# -*- coding: utf-8 -*-
"""CLI controller and composition root for headless MyASUS API redemption (no MyASUS app needed)."""

import argparse
import os
import re
import sys

from app.application.api_redeem_usecase import ApiRedeemBatchService
from app.domain.models import DEFAULT_MAX_DEVICES, DeviceEntry
from app.domain.policies import normalize_sn, resolve_model_sub
from app.infrastructure.asus_products_api import AsusProductsApiClient
from app.infrastructure.camoufox_signup import DEFAULT_ASUS_PRODUCT_REG_URL, TW_ASUS_PRODUCT_REG_URL
from app.infrastructure.gmail_imap import GmailImapOtpProvider
from app.infrastructure.myasus_api_client import MyAsusRedeemApiClient
from app.infrastructure.storage import (
    CsvAndXlsxOfferStore,
    CsvStatusReportStore,
    FileLogger,
    JsonAccountStore,
    JsonDeviceStateStore,
    JsonSessionCacheStore,
    load_devices,
    load_dotenv,
    load_eligible_subs,
    load_otp_config,
    resolve_config_path,
)
from app.presentation.cli_bootstrap import (
    add_proxy_cli_arguments,
    build_camoufox_driver,
    build_proxy_controller_from_args,
    build_redis_coordinator_from_args,
)


def run_api_redeem_cli(base_dir: str, argv=None) -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    load_dotenv(os.path.join(base_dir, "config", ".env"))
    load_dotenv(os.path.join(base_dir, ".env"))

    default_devices = os.path.join(base_dir, "devices.txt")
    default_output = os.path.join(base_dir, "asus-gemini", "asus subscriptuon gemini.csv")
    default_report = os.path.join(base_dir, "asus-gemini", "device_status_report.csv")
    default_state = os.path.join(base_dir, "device_state.json")
    default_accounts = resolve_config_path(base_dir, "accounts.json")
    default_session_cache = os.path.join(base_dir, "config", "session_cache.json")
    default_gmail = resolve_config_path(base_dir, "accounts_config.json")
    default_kv = resolve_config_path(base_dir, "kv_extract.json")
    log_path = os.path.join(base_dir, "logs", "redeem_api.log")

    ap = argparse.ArgumentParser(
        description="Redeem Google AI Pro/Plus truc tiep qua API MyASUS (Camoufox lay aticket -> Member/Token -> Redeem, KHONG can mo AsusMyASUS.exe)"
    )
    ap.add_argument("--input", default=default_devices, help="File danh sach thiet bi (devices.txt)")
    ap.add_argument("--output", default=default_output, help="File CSV/XLSX luu link Google AI offer")
    ap.add_argument("--report-csv", default=default_report, help="File CSV bao cao trang thai")
    ap.add_argument("--state-file", default=default_state, help="File cache trang thai (device_state.json)")
    ap.add_argument("--accounts-file", default=default_accounts, help="File tai khoan ASUS (accounts.json)")
    ap.add_argument("--session-cache", default=default_session_cache, help="File cache cookie/JWT phien dang nhap (config/session_cache.json)")
    ap.add_argument("--no-session-cache", action="store_true", help="Tat cache cookie/JWT ra dia (luon mo Camoufox moi)")
    ap.add_argument("--account", default="", help="Ep dung 1 tai khoan ASUS duy nhat cho ca phien (khong can --add-products)")
    ap.add_argument("--account-pool-size", type=int, default=10, help="So tai khoan ASUS cache & xoay vong round-robin (mac dinh: 10; dat 1 de giu 1 tai khoan)")
    ap.add_argument("--use-owner-account", action="store_true", help="Bat buoc dung dung tai khoan chu so huu trong state (bo qua SN chua add)")
    ap.add_argument("--sn", default="", help="Chay le 1 SN truc tiep (dung kem --model va --cn)")
    ap.add_argument("--model", default="", help="Model may khi dung --sn")
    ap.add_argument("--cn", default="", help="Check Number 4 ky tu khi dung --sn")
    ap.add_argument("--gmail-config", default=default_gmail, help="File cau hinh Gmail IMAP / Proxy / Redis (accounts_config.json)")
    ap.add_argument("--kv", default=default_kv, help="File config/kv_extract.json (chay python .\\extract_kv.py de trich tu MyASUS)")
    ap.add_argument("--tw", action="store_true", help="Dung trang dang nhap ASUS Taiwan cho Camoufox")
    ap.add_argument("--headless", action="store_true", help="Chay Camoufox an")
    ap.add_argument("--probe-only", action="store_true", help="Chi goi ActivityList kiem tra suat Pro/Plus, khong login / khong redeem")
    ap.add_argument("--dry-run", action="store_true", help="Chi kiem tra, khong goi Redeem va khong ghi state")
    ap.add_argument("--limit", type=int, default=0, help="Gioi han so thiet bi xu ly (0 = khong gioi han)")
    ap.add_argument("--device-delay", type=float, default=2.0, help="Khoang nghi giua 2 thiet bi (giay)")
    ap.add_argument("--wait-hours", type=float, default=24.0, help="So gio cho 24h cooldown")
    ap.add_argument("--sub", choices=["all", "pro", "plus"], default="all", help="Loc theo goi pro/plus")
    ap.add_argument("--shard", default="", help="Chia shard K/N (vd: 1/3)")
    ap.add_argument("--only-wait24", action="store_true", help="Chi chay thiet bi den han wait_24h")
    ap.add_argument("--only-retry", action="store_true", help="Chi chay thiet bi retry_later")
    ap.add_argument("--force-retry", "--force", dest="force_retry", action="store_true", help="Bo qua cache va thu lai")
    ap.add_argument("--no-skip-ineligible", action="store_true", help="Khong tu bo qua model ngoai eligible_models.json")
    add_proxy_cli_arguments(ap, include_rotate_per_device=True)
    ap.add_argument("--redis-url", default="", help="Upstash/Redis URL")
    ap.add_argument("--redis-prefix", default="", help="Redis key prefix")
    ap.add_argument("--worker-id", default="", help="Worker ID")
    ap.add_argument("--no-redis", action="store_true", help="Tat dong bo Redis")
    ap.add_argument("--redis-only", action="store_true", help="Lay danh sach thiet bi tu Redis (myasus:devices), bo qua devices.txt")
    a = ap.parse_args(argv)

    logger = FileLogger(log_path)
    if not os.path.exists(a.kv):
        logger.log(f"[ERR] Thieu {a.kv}. Hay chay `python .\\extract_kv.py` tren may co cai MyASUS truoc.")
        return 2

    otp_cfg = load_otp_config(a.gmail_config)
    proxy_ctrl = build_proxy_controller_from_args(
        a,
        otp_cfg.proxy,
        base_cfg_dir=base_dir,
        force_no_system_proxy=True,
        force_require_proxy=(not getattr(a, "allow_direct", False)),
        logger=logger,
    )
    if proxy_ctrl is not None and not a.dry_run:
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

    redis_coord = build_redis_coordinator_from_args(
        a,
        otp_cfg.redis,
        force_enable=bool(a.redis_only),
        logger=logger,
    )
    if redis_coord is not None:
        redis_coord.connect()

    try:
        if a.sn:
            one_sn = normalize_sn(a.sn)
            one_model = (a.model or "").strip().upper()
            one_cn = (a.cn or "").strip().upper()
            if not one_sn or not one_model or not one_cn:
                logger.log("Khi dung --sn can truyen du --sn, --model va --cn.")
                return 2
            all_devices = [DeviceEntry(sn=one_sn, model=one_model, cn=one_cn)]
        elif a.redis_only:
            if redis_coord is None or not redis_coord.active:
                logger.log("--redis-only can ket noi Redis.")
                return 2
            all_devices = redis_coord.pull_devices()
        else:
            if not os.path.exists(a.input):
                logger.log(f"Khong tim thay file thiet bi: {a.input}")
                return 2
            all_devices = load_devices(a.input, logger=logger)
        if not all_devices:
            logger.log("Danh sach thiet bi rong.")
            return 2

        state_store = JsonDeviceStateStore(a.state_file)
        account_store = JsonAccountStore(a.accounts_file, default_max_devices=DEFAULT_MAX_DEVICES)
        account_store.sync_from_state_items(state_store.items)
        eligible_subs = load_eligible_subs(
            resolve_config_path(base_dir, "eligible_models.json"),
            fallback_path=os.path.join(os.path.dirname(base_dir), "eligible_models.json"),
        )

        if a.sub != "all":
            devices = [
                d for d in all_devices
                if resolve_model_sub(d.model, eligible_subs, cached_sub=state_store.get(d.sn).get("sub") or "") == a.sub
            ]
        else:
            devices = list(all_devices)
        if a.shard:
            m_shard = re.fullmatch(r"\s*(\d+)\s*/\s*(\d+)\s*", a.shard)
            if not m_shard:
                logger.log("--shard phai co dang K/N (vd: 1/3)")
                return 2
            k, n = int(m_shard.group(1)), int(m_shard.group(2))
            if n < 1 or k < 1 or k > n:
                logger.log(f"--shard khong hop le ({k}/{n})")
                return 2
            devices = [d for i, d in enumerate(devices) if (i % n) == (k - 1)]

        otp_client = None
        if otp_cfg.gmail_user and otp_cfg.gmail_app_password:
            try:
                otp_client = GmailImapOtpProvider.from_config(otp_cfg)
            except Exception:
                otp_client = None

        login_url = TW_ASUS_PRODUCT_REG_URL if a.tw else DEFAULT_ASUS_PRODUCT_REG_URL
        session_cache = None if a.no_session_cache else JsonSessionCacheStore(a.session_cache)
        svc = ApiRedeemBatchService(
            api=MyAsusRedeemApiClient(kv_path=a.kv),
            products_api=AsusProductsApiClient(website="tw" if a.tw else "vn"),
            state_store=state_store,
            account_store=account_store,
            offer_output=CsvAndXlsxOfferStore(logger=logger),
            report_output=CsvStatusReportStore(),
            browser_factory=lambda relay_url, geo_country: build_camoufox_driver(
                headless=a.headless,
                proxy_controller=proxy_ctrl,
                logger=logger,
            ),
            logger=logger,
            otp_client=otp_client,
            otp_timeout_sec=otp_cfg.otp_timeout_sec,
            otp_poll_interval_sec=otp_cfg.otp_poll_interval_sec,
            default_password=otp_cfg.default_account_password,
            login_url=login_url,
            proxy_controller=proxy_ctrl,
            coordinator=redis_coord,
            session_cache=session_cache,
        )
        return svc.run_batch(
            devices=devices,
            all_devices=all_devices,
            output_path=a.output,
            report_path=a.report_csv,
            eligible_subs=eligible_subs,
            probe_only=a.probe_only,
            dry_run=a.dry_run,
            limit=a.limit,
            device_delay=a.device_delay,
            wait_hours=a.wait_hours,
            only_wait24=a.only_wait24,
            only_retry=a.only_retry,
            force_retry=a.force_retry,
            skip_ineligible=(not a.no_skip_ineligible),
            account=a.account,
            use_owner_account=a.use_owner_account,
            account_pool_size=max(1, int(a.account_pool_size or 1)),
        )
    finally:
        if redis_coord is not None:
            redis_coord.close()
        if proxy_ctrl is not None:
            proxy_ctrl.stop()
