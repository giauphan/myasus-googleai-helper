# -*- coding: utf-8 -*-
"""Background Chrome DevTools Protocol (CDP) adapter for MyASUS Edge WebView2.

Allows filling ASUS SSO login/registration/OTP forms inside WebView2 without
stealing mouse cursor, foreground window focus, or Windows clipboard.
Requires MyASUS to be launched with:
    WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS=--remote-debugging-port=9222
"""

import base64
import json
import os
import secrets
import socket
import struct
import time
import urllib.parse
import urllib.request
from typing import Any, Dict, List, Optional, Tuple


DEFAULT_CDP_PORT = int(os.environ.get("MYASUS_CDP_PORT", "9222") or "9222")


def _recv_exact(sock: socket.socket, n: int) -> bytes:
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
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


def _ws_recv_frame(sock: socket.socket) -> Tuple[int, bytes]:
    b1, b2 = _recv_exact(sock, 2)
    opcode = b1 & 0x0F
    masked = bool(b2 & 0x80)
    length = b2 & 0x7F
    if length == 126:
        length = struct.unpack("!H", _recv_exact(sock, 2))[0]
    elif length == 127:
        length = struct.unpack("!Q", _recv_exact(sock, 8))[0]
    mask_key = _recv_exact(sock, 4) if masked else b""
    payload = _recv_exact(sock, length) if length else b""
    if masked:
        payload = bytes(b ^ mask_key[i & 3] for i, b in enumerate(payload))
    return opcode, payload


def _cdp_rpc(ws_url: str, method: str, params: Optional[Dict[str, Any]] = None, timeout: float = 12.0) -> Dict[str, Any]:
    parsed = urllib.parse.urlparse(ws_url)
    host = parsed.hostname or "127.0.0.1"
    port = parsed.port or DEFAULT_CDP_PORT
    path = parsed.path or "/"
    if parsed.query:
        path += "?" + parsed.query

    key = base64.b64encode(secrets.token_bytes(16)).decode("ascii")
    req = (
        f"GET {path} HTTP/1.1\r\n"
        f"Host: {host}:{port}\r\n"
        f"Upgrade: websocket\r\n"
        f"Connection: Upgrade\r\n"
        f"Sec-WebSocket-Key: {key}\r\n"
        f"Sec-WebSocket-Version: 13\r\n\r\n"
    )

    sock = socket.create_connection((host, port), timeout=timeout)
    try:
        sock.settimeout(timeout)
        sock.sendall(req.encode("ascii"))
        resp_buf = b""
        while b"\r\n\r\n" not in resp_buf:
            chunk = sock.recv(4096)
            if not chunk:
                raise EOFError("WebSocket handshake closed")
            resp_buf += chunk
        status_line = resp_buf.split(b"\r\n", 1)[0].decode("ascii", "replace")
        if "101" not in status_line:
            raise RuntimeError(f"WebSocket upgrade failed: {status_line}")

        req_id = 1
        _ws_send_text(sock, json.dumps({"id": req_id, "method": method, "params": params or {}}))

        deadline = time.time() + timeout
        while time.time() < deadline:
            opcode, payload = _ws_recv_frame(sock)
            if opcode == 0x8:  # close
                break
            if opcode == 0x9:  # ping -> pong
                mask_key = secrets.token_bytes(4)
                masked = bytes(b ^ mask_key[i & 3] for i, b in enumerate(payload))
                sock.sendall(bytes([0x8A, 0x80 | len(payload)]) + mask_key + masked)
                continue
            if opcode != 0x1:
                continue
            msg = json.loads(payload.decode("utf-8", "replace"))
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

    def list_targets(self, timeout: float = 1.2) -> List[dict]:
        url = f"http://127.0.0.1:{self.port}/json"
        try:
            with urllib.request.urlopen(url, timeout=timeout) as resp:
                data = json.loads(resp.read().decode("utf-8", "replace"))
                return data if isinstance(data, list) else []
        except Exception:
            return []

    def is_available(self) -> bool:
        return bool(self.list_targets(timeout=0.8))

    def find_asus_sso_target(self) -> Optional[dict]:
        targets = self.list_targets(timeout=1.2)
        page_targets = [t for t in targets if t.get("type") in (None, "", "page", "webview")]
        for pool in (page_targets, targets):
            for t in pool:
                ws = t.get("webSocketDebuggerUrl") or ""
                url = (t.get("url") or "").lower()
                if ws and "account.asus.com" in url and "recaptcha" not in url:
                    return t
            for t in pool:
                ws = t.get("webSocketDebuggerUrl") or ""
                title = t.get("title") or ""
                if ws and any(k in title for k in ("華碩帳號", "ASUS Account", "登入帳號", "加入華碩")):
                    return t
        return None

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

    def prepare_login_form(self, email_addr: str, password: str = "") -> Optional[Tuple[bool, str]]:
        """Returns None if CDP target isn't available or blocked so caller falls back to UIA."""
        target = self.find_asus_sso_target()
        if not target:
            return None

        for _ in range(18):
            target = self.find_asus_sso_target()
            if not target:
                time.sleep(0.4)
                continue
            ws_url = target["webSocketDebuggerUrl"]
            try:
                state = self._eval_js(
                    ws_url,
                    """
                    (() => {
                      const pw2 = document.querySelector('#txtPassword2');
                      if (pw2) {
                        const backLogin = document.querySelector('#LogInLink');
                        if (backLogin) { backLogin.click(); return 'switching_to_login'; }
                      }
                      const ok = !!(document.querySelector('#txtMail') && document.querySelector('#txtPassword1') && !document.querySelector('#txtPassword2'));
                      return ok ? 'ready' : 'waiting';
                    })()
                    """,
                    timeout=6.0,
                )
            except Exception:
                return None
            if state == "ready":
                break
            time.sleep(0.8 if state == "switching_to_login" else 0.4)
        else:
            return None

        ws_url = target["webSocketDebuggerUrl"]
        js = f"""
        (async () => {{
          const setVal = (el, v) => {{
            if (!el) return false;
            el.focus();
            const desc = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, 'value');
            if (desc && desc.set) desc.set.call(el, v); else el.value = v;
            el.dispatchEvent(new Event('input', {{ bubbles: true }}));
            el.dispatchEvent(new Event('change', {{ bubbles: true }}));
            el.dispatchEvent(new Event('blur', {{ bubbles: true }}));
            return true;
          }};
          const mail = document.querySelector('#txtMail');
          const pw = document.querySelector('#txtPassword1');
          if (!mail || !pw) return {{ ok: false, detail: 'cdp: txtMail/txtPassword1 not found' }};
          const mOk = setVal(mail, {json.dumps(email_addr)});
          const pOk = {json.dumps(bool(password))} ? setVal(pw, {json.dumps(password)}) : true;
          const rem = document.querySelector('#option');
          let rOk = false;
          if (rem) {{
            if (!rem.checked) {{
              const lbl = document.querySelector('label[for="option"]');
              if (lbl) lbl.click(); else rem.click();
            }}
            rOk = !!rem.checked;
          }}
          const btn = Array.from(document.querySelectorAll('button, a')).find(e => /^(登入|Login|Sign in)$/.test((e.textContent || '').trim()));
          if (btn) btn.scrollIntoView({{ block: 'center' }});
          return {{ ok: mOk && pOk, detail: `cdp mail=${{mOk}} pw=${{pOk}} remember=${{rOk}}` }};
        }})()
        """
        try:
            out = self._eval_js(ws_url, js, timeout=12.0)
            if isinstance(out, dict):
                return bool(out.get("ok")), str(out.get("detail") or "")
        except Exception:
            return None
        return None

    def prepare_register_form(self, email_addr: str, password: str) -> Optional[Tuple[bool, str]]:
        """Fills SignUp form via CDP in the background. Returns None if CDP target isn't available."""
        target = self.find_asus_sso_target()
        if not target:
            return None

        # Step 1: if currently on Login page (no #txtPassword2), click '立即註冊' via DOM and wait for SignUp page
        for _ in range(25):
            target = self.find_asus_sso_target()
            if not target:
                time.sleep(0.4)
                continue
            ws_url = target["webSocketDebuggerUrl"]
            try:
                state = self._eval_js(
                    ws_url,
                    """
                    (() => {
                      const hasReg = !!(document.querySelector('#txtMail') && document.querySelector('#txtPassword1') && document.querySelector('#txtPassword2'));
                      if (hasReg) return 'ready';
                      const link = Array.from(document.querySelectorAll('a, u, span, button')).find(e => /^(立即註冊|Sign up|Register)$/.test((e.textContent || '').trim()));
                      if (link) { link.click(); return 'clicked_signup'; }
                      return 'waiting';
                    })()
                    """,
                    timeout=8.0,
                )
            except Exception:
                time.sleep(0.5)
                continue
            if state == "ready":
                break
            time.sleep(1.0 if state == "clicked_signup" else 0.4)
        else:
            return False, "cdp: SignUp inputs (#txtMail/#txtPassword1/#txtPassword2) not found"

        ws_url = target["webSocketDebuggerUrl"]
        js_fill = f"""
        (async () => {{
          const sleep = (ms) => new Promise(r => setTimeout(r, ms));
          const setVal = (el, v) => {{
            if (!el) return false;
            el.focus();
            const desc = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, 'value');
            if (desc && desc.set) desc.set.call(el, v); else el.value = v;
            el.dispatchEvent(new Event('input', {{ bubbles: true }}));
            el.dispatchEvent(new Event('change', {{ bubbles: true }}));
            el.dispatchEvent(new Event('blur', {{ bubbles: true }}));
            return true;
          }};
          const hasDupErr = () => /此帳號已註冊|已經註冊|已被註冊|already registered|already exists/i.test(document.body.innerText || '');

          const mail = document.querySelector('#txtMail');
          const pw1 = document.querySelector('#txtPassword1');
          const pw2 = document.querySelector('#txtPassword2');
          if (!mail || !pw1 || !pw2) return {{ ok: false, detail: 'cdp: inputs missing' }};

          const mOk = setVal(mail, {json.dumps(email_addr)});
          const p1Ok = setVal(pw1, {json.dumps(password)});
          await sleep(700);
          if (hasDupErr()) return {{ ok: false, detail: 'EMAIL_EXISTS' }};

          const p2Ok = setVal(pw2, {json.dumps(password)});
          await sleep(350);
          if (hasDupErr()) return {{ ok: false, detail: 'EMAIL_EXISTS' }};

          const pickSelect = async (labelRe, valText) => {{
            const triggers = Array.from(document.querySelectorAll('.Select__input__3r4iT, [class*="Select__input"]'));
            const trig = triggers.find(e => labelRe.test((e.textContent || '').trim()));
            if (!trig) return false;
            trig.click();
            await sleep(180);
            const root = trig.parentElement || document;
            const item = Array.from(root.querySelectorAll('li')).find(li => (li.textContent || '').trim() === valText);
            if (!item) return false;
            item.click();
            await sleep(120);
            return true;
          }};
          const yOk = await pickSelect(/^(年|Year)$/, '1995');
          const moOk = await pickSelect(/^(月|Month)$/, '6');
          const dOk = await pickSelect(/^(日|Day)$/, '15');
          const bdayOk = yOk && moOk && dOk;

          const ensureCb = (id) => {{
            const cb = document.querySelector('#' + id);
            if (!cb) return false;
            if (!cb.checked) {{
              const lbl = document.querySelector('label[for="' + id + '"]');
              if (lbl) lbl.click(); else cb.click();
            }}
            return !!cb.checked;
          }};
          let agOk = ensureCb('option');
          await sleep(120);
          const o1 = ensureCb('option1');
          const o2 = ensureCb('option2');
          agOk = agOk || (o1 && o2);

          const submitEl = Array.from(document.querySelectorAll('a, button')).find(e => /^加入帳號$/.test((e.textContent || '').trim()));
          if (submitEl) submitEl.scrollIntoView({{ block: 'center' }});

          return {{
            ok: mOk && p1Ok && p2Ok,
            detail: `cdp mail=${{mOk}} pw1=${{p1Ok}} pw2=${{p2Ok}} bday=${{bdayOk}} agree=${{agOk}}`,
          }};
        }})()
        """
        try:
            out = self._eval_js(ws_url, js_fill, timeout=15.0)
            if isinstance(out, dict):
                return bool(out.get("ok")), str(out.get("detail") or "")
        except Exception as exc:
            return False, f"cdp error: {exc}"
        return False, "cdp: empty response"

    def fill_otp_code(self, code: str) -> Optional[bool]:
        """Fills OTP code input via CDP in the background. Returns None if CDP target isn't available."""
        target = self.find_asus_sso_target()
        if not target or not code:
            return None
        ws_url = target["webSocketDebuggerUrl"]
        js = f"""
        (() => {{
          const inputs = Array.from(document.querySelectorAll('input')).filter(el => {{
            const t = (el.type || 'text').toLowerCase();
            if (['hidden', 'checkbox', 'radio', 'submit', 'button'].includes(t)) return false;
            const id = el.id || '';
            if (/^txt(Mail|Password)/.test(id)) return false;
            const r = el.getBoundingClientRect();
            return r.width > 10 && r.height > 10;
          }});
          const target = inputs.find(el => /驗證|認證|otp|code|verif/i.test((el.placeholder || '') + ' ' + (el.name || '') + ' ' + (el.id || '') + ' ' + (el.getAttribute('aria-label') || ''))) || inputs[0];
          if (!target) return false;
          target.focus();
          const desc = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, 'value');
          if (desc && desc.set) desc.set.call(target, {json.dumps(code)}); else target.value = {json.dumps(code)};
          target.dispatchEvent(new Event('input', {{ bubbles: true }}));
          target.dispatchEvent(new Event('change', {{ bubbles: true }}));
          return true;
        }})()
        """
        try:
            return bool(self._eval_js(ws_url, js, timeout=8.0))
        except Exception:
            return False
