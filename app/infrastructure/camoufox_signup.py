# -*- coding: utf-8 -*-
"""Camoufox browser adapter for creating ASUS accounts on account.asus.com/vn/signup.aspx."""

import json
import time
from typing import Optional, Tuple


DEFAULT_ASUS_SIGNUP_URL = "https://account.asus.com/vn/signup.aspx"


class CamoufoxAsusAccountDriver:
    """Drives Camoufox (Playwright Firefox) against ASUS signup page, matching MyAsusUiPort for account creation."""

    def __init__(
        self,
        *,
        signup_url: str = DEFAULT_ASUS_SIGNUP_URL,
        headless: bool = False,
        proxy_server: str = "",
        logger=None,
    ):
        self.signup_url = (signup_url or DEFAULT_ASUS_SIGNUP_URL).strip()
        self.headless = bool(headless)
        self.proxy_server = (proxy_server or "").strip()
        self.logger = logger
        self._cm = None
        self._browser = None
        self._context = None
        self._page = None
        self._last_email = ""
        self._started = False

    def _log(self, msg: str) -> None:
        if self.logger:
            self.logger.log(msg)
        else:
            print(msg, flush=True)

    def start(self) -> bool:
        if self._started and self._page is not None:
            return True
        try:
            from camoufox.sync_api import Camoufox
        except ImportError as exc:
            raise RuntimeError(
                "Chua cai dat 'camoufox'. Chay: pip install -U camoufox && python -m camoufox fetch"
            ) from exc

        kwargs = {"headless": self.headless}
        if self.proxy_server:
            kwargs["proxy"] = {"server": self.proxy_server}

        try:
            self._cm = Camoufox(**kwargs)
            self._browser = self._cm.__enter__()
        except Exception as exc:
            self._cm = None
            self._browser = None
            raise RuntimeError(f"Khong khoi dong duoc Camoufox: {exc}") from exc

        if hasattr(self._browser, "new_context"):
            ctx_kwargs = {"proxy": {"server": self.proxy_server}} if self.proxy_server else {}
            try:
                self._context = self._browser.new_context(**ctx_kwargs)
            except Exception:
                self._context = self._browser.new_context()
            self._page = self._context.new_page()
        elif hasattr(self._browser, "new_page"):
            self._context = self._browser
            self._page = self._browser.new_page()
        else:
            pages = getattr(self._browser, "pages", None) or []
            self._context = self._browser
            self._page = pages[0] if pages else None

        if self._page is None:
            self.close()
            raise RuntimeError("Camoufox khong mo duoc tab trinh duyet.")
        self._started = True
        return True

    def is_running(self) -> bool:
        return bool(self._started and self._page is not None)

    def probe_current_account(self) -> str:
        return ""

    def probe_sso_state(self) -> Tuple[str, str]:
        if not self.is_running():
            return "", "none"
        try:
            state = self._page.evaluate(
                """() => {
                  const isVis = (el) => {
                    if (!el) return false;
                    const r = el.getBoundingClientRect();
                    if (r.width <= 1 || r.height <= 1) return false;
                    const st = getComputedStyle(el);
                    return st.visibility !== 'hidden' && st.display !== 'none';
                  };
                  const otp = document.querySelector('#txtOtp, input[name*="otp" i], input[id*="otp" i], input[placeholder*="OTP" i], input[maxlength="6"]');
                  if (isVis(otp)) return 'otp';
                  const mail = document.querySelector('#txtMail');
                  const pw2 = document.querySelector('#txtPassword2');
                  if (isVis(mail) || isVis(pw2)) return 'signup';
                  return 'done';
                }"""
            )
            if state == "otp":
                return "", "otp"
            if state == "done" and self._last_email:
                return self._last_email, "none"
        except Exception:
            pass
        return "", "none"

    def logout_current_account(self) -> Tuple[bool, str]:
        if not self.is_running():
            return True, ""
        try:
            if self._context is not None and hasattr(self._context, "clear_cookies"):
                self._context.clear_cookies()
            self._page.evaluate("() => { try { localStorage.clear(); sessionStorage.clear(); } catch (_) {} }")
        except Exception:
            pass
        return True, ""

    def prepare_register_form(self, email_addr: str, password: str) -> Tuple[bool, str]:
        self._last_email = (email_addr or "").strip().lower()
        try:
            self.start()
        except Exception as exc:
            return False, str(exc)

        page = self._page
        try:
            page.goto(self.signup_url, wait_until="domcontentloaded", timeout=35000)
        except Exception as exc:
            msg = str(exc)
            if any(k in msg for k in ("NS_ERROR_PROXY", "PROXY", "ERR_PROXY")):
                return False, f"PAGE_ERROR_PROXY_FAILED: {msg}"
            return False, f"PAGE_ERROR_CONNECTION_CLOSED: {msg}"

        # Wait for SPA EntryPage to hydrate #txtMail, #txtPassword1, #txtPassword2
        deadline = time.time() + 25.0
        ready = False
        while time.time() < deadline:
            try:
                body_txt = page.evaluate("() => (document.body && document.body.innerText) ? document.body.innerText : ''") or ""
                low_txt = body_txt.lower()
                if "just a moment..." in low_txt or "access denied" in low_txt:
                    return False, "PAGE_ERROR_CONNECTION_CLOSED: blocked by WAF/Cloudflare"
                if "err_proxy_connection_failed" in low_txt:
                    return False, "PAGE_ERROR_PROXY_FAILED"
                has_inputs = page.evaluate(
                    """() => {
                      const vis = (s) => {
                        const el = document.querySelector(s);
                        if (!el) return false;
                        const r = el.getBoundingClientRect();
                        return r.width > 1 && r.height > 1 && getComputedStyle(el).display !== 'none';
                      };
                      return vis('#txtMail') && vis('#txtPassword1') && vis('#txtPassword2');
                    }"""
                )
                if has_inputs:
                    ready = True
                    break
            except Exception:
                pass
            time.sleep(0.5)

        if not ready:
            return False, "Khong thay form #txtMail/#txtPassword1/#txtPassword2 tren trang signup"

        time.sleep(0.4)
        for sel, val in (("#txtMail", email_addr), ("#txtPassword1", password), ("#txtPassword2", password)):
            try:
                loc = page.locator(sel).first
                loc.click(timeout=5000)
                loc.fill(val, timeout=5000)
                loc.dispatch_event("change")
                loc.dispatch_event("blur")
            except Exception as exc:
                return False, f"Dien {sel} loi: {exc}"
            time.sleep(0.18)

        time.sleep(0.6)
        dup_found = page.evaluate(
            """() => {
              const t = (document.body && document.body.innerText) ? document.body.innerText : '';
              return /此帳號已註冊|已經註冊|已被註冊|already registered|already exists|đã được đăng ký|tài khoản.*tồn tại/i.test(t);
            }"""
        )
        if dup_found:
            return False, "EMAIL_EXISTS"

        res = page.evaluate(
            f"""async () => {{
              const sleep = (ms) => new Promise(r => setTimeout(r, ms));
              const isVis = (el) => {{
                if (!el) return false;
                const r = el.getBoundingClientRect();
                if (r.width <= 1 || r.height <= 1) return false;
                const st = getComputedStyle(el);
                return st.visibility !== 'hidden' && st.display !== 'none';
              }};
              const pickSelect = async (labelRe, valText, alreadyRe) => {{
                const triggers = Array.from(document.querySelectorAll('.Select__input__3r4iT, [class*="Select__input"]'));
                if (triggers.some(e => alreadyRe.test((e.textContent || '').trim()))) return true;
                const trig = triggers.find(e => labelRe.test((e.textContent || '').trim()));
                if (!trig) return false;
                trig.click();
                await sleep(220);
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
                await sleep(150);
                return true;
              }};

              const yOk = await pickSelect(/^(Năm|Year|年)$/i, '1995', /^(19\\d\\d|20[012]\\d)$/);
              const mOk = await pickSelect(/^(Tháng|Month|月)$/i, '6', /^(0?[1-9]|1[0-2])$/);
              const dOk = await pickSelect(/^(Ngày|Day|日)$/i, '15', /^(0?[1-9]|[12]\\d|3[01])$/);

              // Fallback for native <select> elements if present
              if (!(yOk && mOk && dOk)) {{
                for (const sel of Array.from(document.querySelectorAll('select'))) {{
                  if (!isVis(sel)) continue;
                  const opts = Array.from(sel.options || []).map(o => o.value || o.textContent.trim());
                  if (opts.includes('1995')) {{ sel.value = '1995'; sel.dispatchEvent(new Event('change', {{bubbles:true}})); }}
                  else if (opts.includes('06') || opts.includes('6')) {{ sel.value = opts.includes('06') ? '06' : '6'; sel.dispatchEvent(new Event('change', {{bubbles:true}})); }}
                  else if (opts.includes('15')) {{ sel.value = '15'; sel.dispatchEvent(new Event('change', {{bubbles:true}})); }}
                }}
              }}

              const ensureCb = (el) => {{
                if (!el) return false;
                if (!el.checked) {{
                  el.click();
                  if (!el.checked && el.id) {{
                    const lbl = document.querySelector('label[for="' + el.id + '"]');
                    if (lbl) lbl.click();
                  }}
                }}
                return !!el.checked;
              }};
              let agOk = ensureCb(document.querySelector('#option'));
              ensureCb(document.querySelector('#option1'));
              if (!agOk) {{
                const cbs = Array.from(document.querySelectorAll('input[type="checkbox"]')).filter(isVis);
                if (cbs.length) agOk = ensureCb(cbs[0]);
              }}
              await sleep(200);

              const btns = Array.from(document.querySelectorAll('button, input[type="submit"], a[role="button"]')).filter(isVis);
              const subBtn = btns.find(b => /^(Đăng ký|Tạo tài khoản|Tham gia|Sign up|Register|Join|Submit|加入帳號)$/i.test((b.textContent || b.value || '').trim()))
                || btns.find(b => /btnSubmit|submit|signup/i.test((b.id || '') + ' ' + (b.className || '')));
              let clicked = false;
              if (subBtn && !subBtn.disabled) {{
                subBtn.scrollIntoView({{ block: 'center' }});
                subBtn.click();
                clicked = true;
              }}
              await sleep(900);
              const bodyAfter = (document.body && document.body.innerText) ? document.body.innerText : '';
              if (/此帳號已註冊|已經註冊|已被註冊|already registered|already exists|đã được đăng ký|tài khoản.*tồn tại/i.test(bodyAfter)) {{
                return {{ ok: false, detail: 'EMAIL_EXISTS' }};
              }}
              const stillSignup = isVis(document.querySelector('#txtPassword2'));
              return {{
                ok: true,
                detail: 'camoufox bday=' + (yOk && mOk && dOk) + ' agree=' + agOk + ' clicked=' + clicked + ' submitted=' + (!stillSignup)
              }};
            }}"""
        )
        if not isinstance(res, dict) or not res.get("ok"):
            return False, str((res or {}).get("detail") or "camoufox fill failed")
        return True, str(res.get("detail") or "OK")

    def fill_otp_code(self, code: str) -> bool:
        if not self.is_running() or not code:
            return False
        try:
            filled = self._page.evaluate(
                f"""async () => {{
                  const code = {json.dumps(code.strip())};
                  const sleep = (ms) => new Promise(r => setTimeout(r, ms));
                  const isVis = (el) => {{
                    if (!el) return false;
                    const r = el.getBoundingClientRect();
                    if (r.width <= 1 || r.height <= 1) return false;
                    const st = getComputedStyle(el);
                    return st.visibility !== 'hidden' && st.display !== 'none';
                  }};
                  const setVal = (el, v) => {{
                    el.focus();
                    const desc = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, 'value');
                    if (desc && desc.set) desc.set.call(el, v); else el.value = v;
                    el.dispatchEvent(new Event('input', {{ bubbles: true }}));
                    el.dispatchEvent(new Event('change', {{ bubbles: true }}));
                  }};

                  const single = Array.from(document.querySelectorAll('#txtOtp, input[name*="otp" i], input[id*="otp" i], input[placeholder*="OTP" i], input[placeholder*="mã" i], input[maxlength="6"]')).find(isVis);
                  if (single) {{
                    setVal(single, code);
                  }} else {{
                    const boxes = Array.from(document.querySelectorAll('input[maxlength="1"]')).filter(isVis);
                    if (boxes.length >= code.length) {{
                      for (let i = 0; i < code.length; i++) {{
                        setVal(boxes[i], code[i]);
                      }}
                    }} else {{
                      return false;
                    }}
                  }}
                  await sleep(250);
                  const btns = Array.from(document.querySelectorAll('button, input[type="submit"]')).filter(isVis);
                  const sub = btns.find(b => /^(Xác nhận|Xác minh|Gửi|Tiếp tục|Hoàn tất|Verify|Confirm|Submit|Next|Continue|送出|驗證|確認)$/i.test((b.textContent || b.value || '').trim()))
                    || btns.find(b => /submit|verify|confirm/i.test((b.id || '') + ' ' + (b.className || '')));
                  if (sub && !sub.disabled) sub.click();
                  await sleep(1500);
                  return true;
                }}"""
            )
            return bool(filled)
        except Exception:
            return False

    def close(self) -> None:
        self._started = False
        self._page = None
        self._context = None
        if self._cm is not None:
            try:
                self._cm.__exit__(None, None, None)
            except Exception:
                pass
            self._cm = None
            self._browser = None
