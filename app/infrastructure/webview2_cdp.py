# -*- coding: utf-8 -*-
"""Background Chrome DevTools Protocol (CDP) adapter for MyASUS Edge WebView2.

Allows filling ASUS SSO login/registration/OTP forms inside WebView2 without
stealing mouse cursor, foreground window focus, or Windows clipboard.
Configure WebView2 via Registry Policy or environment variable:
    reg add "HKCU\\Software\\Policies\\Microsoft\\Edge\\WebView2\\AdditionalBrowserArguments" /v "*" /t REG_SZ /d "--remote-debugging-port=9222 --remote-allow-origins=*" /f
"""

import base64
import json
import os
import re
import secrets
import socket
import struct
import time
import urllib.parse
import urllib.request
from typing import Any, Dict, List, Optional, Tuple


DEFAULT_CDP_PORT = int(os.environ.get("MYASUS_CDP_PORT", "9222") or "9222")
_SKIP_URL_RE = re.compile(r"recaptcha|privacy|policy|terms|legal", re.I)
_RATE_LIMIT_RE = re.compile(
    r"目前系統無法完成驗證|請稍候.*分鐘|請稍後.*分鐘|unable to complete verification|try again in \d+ minute|too many attempts",
    re.I,
)


def playwright_cookies_to_cdp(cookies: List[Dict[str, Any]], domain_suffix: str = "asus.com") -> List[Dict[str, Any]]:
    """Convert Playwright/Camoufox cookies into CDP Network.CookieParam dicts (only *.asus.com by default)."""
    out: List[Dict[str, Any]] = []
    suffix = (domain_suffix or "").lower().lstrip(".")
    for c in cookies or []:
        if not isinstance(c, dict):
            continue
        name = str(c.get("name") or "")
        domain = str(c.get("domain") or "").strip()
        if not name or not domain:
            continue
        dom_l = domain.lower().lstrip(".")
        if suffix and not (dom_l == suffix or dom_l.endswith("." + suffix)):
            continue
        item: Dict[str, Any] = {
            "name": name,
            "value": str(c.get("value") if c.get("value") is not None else ""),
            "domain": domain,
            "path": str(c.get("path") or "/"),
            "secure": bool(c.get("secure", False)),
            "httpOnly": bool(c.get("httpOnly", False)),
        }
        ss = str(c.get("sameSite") or "").strip().capitalize()
        if ss in ("Strict", "Lax", "None"):
            item["sameSite"] = ss
            if ss == "None":
                item["secure"] = True
        try:
            exp = float(c.get("expires", -1))
        except (TypeError, ValueError):
            exp = -1.0
        if exp > 0:
            item["expires"] = exp
        out.append(item)
    return out


class CdpConnectionError(OSError):
    """Raised when CDP port is unreachable or WebSocket upgrade fails."""


class _BufferedSocket:
    """Preserves leftover bytes read past HTTP 101 headers during WebSocket upgrade."""

    def __init__(self, sock: socket.socket, initial: bytes = b""):
        self.sock = sock
        self.buf = bytearray(initial)

    def recv_exact(self, n: int) -> bytes:
        while len(self.buf) < n:
            chunk = self.sock.recv(max(4096, n - len(self.buf)))
            if not chunk:
                raise EOFError("WebSocket closed")
            self.buf.extend(chunk)
        out = bytes(self.buf[:n])
        del self.buf[:n]
        return out


def _recv_exact(sock_or_buf, n: int) -> bytes:
    if isinstance(sock_or_buf, _BufferedSocket):
        return sock_or_buf.recv_exact(n)
    buf = bytearray()
    while len(buf) < n:
        chunk = sock_or_buf.recv(n - len(buf))
        if not chunk:
            raise EOFError("WebSocket closed")
        buf.extend(chunk)
    return bytes(buf)


def _ws_send_text(sock: socket.socket, payload_text: str) -> None:
    data = payload_text.encode("utf-8")
    mask_key = secrets.token_bytes(4)
    header = bytearray([0x81])  # FIN + text opcode
    length = len(data)
    if length < 126:
        header.append(0x80 | length)
    elif length < 65536:
        header.append(0x80 | 126)
        header.extend(struct.pack("!H", length))
    else:
        header.append(0x80 | 127)
        header.extend(struct.pack("!Q", length))
    header.extend(mask_key)
    masked = bytes(b ^ mask_key[i & 3] for i, b in enumerate(data))
    sock.sendall(bytes(header) + masked)


def _ws_recv_frame(sock_or_buf) -> Tuple[int, bytes, bool]:
    b1, b2 = _recv_exact(sock_or_buf, 2)
    fin = bool(b1 & 0x80)
    opcode = b1 & 0x0F
    masked = bool(b2 & 0x80)
    length = b2 & 0x7F
    if length == 126:
        length = struct.unpack("!H", _recv_exact(sock_or_buf, 2))[0]
    elif length == 127:
        length = struct.unpack("!Q", _recv_exact(sock_or_buf, 8))[0]
    mask_key = _recv_exact(sock_or_buf, 4) if masked else b""
    payload = _recv_exact(sock_or_buf, length) if length else b""
    if masked:
        payload = bytes(b ^ mask_key[i & 3] for i, b in enumerate(payload))
    return opcode, payload, fin


def _cdp_rpc(ws_url: str, method: str, params: Optional[Dict[str, Any]] = None, timeout: float = 12.0) -> Dict[str, Any]:
    parsed = urllib.parse.urlparse(ws_url)
    host = parsed.hostname or "127.0.0.1"
    port = parsed.port or DEFAULT_CDP_PORT
    path = parsed.path or "/"
    if parsed.query:
        path += "?" + parsed.query

    key = base64.b64encode(secrets.token_bytes(16)).decode("ascii")
    # Intentionally omit Origin header so Chromium DevToolsHttpHandler accepts local upgrades
    req = (
        f"GET {path} HTTP/1.1\r\n"
        f"Host: {host}:{port}\r\n"
        f"Upgrade: websocket\r\n"
        f"Connection: Upgrade\r\n"
        f"Sec-WebSocket-Key: {key}\r\n"
        f"Sec-WebSocket-Version: 13\r\n\r\n"
    )

    try:
        sock = socket.create_connection((host, port), timeout=timeout)
    except OSError as exc:
        raise CdpConnectionError(str(exc)) from exc

    try:
        sock.settimeout(timeout)
        sock.sendall(req.encode("ascii"))
        resp_buf = b""
        while b"\r\n\r\n" not in resp_buf:
            chunk = sock.recv(4096)
            if not chunk:
                raise CdpConnectionError("WebSocket handshake closed")
            resp_buf += chunk
        hdr_bytes, leftover = resp_buf.split(b"\r\n\r\n", 1)
        status_line = hdr_bytes.split(b"\r\n", 1)[0].decode("ascii", "replace")
        if "101" not in status_line:
            raise CdpConnectionError(f"WebSocket upgrade failed: {status_line}")

        reader = _BufferedSocket(sock, leftover)
        req_id = 1
        _ws_send_text(sock, json.dumps({"id": req_id, "method": method, "params": params or {}}))

        deadline = time.time() + timeout
        frag_buf = bytearray()
        frag_opcode = 0
        while time.time() < deadline:
            opcode, payload, fin = _ws_recv_frame(reader)
            if opcode == 0x8:  # close
                break
            if opcode == 0x9:  # ping -> pong
                mask_key = secrets.token_bytes(4)
                masked = bytes(b ^ mask_key[i & 3] for i, b in enumerate(payload))
                sock.sendall(bytes([0x8A, 0x80 | len(payload)]) + mask_key + masked)
                continue
            if opcode == 0xA:  # pong
                continue
            if opcode in (0x1, 0x2):
                frag_opcode = opcode
                frag_buf = bytearray(payload)
            elif opcode == 0x0 and frag_opcode:
                frag_buf.extend(payload)
            else:
                continue
            if not fin:
                continue
            full_payload = bytes(frag_buf)
            cur_opcode = frag_opcode
            frag_buf.clear()
            frag_opcode = 0
            if cur_opcode != 0x1:
                continue
            msg = json.loads(full_payload.decode("utf-8", "replace"))
            if msg.get("id") == req_id:
                if "error" in msg:
                    raise RuntimeError(str(msg["error"]))
                return msg.get("result") or {}
        raise TimeoutError(f"CDP timeout waiting for {method}")
    finally:
        try:
            sock.close()
        except Exception:
            pass


class WebView2CdpClient:
    """Drives ASUS SSO WebView2 pages in the background via Chrome DevTools Protocol."""

    def __init__(self, port: int = DEFAULT_CDP_PORT):
        self.port = int(port or DEFAULT_CDP_PORT)

    def list_targets(self, timeout: float = 1.0) -> List[dict]:
        url = f"http://127.0.0.1:{self.port}/json"
        try:
            with urllib.request.urlopen(url, timeout=timeout) as resp:
                data = json.loads(resp.read().decode("utf-8", "replace"))
                return data if isinstance(data, list) else []
        except Exception:
            return []

    def is_available(self) -> bool:
        return bool(self.list_targets(timeout=0.8))

    def probe_doctor_status(self) -> Tuple[str, str]:
        """Return (level, summary) for WebView2 registry policy and CDP targets."""
        reg_val = ""
        try:
            import winreg
            with winreg.OpenKey(
                winreg.HKEY_CURRENT_USER,
                r"Software\Policies\Microsoft\Edge\WebView2\AdditionalBrowserArguments",
            ) as k:
                reg_val, _ = winreg.QueryValueEx(k, "*")
        except Exception:
            pass
        targets = self.list_targets(timeout=1.0)
        sso = self.find_asus_sso_targets()
        status = "OK" if sso else ("WARN" if (targets or reg_val) else "INFO")
        return status, f"port={self.port} targets={len(targets)} sso_pages={len(sso)} reg_policy={bool(reg_val)}"

    def find_asus_sso_targets(self) -> List[dict]:
        targets = self.list_targets(timeout=1.0)
        primary = []
        secondary = []
        for t in targets:
            ws = t.get("webSocketDebuggerUrl") or ""
            ttype = (t.get("type") or "").lower()
            if not ws or ttype in ("service_worker", "shared_worker", "worker"):
                continue
            url = (t.get("url") or "").lower()
            title = t.get("title") or ""
            if _SKIP_URL_RE.search(url):
                continue
            matched = ("account.asus.com" in url) or any(
                k in title for k in ("華碩帳號", "ASUS Account", "登入帳號", "加入華碩", "馬上加入")
            )
            if not matched:
                continue
            if ttype in ("", "page", "webview"):
                primary.append(t)
            else:
                secondary.append(t)
        return primary + secondary

    def find_asus_sso_target(self) -> Optional[dict]:
        cands = self.find_asus_sso_targets()
        return cands[0] if cands else None

    def close_target(self, target_id: str, ws_url: str = "") -> bool:
        """Close a WebView2/Chromium target cleanly via /json/close or Target.closeTarget."""
        tid = (target_id or "").strip()
        if tid:
            try:
                url = f"http://127.0.0.1:{self.port}/json/close/{urllib.parse.quote(tid, safe='')}"
                with urllib.request.urlopen(url, timeout=2.0) as resp:
                    _ = resp.read()
                return True
            except Exception:
                pass
        if ws_url and tid:
            try:
                _cdp_rpc(ws_url, "Target.closeTarget", {"targetId": tid}, timeout=2.5)
                return True
            except Exception:
                pass
        return False

    def cleanup_extra_sso_targets(
        self,
        *,
        keep_ws: str = "",
        close_errors: bool = True,
        max_keep_sso: int = 1,
    ) -> int:
        """Close duplicate ASUS SSO popups and chrome-error WebView2 targets so memory does not bloat.

        Closing a WebView2 target that MyASUS itself still owns freezes MyASUS ("Not Responding" + dimmed modal),
        so this is opt-in only: set MYASUS_CLOSE_DUP_SSO=1. Default is a no-op; recover_error_page() reloads instead.
        """
        if os.environ.get("MYASUS_NO_WEBVIEW_CLEANUP", "").strip() == "1":
            return 0
        if os.environ.get("MYASUS_CLOSE_DUP_SSO", "").strip() != "1":
            return 0
        targets = self.list_targets(timeout=1.0)
        if not targets:
            return 0
        closed = 0
        kept_ids = set()
        sso_targets = []
        for t in targets:
            tid = str(t.get("id") or "")
            ws = str(t.get("webSocketDebuggerUrl") or "")
            ttype = (t.get("type") or "").lower()
            url = (t.get("url") or "").lower()
            title = t.get("title") or ""
            if ttype in ("service_worker", "shared_worker", "worker"):
                continue
            if close_errors and url.startswith("chrome-error://") and ws != keep_ws:
                if self.close_target(tid, ws):
                    closed += 1
                    continue
            if _SKIP_URL_RE.search(url):
                continue
            matched = ("account.asus.com" in url) or any(
                k in title for k in ("華碩帳號", "ASUS Account", "登入帳號", "加入華碩", "馬上加入")
            )
            if matched and ttype in ("", "page", "webview"):
                sso_targets.append(t)

        if max_keep_sso >= 0 and len(sso_targets) > max_keep_sso:
            if keep_ws:
                for t in sso_targets:
                    if t.get("webSocketDebuggerUrl") == keep_ws and len(kept_ids) < max_keep_sso:
                        kept_ids.add(str(t.get("id") or ""))
            for t in sso_targets:
                tid = str(t.get("id") or "")
                if len(kept_ids) < max_keep_sso:
                    kept_ids.add(tid)
                    continue
                if tid in kept_ids:
                    continue
                if self.close_target(tid, str(t.get("webSocketDebuggerUrl") or "")):
                    closed += 1
        return closed

    def recover_error_page(self) -> bool:
        """Recover chrome-error:// pages via safe history navigation without calling location.reload()."""
        targets = self.list_targets(timeout=1.0)
        recovered = False
        for t in targets:
            ws = t.get("webSocketDebuggerUrl") or ""
            ttype = (t.get("type") or "").lower()
            if not ws or ttype in ("service_worker", "shared_worker", "worker"):
                continue
            url = (t.get("url") or "").lower()
            if not url.startswith("chrome-error://"):
                continue
            try:
                # Never call location.reload() inside MyASUS WebView2; it deadlocks the host UI thread.
                did_back = bool(
                    self._eval_js(
                        ws,
                        "(() => { try { if (location.href.startsWith('chrome-error://') && history.length > 1) { history.back(); return true; } } catch (_) {} return false; })()",
                        timeout=2.5,
                    )
                )
                if did_back:
                    recovered = True
            except Exception:
                continue
        return recovered

    def _eval_js(self, ws_url: str, js_code: str, timeout: float = 15.0) -> Any:
        res = _cdp_rpc(
            ws_url,
            "Runtime.evaluate",
            {
                "expression": js_code,
                "awaitPromise": True,
                "returnByValue": True,
            },
            timeout=timeout,
        )
        exc = res.get("exceptionDetails")
        if exc:
            raise RuntimeError(str(exc))
        return (res.get("result") or {}).get("value")

    def _dispatch_trusted_click(self, ws_url: str, x: float, y: float) -> bool:
        """Send a real Chromium-trusted mouse click at viewport (x, y) via CDP without moving the OS cursor."""
        try:
            xi = float(x)
            yi = float(y)
            if xi <= 0 or yi <= 0:
                return False
            _cdp_rpc(
                ws_url,
                "Input.dispatchMouseEvent",
                {"type": "mouseMoved", "x": xi, "y": yi, "button": "none"},
                timeout=5.0,
            )
            _cdp_rpc(
                ws_url,
                "Input.dispatchMouseEvent",
                {
                    "type": "mousePressed",
                    "x": xi,
                    "y": yi,
                    "button": "left",
                    "buttons": 1,
                    "clickCount": 1,
                },
                timeout=5.0,
            )
            time.sleep(0.06)
            _cdp_rpc(
                ws_url,
                "Input.dispatchMouseEvent",
                {
                    "type": "mouseReleased",
                    "x": xi,
                    "y": yi,
                    "button": "left",
                    "buttons": 0,
                    "clickCount": 1,
                },
                timeout=5.0,
            )
            return True
        except Exception:
            return False

    def _dispatch_trusted_enter(self, ws_url: str) -> bool:
        """Send a real Chromium-trusted Enter key press via CDP without activating the window."""
        try:
            _cdp_rpc(
                ws_url,
                "Input.dispatchKeyEvent",
                {
                    "type": "rawKeyDown",
                    "key": "Enter",
                    "code": "Enter",
                    "windowsVirtualKeyCode": 13,
                    "nativeVirtualKeyCode": 13,
                },
                timeout=5.0,
            )
            _cdp_rpc(
                ws_url,
                "Input.dispatchKeyEvent",
                {
                    "type": "keyUp",
                    "key": "Enter",
                    "code": "Enter",
                    "windowsVirtualKeyCode": 13,
                    "nativeVirtualKeyCode": 13,
                },
                timeout=5.0,
            )
            return True
        except Exception:
            return False

    def _dispatch_trusted_type(self, ws_url: str, selector: str, text: str) -> bool:
        """Focus an input, clear it, and insert text via CDP Input.insertText so React/Vue state always updates."""
        try:
            prep_js = f"""
            (() => {{
              const el = document.querySelector({json.dumps(selector)});
              if (!el || el.disabled) return false;
              el.scrollIntoView({{ block: 'center' }});
              el.focus();
              try {{
                if (typeof el.setSelectionRange === 'function') el.setSelectionRange(0, (el.value || '').length);
                else if (typeof el.select === 'function') el.select();
              }} catch (_) {{}}
              return true;
            }})()
            """
            if not self._eval_js(ws_url, prep_js, timeout=4.0):
                return False
            _cdp_rpc(
                ws_url,
                "Input.dispatchKeyEvent",
                {
                    "type": "rawKeyDown",
                    "key": "Backspace",
                    "code": "Backspace",
                    "windowsVirtualKeyCode": 8,
                    "nativeVirtualKeyCode": 8,
                },
                timeout=4.0,
            )
            _cdp_rpc(
                ws_url,
                "Input.dispatchKeyEvent",
                {
                    "type": "keyUp",
                    "key": "Backspace",
                    "code": "Backspace",
                    "windowsVirtualKeyCode": 8,
                    "nativeVirtualKeyCode": 8,
                },
                timeout=4.0,
            )
            if text:
                _cdp_rpc(ws_url, "Input.insertText", {"text": text}, timeout=5.0)
            return True
        except Exception:
            return False

    def get_sso_view_state(self) -> str:
        """Returns 'otp', 'signup', 'login', or '' for any visible ASUS SSO WebView2 page."""
        for t in self.find_asus_sso_targets():
            ws_url = t.get("webSocketDebuggerUrl") or ""
            if not ws_url:
                continue
            try:
                st = self._eval_js(
                    ws_url,
                    """
                    (() => {
                      if (document.visibilityState === 'hidden' || window.innerWidth < 120 || window.innerHeight < 120) return '';
                      const isVis = (el) => {
                        if (!el) return false;
                        const r = el.getBoundingClientRect();
                        if (r.width <= 4 || r.height <= 4) return false;
                        const s = getComputedStyle(el);
                        return s.visibility !== 'hidden' && s.display !== 'none';
                      };
                      const txt = document.body ? (document.body.innerText || '') : '';
                      if (/目前系統無法完成驗證|請稍候.*分鐘|請稍後.*分鐘|unable to complete verification|try again in \d+ minute|too many attempts/i.test(txt)) return 'rate_limit';
                      if (/您的驗證碼已過期|驗證碼已過期|請重新申請新的驗證碼|verification code.*expired|code has expired|đã hết hạn/i.test(txt)) return 'otp_expired';
                      if (isVis(document.querySelector('#txtPassword2'))) return 'signup';
                      if (isVis(document.querySelector('#txtMail')) || isVis(document.querySelector('#txtPassword1'))) return 'login';
                      if (/驗證碼|認證碼|验证码|认证码|verification code/i.test(txt)) return 'otp';
                      if (/登入帳號|馬上加入/i.test(txt)) return 'login';
                      return '';
                    })()
                    """,
                    timeout=2.5,
                )
                if st in ("rate_limit", "otp_expired", "otp", "signup", "login"):
                    return st
            except Exception:
                continue
        return ""

    def has_visible_sso_form(self) -> bool:
        """Fast check whether an ASUS Login/SignUp/OTP WebView2 page is actively visible."""
        return bool(self.get_sso_view_state())

    def _ranked_cookie_targets(self) -> List[dict]:
        """Return safe WebView2 page targets prioritized for *.asus.com cookie storage."""
        ranked = []
        for idx, t in enumerate(self.list_targets(timeout=1.0)):
            ws = str(t.get("webSocketDebuggerUrl") or "")
            ttype = (t.get("type") or "").lower()
            url = (t.get("url") or "").lower()
            if not ws or ttype in ("service_worker", "shared_worker", "worker"):
                continue
            if url.startswith(("devtools://", "edge://", "chrome://", "chrome-extension://", "chrome-error://")):
                continue
            if "asc-appservice" in url or "account.asus.com" in url:
                prio = 0
            elif "asus.com" in url:
                prio = 1
            elif ttype in ("page", "webview", ""):
                prio = 2
            else:
                prio = 3
            ranked.append((prio, idx, t))
        ranked.sort(key=lambda item: (item[0], item[1]))
        return [item[2] for item in ranked]

    @staticmethod
    def _expand_sso_cookie_domains(params: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """Ensure shared ASUS SSO cookies also cover .asus.com so asc-appservice-03.asus.com receives them."""
        shared_sso_names = {"aticket", "ssoauth", "eid", "mid", "token_product", "isreadcookiepolicy"}
        out = list(params)
        seen = {(str(c.get("name") or ""), str(c.get("domain") or "").lower()) for c in out}
        for c in params:
            name_l = str(c.get("name") or "").lower()
            dom_l = str(c.get("domain") or "").lower()
            if name_l in shared_sso_names and dom_l != ".asus.com" and (c.get("name"), ".asus.com") not in seen:
                clone = dict(c)
                clone["domain"] = ".asus.com"
                clone["path"] = "/"
                out.append(clone)
                seen.add((str(c.get("name") or ""), ".asus.com"))
        return out

    def import_cookies(self, cookies: List[Dict[str, Any]]) -> int:
        """Inject Camoufox/Playwright cookies for *.asus.com safely via Network.setCookies without crashing WebView2."""
        params = playwright_cookies_to_cdp(cookies)
        if not params:
            return 0
        payload = self._expand_sso_cookie_domains(params)
        targets = self._ranked_cookie_targets()
        for t in targets:
            ws = str(t.get("webSocketDebuggerUrl") or "")
            if not ws:
                continue
            try:
                _cdp_rpc(ws, "Network.setCookies", {"cookies": payload}, timeout=4.0)
                return len(payload)
            except Exception:
                pass
            set_ok = 0
            for item in payload:
                c_param = dict(item)
                dom_host = str(c_param.get("domain") or "").lstrip(".")
                path_part = str(c_param.get("path") or "/")
                if dom_host and "url" not in c_param:
                    c_param["url"] = f"https://{dom_host}{path_part if path_part.startswith('/') else '/'}"
                try:
                    res = _cdp_rpc(ws, "Network.setCookie", c_param, timeout=2.5)
                    if isinstance(res, dict) and res.get("success", True):
                        set_ok += 1
                except Exception:
                    continue
            if set_ok > 0:
                return set_ok
            url_l = (t.get("url") or "").lower()
            if "asus.com" in url_l:
                try:
                    _cdp_rpc(ws, "Storage.setCookies", {"cookies": payload}, timeout=4.0)
                    return len(payload)
                except Exception:
                    continue
        return 0

    def clear_asus_sso_data(self) -> int:
        """Clear cookies/storage/cache ONLY for ASUS SSO origins inside MyASUS WebView2."""
        targets = self.find_asus_sso_targets() or self._ranked_cookie_targets()
        cleared = 0
        origins = ("https://account.asus.com", "https://asc-appservice-03.asus.com")
        for t in targets:
            ws = str(t.get("webSocketDebuggerUrl") or "")
            ttype = (t.get("type") or "").lower()
            if not ws or ttype in ("service_worker", "shared_worker", "worker"):
                continue
            any_origin_ok = False
            for origin in origins:
                try:
                    _cdp_rpc(
                        ws,
                        "Storage.clearDataForOrigin",
                        {
                            "origin": origin,
                            "storageTypes": "cookies,local_storage,session_storage,cache_storage",
                        },
                        timeout=2.5,
                    )
                    any_origin_ok = True
                except Exception:
                    continue
            if any_origin_ok:
                cleared += 1
                break
        return cleared

    def prepare_login_form(self, email_addr: str, password: str = "") -> Optional[Tuple[bool, str]]:
        """Waits for Login WebView2 to finish loading, fills fields, and verifies readback."""
        if not self.is_available():
            return None

        self.cleanup_extra_sso_targets(close_errors=True, max_keep_sso=1)
        ready_ws_list: List[str] = []
        last_switch_ts = 0.0
        saw_any_sso_dom = False
        recovered_err_once = False
        for tick in range(22):
            cands = self.find_asus_sso_targets()
            if not cands:
                if not recovered_err_once and self.recover_error_page():
                    recovered_err_once = True
                    saw_any_sso_dom = True
                    time.sleep(1.5)
                    continue
                if tick >= 4:
                    return None
                time.sleep(0.45)
                continue
            ready_ws_list = []
            for t in cands:
                ws_url = t["webSocketDebuggerUrl"]
                can_click_switch = (time.time() - last_switch_ts) >= 3.0
                try:
                    state = self._eval_js(
                        ws_url,
                        f"""
                        (() => {{
                          if (document.visibilityState === 'hidden' || window.innerWidth < 120 || window.innerHeight < 120) {{
                            return 'hidden_webview';
                          }}
                          if (document.readyState !== 'complete') return 'loading';
                          const isVis = (el) => {{
                            if (!el) return false;
                            const r = el.getBoundingClientRect();
                            if (r.width <= 2 || r.height <= 2) return false;
                            const st = getComputedStyle(el);
                            return st.visibility !== 'hidden' && st.display !== 'none';
                          }};
                          const mail = document.querySelector('#txtMail');
                          const pw1 = document.querySelector('#txtPassword1');
                          const pw2 = document.querySelector('#txtPassword2');
                          if (isVis(pw2)) {{
                            if ({json.dumps(can_click_switch)}) {{
                              const backLogin = document.querySelector('#LogInLink') ||
                                Array.from(document.querySelectorAll('u, a')).find(e => /^(登入|Log in)$/i.test((e.textContent || '').trim()));
                              if (backLogin) {{ backLogin.click(); return 'switched'; }}
                            }}
                            return 'on_signup';
                          }}
                          if (isVis(mail) && isVis(pw1) && !mail.disabled && !pw1.disabled) return 'ready';
                          if ({json.dumps(can_click_switch)}) {{
                            const nextBtn = Array.from(document.querySelectorAll('a, button, [role="button"]')).find(
                              e => isVis(e) && !e.disabled && /^(立即登入|前往登入|開始使用|完成|確定|確認|Continue|Confirm|Start|Log in|Sign in)$/i.test((e.textContent || '').trim())
                            );
                            if (nextBtn) {{ nextBtn.click(); return 'switched'; }}
                          }}
                          return 'loading';
                        }})()
                        """,
                        timeout=5.0,
                    )
                except CdpConnectionError:
                    return None
                except Exception:
                    continue
                if state == "ready":
                    ready_ws_list.append(ws_url)
                elif state == "switched":
                    last_switch_ts = time.time()
                    saw_any_sso_dom = True
                elif state in ("on_signup", "loading"):
                    saw_any_sso_dom = True
            if ready_ws_list:
                break
            if not saw_any_sso_dom and tick >= 5:
                return None
            time.sleep(0.5)

        if not ready_ws_list:
            return None

        js = f"""
        (async () => {{
          const sleep = (ms) => new Promise(r => setTimeout(r, ms));
          const expMail = {json.dumps(email_addr or "")};
          const expPw = {json.dumps(password or "")};
          const setVal = async (el, v) => {{
            if (!el) return false;
            el.focus();
            const desc = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, 'value');
            if (desc && desc.set) desc.set.call(el, v); else el.value = v;
            el.dispatchEvent(new Event('input', {{ bubbles: true }}));
            el.dispatchEvent(new Event('change', {{ bubbles: true }}));
            await sleep(80);
            el.dispatchEvent(new Event('blur', {{ bubbles: true }}));
            return (el.value || '') === v;
          }};

          // Wait briefly for late Vue/ASUS scripts to finish hydrating before first write
          await sleep(300);

          let mVerified = false;
          let pVerified = false;
          let rVerified = false;
          for (let attempt = 0; attempt < 4; attempt++) {{
            const mail = document.querySelector('#txtMail');
            const pw = document.querySelector('#txtPassword1');
            const rem = document.querySelector('#option');
            if (!mail || !pw) {{
              await sleep(400);
              continue;
            }}
            await setVal(mail, expMail);
            await setVal(pw, expPw);
            if (rem && !rem.checked) {{
              rem.click();
              if (!rem.checked) {{
                const lbl = document.querySelector('label[for="option"]');
                if (lbl) lbl.click();
              }}
            }}
            await sleep(550);
            const mailAfter = document.querySelector('#txtMail');
            const pwAfter = document.querySelector('#txtPassword1');
            const remAfter = document.querySelector('#option');
            mVerified = !!mailAfter && (mailAfter.value || '').trim().toLowerCase() === expMail.trim().toLowerCase();
            pVerified = !!pwAfter && (expPw ? (pwAfter.value === expPw) : (pwAfter.value === ''));
            rVerified = !remAfter || !!remAfter.checked;
            if (mVerified && pVerified && rVerified) break;
            await sleep(350);
          }}

          const isVis = (el) => {{
            if (!el) return false;
            const r = el.getBoundingClientRect();
            if (r.width <= 8 || r.height <= 8) return false;
            const st = getComputedStyle(el);
            return st.visibility !== 'hidden' && st.display !== 'none';
          }};
          const isBtnEnabled = (el) => {{
            if (!el || el.disabled) return false;
            if (el.hasAttribute('inert') || el.getAttribute('aria-disabled') === 'true') return false;
            if (/disabled/i.test(el.className || '')) return false;
            return true;
          }};
          const pwAnchor = document.querySelector('#txtPassword1');
          const pwRect = pwAnchor ? pwAnchor.getBoundingClientRect() : null;
          const findLoginBtn = () => Array.from(document.querySelectorAll('button, a, input[type="submit"], [role="button"]')).find(e => {{
            if (!isVis(e)) return false;
            const t = ((e.textContent || e.value || '')).trim();
            if (/Google|Facebook|Apple|Microsoft|LINE|WeChat|微博|一次性|忘記|Forgot|立即註冊|馬上加入|Sign\s*up|Register/i.test(t)) return false;
            if (!/^(登入|登\s*入|登录|登\s*录|Login|Log\s*in|Sign\s*in|下一步|Next|Continue)$/i.test(t) &&
                !/^(btnLogin|btnSignIn|btnSubmit|loginBtn|submitBtn)$/i.test(e.id || '')) return false;
            if (pwRect && pwRect.height > 2) {{
              const br = e.getBoundingClientRect();
              if (br.bottom < pwRect.top - 8) return false;
            }}
            return true;
          }});
          let btn = findLoginBtn();
          for (let w = 0; w < 12; w++) {{
            btn = findLoginBtn();
            if (btn && isBtnEnabled(btn)) break;
            await sleep(250);
          }}
          if (btn && !isBtnEnabled(btn)) btn = null;
          let btnX = 0, btnY = 0, btnInfo = '';
          if (btn) {{
            btn.scrollIntoView({{ block: 'center' }});
            await sleep(160);
            const r = btn.getBoundingClientRect();
            if (r.width > 4 && r.height > 4) {{
              btnX = Math.round(r.left + r.width / 2);
              btnY = Math.round(r.top + r.height / 2);
            }}
            const hit = (btnX > 0 && btnY > 0) ? document.elementFromPoint(btnX, btnY) : null;
            btnInfo = `${{btn.tagName}}#${{btn.id || ''}}@${{btnX}},${{btnY}}/${{hit ? hit.tagName : 'none'}}`;
          }}
          const hasCaptcha = Array.from(document.querySelectorAll('iframe')).some(f => isVis(f) && /recaptcha|captcha/i.test(f.src || '') && f.getBoundingClientRect().height > 120);
          return {{
            mVerified,
            pVerified,
            rVerified,
            hasBtn: !!btn,
            btnX,
            btnY,
            btnInfo,
            hasCaptcha,
          }};
        }})()
        """
        js_login_status = """
        (() => {
          const isVis = (el) => {
            if (!el) return false;
            const r = el.getBoundingClientRect();
            if (r.width <= 8 || r.height <= 8) return false;
            const st = getComputedStyle(el);
            return st.visibility !== 'hidden' && st.display !== 'none';
          };
          const pw = document.querySelector('#txtPassword1');
          const stillOnLogin = isVis(pw) && !pw.disabled;
          const nodes = Array.from(document.querySelectorAll('.message, [class*="error"], [class*="Error"], [class*="message"], [class*="alert"], #pnlMsg'));
          let err = '';
          for (const n of nodes) {
            if (!isVis(n)) continue;
            const t = (n.textContent || '').trim();
            if (t && t.length <= 160 && /錯誤|有誤|不正確|失敗|鎖定|請輸入|驗證|頻繁|無法|超過|error|invalid|incorrect|failed|required|ParameterIsRequired/i.test(t)) {
              err = t;
              break;
            }
          }
          return { stillOnLogin, err };
        })()
        """
        js_login_js_click = """
        (() => {
          const isVis = (el) => {
            if (!el) return false;
            const r = el.getBoundingClientRect();
            if (r.width <= 8 || r.height <= 8) return false;
            const st = getComputedStyle(el);
            return st.visibility !== 'hidden' && st.display !== 'none';
          };
          const pwAnchor = document.querySelector('#txtPassword1');
          const pwRect = pwAnchor ? pwAnchor.getBoundingClientRect() : null;
          const btn = Array.from(document.querySelectorAll('button, a, input[type="submit"], [role="button"]')).find(e => {
            if (!isVis(e) || e.disabled) return false;
            const t = ((e.textContent || e.value || '')).trim();
            if (/Google|Facebook|Apple|Microsoft|LINE|WeChat|微博|一次性|忘記|Forgot|立即註冊|馬上加入|Sign\\s*up|Register/i.test(t)) return false;
            if (!/^(登入|登\\s*入|登录|登\\s*录|Login|Log\\s*in|Sign\\s*in|下一步|Next|Continue)$/i.test(t) &&
                !/^(btnLogin|btnSignIn|btnSubmit|loginBtn|submitBtn)$/i.test(e.id || '')) return false;
            if (pwRect && pwRect.height > 2) {
              const br = e.getBoundingClientRect();
              if (br.bottom < pwRect.top - 8) return false;
            }
            return true;
          });
          if (btn) {
            btn.scrollIntoView({ block: 'center' });
            btn.focus();
            for (const evType of ['pointerdown', 'mousedown', 'pointerup', 'mouseup']) {
              btn.dispatchEvent(new MouseEvent(evType, { bubbles: true, cancelable: true, view: window }));
            }
            btn.click();
            return 'btn_clicked';
          }
          if (pwAnchor && isVis(pwAnchor) && !pwAnchor.disabled) {
            const frm = pwAnchor.closest('form');
            if (frm && typeof frm.requestSubmit === 'function') {
              try { frm.requestSubmit(); return 'form_submitted'; } catch (_) {}
            }
          }
          return 'none';
        })()
        """
        best_detail = ""
        any_ok = False
        for ws_url in ready_ws_list:
            try:
                out = self._eval_js(ws_url, js, timeout=16.0)
                if not isinstance(out, dict):
                    continue
                m_ok = bool(out.get("mVerified"))
                p_ok = bool(out.get("pVerified"))
                r_ok = bool(out.get("rVerified"))
                has_btn = bool(out.get("hasBtn"))
                btn_x = float(out.get("btnX") or 0)
                btn_y = float(out.get("btnY") or 0)
                btn_info = str(out.get("btnInfo") or "")
                has_captcha = bool(out.get("hasCaptcha"))
                clicked = False
                submitted = False
                login_err = ""
                click_mode = "none"

                def _poll_login_transition(polls: int = 6) -> bool:
                    nonlocal login_err
                    for _ in range(polls):
                        time.sleep(0.3)
                        try:
                            st = self._eval_js(ws_url, js_login_status, timeout=3.5)
                        except Exception:
                            return True
                        if isinstance(st, dict):
                            if st.get("err"):
                                login_err = str(st.get("err"))
                            if not st.get("stillOnLogin"):
                                return True
                            if login_err:
                                return False
                    return False

                if m_ok and p_ok and password and not has_captcha:
                    # Brief human-like pause before submitting so reCAPTCHA v3 finishes collecting
                    # page telemetry instead of flagging an instant <500ms bot click.
                    time.sleep(secrets.SystemRandom().uniform(1.6, 2.4))
                    # Step 1: Try real Chromium-trusted CDP mouse click (works for reCAPTCHA v3 / isTrusted handlers)
                    if has_btn and btn_x > 0 and btn_y > 0:
                        jitter_x = btn_x + secrets.SystemRandom().uniform(-3.0, 3.0)
                        jitter_y = btn_y + secrets.SystemRandom().uniform(-2.0, 2.0)
                        if self._dispatch_trusted_click(ws_url, jitter_x, jitter_y):
                            clicked = True
                            click_mode = "cdp_mouse"
                            submitted = _poll_login_transition(8)

                    # Step 2: If unfocused WebView2 swallowed Input.dispatchMouseEvent, fall back to JS el.click()
                    if not submitted and not login_err:
                        try:
                            js_res = self._eval_js(ws_url, js_login_js_click, timeout=5.0)
                            if js_res and js_res != "none":
                                clicked = True
                                click_mode = str(js_res)
                                submitted = _poll_login_transition(7)
                        except Exception:
                            submitted = True

                    # Step 3: Last-resort form.requestSubmit() + trusted Enter on #txtPassword1
                    if not submitted and not login_err:
                        try:
                            self._eval_js(
                                ws_url,
                                "(() => { const p = document.querySelector('#txtPassword1'); if (p) { p.focus(); const f = p.closest('form'); if (f && f.requestSubmit) { try { f.requestSubmit(); } catch(_) {} } } })()",
                                timeout=4.0,
                            )
                            self._dispatch_trusted_enter(ws_url)
                            clicked = True
                            click_mode = "enter_submit"
                            submitted = _poll_login_transition(6)
                        except Exception:
                            submitted = True

                if login_err and _RATE_LIMIT_RE.search(login_err):
                    return False, f"RATE_LIMIT_WAIT_60S: {login_err}"

                err_tag = f" err={login_err}" if login_err else ""
                dbg_tag = f" mode={click_mode}" + (f" target={btn_info}" if (not submitted and btn_info) else "")
                det = (
                    f"cdp verified mail={str(m_ok).lower()} pw={str(p_ok).lower()} "
                    f"remember={str(r_ok).lower()} btn={str(has_btn).lower()} "
                    f"clicked={str(clicked).lower()} submitted={str(submitted).lower()}{dbg_tag}{err_tag}"
                )
                ok = m_ok and p_ok and (not password or clicked)
                if ok:
                    any_ok = True
                    best_detail = det
                elif not best_detail:
                    best_detail = det
            except Exception:
                continue
        if any_ok:
            return True, best_detail
        return None

    def prepare_register_form(self, email_addr: str, password: str) -> Optional[Tuple[bool, str]]:
        """Fills SignUp form via CDP in the background. Returns None if CDP isn't available."""
        if not self.is_available():
            return None

        self.cleanup_extra_sso_targets(close_errors=True, max_keep_sso=1)
        ready_ws = ""
        last_signup_ts = 0.0
        saw_sso_dom = False
        recovered_err_once = False
        for tick in range(25):
            cands = self.find_asus_sso_targets()
            if not cands:
                if not recovered_err_once and self.recover_error_page():
                    recovered_err_once = True
                    saw_sso_dom = True
                    time.sleep(1.5)
                    continue
                if tick >= 3:
                    return None
                time.sleep(0.4)
                continue
            for t in cands:
                ws_url = t["webSocketDebuggerUrl"]
                can_click_signup = (time.time() - last_signup_ts) >= 3.0
                try:
                    state = self._eval_js(
                        ws_url,
                        f"""
                        (() => {{
                          const isVis = (el) => {{
                            if (!el) return false;
                            const r = el.getBoundingClientRect();
                            if (r.width <= 2 || r.height <= 2) return false;
                            const st = getComputedStyle(el);
                            return st.visibility !== 'hidden' && st.display !== 'none';
                          }};
                          const mail = document.querySelector('#txtMail');
                          const pw1 = document.querySelector('#txtPassword1');
                          const pw2 = document.querySelector('#txtPassword2');
                          if (isVis(mail) && isVis(pw1) && isVis(pw2)) return 'ready';
                          const link = Array.from(document.querySelectorAll('a, u, span, button')).find(
                            e => isVis(e) && /^(立即註冊|Sign up|Register)$/i.test((e.textContent || '').trim())
                          );
                          if (link) {{
                            if ({json.dumps(can_click_signup)}) {{ link.click(); return 'clicked_signup'; }}
                            return 'waiting_signup';
                          }}
                          return isVis(mail) ? 'login_dom' : 'empty';
                        }})()
                        """,
                        timeout=5.0,
                    )
                except CdpConnectionError:
                    return None
                except Exception:
                    continue
                if state == "ready":
                    ready_ws = ws_url
                    break
                if state == "clicked_signup":
                    last_signup_ts = time.time()
                    saw_sso_dom = True
                elif state in ("waiting_signup", "login_dom"):
                    saw_sso_dom = True
            if ready_ws:
                break
            if not saw_sso_dom and tick >= 4:
                return None
            time.sleep(0.45)

        if not ready_ws:
            return None

        js_fill = f"""
        (async () => {{
          const sleep = (ms) => new Promise(r => setTimeout(r, ms));
          const expMail = {json.dumps(email_addr)};
          const expPw = {json.dumps(password)};
          const isVis = (el) => {{
            if (!el) return false;
            const r = el.getBoundingClientRect();
            if (r.width <= 1 || r.height <= 1) return false;
            const st = getComputedStyle(el);
            return st.visibility !== 'hidden' && st.display !== 'none';
          }};
          const setVal = async (el, v) => {{
            if (!el) return false;
            el.focus();
            const desc = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, 'value');
            if (desc && desc.set) desc.set.call(el, v); else el.value = v;
            el.dispatchEvent(new Event('input', {{ bubbles: true }}));
            el.dispatchEvent(new Event('change', {{ bubbles: true }}));
            await sleep(80);
            el.dispatchEvent(new Event('blur', {{ bubbles: true }}));
            return (el.value || '') === v;
          }};
          const isBtnEnabled = (el) => {{
            if (!el || el.disabled) return false;
            if (el.hasAttribute('inert') || el.getAttribute('aria-disabled') === 'true') return false;
            if (/disabled/i.test(el.className || '')) return false;
            return true;
          }};
          const getVisibleErrors = () => {{
            const errs = [];
            const bodyTxt = (document.body && document.body.innerText) ? document.body.innerText : '';
            if (/ParameterIsRequired/i.test(bodyTxt)) errs.push('ParameterIsRequired');
            const dupMatch = bodyTxt.match(/此帳號已註冊|已經註冊|已被註冊|already registered|already exists|đã được đăng ký|đã đăng ký.*asus\/rog|tài khoản.*tồn tại/i);
            if (dupMatch) errs.push(dupMatch[0]);
            const nodes = Array.from(document.querySelectorAll('.message, [class*="error"], [class*="Error"], [class*="message"], [class*="alert"], #pnlMsg'));
            for (const n of nodes) {{
              if (!isVis(n)) continue;
              const t = (n.textContent || '').trim();
              if (!t || t.length > 180) continue;
              if (/ParameterIsRequired|此帳號已註冊|已經註冊|已被註冊|already registered|already exists|đã được đăng ký|đã đăng ký.*asus\/rog|tài khoản.*tồn tại|必填|格式|錯誤|error|required|invalid/i.test(t)) {{
                errs.push(t);
              }}
            }}
            return errs;
          }};
          const hasDupErr = () => {{
            return getVisibleErrors().some(t => /此帳號已註冊|已經註冊|已被註冊|already registered|already exists|đã được đăng ký|đã đăng ký.*asus\/rog|tài khoản.*tồn tại/i.test(t));
          }};
          const hasParamReqErr = () => {{
            return getVisibleErrors().some(t => /ParameterIsRequired|必填|required/i.test(t));
          }};
          const isStillOnSignup = () => isVis(document.querySelector('#txtPassword2'));

          // Wait briefly for Vue/ASUS signup scripts to finish hydrating before first write
          await sleep(350);

          const mail = document.querySelector('#txtMail');
          const pw1 = document.querySelector('#txtPassword1');
          const pw2 = document.querySelector('#txtPassword2');
          if (!mail || !pw1 || !pw2) return {{ ok: false, detail: 'cdp: inputs missing' }};

          // Never dispatch blur on an empty #txtMail (triggers async ASUS ParameterIsRequired error)
          let mOk = false, p1Ok = false, p2Ok = false;
          for (let attempt = 0; attempt < 3; attempt++) {{
            mOk = await setVal(mail, expMail);
            await sleep(140);
            p1Ok = await setVal(pw1, expPw);
            await sleep(120);
            p2Ok = await setVal(pw2, expPw);
            await sleep(500);
            if (hasDupErr()) return {{ ok: false, detail: 'EMAIL_EXISTS' }};
            if ((mail.value || '') === expMail && (pw1.value || '') === expPw && (pw2.value || '') === expPw && !hasParamReqErr()) {{
              mOk = p1Ok = p2Ok = true;
              break;
            }}
          }}
          await sleep(300);
          if (hasDupErr()) return {{ ok: false, detail: 'EMAIL_EXISTS' }};

          const pickSelect = async (labelRe, valText, alreadyRe) => {{
            const triggers = Array.from(document.querySelectorAll('.Select__input__3r4iT, [class*="Select__input"]'));
            if (triggers.some(e => alreadyRe.test((e.textContent || '').trim()))) return true;
            const trig = triggers.find(e => labelRe.test((e.textContent || '').trim()));
            if (!trig) return false;
            trig.click();
            await sleep(200);
            const container = trig.closest('[class*="Select__select"]') || (trig.parentElement && trig.parentElement.parentElement) || document;
            const padded = valText.length === 1 ? ('0' + valText) : valText;
            let item = Array.from(container.querySelectorAll('li, [role="option"]')).find(li => {{
              const t = (li.textContent || '').trim();
              return t === valText || t === padded;
            }});
            if (!item) {{
              item = Array.from(document.querySelectorAll('li, [role="option"]')).find(li => {{
                if (!isVis(li)) return false;
                const t = (li.textContent || '').trim();
                return t === valText || t === padded;
              }});
            }}
            if (!item) return false;
            item.click();
            await sleep(140);
            return true;
          }};
          const yOk = await pickSelect(/^(年|Year)$/i, '1995', /^(19\\d\\d|20[012]\\d)$/);
          const moOk = await pickSelect(/^(月|Month)$/i, '6', /^(0?[1-9]|1[0-2])$/);
          const dOk = await pickSelect(/^(日|Day)$/i, '15', /^(0?[1-9]|[12]\\d|3[01])$/);
          const bdayOk = yOk && moOk && dOk;

          const ensureCb = (id) => {{
            const cb = document.querySelector('#' + id);
            if (!cb) return false;
            if (!cb.checked) {{
              cb.click();
              if (!cb.checked) {{
                const lbl = document.querySelector('label[for="' + id + '"]');
                if (lbl) lbl.click();
              }}
            }}
            return !!cb.checked;
          }};
          let agOk = ensureCb('option');
          await sleep(120);
          const o1 = ensureCb('option1');
          const o2 = ensureCb('option2');
          agOk = agOk || (o1 && o2);

          const findSubmit = () => Array.from(document.querySelectorAll('a, button, input[type="submit"], [role="button"]')).find(
            e => isVis(e) && /^(加入帳號|加入账号|Sign [Uu]p|Register|Create account)$/i.test(((e.textContent || e.value || '')).trim())
          );
          // Wait for Vue async validation to remove inert="inert" and ButtonBlue__disabled__*
          let submitEl = findSubmit();
          for (let w = 0; w < 20; w++) {{
            if (hasDupErr()) return {{ ok: false, detail: 'EMAIL_EXISTS' }};
            submitEl = findSubmit();
            if (submitEl && isBtnEnabled(submitEl)) break;
            if (w === 6 && hasParamReqErr()) {{
              await setVal(mail, expMail);
            }}
            await sleep(250);
          }}
          const btnReady = !!(submitEl && isBtnEnabled(submitEl));
          let btnX = 0, btnY = 0;
          if (submitEl) {{
            submitEl.scrollIntoView({{ block: 'center' }});
            await sleep(180);
            const r = submitEl.getBoundingClientRect();
            if (r.width > 4 && r.height > 4) {{
              btnX = Math.round(r.left + r.width / 2);
              btnY = Math.round(r.top + r.height / 2);
            }}
          }}
          return {{
            ok: mOk && p1Ok && p2Ok,
            mOk,
            p1Ok,
            p2Ok,
            bdayOk,
            agOk,
            hasBtn: btnReady,
            btnX,
            btnY,
          }};
        }})()
        """
        js_reg_status = """
        (() => {
          const isVis = (el) => {
            if (!el) return false;
            const r = el.getBoundingClientRect();
            if (r.width <= 1 || r.height <= 1) return false;
            const st = getComputedStyle(el);
            return st.visibility !== 'hidden' && st.display !== 'none';
          };
          const errs = [];
          const bodyTxt = (document.body && document.body.innerText) ? document.body.innerText : '';
          if (/ParameterIsRequired/i.test(bodyTxt)) errs.push('ParameterIsRequired');
          const dupMatch = bodyTxt.match(/此帳號已註冊|已經註冊|已被註冊|already registered|already exists|đã được đăng ký|đã đăng ký.*asus\/rog|tài khoản.*tồn tại/i);
          if (dupMatch) errs.push(dupMatch[0]);
          const nodes = Array.from(document.querySelectorAll('.message, [class*="error"], [class*="Error"], [class*="message"], [class*="alert"], #pnlMsg'));
          for (const n of nodes) {
            if (!isVis(n)) continue;
            const t = (n.textContent || '').trim();
            if (t && t.length <= 180 && /ParameterIsRequired|此帳號已註冊|已經註冊|已被註冊|already registered|already exists|đã được đăng ký|đã đăng ký.*asus\/rog|tài khoản.*tồn tại|必填|格式|錯誤|error|required|invalid/i.test(t)) {
              errs.push(t);
            }
          }
          const dup = errs.some(t => /此帳號已註冊|已經註冊|已被註冊|already registered|already exists|đã được đăng ký|đã đăng ký.*asus\/rog|tài khoản.*tồn tại/i.test(t));
          const paramReq = errs.some(t => /ParameterIsRequired|必填|required/i.test(t));
          const stillOnSignup = isVis(document.querySelector('#txtPassword2'));
          return { dup, paramReq, stillOnSignup, err: errs[0] || '' };
        })()
        """
        js_reg_recover = f"""
        (async () => {{
          const sleep = (ms) => new Promise(r => setTimeout(r, ms));
          const setVal = (el, v) => {{
            if (!el) return false;
            el.focus();
            const desc = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, 'value');
            if (desc && desc.set) desc.set.call(el, v); else el.value = v;
            el.dispatchEvent(new InputEvent('input', {{ bubbles: true, data: v, inputType: 'insertText' }}));
            el.dispatchEvent(new Event('change', {{ bubbles: true }}));
            el.dispatchEvent(new Event('blur', {{ bubbles: true }}));
            return true;
          }};
          const mail = document.querySelector('#txtMail');
          const pw1 = document.querySelector('#txtPassword1');
          const pw2 = document.querySelector('#txtPassword2');
          if (mail) setVal(mail, {json.dumps(email_addr)});
          await sleep(150);
          if (pw1 && pw1.value !== {json.dumps(password)}) setVal(pw1, {json.dumps(password)});
          if (pw2 && pw2.value !== {json.dumps(password)}) setVal(pw2, {json.dumps(password)});
          await sleep(450);
          const btn = Array.from(document.querySelectorAll('a, button, input[type="submit"], [role="button"]')).find(
            e => !e.disabled && /^(加入帳號|加入账号|Sign [Uu]p|Register|Create account)$/i.test(((e.textContent || e.value || '')).trim())
          );
          if (!btn) return {{ btnX: 0, btnY: 0 }};
          btn.scrollIntoView({{ block: 'center' }});
          await sleep(150);
          const r = btn.getBoundingClientRect();
          return {{ btnX: Math.round(r.left + r.width / 2), btnY: Math.round(r.top + r.height / 2) }};
        }})()
        """
        try:
            out = self._eval_js(ready_ws, js_fill, timeout=24.0)
            if not isinstance(out, dict):
                return None
            if out.get("detail") == "EMAIL_EXISTS":
                return False, "EMAIL_EXISTS"
            if not out.get("ok") and out.get("detail"):
                return False, str(out.get("detail"))
            m_ok = bool(out.get("mOk"))
            p1_ok = bool(out.get("p1Ok"))
            p2_ok = bool(out.get("p2Ok"))
            bday_ok = bool(out.get("bdayOk"))
            ag_ok = bool(out.get("agOk"))
            has_btn = bool(out.get("hasBtn"))
            btn_x = float(out.get("btnX") or 0)
            btn_y = float(out.get("btnY") or 0)
            clicked = False
            submitted = False
            last_err = ""

            js_reg_js_click = """
            (() => {
              const btn = Array.from(document.querySelectorAll('a, button, input[type="submit"], [role="button"]')).find(
                e => !e.disabled && !e.hasAttribute('inert') && !/disabled/i.test(e.className || '') && /^(加入帳號|加入账号|Sign [Uu]p|Register|Create account)$/i.test(((e.textContent || e.value || '')).trim())
              );
              if (!btn) return false;
              btn.scrollIntoView({ block: 'center' });
              btn.focus();
              for (const evType of ['pointerdown', 'mousedown', 'pointerup', 'mouseup']) {
                btn.dispatchEvent(new MouseEvent(evType, { bubbles: true, cancelable: true, view: window }));
              }
              btn.click();
              return true;
            })()
            """
            if has_btn and m_ok and p1_ok and p2_ok and bday_ok and ag_ok:
                for sub_try in range(2):
                    if sub_try > 0:
                        rec = self._eval_js(ready_ws, js_reg_recover, timeout=8.0)
                        if isinstance(rec, dict):
                            btn_x = float(rec.get("btnX") or btn_x)
                            btn_y = float(rec.get("btnY") or btn_y)
                    if btn_x > 0 and btn_y > 0:
                        clicked = self._dispatch_trusted_click(ready_ws, btn_x, btn_y) or clicked
                    st = None
                    for _ in range(5):
                        time.sleep(0.3)
                        try:
                            st = self._eval_js(ready_ws, js_reg_status, timeout=4.0)
                        except Exception:
                            submitted = True
                            break
                        if isinstance(st, dict):
                            if st.get("dup"):
                                return False, "EMAIL_EXISTS"
                            if not st.get("stillOnSignup"):
                                submitted = True
                                break
                            last_err = str(st.get("err") or "")
                    # If unfocused WebView2 swallowed trusted mouse event, fall back to JS el.click()
                    if not submitted and not (isinstance(st, dict) and st.get("paramReq")):
                        try:
                            if self._eval_js(ready_ws, js_reg_js_click, timeout=4.0):
                                clicked = True
                        except Exception:
                            submitted = True
                        if not submitted:
                            for _ in range(6):
                                time.sleep(0.3)
                                try:
                                    st = self._eval_js(ready_ws, js_reg_status, timeout=4.0)
                                except Exception:
                                    submitted = True
                                    break
                                if isinstance(st, dict):
                                    if st.get("dup"):
                                        return False, "EMAIL_EXISTS"
                                    if not st.get("stillOnSignup"):
                                        submitted = True
                                        break
                                    last_err = str(st.get("err") or "")
                    if submitted:
                        break
                    if not (isinstance(st, dict) and st.get("paramReq")):
                        break

            err_tag = f" err={last_err}" if last_err else ""
            det = (
                f"cdp mail={str(m_ok).lower()} pw1={str(p1_ok).lower()} pw2={str(p2_ok).lower()} "
                f"bday={str(bday_ok).lower()} agree={str(ag_ok).lower()} btn={str(has_btn).lower()} "
                f"clicked={str(clicked).lower()} submitted={str(submitted).lower()}{err_tag}"
            )
            return bool(m_ok and p1_ok and p2_ok), det
        except CdpConnectionError:
            return None
        except Exception as exc:
            return False, f"cdp error: {exc}"
        return None

    def fill_otp_code(self, code: str) -> Optional[bool]:
        """Fills single or 6-box OTP input and submits via CDP in the background. Returns None if CDP isn't available."""
        if not code or not self.is_available():
            return None
        for _ in range(6):
            cands = self.find_asus_sso_targets()
            for t in cands:
                ws_url = t["webSocketDebuggerUrl"]
                js = f"""
                (async () => {{
                  const sleep = (ms) => new Promise(r => setTimeout(r, ms));
                  const code = {json.dumps(code)};
                  const isVis = (el) => {{
                    if (!el) return false;
                    const r = el.getBoundingClientRect();
                    if (r.width <= 8 || r.height <= 8) return false;
                    const st = getComputedStyle(el);
                    return st.visibility !== 'hidden' && st.display !== 'none';
                  }};
                  const triggerClick = (el) => {{
                    if (!el) return false;
                    el.scrollIntoView({{ block: 'center' }});
                    el.focus();
                    for (const evType of ['pointerdown', 'mousedown', 'pointerup', 'mouseup']) {{
                      el.dispatchEvent(new MouseEvent(evType, {{ bubbles: true, cancelable: true, view: window }}));
                    }}
                    el.click();
                    return true;
                  }};
                  if (isVis(document.querySelector('#txtMail')) || isVis(document.querySelector('#txtPassword1'))) {{
                    return 'not_otp_view';
                  }}
                  const setNative = (el, v) => {{
                    el.focus();
                    const desc = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, 'value');
                    if (desc && desc.set) desc.set.call(el, v); else el.value = v;
                    el.dispatchEvent(new InputEvent('input', {{ bubbles: true, data: v, inputType: 'insertText' }}));
                    el.dispatchEvent(new Event('change', {{ bubbles: true }}));
                    el.dispatchEvent(new KeyboardEvent('keyup', {{ key: (v || '').slice(-1), bubbles: true }}));
                  }};
                  const inputs = Array.from(document.querySelectorAll('input')).filter(el => {{
                    if (el.disabled || el.readOnly) return false;
                    const t = (el.type || 'text').toLowerCase();
                    if (['hidden', 'checkbox', 'radio', 'submit', 'button', 'search', 'password'].includes(t)) return false;
                    const meta = (el.placeholder || '') + ' ' + (el.name || '') + ' ' + (el.id || '') + ' ' + (el.getAttribute('aria-label') || '');
                    if (/尋找ASUS網頁|Search ASUS/i.test(meta)) return false;
                    if (/^txt(Mail|Password)/i.test(el.id || '')) return false;
                    return isVis(el);
                  }});
                  if (!inputs.length) return 'empty';
                  let anchorOtp = null;
                  const narrow = inputs.filter(el => {{
                    const r = el.getBoundingClientRect();
                    return el.maxLength === 1 || (r.width > 10 && r.width < 150);
                  }});
                  let splitRow = [];
                  for (const a of narrow) {{
                    const at = a.getBoundingClientRect().top;
                    const row = narrow
                      .filter(el => Math.abs(el.getBoundingClientRect().top - at) <= 40)
                      .sort((x, y) => x.getBoundingClientRect().left - y.getBoundingClientRect().left);
                    if (row.length >= code.length) {{ splitRow = row; break; }}
                  }}
                  if (splitRow.length >= code.length) {{
                    for (let i = 0; i < code.length; i++) {{
                      setNative(splitRow[i], code[i]);
                      await sleep(60);
                    }}
                    anchorOtp = splitRow[code.length - 1];
                    anchorOtp.dispatchEvent(new Event('blur', {{ bubbles: true }}));
                  }} else {{
                    anchorOtp = inputs.find(el => /驗證|認證|验证|认证|otp|code|verif/i.test(
                      (el.placeholder || '') + ' ' + (el.name || '') + ' ' + (el.id || '') + ' ' + (el.getAttribute('aria-label') || '')
                    )) || inputs[0];
                    setNative(anchorOtp, code);
                    anchorOtp.dispatchEvent(new Event('blur', {{ bubbles: true }}));
                  }}

                  await sleep(300);
                  if (!isVis(anchorOtp)) return 'filled';

                  const otpRect = anchorOtp.getBoundingClientRect();
                  let submitBtn = null;
                  for (let poll = 0; poll < 5; poll++) {{
                    if (!isVis(anchorOtp)) return 'filled';
                    submitBtn = Array.from(document.querySelectorAll('button, a, input[type="submit"], [role="button"]')).find(e => {{
                      if (!isVis(e) || e.disabled) return false;
                      const t = ((e.textContent || e.value || '')).trim();
                      if (/重新|重發|傳送|再寄|resend|send\s*again|返回|上一步|取消|back|cancel|變更|change|其他|another|忘記|forgot/i.test(t)) return false;
                      const idOk = /^(btnSubmit|btnVerify|btnConfirm|btnNext|btnLogin|submitBtn|verifyBtn)$/i.test(e.id || '');
                      const txtOk = /^(送出|驗證|验证|確認|确认|確定|确定|提交|下一步|登入|登录|完成|繼續|继续|submit|verify|confirm|continue|next|login|log\s*in|sign\s*in|ok|done)$/i.test(t);
                      if (!idOk && !txtOk) return false;
                      if (otpRect.height > 2) {{
                        const br = e.getBoundingClientRect();
                        if (br.bottom < otpRect.top - 12) return false;
                      }}
                      return true;
                    }});
                    if (submitBtn) break;
                    await sleep(200);
                  }}

                  let btnX = 0, btnY = 0;
                  if (submitBtn) {{
                    submitBtn.scrollIntoView({{ block: 'center' }});
                    await sleep(140);
                    const r = submitBtn.getBoundingClientRect();
                    if (r.width > 4 && r.height > 4) {{
                      btnX = Math.round(r.left + r.width / 2);
                      btnY = Math.round(r.top + r.height / 2);
                    }}
                  }} else if (anchorOtp) {{
                    anchorOtp.focus();
                  }}
                  return {{ status: 'filled', hasBtn: !!submitBtn, btnX, btnY }};
                }})()
                """
                try:
                    res = self._eval_js(ws_url, js, timeout=10.0)
                except CdpConnectionError:
                    return None
                except Exception:
                    continue
                if res == "filled":
                    return True
                if isinstance(res, dict) and res.get("status") == "filled":
                    bx = float(res.get("btnX") or 0)
                    by = float(res.get("btnY") or 0)
                    if res.get("hasBtn") and bx > 0 and by > 0:
                        self._dispatch_trusted_click(ws_url, bx, by)
                        time.sleep(0.6)
                        # If unfocused WebView2 swallowed trusted click, also trigger JS click on submit button
                        try:
                            self._eval_js(
                                ws_url,
                                "(() => { const b = Array.from(document.querySelectorAll('button, a, input[type=\"submit\"], [role=\"button\"]')).find(e => !e.disabled && /^(送出|驗證|验证|確認|确认|確定|确定|提交|下一步|登入|登录|完成|繼續|继续|submit|verify|confirm|continue|next|login|log\\s*in|sign\\s*in|ok|done)$/i.test(((e.textContent||e.value||'')).trim())); if (b) { b.click(); return true; } return false; })()",
                                timeout=3.5,
                            )
                        except Exception:
                            pass
                    else:
                        self._dispatch_trusted_enter(ws_url)
                    return True
            time.sleep(0.4)
        return None

    def extract_asus_ticket(self) -> Tuple[str, str]:
        """Extract 32-hex ASUS SSO aticket from live WebView2 CDP cookies or storage."""
        targets = self.list_targets(timeout=1.2)
        if not targets:
            return "", ""

        hex32_re = re.compile(r"^[0-9a-fA-F]{32}$")
        ticket_name_re = re.compile(r"(?:aticket|asus_ticket|a_ticket|ticket|memberid)", re.I)

        # 1. Try CDP Storage.getCookies / Network.getAllCookies across any attachable target
        for t in targets:
            ws_url = t.get("webSocketDebuggerUrl") or ""
            if not ws_url:
                continue
            for method in ("Storage.getCookies", "Network.getAllCookies"):
                try:
                    res = _cdp_rpc(ws_url, method, {}, timeout=4.0)
                except Exception:
                    continue
                cookies = res.get("cookies") if isinstance(res, dict) else None
                if not isinstance(cookies, list):
                    continue
                for c in cookies:
                    if not isinstance(c, dict):
                        continue
                    dom = (c.get("domain") or "").lower()
                    name = str(c.get("name") or "")
                    val = str(c.get("value") or "").strip()
                    if "asus.com" not in dom:
                        continue
                    if ticket_name_re.search(name) and hex32_re.match(val):
                        return val.lower(), f"cdp:{method}:{name}@{dom}"

        # 2. Fallback: inspect document.cookie / localStorage / sessionStorage / URL on asus.com pages
        for t in targets:
            ws_url = t.get("webSocketDebuggerUrl") or ""
            url = (t.get("url") or "").lower()
            if not ws_url or "asus.com" not in url:
                continue
            try:
                found = self._eval_js(
                    ws_url,
                    """
                    (() => {
                      const hex32 = /^[0-9a-fA-F]{32}$/;
                      const keyRe = /(aticket|asus_ticket|a_ticket|ticket|memberid)/i;
                      const scanPairs = (pairs, src) => {
                        for (const [k, v] of pairs) {
                          const s = String(v || '').trim();
                          if (keyRe.test(String(k || '')) && hex32.test(s)) return { ticket: s.toLowerCase(), src: src + ':' + k };
                          const m = s.match(/(?:aticket|ticket|memberid)["'=:\\s]+([0-9a-fA-F]{32})/i);
                          if (m) return { ticket: m[1].toLowerCase(), src: src + ':' + k };
                        }
                        return null;
                      };
                      const cookiePairs = (document.cookie || '').split(';').map(p => {
                        const i = p.indexOf('=');
                        return i > 0 ? [p.slice(0, i).trim(), decodeURIComponent(p.slice(i + 1).trim())] : ['', ''];
                      });
                      let hit = scanPairs(cookiePairs, 'cookie');
                      if (hit) return hit;
                      try {
                        hit = scanPairs(Object.entries(localStorage), 'localStorage');
                        if (hit) return hit;
                      } catch (_) {}
                      try {
                        hit = scanPairs(Object.entries(sessionStorage), 'sessionStorage');
                        if (hit) return hit;
                      } catch (_) {}
                      const uMatch = (location.href || '').match(/(?:aticket|ticket|memberID)=([0-9a-fA-F]{32})/i);
                      if (uMatch) return { ticket: uMatch[1].toLowerCase(), src: 'url' };
                      return null;
                    })()
                    """,
                    timeout=4.0,
                )
                if isinstance(found, dict) and found.get("ticket"):
                    return str(found["ticket"]).lower(), f"cdp:dom:{found.get('src', 'js')}"
            except Exception:
                continue
        return "", ""
