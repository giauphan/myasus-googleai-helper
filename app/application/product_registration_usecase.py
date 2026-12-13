# -*- coding: utf-8 -*-
"""Batch product registration use case (registers serial numbers to pool accounts)."""

import time
from typing import Callable, Optional

from app.application.ports import (
    AccountStorePort,
    CoordinationPort,
    OtpProviderPort,
    ProductRegistrationBrowserPort,
    StateStorePort,
    UserPromptPort,
)
from app.domain.models import DEFAULT_MAX_DEVICES, DeviceStatus
from app.domain.policies import (
    can_account_accept_device,
    normalize_email,
    normalize_sn,
    resolve_model_sub,
)


def add_products_batch(
    *,
    devices,
    state_store: StateStorePort,
    account_store: AccountStorePort,
    browser: ProductRegistrationBrowserPort,
    product_reg_url: str,
    eligible_subs: dict = None,
    otp_client: Optional[OtpProviderPort] = None,
    otp_timeout_sec: float = 120.0,
    otp_poll_interval: float = 3.0,
    default_password: str = "",
    max_devices: int = DEFAULT_MAX_DEVICES,
    limit: int = 0,
    coordinator: Optional[CoordinationPort] = None,
    on_account_rotate: Optional[Callable[[str], None]] = None,
    prompter: Optional[UserPromptPort] = None,
) -> int:
    """Register unregistered SNs from devices.txt to available accounts via browser, syncing state + Redis."""
    def _say(msg: str) -> None:
        if prompter is not None:
            prompter.print_line(msg)
        else:
            print(msg, flush=True)

    subs_map = eligible_subs or {}
    merged_devices = list(devices or [])
    local_count = len(merged_devices)
    redis_added = 0
    if coordinator is not None and coordinator.active:
        if merged_devices:
            coordinator.push_devices(merged_devices)
        seen_sns = {normalize_sn(d.sn) for d in merged_devices if normalize_sn(d.sn)}
        for rd in coordinator.pull_devices():
            rsn = normalize_sn(rd.sn)
            if rsn and rsn not in seen_sns:
                seen_sns.add(rsn)
                merged_devices.append(rd)
                redis_added += 1
        remote_state = coordinator.sync_state(state_store.items)
        if remote_state:
            state_store.items.update(remote_state)
            state_store.save()
        account_store.sync_from_state_items(state_store.items)

    skip_statuses = {
        DeviceStatus.REGISTERED,
        DeviceStatus.REDEEMED,
        DeviceStatus.OTHER_ACCOUNT,
        DeviceStatus.WAIT_24H,
        DeviceStatus.INVALID_CN,
        DeviceStatus.NO_OFFER,
    }
    queue = []
    for dev in merged_devices:
        sn = normalize_sn(dev.sn)
        if not sn:
            continue
        rec = state_store.get(sn)
        st = (rec.get("status") or "").strip().lower()
        if state_store.is_registered(sn) or st in skip_statuses:
            continue
        queue.append(dev)

    if limit and limit > 0:
        queue = queue[:limit]

    if not queue:
        _say(f"[ADD-PRODUCTS] Khong con SN nao chua dang ky (total={len(merged_devices)}, local={local_count}, redis_added={redis_added}).")
        return 0

    _say(
        f"[ADD-PRODUCTS] Total={len(merged_devices)} (local={local_count}, redis_added={redis_added}) -> "
        f"bat dau dang ky {len(queue)} SN chua dang ky (max {max_devices} may/tai khoan) -> {product_reg_url}"
    )
    registered_cnt = 0
    other_cnt = 0
    failed_cnt = 0
    cur_acc_email = ""
    login_attempts = 0
    bad_accounts = set()
    auth_fail_counts = {}

    for idx, dev in enumerate(queue, 1):
        sn = normalize_sn(dev.sn)
        sub_tier = resolve_model_sub(dev.model, subs_map) or ""
        claimed = False
        if coordinator is not None and coordinator.active:
            if not coordinator.try_claim_device(sn):
                _say(f"[{idx}/{len(queue)}] SKIP {sn}: dang duoc worker khac xu ly tren Redis.")
                continue
            claimed = True

        try:
            need_switch = not cur_acc_email or not can_account_accept_device(
                account_store.accounts,
                cur_acc_email,
                sn,
                state_items=state_store.items,
                max_devices=max_devices,
                default_max_devices=account_store.default_max_devices,
            )
            if need_switch:
                logged_in = False
                while True:
                    cand = account_store.next_available_account(
                        sn,
                        state_items=state_store.items,
                        max_devices=max_devices,
                        exclude=list(bad_accounts),
                    )
                    if not cand:
                        _say("[ADD-PRODUCTS] Het tai khoan trong slot trong accounts.json! Hay chay --create-account --camoufox truoc.")
                        return 0 if registered_cnt > 0 else 1
                    c_email = normalize_email(cand["email"])
                    c_pw = (cand.get("password") or default_password or "").strip()
                    if not c_pw:
                        _say(f"[WARN] Tai khoan {c_email} khong co mat khau -> bo qua.")
                        bad_accounts.add(c_email)
                        continue
                    if (cur_acc_email or login_attempts > 0) and callable(on_account_rotate):
                        try:
                            on_account_rotate(f"add_products:{c_email}")
                        except Exception:
                            pass
                    login_attempts += 1
                    _say(f"\n[ADD-PRODUCTS] Dang nhap tai khoan {c_email}...")
                    ok_login, login_det = browser.login_account(
                        c_email,
                        c_pw,
                        login_url=product_reg_url,
                        otp_client=otp_client,
                        otp_timeout_sec=otp_timeout_sec,
                        otp_poll_interval=otp_poll_interval,
                    )
                    det_str = str(login_det or "")
                    is_rate_limit = ("RATE_LIMIT_WAIT_60S" in det_str) or ("RATE_LIMIT_429" in det_str)
                    is_retryable_login_err = (
                        not ok_login
                        and (
                            det_str.startswith("PAGE_ERROR_")
                            or is_rate_limit
                            or "OTP_EXPIRED" in det_str
                            or (det_str.startswith("LOGIN_TIMEOUT") and callable(on_account_rotate))
                        )
                    )
                    if is_retryable_login_err:
                        rotated = False
                        if callable(on_account_rotate):
                            rot_reason = (
                                f"proxy_err:{c_email}"
                                if "PAGE_ERROR_PROXY_FAILED" in det_str
                                else (
                                    f"rate_limit_429:{c_email}"
                                    if "RATE_LIMIT_429" in det_str
                                    else (
                                        f"rate_limit_60s:{c_email}"
                                        if "RATE_LIMIT_WAIT_60S" in det_str
                                        else (
                                            f"login_net_err:{c_email}"
                                            if det_str.startswith("PAGE_ERROR_")
                                            else f"login_fail:{c_email}"
                                        )
                                    )
                                )
                            )
                            try:
                                rotated = bool(on_account_rotate(rot_reason))
                            except Exception:
                                rotated = False
                        if is_rate_limit and not rotated:
                            _say(f"[RATE-LIMIT] ASUS rate-limit ({det_str}) khi dang nhap {c_email} (khong co IP proxy moi) -> tam nghi 65s & thu lai...")
                            time.sleep(65.0)
                        else:
                            _say(
                                f"[WARN] Loi dang nhap {c_email} ({det_str}) -> "
                                f"{'da xoay proxy IP moi & ' if rotated else ''}thu lai 1 lan sau 3s..."
                            )
                            time.sleep(3.0)
                        ok_login, login_det = browser.login_account(
                            c_email,
                            c_pw,
                            login_url=product_reg_url,
                            otp_client=otp_client,
                            otp_timeout_sec=otp_timeout_sec,
                            otp_poll_interval=otp_poll_interval,
                        )
                    if ok_login:
                        cur_acc_email = c_email
                        logged_in = True
                        break
                    if "ACCOUNT_UNVERIFIED" in str(login_det or ""):
                        if hasattr(account_store, "remove"):
                            account_store.remove(c_email)
                        _say(f"[REMOVE] Tai khoan {c_email} chua xac minh (ACCOUNT_UNVERIFIED) -> da XOA khoi accounts.json & chuyen tai khoan ke tiep.")
                        bad_accounts.add(c_email)
                        continue
                    if callable(on_account_rotate):
                        try:
                            on_account_rotate(f"login_fail:{c_email}")
                        except Exception:
                            pass
                    _say(f"[WARN] Dang nhap {c_email} that bai ({login_det}) -> thu tai khoan ke tiep.")
                    bad_accounts.add(c_email)
                if not logged_in:
                    break

            _say(f"[{idx}/{len(queue)}] Dang ky SN={sn} MODEL={dev.model} CN={dev.cn} -> {cur_acc_email} ...")
            outcome, detail = browser.register_product(sn, cn=dev.cn, product_reg_url=product_reg_url)
            if outcome == "AUTH_REQUIRED":
                auth_fail_counts[cur_acc_email] = auth_fail_counts.get(cur_acc_email, 0) + 1
                if auth_fail_counts[cur_acc_email] >= 2:
                    _say(f"[WARN] Tai khoan {cur_acc_email} bi AUTH_REQUIRED lien tiep -> bo qua tai khoan nay.")
                    bad_accounts.add(cur_acc_email)
                else:
                    _say(f"[WARN] Phien dang nhap het han khi dang ky {sn} -> se dang nhap lai o luot tiep.")
                cur_acc_email = ""
                failed_cnt += 1
                continue

            if outcome == "REGISTERED_NEW":
                rec_out = state_store.record_outcome(
                    sn=sn,
                    model=dev.model,
                    cn=dev.cn,
                    sub=sub_tier,
                    events=["REGISTERED_NEW"],
                    message=detail,
                    account=cur_acc_email,
                )
                account_store.bind_device(cur_acc_email, sn)
                if coordinator is not None and coordinator.active and rec_out:
                    coordinator.publish_device_outcome(sn, rec_out)
                registered_cnt += 1
                _say(f"[OK] Da dang ky {sn} vao {cur_acc_email} ({detail}).")
            elif outcome == "OTHER_ACCOUNT":
                rec_out = state_store.record_outcome(
                    sn=sn,
                    model=dev.model,
                    cn=dev.cn,
                    sub=sub_tier,
                    events=["OTHER_ACCOUNT"],
                    message=detail,
                )
                if coordinator is not None and coordinator.active and rec_out:
                    coordinator.publish_device_outcome(sn, rec_out)
                other_cnt += 1
                _say(f"[SKIP] {sn} da thuoc tai khoan khac ({detail}).")
            elif outcome == "INVALID_CN":
                rec_out = state_store.record_outcome(
                    sn=sn,
                    model=dev.model,
                    cn=dev.cn,
                    sub=sub_tier,
                    events=["INVALID_CN"],
                    message=detail,
                )
                if coordinator is not None and coordinator.active and rec_out:
                    coordinator.publish_device_outcome(sn, rec_out)
                failed_cnt += 1
                _say(f"[ERR] {sn} khong hop le ({detail}).")
            else:
                if str(detail or "").startswith("PAGE_ERROR_") and callable(on_account_rotate):
                    rot_reason = f"proxy_err:{cur_acc_email}" if "PROXY" in str(detail or "") else f"login_net_err:{cur_acc_email}"
                    try:
                        on_account_rotate(rot_reason)
                    except Exception:
                        pass
                    cur_acc_email = ""
                failed_cnt += 1
                _say(f"[WARN] Dang ky {sn} loi ({detail}).")
        finally:
            if claimed and coordinator is not None:
                coordinator.release_device(sn)

    _say(f"\n[ADD-PRODUCTS DONE] registered={registered_cnt}, other_account={other_cnt}, failed={failed_cnt}")
    return 0 if (registered_cnt > 0 or failed_cnt == 0) else 1
