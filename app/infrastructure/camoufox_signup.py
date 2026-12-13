# -*- coding: utf-8 -*-
"""Camoufox browser adapter for creating ASUS accounts on account.asus.com/vn/signup.aspx."""

import json
import re
import sys
import time
import urllib.parse
from typing import Optional, Tuple


def _url_path(url: str) -> str:
    return (urllib.parse.urlparse(url or "").path or "").lower()


DEFAULT_ASUS_SIGNUP_URL = "https://account.asus.com/en/signup.aspx"
TW_ASUS_SIGNUP_URL = "https://account.asus.com/tw/signup.aspx"
DEFAULT_ASUS_PRODUCT_REG_URL = "https://account.asus.com/en/product_reg.aspx"
TW_ASUS_PRODUCT_REG_URL = "https://account.asus.com/tw/product_reg.aspx"

# Browser locale/timezone matching the proxy exit country (a VN/US IP with a mismatching timezone/language
# looks like a bot to ASUS reCAPTCHA, which then silently ignores the login submit).
_GEO_CONTEXT = {
    "VN": {"locale": "vi-VN", "timezone_id": "Asia/Ho_Chi_Minh"},
    "US": {"locale": "en-US", "timezone_id": "America/New_York"},
    "JP": {"locale": "ja-JP", "timezone_id": "Asia/Tokyo"},
    "GB": {"locale": "en-GB", "timezone_id": "Europe/London"},
    "UK": {"locale": "en-GB", "timezone_id": "Europe/London"},
    "TW": {"locale": "zh-TW", "timezone_id": "Asia/Taipei"},
    "SG": {"locale": "en-SG", "timezone_id": "Asia/Singapore"},
    "HK": {"locale": "zh-HK", "timezone_id": "Asia/Hong_Kong"},
    "KR": {"locale": "ko-KR", "timezone_id": "Asia/Seoul"},
    "CA": {"locale": "en-CA", "timezone_id": "America/Toronto"},
    "AU": {"locale": "en-AU", "timezone_id": "Australia/Sydney"},
    "DE": {"locale": "de-DE", "timezone_id": "Europe/Berlin"},
    "FR": {"locale": "fr-FR", "timezone_id": "Europe/Paris"},
    "NL": {"locale": "nl-NL", "timezone_id": "Europe/Amsterdam"},
    "TH": {"locale": "th-TH", "timezone_id": "Asia/Bangkok"},
    "MY": {"locale": "ms-MY", "timezone_id": "Asia/Kuala_Lumpur"},
    "ID": {"locale": "id-ID", "timezone_id": "Asia/Jakarta"},
    "PH": {"locale": "en-PH", "timezone_id": "Asia/Manila"},
    "IN": {"locale": "en-IN", "timezone_id": "Asia/Kolkata"},
    "BR": {"locale": "pt-BR", "timezone_id": "America/Sao_Paulo"},
    "MX": {"locale": "es-MX", "timezone_id": "America/Mexico_City"},
    "ES": {"locale": "es-ES", "timezone_id": "Europe/Madrid"},
    "IT": {"locale": "it-IT", "timezone_id": "Europe/Rome"},
    "PL": {"locale": "pl-PL", "timezone_id": "Europe/Warsaw"},
    "SE": {"locale": "sv-SE", "timezone_id": "Europe/Stockholm"},
    "CH": {"locale": "de-CH", "timezone_id": "Europe/Zurich"},
}

# Firefox prefs applied whenever a proxy (HTTP or SOCKS5 local relay) is active to prevent
# WebRTC STUN real-IP leaks, DoH bypass, and IPv6 DNS leaks.
PROXY_LEAK_GUARD_PREFS = {
    "media.peerconnection.ice.no_host": True,
    "media.peerconnection.ice.proxy_only_if_behind_proxy": True,
    "media.peerconnection.ice.default_address_only": True,
    "network.trr.mode": 5,
    "network.dns.disableIPv6": True,
    "network.proxy.socks_remote_dns": True,
}


def geo_context_kwargs(country: str) -> dict:
    return dict(_GEO_CONTEXT.get((country or "").strip().upper(), {}))


class CamoufoxAsusAccountDriver:
    """Drives Camoufox (Playwright Firefox) against ASUS signup page, matching MyAsusUiPort for account creation."""

    def __init__(
        self,
        *,
        signup_url: str = DEFAULT_ASUS_SIGNUP_URL,
        headless: bool = False,
        proxy_server: str = "",
        geo_country: str = "",
        logger=None,
    ):
        self.signup_url = (signup_url or DEFAULT_ASUS_SIGNUP_URL).strip()
        self.headless = bool(headless)
        self.proxy_server = (proxy_server or "").strip()
        self.geo_country = (geo_country or "").strip().upper()
        self.logger = logger
        self._cm = None
        self._browser = None
        self._context = None
        self._page = None
        self._last_email = ""
        self._started = False

    def _ctx_kwargs(self) -> dict:
        kw = {"proxy": {"server": self.proxy_server}} if self.proxy_server else {}
        if self.proxy_server and self.geo_country:
            kw.update(geo_context_kwargs(self.geo_country))
        return kw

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

        kwargs = {"headless": self.headless, "humanize": True}
        if sys.platform == "win32":
            kwargs["os"] = "windows"
        if self.proxy_server:
            kwargs["proxy"] = {"server": self.proxy_server}
            kwargs["firefox_user_prefs"] = dict(PROXY_LEAK_GUARD_PREFS)

        # Graceful fallback if an older Camoufox release rejects optional kwargs
        optional_drop_order = ("os", "humanize", "firefox_user_prefs")
        last_exc = None
        for drop_idx in range(len(optional_drop_order) + 1):
            try:
                self._cm = Camoufox(**kwargs)
                self._browser = self._cm.__enter__()
                last_exc = None
                break
            except TypeError as exc:
                last_exc = exc
                self._cm = None
                self._browser = None
                if drop_idx < len(optional_drop_order):
                    kwargs.pop(optional_drop_order[drop_idx], None)
                    continue
                break
            except Exception as exc:
                self._cm = None
                self._browser = None
                raise RuntimeError(f"Khong khoi dong duoc Camoufox: {exc}") from exc
        if last_exc is not None:
            raise RuntimeError(f"Khong khoi dong duoc Camoufox: {last_exc}") from last_exc

        if hasattr(self._browser, "new_context"):
            ctx_kwargs = self._ctx_kwargs()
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
        acct, _ = self.probe_sso_state()
        return acct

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
                  const p = (location.pathname || '').toLowerCase();
                  if (p.includes('verifymfa')) return 'otp';
                  const otp = document.querySelector('#txtOtp, input[name*="otp" i], input[id*="otp" i], input[placeholder*="OTP" i], input[maxlength="6"]');
                  if (isVis(otp)) return 'otp';
                  const narrow = Array.from(document.querySelectorAll('input')).filter(el => {
                    if (el.disabled || el.readOnly) return false;
                    const t = (el.type || 'text').toLowerCase();
                    if (['hidden', 'checkbox', 'radio', 'submit', 'button', 'search', 'password'].includes(t)) return false;
                    if (/^txt(Mail|Password)/i.test(el.id || '')) return false;
                    if (!isVis(el)) return false;
                    const r = el.getBoundingClientRect();
                    return el.maxLength === 1 || (r.width > 10 && r.width < 150);
                  });
                  if (narrow.length >= 6) return 'otp';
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

    def export_cookies(self, domain_suffix: str = "asus.com"):
        """Return cookies for *.asus.com from the current Camoufox context (after a successful login)."""
        page = self._page
        if page is None:
            return []
        try:
            ctx = page.context
            raw = ctx.cookies()
        except Exception:
            return []
        suffix = (domain_suffix or "").lower().lstrip(".")
        out = []
        for c in raw or []:
            dom = str(c.get("domain") or "").lower().lstrip(".")
            if not suffix or dom == suffix or dom.endswith("." + suffix):
                out.append(dict(c))
        return out

    def extract_cusid(self) -> str:
        """Extract the real 36-char ASUS CUSID UUID from the logged-in account.asus.com browser session."""
        page = self._page
        if page is None:
            return ""
        uuid_re = re.compile(r"\b([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})\b")
        near_re = re.compile(
            r"(?:cus_?id|member_?id|user_?id)[^0-9a-fA-F]{0,24}([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})",
            re.I,
        )
        captured = {"cusid": "", "xhr_urls": []}

        def _on_profile_resp(resp):
            if captured["cusid"]:
                return
            try:
                u = (resp.url or "")
                low_u = u.lower()
                if "asus.com" not in low_u:
                    return
                if any(ext in low_u for ext in (".js", ".css", ".png", ".jpg", ".svg", ".woff", ".ico")):
                    return
                ct = (resp.headers or {}).get("content-type", "").lower()
                if "json" not in ct and "xml" not in ct and "text/plain" not in ct and "/api/" not in low_u:
                    return
                if len(captured["xhr_urls"]) < 12:
                    captured["xhr_urls"].append(u.split("?")[0])
                txt = resp.text()
                m = near_re.search(txt or "")
                if m:
                    captured["cusid"] = m.group(1).upper()
            except Exception:
                pass

        try:
            # 1. Quick scan of current page storage/DOM first
            val = page.evaluate(
                """() => {
                  const uuidRe = /[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}/;
                  const nearCusid = (txt) => {
                    if (!txt) return '';
                    const m = txt.match(/(?:cus_?id|member_?id|user_?id)[^0-9a-fA-F]{0,20}([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})/i);
                    return m ? m[1].toUpperCase() : '';
                  };
                  const scanStore = (st) => {
                    try {
                      for (let i = 0; i < st.length; i++) {
                        const k = st.key(i) || '';
                        const v = st.getItem(k) || '';
                        if (/cus_?id|member_?id/i.test(k)) {
                          const m = v.match(uuidRe);
                          if (m) return m[0].toUpperCase();
                        }
                        const hit = nearCusid(v);
                        if (hit) return hit;
                      }
                    } catch (_) {}
                    return '';
                  };
                  return scanStore(window.localStorage)
                    || scanStore(window.sessionStorage)
                    || nearCusid(document.cookie || '')
                    || nearCusid(document.documentElement ? document.documentElement.innerHTML : '');
                }"""
            )
            if val:
                return str(val).strip().upper()

            # 2. Navigate to info.aspx while intercepting JSON XHR responses from account.asus.com
            page.on("response", _on_profile_resp)
            try:
                try:
                    page.goto("https://account.asus.com/info.aspx", wait_until="domcontentloaded", timeout=15000)
                except Exception:
                    pass
                end_t = time.time() + 6.0
                while time.time() < end_t and not captured["cusid"]:
                    time.sleep(0.3)
                if not captured["cusid"]:
                    html = page.content() or ""
                    m = near_re.search(html) or uuid_re.search("")
                    if m:
                        captured["cusid"] = m.group(1).upper()
            finally:
                try:
                    page.remove_listener("response", _on_profile_resp)
                except Exception:
                    pass
            if not captured["cusid"] and captured["xhr_urls"]:
                self._log("[CAMOUFOX] extract_cusid miss; info.aspx XHRs=" + ",".join(captured["xhr_urls"][:8]))
            return captured["cusid"]
        except Exception:
            return ""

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

    def set_geo_country(self, country: str) -> None:
        self.geo_country = (country or "").strip().upper()

    def reset_context(self, *, geo_country: Optional[str] = None) -> bool:
        """Recycle browser context/page so Firefox drops persistent keep-alive tunnels and matches the new proxy country."""
        if geo_country is not None:
            self.set_geo_country(geo_country)
        if not self._started or self._browser is None:
            return False
        if not hasattr(self._browser, "new_context"):
            self.logout_current_account()
            return True
        old_ctx = self._context
        try:
            ctx_kwargs = self._ctx_kwargs()
            try:
                new_ctx = self._browser.new_context(**ctx_kwargs)
            except Exception:
                new_ctx = self._browser.new_context()
            new_page = new_ctx.new_page()
            self._context = new_ctx
            self._page = new_page
            if old_ctx is not None and old_ctx is not self._browser:
                try:
                    old_ctx.close()
                except Exception:
                    pass
            return True
        except Exception:
            self.logout_current_account()
            return False

    def clear_sso_data(self) -> bool:
        ok, _ = self.logout_current_account()
        return bool(ok)

    def recover_error_page(self) -> bool:
        return self.reset_context()

    def set_proxy_server(self, proxy_server: str) -> None:
        self.proxy_server = (proxy_server or "").strip()

    def prepare_register_form(self, email_addr: str, password: str) -> Tuple[bool, str]:
        self._last_email = (email_addr or "").strip().lower()
        try:
            self.start()
        except Exception as exc:
            return False, str(exc)

        page = self._page
        try:
            # Force a clean reload so retrying after a form error never stays on stale SPA state
            try:
                if (page.url or "").startswith("http"):
                    page.goto("about:blank", wait_until="load", timeout=5000)
            except Exception:
                pass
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

        time.sleep(0.8)
        for attempt in range(2):
            for sel, val in (("#txtMail", email_addr), ("#txtPassword1", password), ("#txtPassword2", password)):
                try:
                    loc = page.locator(sel).first
                    loc.scroll_into_view_if_needed(timeout=5000)
                    loc.click(timeout=5000)
                    loc.fill("", timeout=3000)
                    loc.press_sequentially(val, delay=18, timeout=15000)
                    page.keyboard.press("Tab")
                    if (loc.input_value(timeout=3000) or "") != val:
                        loc.fill(val, timeout=5000)
                        loc.dispatch_event("input")
                        loc.dispatch_event("change")
                        loc.dispatch_event("blur")
                except Exception as exc:
                    return False, f"Dien {sel} loi: {exc}"
                time.sleep(0.2)
            time.sleep(0.5)
            val_err = page.evaluate(
                """() => {
                  const t = (document.body && document.body.innerText) ? document.body.innerText : '';
                  return /請輸入電子郵件|email格式錯誤|格式錯誤|密碼不符合規範|兩次輸入不一致|ParameterIsRequired/i.test(t);
                }"""
            )
            mail_now = ""
            try:
                mail_now = (page.locator("#txtMail").first.input_value(timeout=2000) or "").strip()
            except Exception:
                mail_now = ""
            if not val_err and mail_now.lower() == (email_addr or "").strip().lower():
                break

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
              const pickSelect = async (labelRe, valText) => {{
                for (let retry = 0; retry < 3; retry++) {{
                  const triggers = Array.from(document.querySelectorAll('.Select__input__3r4iT, [class*="Select__input"]'));
                  const trig = triggers.find(e => labelRe.test((e.textContent || '').trim()));
                  if (!trig) return true;
                  trig.scrollIntoView({{ block: 'center' }});
                  trig.click();
                  await sleep(320);
                  const container = trig.closest('[class*="Select__select"]') || (trig.parentElement && trig.parentElement.parentElement) || document;
                  const padded = valText.length === 1 ? ('0' + valText) : valText;
                  let item = Array.from(container.querySelectorAll('li, [role="option"], [class*="Select__option"]')).find(li => {{
                    const t = (li.textContent || '').trim();
                    return t === valText || t === padded;
                  }});
                  if (!item) {{
                    item = Array.from(document.querySelectorAll('li, [role="option"], [class*="Select__option"]')).find(li => {{
                      if (!isVis(li)) return false;
                      const t = (li.textContent || '').trim();
                      return t === valText || t === padded;
                    }});
                  }}
                  if (item) {{
                    item.scrollIntoView({{ block: 'nearest' }});
                    item.click();
                    await sleep(250);
                    if (!labelRe.test((trig.textContent || '').trim())) return true;
                  }}
                  await sleep(220);
                }}
                return false;
              }};

              const yOk = await pickSelect(/^(Năm|Year|年)$/i, '1995');
              await sleep(200);
              const mOk = await pickSelect(/^(Tháng|Month|月)$/i, '6');
              await sleep(350);
              const dOk = await pickSelect(/^(Ngày|Day|日)$/i, '15');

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
              await sleep(100);
              const o1 = ensureCb(document.querySelector('#option1'));
              const o2 = ensureCb(document.querySelector('#option2'));
              agOk = agOk || (o1 && o2);
              if (!agOk) {{
                const cbs = Array.from(document.querySelectorAll('input[type="checkbox"]')).filter(isVis);
                if (cbs.length) agOk = ensureCb(cbs[0]);
              }}
              await sleep(250);

              const isBtnEnabled = (el) => {{
                if (!el || el.disabled) return false;
                if (el.hasAttribute('inert') || el.getAttribute('aria-disabled') === 'true') return false;
                if (/disabled/i.test(el.className || '')) return false;
                return true;
              }};
              const findSubmit = () => {{
                const all = Array.from(document.querySelectorAll('a, button, input[type="submit"], [role="button"], [class*="ButtonBlue"]')).filter(isVis);
                return all.find(b => /^(Đăng ký|Đăng ký ngay|Tạo tài khoản|Tham gia|Sign [Uu]p|Register|Create account|Join|Submit|加入帳號|加入账号|註冊)$/i.test((b.textContent || b.value || '').trim()))
                  || all.find(b => /ButtonBlue|btnSubmit|submit|signup/i.test((b.id || '') + ' ' + (b.className || '')));
              }};

              let subBtn = findSubmit();
              for (let w = 0; w < 20; w++) {{
                const bt = (document.body && document.body.innerText) ? document.body.innerText : '';
                if (/此帳號已註冊|已經註冊|已被註冊|already registered|already exists|đã được đăng ký|tài khoản.*tồn tại/i.test(bt)) {{
                  return {{ ok: false, detail: 'EMAIL_EXISTS' }};
                }}
                subBtn = findSubmit();
                if (subBtn && isBtnEnabled(subBtn)) break;
                await sleep(250);
              }}

              let btnX = 0, btnY = 0;
              const btnReady = !!(subBtn && isBtnEnabled(subBtn));
              if (subBtn) {{
                subBtn.scrollIntoView({{ block: 'center' }});
                await sleep(180);
                const r = subBtn.getBoundingClientRect();
                if (r.width > 4 && r.height > 4) {{
                  btnX = Math.round(r.left + r.width / 2);
                  btnY = Math.round(r.top + r.height / 2);
                }}
              }}
              return {{
                ok: true,
                bdayOk: !!(yOk && mOk && dOk),
                agOk: !!agOk,
                btnReady,
                btnX,
                btnY,
              }};
            }}"""
        )
        if not isinstance(res, dict) or not res.get("ok"):
            return False, str((res or {}).get("detail") or "camoufox fill failed")

        clicked = False
        btn_x = int(res.get("btnX") or 0)
        btn_y = int(res.get("btnY") or 0)
        if res.get("btnReady") and btn_x > 0 and btn_y > 0:
            try:
                page.mouse.click(btn_x, btn_y)
                clicked = True
            except Exception:
                clicked = False
        if not clicked and res.get("btnReady"):
            try:
                clicked = bool(
                    page.evaluate(
                        """() => {
                          const all = Array.from(document.querySelectorAll('a, button, input[type="submit"], [role="button"], [class*="ButtonBlue"]'));
                          const b = all.find(e => /^(Đăng ký|Đăng ký ngay|Tạo tài khoản|Tham gia|Sign [Uu]p|Register|Create account|Join|Submit|加入帳號|加入账号|註冊)$/i.test((e.textContent || e.value || '').trim()))
                            || all.find(e => /ButtonBlue|btnSubmit|submit|signup/i.test((e.id || '') + ' ' + (e.className || '')));
                          if (b) { b.click(); return true; }
                          return false;
                        }"""
                    )
                )
            except Exception:
                clicked = False

        # Poll up to 5s for ASUS SPA transition or visible error/reCAPTCHA
        post = {}
        js_clicked_fallback = False
        for tick in range(10):
            time.sleep(0.5)
            post = page.evaluate(
                """() => {
                  const isVis = (el) => {
                    if (!el) return false;
                    const r = el.getBoundingClientRect();
                    return r.width > 1 && r.height > 1 && getComputedStyle(el).visibility !== 'hidden' && getComputedStyle(el).display !== 'none';
                  };
                  const t = (document.body && document.body.innerText) ? document.body.innerText : '';
                  const dup = /此帳號已註冊|已經註冊|已被註冊|already registered|already exists|đã được đăng ký|tài khoản.*tồn tại/i.test(t);
                  const rateLimited = /目前系統無法完成驗證|請稍候.*分鐘再嘗試|請稍後.*分鐘再嘗試|unable to complete verification|try again in \d+ minute|too many attempts/i.test(t);
                  const stillSignup = isVis(document.querySelector('#txtPassword2'));
                  const errs = [];
                  for (const n of Array.from(document.querySelectorAll('.message, [class*="error"], [class*="Error"], [class*="alert"], #pnlMsg'))) {
                    if (!isVis(n)) continue;
                    const txt = (n.textContent || '').trim();
                    if (txt && txt.length <= 160 && /error|required|invalid|captcha|ParameterIsRequired|必填|錯誤|驗證|lỗi|bắt buộc/i.test(txt)) {
                      errs.push(txt);
                    }
                  }
                  const hasCaptcha = Array.from(document.querySelectorAll('iframe[src*="recaptcha"], iframe[title*="reCAPTCHA" i], .g-recaptcha')).some(isVis);
                  return { dup, rateLimited, stillSignup, err: errs[0] || '', hasCaptcha };
                }"""
            ) or {}
            if post.get("dup"):
                return False, "EMAIL_EXISTS"
            if post.get("rateLimited"):
                try:
                    page.evaluate(
                        """() => {
                          const b = Array.from(document.querySelectorAll('button, a, [role="button"]')).find(
                            e => /^(關閉視窗|关闭窗口|Close|OK|Đóng)$/i.test((e.textContent || '').trim())
                          );
                          if (b) b.click();
                        }"""
                    )
                except Exception:
                    pass
                return False, "RATE_LIMIT_WAIT_60S"
            if not post.get("stillSignup"):
                break
            if tick == 3 and res.get("btnReady") and not js_clicked_fallback:
                js_clicked_fallback = True
                try:
                    page.evaluate(
                        """() => {
                          const all = Array.from(document.querySelectorAll('a, button, input[type="submit"], [role="button"], [class*="ButtonBlue"]'));
                          const b = all.find(e => /^(Đăng ký|Đăng ký ngay|Tạo tài khoản|Tham gia|Sign [Uu]p|Register|Create account|Join|Submit|加入帳號|加入账号|註冊)$/i.test((e.textContent || e.value || '').trim()))
                            || all.find(e => /ButtonBlue|btnSubmit|submit|signup/i.test((e.id || '') + ' ' + (e.className || '')));
                          if (b) b.click();
                        }"""
                    )
                except Exception:
                    pass
        submitted = not bool(post.get("stillSignup"))
        has_captcha = bool(post.get("hasCaptcha"))
        err_msg = str(post.get("err") or "").strip()
        extra = []
        if has_captcha:
            extra.append("captcha=true")
        if err_msg:
            extra.append("err=" + err_msg[:80])
        detail = (
            f"camoufox bday={str(bool(res.get('bdayOk'))).lower()} "
            f"agree={str(bool(res.get('agOk'))).lower()} "
            f"clicked={str(clicked).lower()} "
            f"submitted={str(submitted).lower()}"
            + ((" " + " ".join(extra)) if extra else "")
        )
        # Only report success if the form actually transitioned off signup OR a visible reCAPTCHA awaits the user.
        # On any form error / failed submit without captcha, return False so account_usecases reloads & re-fills.
        if submitted or (has_captcha and not err_msg):
            return True, detail
        return False, detail

    def fill_otp_code(self, code: str) -> bool:
        if not self.is_running() or not code:
            return False
        code_clean = code.strip()
        page = self._page
        try:
            # Tag visible OTP inputs so Playwright can type real keystrokes (required for Vue/React v-model on verifyMFA.aspx)
            mode_info = page.evaluate(
                f"""() => {{
                  const codeLen = {len(code_clean)};
                  const isVis = (el) => {{
                    if (!el) return false;
                    const r = el.getBoundingClientRect();
                    if (r.width <= 1 || r.height <= 1) return false;
                    const st = getComputedStyle(el);
                    return st.visibility !== 'hidden' && st.display !== 'none';
                  }};
                  document.querySelectorAll('[data-myasus-otp]').forEach(e => e.removeAttribute('data-myasus-otp'));
                  const allInputs = Array.from(document.querySelectorAll('input')).filter(el => {{
                    if (el.disabled || el.readOnly) return false;
                    const t = (el.type || 'text').toLowerCase();
                    if (['hidden', 'checkbox', 'radio', 'submit', 'button', 'search', 'password'].includes(t)) return false;
                    if (/^txt(Mail|Password)/i.test(el.id || '')) return false;
                    return isVis(el);
                  }});
                  const narrow = allInputs.filter(el => {{
                    const r = el.getBoundingClientRect();
                    return el.maxLength === 1 || (r.width > 10 && r.width < 150);
                  }});
                  let splitRow = [];
                  for (const a of narrow) {{
                    const at = a.getBoundingClientRect().top;
                    const row = narrow
                      .filter(el => Math.abs(el.getBoundingClientRect().top - at) <= 40)
                      .sort((x, y) => x.getBoundingClientRect().left - y.getBoundingClientRect().left);
                    if (row.length >= codeLen) {{ splitRow = row; break; }}
                  }}
                  if (splitRow.length >= codeLen) {{
                    for (let i = 0; i < codeLen; i++) splitRow[i].setAttribute('data-myasus-otp', String(i));
                    return {{ mode: 'split', count: codeLen }};
                  }}
                  const single = Array.from(document.querySelectorAll('#txtOtp, input[name*="otp" i], input[id*="otp" i], input[placeholder*="OTP" i], input[placeholder*="mã" i], input[maxlength="6"]')).find(isVis) || allInputs[0];
                  if (single) {{
                    single.setAttribute('data-myasus-otp', 'single');
                    return {{ mode: 'single', count: 1 }};
                  }}
                  return {{ mode: 'none', count: 0 }};
                }}"""
            ) or {}

            mode = mode_info.get("mode")
            if mode == "split":
                for i, ch in enumerate(code_clean):
                    loc = page.locator(f'input[data-myasus-otp="{i}"]').first
                    loc.click(timeout=3000)
                    loc.fill("", timeout=2000)
                    loc.press_sequentially(ch, delay=40, timeout=5000)
                    time.sleep(0.06)
            elif mode == "single":
                loc = page.locator('input[data-myasus-otp="single"]').first
                loc.click(timeout=3000)
                loc.fill("", timeout=2000)
                loc.press_sequentially(code_clean, delay=40, timeout=8000)
                page.keyboard.press("Tab")
            else:
                return False

            time.sleep(0.45)
            btn_info = page.evaluate(
                """() => {
                  const isVis = (el) => {
                    if (!el) return false;
                    const r = el.getBoundingClientRect();
                    if (r.width <= 4 || r.height <= 4) return false;
                    const st = getComputedStyle(el);
                    return st.visibility !== 'hidden' && st.display !== 'none';
                  };
                  const btns = Array.from(document.querySelectorAll('a, button, input[type="submit"], [role="button"], [class*="ButtonBlue"]')).filter(isVis);
                  const notResend = (b) => !/gửi lại|yêu cầu mã|resend|send again|重新|再寄|返回|quay lại|back|cancel|hủy/i.test((b.textContent || b.value || '').trim());
                  const sub = btns.find(b => notResend(b) && /^(Xác nhận|Xác minh|Gửi|Tiếp tục|Hoàn tất|Verify|Confirm|Submit|Next|Continue|送出|驗證|確認)$/i.test((b.textContent || b.value || '').trim()))
                    || btns.find(b => notResend(b) && /ButtonBlue|submit|verify|confirm/i.test((b.id || '') + ' ' + (b.className || '')));
                  if (!sub || sub.disabled || sub.hasAttribute('inert') || /disabled/i.test(sub.className || '')) return { ok: false, x: 0, y: 0 };
                  sub.scrollIntoView({ block: 'center' });
                  const r = sub.getBoundingClientRect();
                  return { ok: true, x: Math.round(r.left + r.width / 2), y: Math.round(r.top + r.height / 2) };
                }"""
            ) or {}
            if btn_info.get("ok") and btn_info.get("x", 0) > 0:
                page.mouse.click(int(btn_info["x"]), int(btn_info["y"]))
            time.sleep(1.5)
            return True
        except Exception:
            return False

    @staticmethod
    def _dismiss_cookie_banner(page) -> bool:
        """Dismiss ASUS / OneTrust cookie consent overlays that can obscure the Sign In button on US/EU/JP pages."""
        if page is None:
            return False
        try:
            clicked = bool(
                page.evaluate(
                    """() => {
                      const isVis = (el) => {
                        if (!el) return false;
                        const r = el.getBoundingClientRect();
                        if (r.width <= 4 || r.height <= 4) return false;
                        const st = getComputedStyle(el);
                        return st.visibility !== 'hidden' && st.display !== 'none' && st.opacity !== '0';
                      };
                      const directSels = [
                        '#onetrust-accept-btn-handler',
                        '.cookie-btn-yes',
                        '.btn-asus-cookie-accept',
                        '[class*="cookie"] button[class*="accept" i]',
                        '[class*="cookie"] a[class*="accept" i]',
                        '[id*="cookie"] button',
                      ];
                      for (const sel of directSels) {
                        const el = document.querySelector(sel);
                        if (isVis(el)) { el.click(); return true; }
                      }
                      const containers = Array.from(document.querySelectorAll('div, section, aside, footer, [role="dialog"]')).filter(el => {
                        if (!isVis(el)) return false;
                        const txt = (el.innerText || '').toLowerCase();
                        return txt.includes('uses cookies') || txt.includes('cookie policy') || txt.includes('similar technologies') || txt.includes('cookie 設定');
                      });
                      const acceptRe = /^(yes|accept|accept all|allow all|agree|i agree|ok|got it|chấp nhận|đồng ý|tôi đồng ý|同意|接受|全部接受|確定)$/i;
                      for (const box of containers) {
                        const btns = Array.from(box.querySelectorAll('button, a, [role="button"], input[type="button"]')).filter(isVis);
                        const hit = btns.find(b => acceptRe.test((b.textContent || b.value || '').trim()));
                        if (hit) { hit.click(); return true; }
                      }
                      return false;
                    }"""
                )
            )
            if clicked:
                time.sleep(0.35)
            return clicked
        except Exception:
            return False

    def login_account(
        self,
        email_addr: str,
        password: str,
        *,
        login_url: str = DEFAULT_ASUS_PRODUCT_REG_URL,
        otp_client=None,
        otp_timeout_sec: float = 60.0,
        otp_poll_interval: float = 3.0,
    ) -> Tuple[bool, str]:
        """Log into an existing ASUS account in Camoufox, handling Gmail IMAP OTP if prompted."""
        self._last_email = (email_addr or "").strip().lower()
        try:
            self.start()
        except Exception as exc:
            return False, str(exc)

        self.logout_current_account()
        page = self._page
        # Navigate to product_reg_url so ASUS issues the proper loginform.aspx?returnUrl=...&id=<appId>
        # redirect (required for ASUS SSO to set the account.asus.com session cookie/aticket).
        target_login_entry = (login_url or DEFAULT_ASUS_PRODUCT_REG_URL).strip()
        goto_err = ""
        for goto_try in range(2):
            try:
                page.goto(target_login_entry, wait_until="domcontentloaded", timeout=20000)
                goto_err = ""
                break
            except Exception as exc:
                goto_err = str(exc)
                if goto_try < 1:
                    time.sleep(1.5)
        if goto_err:
            if any(k in goto_err for k in ("NS_ERROR_PROXY", "PROXY", "ERR_PROXY")):
                return False, f"PAGE_ERROR_PROXY_FAILED: {goto_err}"
            return False, f"PAGE_ERROR_CONNECTION_CLOSED: {goto_err}"

        # Wait for #txtMail and #txtPassword1 on signin/loginform
        deadline = time.time() + 25.0
        ready = False
        while time.time() < deadline:
            cur_path = _url_path(page.url)
            if any(k in cur_path for k in ("overview.aspx", "myproducts.aspx")) and "loginform" not in cur_path and "signin" not in cur_path:
                return True, "already_logged_in"
            try:
                has_login = page.evaluate(
                    """() => {
                      const vis = (s) => {
                        const el = document.querySelector(s);
                        if (!el) return false;
                        const r = el.getBoundingClientRect();
                        return r.width > 1 && r.height > 1 && getComputedStyle(el).display !== 'none';
                      };
                      return vis('#txtMail') && vis('#txtPassword1');
                    }"""
                )
                if has_login:
                    ready = True
                    break
            except Exception:
                pass
            time.sleep(0.5)

        if not ready:
            return False, f"Khong thay form dang nhap tren {page.url}"

        baseline_uid = 0
        if otp_client is not None:
            try:
                baseline_uid = otp_client.snapshot_cursor()
            except Exception:
                baseline_uid = 0

        time.sleep(0.5)
        self._dismiss_cookie_banner(page)
        for sel, val in (("#txtMail", email_addr), ("#txtPassword1", password)):
            try:
                loc = page.locator(sel).first
                loc.scroll_into_view_if_needed(timeout=5000)
                loc.click(timeout=5000)
                loc.fill("", timeout=3000)
                loc.press_sequentially(val, delay=18, timeout=15000)
                page.keyboard.press("Tab")
            except Exception as exc:
                return False, f"Dien {sel} loi: {exc}"
            time.sleep(0.2)

        time.sleep(0.4)
        self._dismiss_cookie_banner(page)
        btn_info = page.evaluate(
            """() => {
              const isVis = (el) => {
                if (!el) return false;
                const r = el.getBoundingClientRect();
                return r.width > 4 && r.height > 4 && getComputedStyle(el).visibility !== 'hidden' && getComputedStyle(el).display !== 'none';
              };
              const all = Array.from(document.querySelectorAll('a, button, input[type="submit"], [role="button"], [class*="ButtonBlue"]')).filter(isVis);
              const btn = all.find(b => /^(Đăng nhập|登入|登录|Sign [Ii]n|Log [Ii]n|Login)$/i.test((b.textContent || b.value || '').trim()))
                || all.find(b => /ButtonBlue|btnLogin|btnSignIn|submit/i.test((b.id || '') + ' ' + (b.className || '')));
              if (!btn) return { ok: false, x: 0, y: 0 };
              btn.scrollIntoView({ block: 'center' });
              const r = btn.getBoundingClientRect();
              return { ok: true, x: Math.round(r.left + r.width / 2), y: Math.round(r.top + r.height / 2) };
            }"""
        ) or {}
        if btn_info.get("ok") and btn_info.get("x", 0) > 0:
            try:
                page.mouse.click(int(btn_info["x"]), int(btn_info["y"]))
            except Exception:
                pass
        else:
            try:
                page.keyboard.press("Enter")
            except Exception:
                pass

        # Wait for redirect, OTP prompt, HTTP 429 rate-limit, or login error
        rate_hit = {"status": 0, "url": ""}

        def _on_login_resp(resp):
            try:
                st = int(getattr(resp, "status", 0) or 0)
                u = (getattr(resp, "url", "") or "")
                if st == 429 and "account.asus.com" in u.lower():
                    rate_hit["status"] = 429
                    rate_hit["url"] = u
            except Exception:
                pass

        page.on("response", _on_login_resp)
        try:
            otp_handled = False
            otp_submit_at = 0.0
            otp_reclicked = False
            login_reclicked = False
            login_submit_at = time.time()
            wait_end = time.time() + (45.0 if self.proxy_server else 25.0)
            while time.time() < wait_end:
                time.sleep(0.6)
                if rate_hit["status"] == 429:
                    self._log(f"[CAMOUFOX] HTTP 429 rate-limit tu {rate_hit['url']} -> can xoay proxy IP moi!")
                    return False, f"RATE_LIMIT_429 ({rate_hit['url']})"
                parsed_now = urllib.parse.urlparse(page.url or "")
                cur_host = (parsed_now.hostname or "").lower()
                cur_path = (parsed_now.path or "").lower()
                if (
                    not otp_handled
                    and not login_reclicked
                    and ("loginform" in cur_path or "signin" in cur_path)
                    and (time.time() - login_submit_at) >= 10.0
                ):
                    login_reclicked = True
                    try:
                        self._dismiss_cookie_banner(page)
                        page.evaluate(
                            """() => {
                              const isVis = (el) => {
                                if (!el) return false;
                                const r = el.getBoundingClientRect();
                                return r.width > 4 && r.height > 4 && getComputedStyle(el).visibility !== 'hidden' && getComputedStyle(el).display !== 'none';
                              };
                              const all = Array.from(document.querySelectorAll('a, button, input[type="submit"], [role="button"], [class*="ButtonBlue"]')).filter(isVis);
                              const btn = all.find(b => /^(Đăng nhập|登入|登录|Sign [Ii]n|Log [Ii]n|Login)$/i.test((b.textContent || b.value || '').trim()))
                                || all.find(b => /ButtonBlue|btnLogin|btnSignIn|submit/i.test((b.id || '') + ' ' + (b.className || '')));
                              if (btn && !btn.disabled) btn.click();
                            }"""
                        )
                    except Exception:
                        pass
                if cur_host == "account.asus.com" and any(k in cur_path for k in ("product_reg", "registerform", "overview.aspx", "myproducts.aspx", "member")) and "loginform" not in cur_path and "signin" not in cur_path:
                    time.sleep(1.2)
                    self._log(f"[CAMOUFOX] Login OK -> {page.url}")
                    return True, "logged_in"
                if cur_host.endswith("asus.com") and not any(k in cur_path for k in ("loginform", "signin", "verifymfa")):
                    try:
                        ck_names = {str(c.get("name") or "").lower() for c in (page.context.cookies() or []) if "asus.com" in str(c.get("domain") or "").lower()}
                    except Exception:
                        ck_names = set()
                    if "aticket" in ck_names and "ssoauth" in ck_names:
                        time.sleep(0.8)
                        self._log(f"[CAMOUFOX] Login OK via SSO cookies -> {page.url}")
                        return True, "logged_in"
                _, sso_st = self.probe_sso_state()
                if (sso_st == "otp" or "verifymfa" in cur_path) and not otp_handled:
                    otp_handled = True
                    if otp_client is None:
                        return False, "OTP_REQUIRED_NO_IMAP"
                    # Wait briefly for verifyMFA.aspx 6-box inputs to finish rendering
                    time.sleep(2.0)
                    self._log(f"[CAMOUFOX] Yeu cau OTP dang nhap ({page.url}) cho {email_addr} -> dang cho Gmail IMAP...")
                    code, _, _ = otp_client.wait_for_otp(
                        target_to=email_addr,
                        timeout_sec=otp_timeout_sec,
                        poll_interval=otp_poll_interval,
                        min_uid=baseline_uid,
                    )
                    if not code:
                        return False, "OTP_TIMEOUT"
                    self._log(f"[CAMOUFOX] Dien OTP {code} cho {email_addr}...")
                    ok_fill = self.fill_otp_code(code)
                    otp_submit_at = time.time()
                    self._log(f"[CAMOUFOX] fill_otp_code={ok_fill} -> cho chuyen trang...")
                    wait_end = time.time() + 20.0
                    continue
                if otp_handled and not otp_reclicked and "verifymfa" in cur_path and otp_submit_at > 0 and (time.time() - otp_submit_at) >= 4.0:
                    otp_reclicked = True
                    try:
                        rebtn = page.evaluate(
                            """() => {
                              const isVis = (el) => {
                                if (!el) return false;
                                const r = el.getBoundingClientRect();
                                if (r.width <= 4 || r.height <= 4) return false;
                                const st = getComputedStyle(el);
                                return st.visibility !== 'hidden' && st.display !== 'none';
                              };
                              const btns = Array.from(document.querySelectorAll('a, button, input[type="submit"], [role="button"], [class*="ButtonBlue"]')).filter(isVis);
                              const notResend = (b) => !/gửi lại|yêu cầu mã|resend|send again|重新|再寄|返回|quay lại|back|cancel|hủy/i.test((b.textContent || b.value || '').trim());
                              const sub = btns.find(b => notResend(b) && /^(Xác nhận|Xác minh|Gửi|Tiếp tục|Hoàn tất|Verify|Confirm|Submit|Next|Continue|送出|驗證|確認)$/i.test((b.textContent || b.value || '').trim()))
                                || btns.find(b => notResend(b) && /ButtonBlue|submit|verify|confirm/i.test((b.id || '') + ' ' + (b.className || '')));
                              if (!sub || sub.disabled || sub.hasAttribute('inert') || /disabled/i.test(sub.className || '')) return { ok: false, x: 0, y: 0 };
                              const r = sub.getBoundingClientRect();
                              return { ok: true, x: Math.round(r.left + r.width / 2), y: Math.round(r.top + r.height / 2) };
                            }"""
                        ) or {}
                        if rebtn.get("ok") and rebtn.get("x", 0) > 0:
                            page.mouse.click(int(rebtn["x"]), int(rebtn["y"]))
                    except Exception:
                        pass
                try:
                    err_info = page.evaluate(
                        """(onMfa) => {
                          const t = (document.body && document.body.innerText) ? document.body.innerText : '';
                          if (/chưa được xác minh|Gửi lại Email xác minh|not been verified|account is not verified|unverified|尚未驗證|未驗證|重新寄送驗證信/i.test(t)) {
                            return { kind: 'unverified', msg: 'ACCOUNT_UNVERIFIED' };
                          }
                          if (/目前系統無法完成驗證|請稍候\s*\d+\s*分鐘|too many requests|try again later|vui lòng thử lại sau/i.test(t)) {
                            return { kind: 'rate_limit', msg: 'RATE_LIMIT_WAIT_60S' };
                          }
                          if (onMfa && /đã hết hạn|hết hạn|expired|已過期|過期|mã xác minh không đúng|verification code.*incorrect|invalid.*code|驗證碼錯誤|驗證碼無效/i.test(t)) {
                            return { kind: 'otp_expired', msg: 'OTP_EXPIRED' };
                          }
                          const m = t.match(/密碼錯誤|帳號或密碼|incorrect|wrong password|invalid password|mật khẩu.*không đúng/i);
                          return m ? { kind: 'bad_login', msg: m[0] } : { kind: '', msg: '' };
                        }""",
                        bool(otp_handled or "verifymfa" in cur_path),
                    ) or {}
                except Exception:
                    continue
                if err_info.get("kind") == "unverified":
                    return False, "ACCOUNT_UNVERIFIED"
                if err_info.get("kind") == "rate_limit":
                    return False, "RATE_LIMIT_WAIT_60S"
                if err_info.get("kind") == "otp_expired":
                    return False, "OTP_EXPIRED"
                if err_info.get("msg"):
                    return False, f"LOGIN_FAILED: {err_info['msg']}"

            if rate_hit["status"] == 429:
                return False, f"RATE_LIMIT_429 ({rate_hit['url']})"
            parsed_end = urllib.parse.urlparse(page.url or "")
            cur_host = (parsed_end.hostname or "").lower()
            cur_path = (parsed_end.path or "").lower()
            if cur_host == "account.asus.com" and not any(k in cur_path for k in ("loginform", "signin", "verifymfa")) and cur_path not in ("", "/"):
                time.sleep(1.0)
                self._log(f"[CAMOUFOX] Login OK -> {page.url}")
                return True, "logged_in"
            snippet = ""
            captcha = False
            try:
                diag = page.evaluate(
                    """() => {
                      const t = (document.body && document.body.innerText) ? document.body.innerText : '';
                      const f = Array.from(document.querySelectorAll('iframe[src*="recaptcha"]')).some(el => {
                        const r = el.getBoundingClientRect();
                        return /bframe/.test(el.src || '') && r.width > 100 && r.height > 100;
                      });
                      return { t: t.replace(/\\s+/g, ' ').trim().slice(0, 160), captcha: f };
                    }"""
                ) or {}
                snippet = str(diag.get("t") or "")
                captcha = bool(diag.get("captcha"))
            except Exception:
                pass
            if captcha:
                return False, f"CAPTCHA_CHALLENGE ({page.url})"
            return False, f"LOGIN_TIMEOUT ({page.url}) page_text={snippet!r}"
        finally:
            try:
                page.remove_listener("response", _on_login_resp)
            except Exception:
                pass

    def register_product(
        self,
        sn: str,
        *,
        cn: str = "",
        product_reg_url: str = DEFAULT_ASUS_PRODUCT_REG_URL,
    ) -> Tuple[str, str]:
        """Register one product SN (and optional CN) on account.asus.com/<lang>/product_reg.aspx.

        Returns (outcome, detail) where outcome is one of:
          REGISTERED_NEW | OTHER_ACCOUNT | INVALID_CN | AUTH_REQUIRED | ERROR
        """
        if not self.is_running():
            return "ERROR", "Camoufox chua khoi dong"
        page = self._page
        captured = {"reg": None, "model": None, "rate_429": ""}

        def _on_resp(resp):
            try:
                u = (resp.url or "").lower()
                st = int(getattr(resp, "status", 0) or 0)
                if st == 429 and "asus.com" in u:
                    captured["rate_429"] = u
                if "productapi/regproduct" in u or "registerproduct" in u:
                    captured["reg"] = resp.json()
                elif "productapi/getproducttypemodel" in u:
                    captured["model"] = resp.json()
            except Exception:
                pass

        page.on("response", _on_resp)
        try:
            try:
                page.goto(product_reg_url, wait_until="load", timeout=35000)
            except Exception as exc:
                msg = str(exc)
                if any(k in msg for k in ("NS_ERROR_PROXY", "PROXY", "ERR_PROXY")):
                    return "ERROR", f"PAGE_ERROR_PROXY_FAILED: {msg}"
                return "ERROR", f"PAGE_ERROR_CONNECTION_CLOSED: {msg}"

            # Give ASUS SPA/client-side redirects (e.g. -> registerform.aspx) time to settle before locating inputs
            time.sleep(2.2)
            self._dismiss_cookie_banner(page)
            cur_path = _url_path(page.url)
            if "loginform" in cur_path or "signin" in cur_path:
                return "AUTH_REQUIRED", "Redirected to loginform"
            self._log(f"[CAMOUFOX] product_reg loaded -> {page.url}")

            # Wait for SN input box on product_reg / registerform
            sn_sel = ""
            wait_sn_end = time.time() + 18.0
            while time.time() < wait_sn_end:
                cur_path = _url_path(page.url)
                if "loginform" in cur_path or "signin" in cur_path:
                    return "AUTH_REQUIRED", "Redirected to loginform"
                try:
                    found = page.evaluate(
                        """() => {
                          const isVis = (el) => {
                            if (!el) return false;
                            const r = el.getBoundingClientRect();
                            return r.width > 40 && r.height > 12 && getComputedStyle(el).visibility !== 'hidden' && getComputedStyle(el).display !== 'none';
                          };
                          const cands = Array.from(document.querySelectorAll('input')).filter(el => {
                            if (el.disabled || el.readOnly) return false;
                            const t = (el.type || 'text').toLowerCase();
                            if (['hidden', 'checkbox', 'radio', 'submit', 'button', 'password', 'search'].includes(t)) return false;
                            const meta = (el.placeholder || '') + ' ' + (el.name || '') + ' ' + (el.id || '') + ' ' + (el.getAttribute('aria-label') || '');
                            if (/search|尋找|tìm kiếm/i.test(meta)) return false;
                            return isVis(el);
                          });
                          const best = cands.find(el => /serial|sê-?ri|序號|sn/i.test(
                            (el.placeholder || '') + ' ' + (el.name || '') + ' ' + (el.id || '') + ' ' + (el.getAttribute('aria-label') || '')
                          )) || cands[0];
                          if (!best) return '';
                          if (best.id) return '#' + best.id;
                          if (best.name) return 'input[name="' + best.name + '"]';
                          best.setAttribute('data-myasus-sn', '1');
                          return 'input[data-myasus-sn="1"]';
                        }"""
                    ) or ""
                except Exception:
                    found = ""
                if found:
                    sn_sel = found
                    break
                time.sleep(0.5)

            if not sn_sel:
                return "ERROR", f"Khong tim thay o nhap Serial Number tren {page.url}"

            try:
                loc_sn = page.locator(sn_sel).first
                loc_sn.scroll_into_view_if_needed(timeout=8000)
                loc_sn.click(timeout=5000)
                loc_sn.fill("", timeout=3000)
                loc_sn.press_sequentially(sn.strip().upper(), delay=20, timeout=15000)
                page.keyboard.press("Tab")
            except Exception as exc:
                return "ERROR", f"Dien SN ({sn_sel}) loi tren {page.url}: {exc}"

            # Wait up to 6s for GetProductTypeModel lookup to finish hydrating CN/Submit fields
            model_wait_end = time.time() + 6.0
            while time.time() < model_wait_end:
                if captured["model"] is not None:
                    time.sleep(0.5)
                    break
                time.sleep(0.25)

            # Fill Check Number if the page displays a CheckNum input
            if cn:
                cn_sel = page.evaluate(
                    """() => {
                      const isVis = (el) => {
                        if (!el) return false;
                        const r = el.getBoundingClientRect();
                        return r.width > 20 && r.height > 12 && getComputedStyle(el).visibility !== 'hidden' && getComputedStyle(el).display !== 'none';
                      };
                      const el = Array.from(document.querySelectorAll('input')).find(e => {
                        if (!isVis(e) || e.disabled || e.readOnly) return false;
                        const meta = (e.placeholder || '') + ' ' + (e.name || '') + ' ' + (e.id || '') + ' ' + (e.getAttribute('aria-label') || '');
                        return /check\s*num|check\s*code|檢查碼|核對碼|mã kiểm tra/i.test(meta);
                      });
                      if (!el) return '';
                      if (el.id) return '#' + el.id;
                      el.setAttribute('data-myasus-cn', '1');
                      return 'input[data-myasus-cn="1"]';
                    }"""
                ) or ""
                if cn_sel:
                    try:
                        loc_cn = page.locator(cn_sel).first
                        loc_cn.click(timeout=3000)
                        loc_cn.fill("", timeout=2000)
                        loc_cn.press_sequentially(cn.strip().upper(), delay=20, timeout=8000)
                        page.keyboard.press("Tab")
                        time.sleep(0.3)
                    except Exception:
                        pass

            self._dismiss_cookie_banner(page)
            # Scroll the product registration submit button into view first, then read fresh coordinates
            _find_sub_js = """() => {
              const isVis = (el) => {
                if (!el) return false;
                const r = el.getBoundingClientRect();
                return r.width > 10 && r.height > 10 && getComputedStyle(el).visibility !== 'hidden' && getComputedStyle(el).display !== 'none';
              };
              const all = Array.from(document.querySelectorAll('button, a, input[type="submit"], [role="button"], [class*="ButtonBlue"]')).filter(isVis);
              const btn = all.find(b => {
                if (b.disabled || b.hasAttribute('inert') || /disabled/i.test(b.className || '')) return false;
                const t = (b.textContent || b.value || '').trim();
                return /^(Đăng ký|Đăng ký sản phẩm|Gửi|Xác nhận|註冊|送出|提交|確認|Register|Submit|Confirm)$/i.test(t);
              }) || all.find(b => !b.disabled && /ButtonBlue|btnSubmit|btnRegister/i.test((b.id || '') + ' ' + (b.className || '')));
              if (!btn) return { ok: false, x: 0, y: 0 };
              btn.scrollIntoView({ block: 'center' });
              const r = btn.getBoundingClientRect();
              return { ok: true, x: Math.round(r.left + r.width / 2), y: Math.round(r.top + r.height / 2) };
            }"""
            sub_info = page.evaluate(_find_sub_js) or {}
            if sub_info.get("ok"):
                time.sleep(0.25)
                sub_info = page.evaluate(_find_sub_js) or sub_info
            if sub_info.get("ok") and sub_info.get("x", 0) > 0:
                page.mouse.click(int(sub_info["x"]), int(sub_info["y"]))
            else:
                return "ERROR", "Khong tim thay nut Submit tren product_reg.aspx"

            # Wait up to 25s (or +35s if visible reCAPTCHA challenge appears) for ProductApi/RegProduct JSON
            submit_ts = time.time()
            deadline = submit_ts + 25.0
            extended_for_captcha = False
            js_reclicked = False
            while time.time() < deadline:
                if captured["reg"] is not None:
                    break
                if captured["rate_429"]:
                    return "ERROR", f"RATE_LIMIT_429 ({captured['rate_429']})"
                if not js_reclicked and (time.time() - submit_ts) >= 6.0:
                    js_reclicked = True
                    try:
                        self._dismiss_cookie_banner(page)
                        page.evaluate(
                            """() => {
                              const isVis = (el) => {
                                if (!el) return false;
                                const r = el.getBoundingClientRect();
                                return r.width > 10 && r.height > 10 && getComputedStyle(el).visibility !== 'hidden' && getComputedStyle(el).display !== 'none';
                              };
                              const all = Array.from(document.querySelectorAll('button, a, input[type="submit"], [role="button"], [class*="ButtonBlue"]')).filter(isVis);
                              const btn = all.find(b => {
                                if (b.disabled || b.hasAttribute('inert') || /disabled/i.test(b.className || '')) return false;
                                const t = (b.textContent || b.value || '').trim();
                                return /^(Đăng ký|Đăng ký sản phẩm|Gửi|Xác nhận|註冊|送出|提交|確認|Register|Submit|Confirm)$/i.test(t);
                              }) || all.find(b => !b.disabled && /ButtonBlue|btnSubmit|btnRegister/i.test((b.id || '') + ' ' + (b.className || '')));
                              if (btn) btn.click();
                            }"""
                        )
                    except Exception:
                        pass
                if not extended_for_captcha:
                    has_cap = page.evaluate(
                        """() => Array.from(document.querySelectorAll('iframe[src*="recaptcha"], iframe[title*="reCAPTCHA" i]')).some(el => {
                          const r = el.getBoundingClientRect();
                          return r.width > 120 && r.height > 120 && getComputedStyle(el).display !== 'none';
                        })"""
                    )
                    if has_cap:
                        extended_for_captcha = True
                        self._log("[CAMOUFOX] Phat hien reCAPTCHA khi dang ky SN -> vui long hoan tat tren trinh duyet (cho them 35s)...")
                        deadline = time.time() + 35.0
                time.sleep(0.4)

            reg = captured["reg"]
            if isinstance(reg, dict):
                code = reg.get("StatusCode")
                msg = str(reg.get("Message") or "")
                res_obj = reg.get("Result") if isinstance(reg.get("Result"), dict) else {}
                ui_msg = str(res_obj.get("Message") or msg or "")
                low = (msg + " " + ui_msg).lower()
                if code == 0:
                    return "REGISTERED_NEW", ui_msg or "SUCCESS"
                if code == 3 or "already registered" in low or "đã được đăng ký" in low or "已註冊" in low or "已经注册" in low:
                    return "OTHER_ACCOUNT", ui_msg or "already registered"
                if "check" in low or "serial" in low or "invalid" in low or "不正確" in low or "không hợp lệ" in low:
                    return "INVALID_CN", ui_msg or f"StatusCode={code}"
                return "ERROR", f"StatusCode={code}: {ui_msg}"

            # Fallback: inspect visible DOM text if RegProduct response was missed or blocked client-side
            dom_diag = ""
            try:
                dom_text = str(page.evaluate("() => (document.body && document.body.innerText) ? document.body.innerText : ''") or "")
                low_dom = dom_text.lower()
                if any(k in low_dom for k in ("already registered", "đã được đăng ký", "已註冊", "已经注册")):
                    return "OTHER_ACCOUNT", "DOM: already registered"
                if any(k in low_dom for k in ("mã kiểm tra không đúng", "check number", "số sê-ri không hợp lệ", "invalid serial", "序號錯誤", "檢查碼錯誤")):
                    return "INVALID_CN", "DOM: invalid SN/CN"
                if any(k in low_dom for k in ("目前系統無法完成驗證", "too many requests", "vui lòng thử lại sau")):
                    return "ERROR", "RATE_LIMIT_WAIT_60S"
                dom_diag = " ".join(dom_text.split())[:140]
            except Exception:
                pass
            return "ERROR", f"Timeout cho phan hoi ProductApi/RegProduct (dom={dom_diag!r})"
        finally:
            try:
                page.remove_listener("response", _on_resp)
            except Exception:
                pass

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
