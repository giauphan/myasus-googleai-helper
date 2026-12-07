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
                      if (isVis(document.querySelector('#txtPassword2'))) return 'signup';
                      if (isVis(document.querySelector('#txtMail')) || isVis(document.querySelector('#txtPassword1'))) return 'login';
                      const txt = document.body ? (document.body.innerText || '') : '';
                      if (/驗證碼|認證碼|验证码|认证码|verification code/i.test(txt)) return 'otp';
                      if (/登入帳號|馬上加入/i.test(txt)) return 'login';
                      return '';
                    })()
                    """,
                    timeout=2.5,
                )
                if st in ("otp", "signup", "login"):
                    return st
            except Exception:
                continue
        return ""

    def has_visible_sso_form(self) -> bool:
        """Fast check whether an ASUS Login/SignUp/OTP WebView2 page is actively visible."""
        return bool(self.get_sso_view_state())

    def prepare_login_form(self, email_addr: str, password: str = "") -> Optional[Tuple[bool, str]]:
        """Waits for Login WebView2 to finish loading, fills fields, and verifies readback."""
        if not self.is_available():
            return None

        ready_ws_list: List[str] = []
        last_switch_ts = 0.0
        saw_any_sso_dom = False
        for tick in range(22):
            cands = self.find_asus_sso_targets()
            if not cands:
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
            setVal(mail, expMail);
            setVal(pw, expPw);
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
          const pwAnchor = document.querySelector('#txtPassword1');
          const pwRect = pwAnchor ? pwAnchor.getBoundingClientRect() : null;
          const btn = Array.from(document.querySelectorAll('button, a, input[type="submit"], [role="button"]')).find(e => {{
            if (!isVis(e) || e.disabled) return false;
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
          let clicked = false;
          if (btn) btn.scrollIntoView({{ block: 'center' }});
          if (mVerified && pVerified && expPw) {{
            await sleep(180);
            if (btn && !btn.disabled) {{
              clicked = triggerClick(btn);
              await sleep(450);
            }}
            const pwStill = document.querySelector('#txtPassword1');
            const hasCaptcha = Array.from(document.querySelectorAll('iframe')).some(f => isVis(f) && /recaptcha|captcha/i.test(f.src || ''));
            if (isVis(pwStill) && !pwStill.disabled && !hasCaptcha) {{
              const frm = pwStill.closest('form');
              if (frm && typeof frm.requestSubmit === 'function') {{
                try {{ frm.requestSubmit(); clicked = true; }} catch (_) {{}}
              }} else if (pwStill) {{
                pwStill.dispatchEvent(new KeyboardEvent('keydown', {{ key: 'Enter', code: 'Enter', keyCode: 13, which: 13, bubbles: true }}));
                pwStill.dispatchEvent(new KeyboardEvent('keyup', {{ key: 'Enter', code: 'Enter', keyCode: 13, which: 13, bubbles: true }}));
                clicked = true;
              }}
            }}
          }}
          return {{
            ok: mVerified && pVerified && (!expPw || clicked),
            detail: `cdp verified mail=${{mVerified}} pw=${{pVerified}} remember=${{rVerified}} btn=${{!!btn}} clicked=${{clicked}}`,
          }};
        }})()
        """
        best_detail = ""
        any_ok = False
        for ws_url in ready_ws_list:
            try:
                out = self._eval_js(ws_url, js, timeout=14.0)
                if isinstance(out, dict):
                    ok = bool(out.get("ok"))
                    det = str(out.get("detail") or "")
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

        ready_ws = ""
        last_signup_ts = 0.0
        saw_sso_dom = False
        for tick in range(25):
            cands = self.find_asus_sso_targets()
            if not cands:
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
          const setVal = (el, v) => {{
            if (!el) return false;
            el.focus();
            const desc = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, 'value');
            if (desc && desc.set) desc.set.call(el, v); else el.value = v;
            el.dispatchEvent(new InputEvent('input', {{ bubbles: true, data: v, inputType: 'insertText' }}));
            el.dispatchEvent(new Event('change', {{ bubbles: true }}));
            el.dispatchEvent(new Event('blur', {{ bubbles: true }}));
            return (el.value || '') === v;
          }};
          const getVisibleErrors = () => {{
            const nodes = Array.from(document.querySelectorAll('.message, [class*="error"], [class*="Error"], [class*="message"], #pnlMsg'));
            const errs = [];
            for (const n of nodes) {{
              if (!isVis(n)) continue;
              const t = (n.textContent || '').trim();
              if (!t || t.length > 180) continue;
              if (/ParameterIsRequired|此帳號已註冊|已經註冊|已被註冊|already registered|already exists|必填|格式|錯誤|error|required|invalid/i.test(t)) {{
                errs.push(t);
              }}
            }}
            return errs;
          }};
          const hasDupErr = () => {{
            return getVisibleErrors().some(t => /此帳號已註冊|已經註冊|已被註冊|already registered|already exists/i.test(t));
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
            mOk = setVal(mail, expMail);
            await sleep(120);
            p1Ok = setVal(pw1, expPw);
            await sleep(120);
            p2Ok = setVal(pw2, expPw);
            await sleep(450);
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
            e => isVis(e) && !e.disabled && /^(加入帳號|加入账号|Sign [Uu]p|Register|Create account)$/i.test(((e.textContent || e.value || '')).trim())
          );
          let submitEl = findSubmit();
          let clicked = false;
          let submitted = false;
          let lastErr = '';
          if (submitEl) {{
            submitEl.scrollIntoView({{ block: 'center' }});
            if (mOk && p1Ok && p2Ok && bdayOk && agOk) {{
              for (let subTry = 0; subTry < 2; subTry++) {{
                if (subTry > 0) {{
                  // Recover from transient ParameterIsRequired / stale v-model state before retrying submit
                  setVal(mail, expMail);
                  await sleep(150);
                  if ((pw1.value || '') !== expPw) setVal(pw1, expPw);
                  if ((pw2.value || '') !== expPw) setVal(pw2, expPw);
                  await sleep(500);
                  submitEl = findSubmit();
                  if (!submitEl) break;
                }}
                await sleep(220);
                submitEl.focus();
                for (const evType of ['pointerdown', 'mousedown', 'pointerup', 'mouseup']) {{
                  submitEl.dispatchEvent(new MouseEvent(evType, {{ bubbles: true, cancelable: true, view: window }}));
                }}
                submitEl.click();
                clicked = true;
                for (let w = 0; w < 8; w++) {{
                  await sleep(300);
                  if (hasDupErr()) return {{ ok: false, detail: 'EMAIL_EXISTS' }};
                  if (!isStillOnSignup()) {{
                    submitted = true;
                    break;
                  }}
                }}
                if (submitted) break;
                const errs = getVisibleErrors();
                lastErr = errs.length ? errs[0] : '';
                if (!hasParamReqErr()) break;
              }}
            }}
          }}

          const errTag = lastErr ? ` err=${{lastErr}}` : '';
          return {{
            ok: mOk && p1Ok && p2Ok,
            detail: `cdp mail=${{mOk}} pw1=${{p1Ok}} pw2=${{p2Ok}} bday=${{bdayOk}} agree=${{agOk}} btn=${{!!submitEl}} clicked=${{clicked}} submitted=${{submitted}}${{errTag}}`,
          }};
        }})()
        """
        try:
            out = self._eval_js(ready_ws, js_fill, timeout=22.0)
            if isinstance(out, dict):
                return bool(out.get("ok")), str(out.get("detail") or "")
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
                  if (inputs.length >= code.length && inputs.slice(0, code.length).every(el => el.maxLength === 1)) {{
                    for (let i = 0; i < code.length; i++) setNative(inputs[i], code[i]);
                    anchorOtp = inputs[code.length - 1];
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

                  if (submitBtn) {{
                    triggerClick(submitBtn);
                    await sleep(450);
                  }}
                  if (isVis(anchorOtp) && !anchorOtp.disabled) {{
                    const frm = anchorOtp.closest('form');
                    if (frm && typeof frm.requestSubmit === 'function') {{
                      try {{ frm.requestSubmit(); }} catch (_) {{}}
                    }} else {{
                      anchorOtp.focus();
                      anchorOtp.dispatchEvent(new KeyboardEvent('keydown', {{ key: 'Enter', code: 'Enter', keyCode: 13, which: 13, bubbles: true }}));
                      anchorOtp.dispatchEvent(new KeyboardEvent('keyup', {{ key: 'Enter', code: 'Enter', keyCode: 13, which: 13, bubbles: true }}));
                    }}
                  }}
                  return 'filled';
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
