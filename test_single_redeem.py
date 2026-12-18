# -*- coding: utf-8 -*-
"""Standalone single-SN direct API redeem script (skips ProductApi/RegProduct; syncs state/offer to local + Redis).

Usage example:
  python .\\test_single_redeem.py --sn YOUR_SN --model GA403UI --cn ABCD --tw --proxy-guard --proxy-pool static_ip --proxy-country US
"""

import argparse
import json
import os
import sys
import time
from typing import Tuple

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

from app.application.api_redeem_usecase import (
    EVENT_PLUS,
    EVENT_PRO,
    _extract_jwt_exp,
    _extract_member_token,
    _find_offer_url,
    _pick_google_ai_event_detail,
)
from app.domain.models import DeviceEntry, DeviceStatus
from app.domain.policies import count_account_devices, extract_cusid_from_login_info, normalize_email, normalize_sn
from app.infrastructure.camoufox_signup import DEFAULT_ASUS_PRODUCT_REG_URL, TW_ASUS_PRODUCT_REG_URL
from app.infrastructure.gmail_imap import GmailImapOtpProvider
from app.infrastructure.myasus_api_client import MyAsusRedeemApiClient
from app.infrastructure.storage import (
    CsvAndXlsxOfferStore,
    FileLogger,
    JsonAccountStore,
    JsonDeviceStateStore,
    JsonSessionCacheStore,
    load_dotenv,
    load_otp_config,
    resolve_config_path,
)
from app.presentation.cli_bootstrap import (
    add_proxy_cli_arguments,
    build_camoufox_driver,
    build_proxy_controller_from_args,
    build_redis_coordinator_from_args,
)


def _extract_aticket(cookies) -> str:
    for c in cookies or []:
        if not isinstance(c, dict):
            continue
        name = str(c.get("name") or "").strip().lower()
        val = str(c.get("value") or "").strip()
        if name == "aticket" and len(val) >= 16:
            return val
    return ""


def _build_account_candidates(
    acc_store: JsonAccountStore,
    email_arg: str,
    pw_arg: str,
    default_pw: str,
    session_cache=None,
    pool_size: int = 10,
    state_items=None,
):
    """Build ordered (email, password) candidates: cached verified accounts first (LRU), then zero-device accounts."""
    target = normalize_email(email_arg)
    if target:
        rec = acc_store.accounts.get(target) or {}
        pw = (pw_arg or rec.get("password") or default_pw or "").strip()
        return [(target, pw)] if pw else []

    target_n = max(1, int(pool_size or 1))
    cached_ranked = []
    uncached_zero = []
    seen = set()

    for em, rec in sorted(acc_store.accounts.items()):
        norm = normalize_email(em)
        if not norm or norm in seen:
            continue
        if (rec.get("status") or "active").lower() != "active":
            continue
        pw = (pw_arg or rec.get("password") or default_pw or "").strip()
        if not pw:
            continue
        seen.add(norm)
        srec = session_cache.get(norm) if session_cache is not None else None
        srec = srec or {}
        has_cache = bool((srec.get("token") and srec.get("cusid")) or len(str(srec.get("aticket") or "")) >= 16)
        if has_cache:
            last_used = float(srec.get("last_used_ts") or srec.get("updated_ts") or 0.0)
            cached_ranked.append((last_used, norm, pw))
        elif count_account_devices(acc_store.accounts, norm, state_items=state_items) == 0:
            uncached_zero.append((norm, pw))

    cached_ranked.sort(key=lambda x: (x[0], x[1]))
    candidates = [(em, pw) for _ts, em, pw in cached_ranked[:target_n]]
    if len(candidates) < target_n:
        candidates.extend(uncached_zero[: target_n - len(candidates)])
    # Keep remaining cached/uncached accounts as failover tail if top pool fails
    tail = [(em, pw) for _ts, em, pw in cached_ranked[target_n:]] + uncached_zero[max(0, target_n - len(cached_ranked[:target_n])):]
    return candidates + tail


def _pick_account(
    acc_store: JsonAccountStore,
    email_arg: str,
    pw_arg: str,
    default_pw: str,
    session_cache=None,
    pool_size: int = 10,
    state_items=None,
) -> Tuple[str, str]:
    cands = _build_account_candidates(
        acc_store,
        email_arg,
        pw_arg,
        default_pw,
        session_cache=session_cache,
        pool_size=pool_size,
        state_items=state_items,
    )
    return cands[0] if cands else ("", "")


def main(argv=None) -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    load_dotenv(os.path.join(HERE, "config", ".env"))
    load_dotenv(os.path.join(HERE, ".env"))

    ap = argparse.ArgumentParser(
        description="Redeem truc tiep 1 SN qua /ActivityList -> /Member/Token -> /Redeem (KHONG goi RegProduct, CO luu CSV/state va dong bo Redis)."
    )
    ap.add_argument("--sn", required=True, help="Serial Number can test")
    ap.add_argument("--model", required=True, help="Model may (vd: GA403UI, X1407QA)")
    ap.add_argument("--cn", default="", help="Check Number 4 ky tu (hoac dung --cn-list)")
    ap.add_argument("--cn-list", default="", help="Thu lan luot nhieu CN cach nhau dau phay (vd: 4BDK,4B0K,480K); dung ngay khi trung hoac gap 429")
    ap.add_argument("--cn-delay", type=float, default=3.0, help="Khoang nghi giua cac CN trong --cn-list (mac dinh: 3s)")
    ap.add_argument("--account", default="", help="Email tai khoan ASUS trong accounts.json (bo trong = xoay vong round-robin trong pool)")
    ap.add_argument("--account-pool-size", type=int, default=10, help="So tai khoan cache & xoay vong round-robin (mac dinh: 10)")
    ap.add_argument("--password", default="", help="Mat khau tai khoan ASUS (neu khong co trong accounts.json)")
    ap.add_argument("--event-key", default="", help="Ep EventKey (bo trong = tu lay tu ActivityList)")
    ap.add_argument("--probe-only", action="store_true", help="Chi goi ActivityList, khong login / khong goi Redeem")
    ap.add_argument("--tw", action="store_true", help="Dung trang dang nhap ASUS Taiwan cho Camoufox")
    ap.add_argument("--headless", action="store_true", help="Chay Camoufox an")
    ap.add_argument("--output", default=os.path.join(HERE, "asus-gemini", "asus subscriptuon gemini.csv"), help="File CSV luu link offer")
    ap.add_argument("--state-file", default=os.path.join(HERE, "device_state.json"), help="File cache trang thai (device_state.json)")
    ap.add_argument("--accounts-file", default=resolve_config_path(HERE, "accounts.json"))
    ap.add_argument("--session-cache", default=os.path.join(HERE, "config", "session_cache.json"), help="File cache cookie/JWT phien dang nhap")
    ap.add_argument("--no-session-cache", action="store_true", help="Tat cache cookie/JWT, luon mo Camoufox moi")
    ap.add_argument("--gmail-config", default=resolve_config_path(HERE, "accounts_config.json"))
    ap.add_argument("--kv", default=resolve_config_path(HERE, "kv_extract.json"))
    add_proxy_cli_arguments(ap, include_rotate_per_device=False)
    ap.add_argument("--redis-url", default="", help="Upstash/Redis URL")
    ap.add_argument("--redis-prefix", default="", help="Redis key prefix")
    ap.add_argument("--worker-id", default="", help="Worker ID")
    ap.add_argument("--no-redis", action="store_true", help="Tat dong bo Redis")
    a = ap.parse_args(argv)

    sn = normalize_sn(a.sn)
    model = (a.model or "").strip().upper()
    cn_candidates = []
    for raw_c in ([a.cn] if a.cn else []) + [x for x in (a.cn_list or "").split(",") if x.strip()]:
        c_up = raw_c.strip().upper()
        if c_up and c_up not in cn_candidates:
            cn_candidates.append(c_up)
    if not cn_candidates and not a.probe_only:
        print("[ERR] Can truyen --cn hoac --cn-list.")
        return 2
    cn = cn_candidates[0] if cn_candidates else ""

    if not os.path.exists(a.kv):
        print(f"[ERR] Thieu {a.kv}. Hay chay `python .\\extract_kv.py` truoc.")
        return 2

    logger = FileLogger(os.path.join(HERE, "logs", "test_single_redeem.log"))
    otp_cfg = load_otp_config(a.gmail_config)
    proxy_ctrl = build_proxy_controller_from_args(
        a,
        otp_cfg.proxy,
        base_cfg_dir=HERE,
        force_no_system_proxy=True,
        force_require_proxy=(not getattr(a, "allow_direct", False)),
        logger=logger,
    )
    if proxy_ctrl is not None:
        ok_p, p_det = proxy_ctrl.start_and_verify(check_sso=False)
        if not ok_p:
            if not getattr(a, "allow_direct", False):
                logger.log(
                    f"[ERR] Bat buoc dung proxy (static_ip/auto) nhung khong lay duoc proxy ({p_det}). "
                    "Dung script de tranh chay direct dinh 429 (them --allow-direct neu muon chay direct)."
                )
                return 2
            logger.log(f"[PROXY] Pre-flight check FAILED ({p_det}) -> chay direct.")
            proxy_ctrl = None

    def _current_proxy_url() -> str:
        return proxy_ctrl.local_proxy_url if (proxy_ctrl is not None and proxy_ctrl.active) else ""

    def _rotate_on_429(reason: str) -> bool:
        if proxy_ctrl is None or not proxy_ctrl.active:
            return False
        try:
            proxy_ctrl.report_result(success=False, status_code=429, rate_limited=True)
        except Exception:
            pass
        return bool(proxy_ctrl.rotate(reason=reason, exclude_current=True))

    proxy_url = _current_proxy_url()
    redis_coord = build_redis_coordinator_from_args(a, otp_cfg.redis, logger=logger)
    if redis_coord is not None:
        redis_coord.connect()

    state_store = JsonDeviceStateStore(a.state_file)
    offer_store = CsvAndXlsxOfferStore(logger=logger)
    if redis_coord is not None and redis_coord.active:
        remote = redis_coord.sync_state(state_store.items, only_sns=[sn])
        if remote:
            state_store.items.update(remote)
            state_store.save()

    api = MyAsusRedeemApiClient(kv_path=a.kv)
    browser = None

    def _sync_outcome(*, eff_sub: str, events_out, link_out: str = "", message: str = "", account_out: str = "") -> None:
        rec_out = state_store.record_outcome(
            sn=sn,
            model=model,
            cn=cn,
            sub=eff_sub,
            events=events_out,
            link=link_out,
            message=message,
            account=account_out,
        )
        if redis_coord is not None and redis_coord.active:
            redis_coord.push_devices([DeviceEntry(sn=sn, model=model, cn=cn)])
            if rec_out:
                redis_coord.publish_device_outcome(sn, rec_out)
            logger.log(f"[REDIS] Da dong bo SN={sn} status={rec_out.get('status') if isinstance(rec_out, dict) else '-'} len Redis.")

    try:
        # Step 1: ActivityList probe (rotate proxy up to 3x on HTTP 429)
        logger.log(f"[STEP 1] Probe ActivityList SN={sn} MODEL={model} ...")
        probe_res = {}
        for _p_try in range(3):
            probe_res = api.probe_activity(sn=sn, model=model, proxy_url=_current_proxy_url())
            if int(probe_res.get("http") or 0) == 429 and _p_try < 2:
                logger.log(f"[STEP 1] ActivityList HTTP 429 (lan {_p_try + 1}/3) -> xoay proxy & thu lai...")
                if _rotate_on_429(f"rate_limit_429:{sn}"):
                    time.sleep(1.5)
                    continue
            break
        probe_json = probe_res.get("json") if isinstance(probe_res.get("json"), dict) else {}
        ev_key, redeem_state, req_time = _pick_google_ai_event_detail(probe_json)
        logger.log(
            f"[STEP 1] http={probe_res.get('http')} Result={probe_json.get('Result')} "
            f"event={ev_key or '-'} RedeemState={redeem_state} RequestTime={req_time or '-'}"
        )
        logger.log("[STEP 1] raw=" + json.dumps(probe_json, ensure_ascii=False)[:400])

        if a.probe_only:
            return 0

        if redeem_state in (2, 3, 4) and not a.event_key:
            existing_st = (state_store.get(sn).get("status") or "").lower()
            req_part = f" RequestTime={req_time}" if req_time else ""
            logger.log(f"[STEP 1] SN={sn} khong the doi (RedeemState={redeem_state}{req_part}, chi doi khi state=1) -> dung som.")
            if existing_st != DeviceStatus.REDEEMED:
                eff_sub_no = "pro" if ev_key == EVENT_PRO else ("plus" if ev_key == EVENT_PLUS else "")
                _sync_outcome(
                    eff_sub=eff_sub_no,
                    events_out=["NO_OFFER"],
                    message=f"ActivityList RedeemState={redeem_state}{req_part}",
                )
            return 0

        event_key = (a.event_key or ev_key or "").strip()
        if not event_key:
            logger.log("[ERR] Khong tim thay EventKey Google AI trong ActivityList (co the dung --event-key de ep).")
            return 1

        # Step 2 & 3: 3-tier session cache (JWT -> aticket refresh -> Camoufox login) with account failover
        session_cache = None if a.no_session_cache else JsonSessionCacheStore(a.session_cache)
        acc_store = JsonAccountStore(a.accounts_file)
        acc_store.sync_from_state_items(state_store.items)
        account_candidates = _build_account_candidates(
            acc_store,
            a.account,
            a.password,
            otp_cfg.default_account_password,
            session_cache=session_cache,
            pool_size=a.account_pool_size,
            state_items=state_store.items,
        )
        if not account_candidates:
            logger.log("[ERR] Khong tim thay tai khoan hop le trong accounts.json (hay truyen --account va --password).")
            return 2

        otp_client = None
        if otp_cfg.gmail_user and otp_cfg.gmail_app_password:
            try:
                otp_client = GmailImapOtpProvider.from_config(otp_cfg)
            except Exception:
                otp_client = None
        login_url = TW_ASUS_PRODUCT_REG_URL if a.tw else DEFAULT_ASUS_PRODUCT_REG_URL

        def _obtain_session_for(acc_email: str, acc_pw: str, *, force_refresh: bool = False) -> Tuple[str, str, bool]:
            nonlocal browser
            if force_refresh and session_cache is not None:
                session_cache.invalidate(acc_email)

            cur_px = _current_proxy_url()
            if session_cache is not None and not force_refresh:
                srec = session_cache.get(acc_email) or {}
                c_tok = str(srec.get("token") or "").strip()
                c_cid = str(srec.get("cusid") or "").strip()
                c_exp = float(srec.get("token_exp") or _extract_jwt_exp(c_tok) or 0.0)
                if c_tok and c_cid and c_exp > (time.time() + 60.0):
                    rem_min = max(0, int((c_exp - time.time()) / 60.0))
                    logger.log(
                        f"[STEP 2-3] Dung lai JWT cache cho '{acc_email}' (cusid={c_cid}, con ~{rem_min} phut, 0 browser)."
                    )
                    return c_tok, c_cid, True

                c_ticket = str(srec.get("aticket") or "").strip()
                if len(c_ticket) >= 16:
                    logger.log(f"[STEP 2-3] JWT het han -> thu refresh bang aticket cache cho '{acc_email}' (0 browser)...")
                    cid_r = c_cid
                    if not cid_r:
                        ud_r = api.get_user_data_by_ticket(ticket=c_ticket, proxy_url=cur_px)
                        cid_r = extract_cusid_from_login_info(ud_r.get("json") if isinstance(ud_r, dict) else None)
                    tok_r = api.exchange_member_token(ticket=c_ticket, proxy_url=cur_px)
                    tok_val = _extract_member_token(tok_r.get("json") if isinstance(tok_r, dict) else None)
                    if tok_val and cid_r:
                        session_cache.save_session(
                            acc_email,
                            aticket=c_ticket,
                            token=tok_val,
                            cusid=cid_r,
                            token_exp=_extract_jwt_exp(tok_val),
                        )
                        logger.log(f"[STEP 2-3] Refresh /Member/Token bang aticket cache OK (cusid={cid_r}).")
                        return tok_val, cid_r, True
                    logger.log(f"[STEP 2-3] aticket cache het han -> dang nhap lai bang Camoufox.")
                    session_cache.invalidate(acc_email)

            if not acc_pw:
                logger.log(f"[ERR] Thieu mat khau cho '{acc_email}'.")
                return "", "", False

            logger.log(f"[STEP 2] Camoufox login '{acc_email}' (khong goi RegProduct) ...")
            browser = build_camoufox_driver(
                headless=bool(a.headless),
                proxy_controller=proxy_ctrl,
                logger=logger,
            )
            try:
                ok_b, det_b = browser.login_account(
                    acc_email,
                    acc_pw,
                    login_url=login_url,
                    otp_client=otp_client,
                    otp_timeout_sec=120.0,
                    otp_poll_interval=3.0,
                )
                if not ok_b:
                    logger.log(f"[ERR] Camoufox login that bai cho '{acc_email}': {det_b}")
                    if "ACCOUNT_UNVERIFIED" in str(det_b or ""):
                        acc_store.remove(acc_email)
                    return "", "", False
                cookies = browser.export_cookies()
                aticket = _extract_aticket(cookies)
            finally:
                try:
                    browser.close()
                except Exception:
                    pass
                browser = None

            if not aticket:
                logger.log("[ERR] Dang nhap OK nhung khong lay duoc cookie aticket.")
                return "", "", False

            cur_px = _current_proxy_url()
            ud_res = api.get_user_data_by_ticket(ticket=aticket, proxy_url=cur_px)
            cid_new = extract_cusid_from_login_info(ud_res.get("json") if isinstance(ud_res, dict) else None)
            tok_res = api.exchange_member_token(ticket=aticket, proxy_url=cur_px)
            tok_new = _extract_member_token(tok_res.get("json") if isinstance(tok_res, dict) else None)
            logger.log(
                f"[STEP 3] AOCC cusid={cid_new or '-'} (http={ud_res.get('http') if isinstance(ud_res, dict) else '-'}) | "
                f"Member/Token ok={bool(tok_new)} (http={tok_res.get('http') if isinstance(tok_res, dict) else '-'})"
            )
            if not tok_new or not cid_new:
                logger.log(f"[ERR] Thieu token hoac CusId. ud={ud_res} tok={tok_res}")
                return "", "", False
            if session_cache is not None:
                session_cache.save_session(
                    acc_email,
                    aticket=aticket,
                    token=tok_new,
                    cusid=cid_new,
                    token_exp=_extract_jwt_exp(tok_new),
                )
            return tok_new, cid_new, False

        max_acc_tries = 1 if normalize_email(a.account) else min(5, len(account_candidates))
        email_addr, password = "", ""
        token, cusid, used_cache = "", "", False
        for cand_email, cand_pw in account_candidates[:max_acc_tries]:
            token, cusid, used_cache = _obtain_session_for(cand_email, cand_pw, force_refresh=False)
            if token and cusid:
                email_addr, password = cand_email, cand_pw
                break
        if not token or not cusid:
            return 1

        def _obtain_session(*, force_refresh: bool = False) -> Tuple[str, str, bool]:
            return _obtain_session_for(email_addr, password, force_refresh=force_refresh)

        # Step 4: Direct /Redemption/Event/Redeem (auto-rotate on HTTP 429 up to 3 IPs, auto-refresh once on HTTP 401)
        eff_sub = "pro" if event_key == EVENT_PRO else ("plus" if event_key == EVENT_PLUS else "")
        final_link = ""
        events_out = []
        raw_summary = ""
        used_cn = cn

        for cn_idx, try_cn in enumerate(cn_candidates):
            if cn_idx > 0 and float(a.cn_delay or 0) > 0:
                time.sleep(float(a.cn_delay))
            used_cn = try_cn
            cn = try_cn
            logger.log(f"[STEP 4] Goi /Redemption/Event/Redeem SN={sn} CN={try_cn} ({cn_idx + 1}/{len(cn_candidates)}) EventKey={event_key} Account={email_addr} ...")
            r_res = {}
            refreshed_401 = False
            for _r_try in range(4):
                r_res = api.redeem_event(
                    sn=sn,
                    model=model,
                    cn=try_cn,
                    event_key=event_key,
                    token=token,
                    cusid=cusid,
                    email=email_addr,
                    proxy_url=_current_proxy_url(),
                )
                r_http = int(r_res.get("http") or 0)
                if (r_http == 429 or (r_http == 0 and r_res.get("network_error"))) and _r_try < 3:
                    logger.log(f"[STEP 4] /Redeem bi {'HTTP 429' if r_http == 429 else 'loi mang'} (lan {_r_try + 1}/3) -> xoay proxy & thu lai...")
                    if _rotate_on_429(f"rate_limit_429:{sn}"):
                        time.sleep(1.5)
                        continue
                if r_http == 401 and used_cache and not refreshed_401:
                    refreshed_401 = True
                    logger.log(f"[STEP 4] Token cache bi HTTP 401 -> xoa cache & dang nhap lai '{email_addr}'...")
                    token, cusid, _ = _obtain_session(force_refresh=True)
                    if token and cusid:
                        continue
                break

            if session_cache is not None:
                session_cache.mark_used(email_addr)
            r_json = r_res.get("json")
            link = _find_offer_url(r_json) or _find_offer_url(r_res.get("raw") or "")
            r_code = r_json.get("Result") if isinstance(r_json, dict) else None
            redeem_code = str(r_json.get("RedeemCode") or "").strip() if isinstance(r_json, dict) else ""
            raw_summary = json.dumps(r_json, ensure_ascii=False) if isinstance(r_json, dict) else str(r_res.get("raw") or "")[:300]
            logger.log(f"[STEP 4] CN={try_cn} http={r_res.get('http')} link={link or '-'} code={redeem_code or '-'} resp={raw_summary}")

            events_out = []
            final_link = link
            if link:
                offer_store.append_link(a.output, eff_sub or "plus", link)
                events_out.append("REDEEMED")
                break
            if r_code == 1 and redeem_code:
                offer_store.append_link(a.output, eff_sub or "plus", redeem_code)
                final_link = redeem_code
                events_out.append("REDEEMED")
                break

            low_resp = raw_summary.lower()
            r_state = int(r_json.get("RedeemState") or 0) if isinstance(r_json, dict) else 0
            if int(r_res.get("http") or 0) == 429:
                events_out.append("TRANSIENT_ERR")
                logger.log("[STEP 4] Gap HTTP 429 -> dung thu them CN de tranh bi khoa SN.")
                break
            if r_code == 2 and r_state in (2, 3, 4):
                events_out.append("NO_OFFER")
                break
            if r_code == 2 or ("24" in low_resp and ("hour" in low_resp or "小時" in low_resp or "小时" in low_resp)):
                events_out.append("WAIT_24H")
                break
            if r_code == 21:
                events_out.append("INVALID_SN")
                break
            if r_code == 25 or "check" in low_resp or "invalid" in low_resp or "不正確" in low_resp:
                events_out.append("INVALID_CN")
                continue
            if r_code in (22, 24):
                events_out.append("NO_OFFER")
                break
            events_out.append("TRANSIENT_ERR")
            break

        _sync_outcome(
            eff_sub=eff_sub,
            events_out=events_out,
            link_out=final_link,
            message=raw_summary[:220],
            account_out=email_addr,
        )
        return 0 if final_link else 1
    finally:
        if browser is not None:
            try:
                browser.close()
            except Exception:
                pass
        if redis_coord is not None:
            redis_coord.close()
        if proxy_ctrl is not None:
            proxy_ctrl.stop()


if __name__ == "__main__":
    sys.exit(main() or 0)
