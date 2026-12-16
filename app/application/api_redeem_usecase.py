# -*- coding: utf-8 -*-
"""Headless API redeem use case: Camoufox web login (aticket) -> Member/Token -> Redemption/Event/Redeem."""

import time
from typing import Callable, Dict, List, Optional, Tuple

from app.application.ports import (
    AccountStorePort,
    CoordinationPort,
    LoggerPort,
    OfferOutputPort,
    OtpProviderPort,
    ProductRegistrationBrowserPort,
    ProductsApiPort,
    ProxySessionPort,
    RedeemApiPort,
    ReportOutputPort,
    SessionCachePort,
    StateStorePort,
)
from app.domain.models import DeviceEntry, DeviceStatus
from app.domain.parsers import extract_google_offer_url
from app.domain.policies import (
    count_account_devices,
    evaluate_device_eligibility,
    extract_cusid_from_cookies,
    extract_cusid_from_jwt,
    extract_cusid_from_login_info,
    is_placeholder_password,
    normalize_email,
    normalize_sn,
    resolve_model_sub,
)

EVENT_PRO = "Gemini_AI_Pro"
EVENT_PLUS = "Google_AI_Plus"


def _find_offer_url(obj) -> str:
    if isinstance(obj, str):
        return extract_google_offer_url(obj)
    if isinstance(obj, dict):
        for v in obj.values():
            hit = _find_offer_url(v)
            if hit:
                return hit
    elif isinstance(obj, (list, tuple)):
        for item in obj:
            hit = _find_offer_url(item)
            if hit:
                return hit
    return ""


def _extract_member_token(obj) -> str:
    if not isinstance(obj, dict):
        return ""
    for key in ("Token", "token", "AccessToken", "access_token", "MemberToken"):
        val = obj.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    for nested_key in ("Data", "Result", "data", "result"):
        sub = obj.get(nested_key)
        if isinstance(sub, dict):
            tok = _extract_member_token(sub)
            if tok:
                return tok
    return ""


def _extract_jwt_exp(token: str) -> float:
    """Decode JWT payload `exp` claim (Unix timestamp) without verifying signature."""
    parts = (token or "").split(".")
    if len(parts) < 2:
        return 0.0
    try:
        import base64
        import json

        seg = parts[1] + "=" * (-len(parts[1]) % 4)
        payload = json.loads(base64.urlsafe_b64decode(seg).decode("utf-8", errors="replace"))
        if isinstance(payload, dict) and payload.get("exp") is not None:
            return float(payload["exp"])
    except Exception:
        return 0.0
    return 0.0


def _extract_ticket_from_cookies(cookies) -> str:
    for c in cookies or []:
        if not isinstance(c, dict):
            continue
        dom = str(c.get("domain") or "").lower()
        name = str(c.get("name") or "").strip().lower()
        val = str(c.get("value") or "").strip()
        if "asus.com" in dom and name in ("aticket", "asus_ticket", "a_ticket", "ticket") and len(val) == 32:
            return val.lower()
    return ""


def _pick_google_ai_event_detail(probe_json: dict) -> Tuple[str, int, str]:
    """Return (event_key, redeem_state, request_time) if Gemini_AI_Pro or Google_AI_Plus is present."""
    if not isinstance(probe_json, dict):
        return "", 0, ""
    events = probe_json.get("Events") or []
    for preferred in (EVENT_PRO, EVENT_PLUS):
        for ev in events:
            if isinstance(ev, dict) and str(ev.get("EventKey") or "") == preferred:
                try:
                    st = int(ev.get("RedeemState") or 0)
                except (TypeError, ValueError):
                    st = 0
                req_time = str(ev.get("RequestTime") or "").strip()
                return preferred, st, req_time
    return "", 0, ""


def _pick_google_ai_event(probe_json: dict) -> Tuple[str, int]:
    """Return (event_key, redeem_state) if Gemini_AI_Pro or Google_AI_Plus is present."""
    ev, st, _req = _pick_google_ai_event_detail(probe_json)
    return ev, st


class ApiRedeemBatchService:
    """Claims Google AI Pro/Plus offers directly via MyASUS encrypted API using Camoufox web login cookies."""

    def __init__(
        self,
        *,
        api: RedeemApiPort,
        products_api: Optional[ProductsApiPort],
        state_store: StateStorePort,
        account_store: AccountStorePort,
        offer_output: OfferOutputPort,
        report_output: ReportOutputPort,
        browser_factory: Callable[[str, str], ProductRegistrationBrowserPort],
        logger: LoggerPort,
        otp_client: Optional[OtpProviderPort] = None,
        otp_timeout_sec: float = 60.0,
        otp_poll_interval_sec: float = 3.0,
        default_password: str = "",
        login_url: str = "https://account.asus.com/tw/product_reg.aspx",
        proxy_controller: Optional[ProxySessionPort] = None,
        coordinator: Optional[CoordinationPort] = None,
        session_cache: Optional[SessionCachePort] = None,
        sleep_fn: Optional[Callable[[float], None]] = time.sleep,
    ):
        self.api = api
        self.products_api = products_api
        self.state_store = state_store
        self.account_store = account_store
        self.offer_output = offer_output
        self.report_output = report_output
        self.browser_factory = browser_factory
        self.logger = logger
        self.otp_client = otp_client
        self.otp_timeout_sec = float(otp_timeout_sec or 60.0)
        self.otp_poll_interval_sec = float(otp_poll_interval_sec or 3.0)
        self.default_password = (default_password or "").strip()
        self.login_url = login_url
        self.proxy_controller = proxy_controller
        self.coordinator = coordinator
        self.session_cache = session_cache
        self.sleep_fn = sleep_fn
        # Per-run cache: email -> (member_token, cusid) so /Member/Token is only called once per account
        self._token_cache: Dict[str, Tuple[str, str]] = {}
        self._failed_accounts = set()
        self._rr_account_idx = 0
        self._rr_pool: List[str] = []

    def _current_proxy_url(self) -> str:
        if self.proxy_controller is not None and self.proxy_controller.active:
            return self.proxy_controller.local_proxy_url
        return ""

    def _rotate_proxy(self, reason: str) -> str:
        if self.proxy_controller is not None and self.proxy_controller.active:
            self.proxy_controller.rotate(reason=reason, exclude_current=True)
            return self.proxy_controller.local_proxy_url
        return ""

    def _resolve_password(self, email_addr: str) -> str:
        norm = normalize_email(email_addr)
        pw = (self.account_store.accounts.get(norm, {}).get("password") or "").strip()
        if pw:
            return pw
        if not is_placeholder_password(self.default_password):
            return self.default_password
        return ""

    def _has_usable_cached_session(self, email_addr: str) -> bool:
        norm = normalize_email(email_addr)
        if not norm:
            return False
        if norm in self._token_cache:
            return True
        if self.session_cache is None:
            return False
        rec = self.session_cache.get(norm) or {}
        tok = str(rec.get("token") or "").strip()
        cid = str(rec.get("cusid") or "").strip()
        exp = float(rec.get("token_exp") or _extract_jwt_exp(tok) or 0.0)
        if tok and cid and exp > (time.time() + 60.0):
            return True
        return False

    def _is_zero_product_account(self, email_addr: str) -> bool:
        norm = normalize_email(email_addr)
        if not norm:
            return False
        state_items = getattr(self.state_store, "items", None)
        return count_account_devices(self.account_store.accounts, norm, state_items=state_items) == 0

    def _build_account_pool(self, pool_size: int) -> List[str]:
        """Build up to pool_size active zero-product accounts, keeping already-selected pool accounts warm."""
        target_n = max(1, int(pool_size or 1))
        pool: List[str] = []
        seen = set()

        def _add(em: str, *, allow_existing_pool: bool = False) -> None:
            norm = normalize_email(em)
            if not norm or norm in seen or norm in self._failed_accounts:
                return
            if not allow_existing_pool and not self._is_zero_product_account(norm):
                return
            seen.add(norm)
            pool.append(norm)

        # 1. Keep accounts already selected into this run's round-robin pool
        for em in self._rr_pool:
            _add(em, allow_existing_pool=True)
            if len(pool) >= target_n:
                self._rr_pool = list(pool)
                return pool

        # 2. Active accounts already warm in RAM (already verified in this session)
        for em in self._token_cache.keys():
            _add(em, allow_existing_pool=True)
            if len(pool) >= target_n:
                self._rr_pool = list(pool)
                return pool

        # 3. Active accounts already verified & cached on disk (ordered by oldest last_used_ts)
        # Note: Direct API claims record `account` in device_state without calling RegProduct,
        # so verified accounts in session_cache must NOT be excluded by state_items count.
        if self.session_cache is not None:
            cached_candidates = []
            for em, rec in sorted((self.account_store.accounts or {}).items()):
                norm = normalize_email(em)
                if not norm or norm in seen or norm in self._failed_accounts:
                    continue
                if str((rec or {}).get("status") or "active").strip().lower() != "active":
                    continue
                srec = self.session_cache.get(norm) or {}
                if (srec.get("token") and srec.get("cusid")) or len(str(srec.get("aticket") or "")) >= 16:
                    last_used = float(srec.get("last_used_ts") or srec.get("updated_ts") or 0.0)
                    cached_candidates.append((last_used, norm))
            cached_candidates.sort(key=lambda x: (x[0], x[1]))
            for _ts, norm in cached_candidates:
                _add(norm, allow_existing_pool=True)
                if len(pool) >= target_n:
                    self._rr_pool = list(pool)
                    return pool

        # 4. Fill remaining slots with active zero-product accounts that have a password
        for em, rec in sorted((self.account_store.accounts or {}).items()):
            norm = normalize_email(em)
            if not norm or norm in seen or norm in self._failed_accounts:
                continue
            if str((rec or {}).get("status") or "active").strip().lower() != "active":
                continue
            if not self._is_zero_product_account(norm):
                continue
            if self._resolve_password(norm):
                _add(norm)
                if len(pool) >= target_n:
                    self._rr_pool = list(pool)
                    return pool
        self._rr_pool = list(pool)
        return pool

    def _next_round_robin_account(self, pool_size: int) -> str:
        pool = self._build_account_pool(pool_size)
        if not pool:
            return ""
        chosen = pool[self._rr_account_idx % len(pool)]
        self._rr_account_idx += 1
        return chosen

    def _pick_reusable_account(self, preferred_account: str = "") -> str:
        pref = normalize_email(preferred_account)
        if pref:
            return pref
        for cached_em in self._token_cache.keys():
            if cached_em and cached_em not in self._failed_accounts:
                return cached_em
        # Prefer an active account that already has a cached JWT or aticket on disk (zero browser opens)
        if self.session_cache is not None:
            for em, rec in sorted((self.account_store.accounts or {}).items()):
                norm = normalize_email(em)
                if not norm or norm in self._failed_accounts:
                    continue
                if str((rec or {}).get("status") or "active").strip().lower() != "active":
                    continue
                srec = self.session_cache.get(norm) or {}
                if (srec.get("token") and srec.get("cusid")) or len(str(srec.get("aticket") or "")) >= 16:
                    return norm
        for em, rec in sorted((self.account_store.accounts or {}).items()):
            norm = normalize_email(em)
            if not norm or norm in self._failed_accounts:
                continue
            status = str((rec or {}).get("status") or "active").strip().lower()
            if status != "active":
                continue
            if self._resolve_password(norm):
                return norm
        return ""

    def _exchange_ticket_for_member_token(
        self,
        norm: str,
        ticket: str,
        *,
        existing_cusid: str = "",
        cookies=None,
        browser_cusid: str = "",
        source_label: str = "",
    ) -> Tuple[str, str, str]:
        """Use an aticket to resolve AOCC CusId + exchange /Member/Token. Returns (token, cusid, err)."""
        ck_cusid = extract_cusid_from_cookies(cookies or [])
        aocc_cusid = ""
        li_cusid = ""
        info_debug = ""
        get_ud_fn = getattr(self.api, "get_user_data_by_ticket", None)
        if not existing_cusid and callable(get_ud_fn):
            try:
                ud_res = get_ud_fn(ticket=ticket, proxy_url=self._current_proxy_url())
                ud_json = ud_res.get("json") if isinstance(ud_res, dict) else None
                aocc_cusid = extract_cusid_from_login_info(ud_json) if isinstance(ud_json, dict) else ""
                if not aocc_cusid and isinstance(ud_res, dict):
                    info_debug = f"aocc_http={ud_res.get('http')} aocc={str(ud_json)[:160]}"
            except Exception as exc:
                info_debug = f"aocc_err={exc}"
        if not existing_cusid and not aocc_cusid and not browser_cusid and not ck_cusid and self.products_api is not None:
            try:
                info = self.products_api.get_login_info(ticket)
                li_cusid = extract_cusid_from_login_info(info)
            except Exception as exc:
                if not info_debug:
                    info_debug = f"li_err={exc}"
        cusid = existing_cusid or aocc_cusid or browser_cusid or ck_cusid or li_cusid

        last_err = "MEMBER_TOKEN_ERR"
        for _tok_try in range(2):
            res = self.api.exchange_member_token(ticket=ticket, proxy_url=self._current_proxy_url())
            http_code = int(res.get("http") or 0)
            if http_code == 429:
                self.logger.log("[API-REDEEM] /Member/Token bi HTTP 429 -> xoay proxy & thu lai...")
                self._rotate_proxy(f"rate_limit_429:{norm}")
                if self.sleep_fn:
                    self.sleep_fn(2.0)
                continue
            tok = _extract_member_token(res.get("json"))
            if tok:
                jwt_cusid = extract_cusid_from_jwt(tok)
                tok_exp = _extract_jwt_exp(tok)
                tok_parts = tok.split(".")
                jwt_meta = ""
                if len(tok_parts) >= 2:
                    try:
                        import base64 as _b64
                        import json as _json

                        seg = tok_parts[1] + "=" * (-len(tok_parts[1]) % 4)
                        jp = _json.loads(_b64.urlsafe_b64decode(seg).decode("utf-8", errors="replace"))
                        if isinstance(jp, dict):
                            jwt_meta = " iss=%s aud=%s rv=%s" % (
                                jp.get("iss", "-"),
                                jp.get("aud", "-"),
                                jp.get("rv", "-"),
                            )
                    except Exception:
                        pass
                if not cusid and jwt_cusid:
                    cusid = jwt_cusid
                self._token_cache[norm] = (tok, cusid)
                if self.session_cache is not None:
                    self.session_cache.save_session(
                        norm,
                        aticket=ticket,
                        token=tok,
                        cusid=cusid,
                        token_exp=tok_exp,
                    )
                extra = f" ({info_debug})" if info_debug else ""
                src = f" [{source_label}]" if source_label else ""
                self.logger.log(
                    "[API-REDEEM] Doi /Member/Token OK%s cho '%s' (cusid=%s aocc=%s br=%s ck=%s li=%s sub=%s%s)%s."
                    % (src, norm, cusid or "-", aocc_cusid or existing_cusid or "-", browser_cusid or "-", ck_cusid or "-", li_cusid or "-", jwt_cusid or "-", jwt_meta, extra)
                )
                return tok, cusid, ""
            last_err = f"MEMBER_TOKEN_ERR(http={http_code}, body={str(res.get('json') or res.get('raw') or '')[:160]})"
            return "", "", last_err
        return "", "", last_err

    def _acquire_member_token(
        self,
        email_addr: str,
        *,
        retries: int = 2,
        force_refresh: bool = False,
    ) -> Tuple[str, str, str]:
        """Get (token, cusid, err) using 3-tier cache: RAM -> disk JWT/aticket -> Camoufox login."""
        norm = normalize_email(email_addr)
        if force_refresh:
            self._token_cache.pop(norm, None)
            self._failed_accounts.discard(norm)
            if self.session_cache is not None:
                self.session_cache.invalidate(norm)

        # Tier 1a: in-memory cache
        if norm in self._token_cache:
            tok, cid = self._token_cache[norm]
            return tok, cid, ""
        if norm in self._failed_accounts:
            return "", "", "account_skipped_in_session"

        # Tier 1b & Tier 2: persistent disk session cache (0 browser opens, 0 OTPs)
        if self.session_cache is not None and not force_refresh:
            srec = self.session_cache.get(norm) or {}
            c_tok = str(srec.get("token") or "").strip()
            c_cid = str(srec.get("cusid") or "").strip()
            c_exp = float(srec.get("token_exp") or _extract_jwt_exp(c_tok) or 0.0)
            if c_tok and c_cid and c_exp > (time.time() + 60.0):
                self._token_cache[norm] = (c_tok, c_cid)
                rem_min = max(0, int((c_exp - time.time()) / 60.0))
                self.logger.log(
                    "[API-REDEEM] Dung lai JWT cache cho '%s' (cusid=%s, con ~%d phut, khong can mo Camoufox)."
                    % (norm, c_cid, rem_min)
                )
                return c_tok, c_cid, ""

            c_ticket = str(srec.get("aticket") or "").strip()
            if len(c_ticket) >= 16:
                self.logger.log("[API-REDEEM] JWT het han -> thu doi /Member/Token bang aticket cache cho '%s'..." % norm)
                tok, cid, err = self._exchange_ticket_for_member_token(
                    norm,
                    c_ticket,
                    existing_cusid=c_cid,
                    source_label="aticket_cache",
                )
                if tok:
                    return tok, cid, ""
                self.logger.log("[API-REDEEM] aticket cache cua '%s' het han (%s) -> dang nhap lai bang Camoufox." % (norm, err))
                self.session_cache.invalidate(norm)

        # Tier 3: Camoufox web login + Gmail IMAP OTP
        pw = self._resolve_password(norm)
        if not pw:
            self._failed_accounts.add(norm)
            return "", "", "missing_password"

        last_err = "unknown"
        for attempt in range(max(1, int(retries))):
            relay_url = self._current_proxy_url()
            geo_country = (
                self.proxy_controller.current_country
                if (self.proxy_controller is not None and self.proxy_controller.active)
                else ""
            )
            browser = self.browser_factory(relay_url, geo_country)
            ticket = ""
            cookies = []
            browser_cusid = ""
            try:
                self.logger.log("[API-REDEEM] Dang nhap Camoufox lay cookie aticket cho '%s' (lan %d/%d)..." % (
                    norm, attempt + 1, max(1, int(retries))))
                ok_b, det_b = browser.login_account(
                    norm,
                    pw,
                    login_url=self.login_url,
                    otp_client=self.otp_client,
                    otp_timeout_sec=self.otp_timeout_sec,
                    otp_poll_interval=self.otp_poll_interval_sec,
                )
                if not ok_b:
                    last_err = det_b or "camoufox_login_failed"
                    if "ACCOUNT_UNVERIFIED" in last_err:
                        if hasattr(self.account_store, "remove"):
                            self.account_store.remove(norm)
                        self._failed_accounts.add(norm)
                        return "", "", last_err
                    self._rotate_proxy(f"login_fail:{norm}")
                    continue
                cookies = browser.export_cookies()
                ticket = _extract_ticket_from_cookies(cookies)
                get_ud_fn = getattr(self.api, "get_user_data_by_ticket", None)
                ext_cusid_fn = getattr(browser, "extract_cusid", None)
                if ticket and not callable(get_ud_fn) and callable(ext_cusid_fn):
                    try:
                        browser_cusid = str(ext_cusid_fn() or "").strip()
                    except Exception:
                        browser_cusid = ""
            finally:
                browser.close()

            if not ticket:
                last_err = "NO_ATICKET_COOKIE"
                self._rotate_proxy(f"login_fail:{norm}")
                continue

            tok, cid, err = self._exchange_ticket_for_member_token(
                norm,
                ticket,
                cookies=cookies,
                browser_cusid=browser_cusid,
            )
            if tok:
                return tok, cid, ""
            last_err = err
            # Camoufox login + aticket already succeeded; a non-429 /Member/Token error
            # (e.g. HTTP 400 payload/ticket rejection) will not be fixed by repeating OTP login.
            self._failed_accounts.add(norm)
            return "", "", last_err

        self._failed_accounts.add(norm)
        return "", "", last_err

    def run_batch(
        self,
        *,
        devices: List[DeviceEntry],
        all_devices: List[DeviceEntry],
        output_path: str,
        report_path: str,
        eligible_subs: Dict[str, str],
        probe_only: bool = False,
        dry_run: bool = False,
        limit: int = 0,
        device_delay: float = 2.0,
        wait_hours: float = 24.0,
        only_wait24: bool = False,
        only_retry: bool = False,
        force_retry: bool = False,
        skip_ineligible: bool = True,
        account: str = "",
        use_owner_account: bool = False,
        account_pool_size: int = 1,
    ) -> int:
        if self.coordinator is not None and self.coordinator.active:
            scope = [normalize_sn(d.sn) for d in (devices or all_devices) if normalize_sn(d.sn)]
            remote = self.coordinator.sync_state(self.state_store.items, only_sns=scope or None)
            if remote:
                self.state_store.items.update(remote)
                self.state_store.save()
            self.account_store.sync_from_state_items(self.state_store.items)

        ok_count = 0
        skip_count = 0
        probed_eligible = 0
        processed = 0
        deferred_devices: List[DeviceEntry] = []

        for pass_num in (1, 2):
            batch_devices = devices if pass_num == 1 else deferred_devices
            if not batch_devices:
                continue
            if pass_num == 2:
                self.logger.log("[API-REDEEM] Thu lai %d thiet bi bi hoan do trung tai khoan voi VM khac..." % len(batch_devices))
            for idx, dev in enumerate(batch_devices, 1):
                if limit and limit > 0 and processed >= limit:
                    break
                sn = normalize_sn(dev.sn)
                sub_tier = resolve_model_sub(dev.model, eligible_subs, cached_sub=self.state_store.get(sn).get("sub") or "")
                if skip_ineligible and eligible_subs and not sub_tier:
                    existing = self.state_store.get(sn)
                    if not existing or (existing.get("status") or "").lower() in ("", DeviceStatus.NEW):
                        if not dry_run:
                            rec_no = self.state_store.record_outcome(
                                sn=sn, model=dev.model, cn=dev.cn, sub="", events=["NO_OFFER"],
                                message="model not in eligible_models.json",
                            )
                            if self.coordinator is not None and self.coordinator.active and rec_no:
                                self.coordinator.publish_device_outcome(sn, rec_no)
                    skip_count += 1
                    continue

                should_run, why = evaluate_device_eligibility(
                    self.state_store.get(sn), dev.cn,
                    only_wait24=only_wait24, only_retry=only_retry, force_retry=force_retry,
                )
                if not should_run:
                    skip_count += 1
                    continue

                state_owner = normalize_email(self.state_store.get(sn).get("account") or "")
                forced_acc = normalize_email(account)
                rr_pool_size = max(1, int(account_pool_size or 1))
                use_rr_pool = (not forced_acc) and (not use_owner_account) and (rr_pool_size > 1)
                if forced_acc:
                    owner = forced_acc
                elif use_owner_account:
                    owner = state_owner
                elif use_rr_pool:
                    # Pre-check that at least one active account exists; actual round-robin pick happens at RedeemState=1
                    pool_check = self._build_account_pool(rr_pool_size)
                    owner = pool_check[0] if pool_check else ""
                else:
                    # Direct single-account mode (no RegProduct required):
                    # reuse already-cached token account first, else device's owner if present,
                    # else first active account from accounts.json.
                    cached_acc = next(
                        (em for em in self._token_cache.keys() if em and em not in self._failed_accounts),
                        "",
                    )
                    if cached_acc:
                        owner = cached_acc
                    elif state_owner and state_owner not in self._failed_accounts and self._resolve_password(state_owner):
                        owner = state_owner
                    else:
                        owner = self._pick_reusable_account()

                if not probe_only and not owner:
                    msg_skip = (
                        "chua co tai khoan so huu trong state (chay --add-products truoc)"
                        if use_owner_account
                        else "khong tim thay tai khoan ASUS hop le trong accounts.json"
                    )
                    self.logger.log("--- [%d/%d] SKIP SN=%s: %s ---" % (
                        idx, len(batch_devices), sn, msg_skip))
                    skip_count += 1
                    continue

                claimed = False
                acc_claimed = False
                if self.coordinator is not None and self.coordinator.active and not dry_run:
                    if not self.coordinator.try_claim_device(sn):
                        skip_count += 1
                        continue
                    claimed = True

                try:
                    if processed > 0 and device_delay > 0 and not dry_run and self.sleep_fn:
                        self.sleep_fn(device_delay)
                    processed += 1

                    # Step 1: ActivityList probe (fast read-only check, retries on 429 or proxy/network error with rotated proxy)
                    probe_res = {}
                    for _p_try in range(3):
                        probe_res = self.api.probe_activity(sn=sn, model=dev.model, proxy_url=self._current_proxy_url())
                        p_http = int(probe_res.get("http") or 0)
                        if p_http == 429 or (p_http == 0 and probe_res.get("network_error")):
                            reason = f"rate_limit_429:{sn}" if p_http == 429 else f"proxy_err:{sn}"
                            self.logger.log("[API-REDEEM] ActivityList loi (%s) cho SN=%s -> xoay proxy..." % (
                                "HTTP 429" if p_http == 429 else probe_res.get("network_error"), sn))
                            self._rotate_proxy(reason)
                            continue
                        break

                    probe_json = probe_res.get("json") if isinstance(probe_res.get("json"), dict) else {}
                    event_key, redeem_state, req_time = _pick_google_ai_event_detail(probe_json)
                    res_code = probe_json.get("Result")
                    self.logger.log("=== [%d/%d] API-PROBE SN=%s MODEL=%s http=%s Result=%s event=%s state=%s ===" % (
                        idx, len(batch_devices), sn, dev.model, probe_res.get("http"), res_code, event_key or "-", redeem_state))

                    if probe_only:
                        if event_key and redeem_state == 1:
                            probed_eligible += 1
                        continue

                    if int(probe_res.get("http") or 0) != 200 or not probe_json:
                        continue

                    if not event_key or res_code in (11, 23):
                        if not dry_run:
                            rec_no = self.state_store.record_outcome(
                                sn=sn, model=dev.model, cn=dev.cn, sub=sub_tier, events=["NO_OFFER"],
                                message=f"ActivityList Result={res_code}", account=owner,
                            )
                            if self.coordinator is not None and self.coordinator.active and rec_no:
                                self.coordinator.publish_device_outcome(sn, rec_no)
                        continue

                    if redeem_state != 1:
                        req_part = f" RequestTime={req_time}" if req_time else ""
                        self.logger.log("[API-REDEEM] SN=%s khong the doi (RedeemState=%d%s, chi doi khi state=1)." % (
                            sn, redeem_state, req_part))
                        if redeem_state in (2, 3, 4) and not dry_run:
                            existing_st = (self.state_store.get(sn).get("status") or "").lower()
                            if existing_st != DeviceStatus.REDEEMED:
                                eff_sub_no = (
                                    "pro" if event_key == EVENT_PRO
                                    else ("plus" if event_key == EVENT_PLUS else sub_tier)
                                )
                                rec_done = self.state_store.record_outcome(
                                    sn=sn,
                                    model=dev.model,
                                    cn=dev.cn,
                                    sub=eff_sub_no,
                                    events=["NO_OFFER"],
                                    message=f"ActivityList RedeemState={redeem_state}{req_part}",
                                    account=owner,
                                )
                                if self.coordinator is not None and self.coordinator.active and rec_done:
                                    self.coordinator.publish_device_outcome(sn, rec_done)
                        continue

                    if dry_run:
                        self.logger.log("[DRY-RUN] Would redeem SN=%s event=%s acc=%s" % (sn, event_key, owner))
                        continue

                    # Step 2: Obtain / reuse Member/Token, failing over to another pool account if unverified/login fails
                    can_failover = (not forced_acc) and (not use_owner_account) and (use_rr_pool or not state_owner)
                    max_acc_tries = 5 if can_failover else 1
                    token, cusid, tok_err = "", "", ""
                    used_cached_token = False
                    deferred_by_vm_lock = False
                    tried_owners = set()
                    for _acc_try in range(max_acc_tries):
                        if _acc_try == 0:
                            if use_rr_pool:
                                rr_owner = self._next_round_robin_account(rr_pool_size)
                                if rr_owner:
                                    owner = rr_owner
                                    self.logger.log(
                                        "[API-REDEEM] Round-robin account -> '%s' (pool=%d) cho SN=%s."
                                        % (owner, rr_pool_size, sn)
                                    )
                        else:
                            next_acc = (
                                self._next_round_robin_account(rr_pool_size)
                                if use_rr_pool
                                else self._pick_reusable_account()
                            )
                            if not next_acc or next_acc in tried_owners:
                                break
                            owner = next_acc
                            self.logger.log(
                                "[API-REDEEM] Thu doi sang tai khoan khac '%s' cho SN=%s..."
                                % (owner, sn)
                            )
                        tried_owners.add(owner)

                        # Lock owner account across VMs only when Camoufox login / IMAP OTP is needed
                        used_cached_token = self._has_usable_cached_session(owner)
                        if self.coordinator is not None and self.coordinator.active and not used_cached_token:
                            claim_acc_fn = getattr(self.coordinator, "try_claim_account", None)
                            if callable(claim_acc_fn):
                                if not claim_acc_fn(owner):
                                    if use_rr_pool and _acc_try + 1 < max_acc_tries:
                                        pool_now = self._build_account_pool(rr_pool_size)
                                        if any(acc not in tried_owners for acc in pool_now):
                                            continue
                                    if pass_num == 1:
                                        self.logger.log(
                                            "[API-REDEEM] Tai khoan '%s' dang duoc VM khac xu ly -> tam hoan SN=%s sang cuoi luot."
                                            % (owner, sn)
                                        )
                                        deferred_devices.append(dev)
                                    else:
                                        self.logger.log(
                                            "[API-REDEEM] Tai khoan '%s' van dang ban o VM khac -> bo qua SN=%s trong phien nay."
                                            % (owner, sn)
                                        )
                                    deferred_by_vm_lock = True
                                    break
                                acc_claimed = True

                        token, cusid, tok_err = self._acquire_member_token(owner)
                        if token:
                            break
                        self.logger.log("[API-REDEEM] Khong lay duoc Member/Token cho '%s' (%s)." % (owner, tok_err))
                        if acc_claimed and self.coordinator is not None:
                            rel_acc_fn = getattr(self.coordinator, "release_account", None)
                            if callable(rel_acc_fn):
                                rel_acc_fn(owner)
                            acc_claimed = False

                    if deferred_by_vm_lock:
                        processed -= 1
                        skip_count += 1
                        continue
                    if not token:
                        self.logger.log("[API-REDEEM] Het tai khoan kha dung -> bo qua SN=%s." % sn)
                        continue

                    # Step 3: Submit Redemption/Event/Redeem (rotate on HTTP 429 up to 3 IPs, auto-refresh once on HTTP 401)
                    eff_sub = "pro" if event_key == EVENT_PRO else "plus"
                    redeem_res = {}
                    refreshed_on_401 = False
                    for _r_try in range(4):
                        redeem_res = self.api.redeem_event(
                            sn=sn,
                            model=dev.model,
                            cn=dev.cn,
                            event_key=event_key,
                            token=token,
                            cusid=cusid,
                            email=owner,
                            proxy_url=self._current_proxy_url(),
                        )
                        r_http = int(redeem_res.get("http") or 0)
                        if (r_http == 429 or (r_http == 0 and redeem_res.get("network_error"))) and _r_try < 3:
                            if self.proxy_controller is not None and self.proxy_controller.active:
                                try:
                                    self.proxy_controller.report_result(
                                        success=False,
                                        status_code=(429 if r_http == 429 else 502),
                                        rate_limited=(r_http == 429),
                                    )
                                except Exception:
                                    pass
                            self._rotate_proxy(f"rate_limit_429:{sn}" if r_http == 429 else f"proxy_err:{sn}")
                            if self.sleep_fn:
                                self.sleep_fn(1.5)
                            continue
                        if r_http == 401 and used_cached_token and not refreshed_on_401:
                            refreshed_on_401 = True
                            self.logger.log("[API-REDEEM] Token cache bi HTTP 401 cho '%s' -> xoa cache & dang nhap lai..." % owner)
                            token, cusid, tok_err = self._acquire_member_token(owner, force_refresh=True)
                            if not token:
                                break
                            continue
                        break

                    if self.session_cache is not None and hasattr(self.session_cache, "mark_used"):
                        self.session_cache.mark_used(owner)

                    r_json = redeem_res.get("json")
                    link = _find_offer_url(r_json) or _find_offer_url(redeem_res.get("raw") or "")
                    redeem_code = ""
                    r_code = None
                    if isinstance(r_json, dict):
                        r_code = r_json.get("Result")
                        redeem_code = str(r_json.get("RedeemCode") or "").strip()
                    raw_summary = str(r_json or redeem_res.get("raw") or "")[:240]
                    self.logger.log("[API-REDEEM] SN=%s cn=%s http=%s link=%s code=%s resp=%s" % (
                        sn, dev.cn or "-", redeem_res.get("http"), link or "-", redeem_code or "-", raw_summary))

                    events_out = []
                    if link:
                        self.offer_output.append_link(output_path, eff_sub, link)
                        events_out.append("REDEEMED")
                        ok_count += 1
                    elif r_code == 1 and redeem_code:
                        self.offer_output.append_link(output_path, eff_sub, redeem_code)
                        events_out.append("REDEEMED")
                        ok_count += 1
                    else:
                        low_resp = raw_summary.lower()
                        r_state = int(r_json.get("RedeemState") or 0) if isinstance(r_json, dict) else 0
                        if r_code == 2 and r_state in (2, 3, 4):
                            events_out.append("NO_OFFER")
                        elif r_code == 2 or ("24" in low_resp and ("hour" in low_resp or "小時" in low_resp or "小时" in low_resp)):
                            events_out.append("WAIT_24H")
                        elif r_code == 21:
                            events_out.append("INVALID_SN")
                        elif r_code == 25 or "check" in low_resp or "invalid" in low_resp or "不正確" in low_resp:
                            events_out.append("INVALID_CN")
                        elif r_code in (22, 24):
                            events_out.append("NO_OFFER")
                        else:
                            events_out.append("TRANSIENT_ERR")

                    rec_out = self.state_store.record_outcome(
                        sn=sn,
                        model=dev.model,
                        cn=dev.cn,
                        sub=eff_sub,
                        events=events_out,
                        link=link,
                        wait_hours=wait_hours,
                        message=raw_summary,
                        account=owner,
                    )
                    if self.coordinator is not None and self.coordinator.active and rec_out:
                        self.coordinator.publish_device_outcome(sn, rec_out)
                    if report_path:
                        self.report_output.write_report(
                            report_path, self.state_store.items, devices=all_devices, eligible_subs=eligible_subs
                        )
                finally:
                    if acc_claimed and self.coordinator is not None:
                        rel_acc_fn = getattr(self.coordinator, "release_account", None)
                        if callable(rel_acc_fn):
                            rel_acc_fn(owner)
                    if claimed and self.coordinator is not None:
                        self.coordinator.release_device(sn)

        if probe_only:
            self.logger.log("[API-PROBE DONE] probed=%d eligible=%d skipped=%d" % (processed, probed_eligible, skip_count))
            return 0
        self.logger.log("[API-REDEEM DONE] claimed=%d processed=%d skipped=%d" % (ok_count, processed, skip_count))
        return 0 if ok_count > 0 else 1
