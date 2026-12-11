# -*- coding: utf-8 -*-
"""CLI controller and DI composition root for redeem_worker."""

import argparse
import os
import re
import sys
import time

from app.application.account_usecases import AccountSwitcher
from app.application.redeem_usecases import RedeemBatchService
from app.domain.models import BatchOptions, DEFAULT_MAX_DEVICES, DeviceStatus, MIN_CLAIM_OFFER_RETRIES
from app.domain.policies import resolve_model_sub
from app.infrastructure.browser_history import BrowserHistoryOfferFinder
from app.infrastructure.camoufox_signup import CamoufoxAsusAccountDriver, TW_ASUS_PRODUCT_REG_URL
from app.infrastructure.gmail_imap import ConsolePrompter, GmailImapOtpProvider, WindowsClipboard
from app.infrastructure.memory_patcher import DeviceInjectSubprocessPatcher
from app.infrastructure.myasus_uia import PS_TEMPLATE, PowerShellMyAsusUiDriver
from app.infrastructure.proxy_guard import (
    DEFAULT_PROXY_GUARD_URL,
    ProxySessionController,
    VALID_STRATEGIES,
    cleanup_stale_local_wininet_proxy,
    normalize_proxy_pool,
)
from app.infrastructure.redis_sync import RedisCoordinator
from app.infrastructure.storage import (
    CsvAndXlsxOfferStore,
    CsvStatusReportStore,
    FileLogger,
    JsonAccountStore,
    JsonDeviceStateStore,
    load_devices,
    load_dotenv,
    load_eligible_subs,
    load_otp_config,
    read_saved_activation_link,
    resolve_config_path,
)
from app.presentation.account_cli import format_account_summary


def format_state_summary(state_items: dict, state_path: str) -> str:
    now = time.time()
    lines = ["=== Device State Cache (%s) ===" % state_path]
    if not state_items:
        lines.append("  (empty)")
        return "\n".join(lines)

    counts = {}
    for sn, rec in sorted(state_items.items()):
        st = rec.get("status") or (DeviceStatus.REGISTERED if rec.get("registered") else "unknown")
        counts[st] = counts.get(st, 0) + 1
        reg_tag = "reg=Y" if rec.get("registered") else "reg=N"
        extra = ""
        if st == DeviceStatus.WAIT_24H:
            until_ts = float(rec.get("wait_until_ts") or 0)
            if until_ts > now:
                extra = " | %.1fh left (until %s)" % ((until_ts - now) / 3600.0, rec.get("wait_until", "-"))
            else:
                extra = " | READY NOW (since %s)" % rec.get("wait_until", "-")
        elif st == DeviceStatus.REDEEMED:
            extra = " | %s" % (rec.get("link") or "(claimed)")
        elif st == DeviceStatus.INVALID_CN:
            extra = " | bad_cn=%s" % rec.get("failed_cn", "")
        acc_tag = (" acc=%s" % rec["account"]) if rec.get("account") else ""
        lines.append("  %-16s %-10s %-5s %-13s %s%s%s" % (
            sn,
            rec.get("model", "-"),
            rec.get("sub", "-"),
            st,
            reg_tag,
            acc_tag,
            extra,
        ))
    summary = ", ".join("%s=%d" % (k, v) for k, v in sorted(counts.items()))
    lines.insert(1, "Totals: %s (all=%d)" % (summary, len(state_items)))
    return "\n".join(lines)


def build_redeem_service(
    *,
    base_dir: str,
    state_file: str,
    accounts_file: str,
    gmail_config: str,
    max_per_account: int,
    logger: FileLogger,
    proxy_controller: ProxySessionController = None,
    coordinator: RedisCoordinator = None,
    cookie_login: bool = True,
    cookie_login_url: str = TW_ASUS_PRODUCT_REG_URL,
):
    state_store = JsonDeviceStateStore(state_file)
    account_store = JsonAccountStore(accounts_file, default_max_devices=max(1, max_per_account))
    account_store.sync_from_state_items(state_store.items)

    clipboard = WindowsClipboard()
    prompter = ConsolePrompter()
    browser_history = BrowserHistoryOfferFinder()
    ui = PowerShellMyAsusUiDriver(
        base_dir=base_dir,
        stop_file=os.path.join(base_dir, "redeem.stop"),
        logger=logger,
        browser_history=browser_history,
    )
    patcher = DeviceInjectSubprocessPatcher(os.path.join(base_dir, "device_inject.py"), logger=logger)
    offer_output = CsvAndXlsxOfferStore(logger=logger)
    report_output = CsvStatusReportStore()

    otp_cfg = load_otp_config(gmail_config)
    has_otp_cfg = bool(otp_cfg.gmail_user and otp_cfg.gmail_app_password)
    login_otp_client = None
    if has_otp_cfg:
        try:
            login_otp_client = GmailImapOtpProvider.from_config(otp_cfg)
        except Exception:
            login_otp_client = None

    cookie_login_fn = None
    if cookie_login and login_otp_client is not None:
        def cookie_login_fn(email_addr: str, password: str):
            relay_url = ""
            geo_country = ""
            if proxy_controller is not None and getattr(proxy_controller, "active", False):
                relay_url = proxy_controller._relay.local_url
                cur_lease = proxy_controller.current_lease
                geo_country = (cur_lease.country if cur_lease is not None else "") or ""
            browser = CamoufoxAsusAccountDriver(headless=False, proxy_server=relay_url, geo_country=geo_country, logger=logger)
            try:
                ok_b, det_b = browser.login_account(
                    email_addr,
                    password,
                    login_url=cookie_login_url,
                    otp_client=login_otp_client,
                    otp_timeout_sec=otp_cfg.otp_timeout_sec,
                    otp_poll_interval=otp_cfg.otp_poll_interval_sec,
                )
                if not ok_b:
                    return False, det_b
                cookies = browser.export_cookies()
            finally:
                browser.close()
            return ui.login_via_cookies(email_addr, password, cookies)

    switcher = AccountSwitcher(
        state_store=state_store,
        account_store=account_store,
        ui=ui,
        clipboard=clipboard,
        logger=logger,
        prompter=prompter,
        create_account_cb=None,
        otp_client=login_otp_client,
        otp_timeout_sec=otp_cfg.otp_timeout_sec,
        otp_poll_interval_sec=otp_cfg.otp_poll_interval_sec,
        default_password=otp_cfg.default_account_password,
        managed_domain=otp_cfg.email_domain,
        on_account_rotate=(
            (lambda reason: proxy_controller.rotate(reason=reason))
            if proxy_controller is not None
            else None
        ),
        cookie_login_fn=cookie_login_fn,
    )
    service = RedeemBatchService(
        state_store=state_store,
        account_store=account_store,
        offer_output=offer_output,
        report_output=report_output,
        patcher=patcher,
        ui=ui,
        logger=logger,
        account_switcher=switcher,
        saved_link_reader=lambda sn: read_saved_activation_link(base_dir, sn),
        sleep_fn=time.sleep,
        proxy_controller=proxy_controller,
        coordinator=coordinator,
    )
    return service, state_store, account_store, ui, switcher


def run_redeem_cli(base_dir: str, argv=None) -> int:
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
    default_gmail = resolve_config_path(base_dir, "accounts_config.json")
    log_path = os.path.join(base_dir, "logs", "redeem_worker.log")

    ap = argparse.ArgumentParser(description="MyASUS 兑换 worker（UIA 自动化）")
    ap.add_argument("--cn", default="", help="Check Number，4 字符（省略时默认从 --input 批量读取）")
    ap.add_argument("--sn", default="", help="注入的目标 SN（用于命名激活链接）")
    ap.add_argument("--model", default="", help="用于定位字段的机型（默认 WMI 自动）")
    ap.add_argument("--model-override", default="", help="同时改机型")
    ap.add_argument("--input", default=default_devices, help="批量设备列表文件（SN,MODEL,CN）")
    ap.add_argument("--output", default=default_output, help="存在激活链接时写入的 CSV/XLSX 路径（默认 CSV）")
    ap.add_argument("--report-csv", default=default_report, help="全部设备状态汇总 CSV（SN,MODEL,type,status,short message）")
    ap.add_argument("--state-file", default=default_state, help="设备状态缓存文件路径（device_state.json）")
    ap.add_argument("--accounts-file", default=default_accounts, help="ASUS 账号池文件路径（accounts.json）")
    ap.add_argument("--gmail-config", default=default_gmail, help="Gmail IMAP OTP 配置文件（accounts_config.json）")
    ap.add_argument("--max-per-account", type=int, default=DEFAULT_MAX_DEVICES, help="每个 ASUS 账号最多绑定设备数（默认 2，0=不限制）")
    ap.add_argument("--no-account-switch", action="store_true", help="禁用自动检测账号上限/提示切换旧账号")
    ap.add_argument("--no-cookie-login", action="store_true", help="Khong dung cookie-login (Camoufox -> cookie -> MyASUS); luon dien form email/mat khau trong MyASUS")
    ap.add_argument("--status", action="store_true", help="查看当前缓存状态（已注册 / 等 24h / 已领链接）并退出")
    ap.add_argument("--only-wait24", action="store_true", help="只跑处于 24h 等待队列中且已到时间的设备")
    ap.add_argument("--only-retry", action="store_true", help="只跑上次出现临时服务器错误的设备（retry_later）")
    ap.add_argument("--force-retry", "--force", dest="force_retry", action="store_true", help="忽略冷却时间和历史失败缓存，强制重试")
    ap.add_argument("--wait-hours", type=float, default=24.0, help="遇到 24h 提示时记录的等待小时数（默认 24）")
    ap.add_argument("--post-reg-wait", type=float, default=8.0, help="新注册 SN 后等待服务端同步的秒数（默认 8）")
    ap.add_argument("--transient-retries", type=int, default=MIN_CLAIM_OFFER_RETRIES, help="领券失败（如 -99 / 伺服器發生問題 / 超时）时重按 Redeem 次数（最少 2 次，默认 2）")
    ap.add_argument("--transient-delay", type=float, default=8.0, help="遇到「伺服器發生問題」后的冷却秒数（默认 8）")
    ap.add_argument("--device-delay", type=float, default=4.0, help="批量模式下相邻两台实际执行设备之间的间隔秒数（默认 4）")
    ap.add_argument("--sub", choices=["all", "pro", "plus"], default="all", help="批量模式下按订阅档位过滤（all/pro/plus）")
    ap.add_argument("--attempts", type=int, default=0, help="0 = 单机无限 / 批量默认每台 1 次")
    ap.add_argument("--interval", type=float, default=0.3)
    ap.add_argument("--submit-delay", type=float, default=0.8)
    ap.add_argument("--inject-timeout", type=float, default=120.0, help="等待注入引擎确认写入的超时秒数")
    ap.add_argument("--reload-wait", type=int, default=12, help="切换机型后刷新优惠券页的最长等待秒数")
    ap.add_argument("--no-reload", action="store_true", help="跳过切换设备后的强制刷新优惠券页")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--shard", default="", help="Chia phan doan chay nhieu may/VM theo dang K/N (vd: 1/3, 2/3, 3/3)")
    ap.add_argument("--no-engine", action="store_true", help="不自动起注入守护")
    ap.add_argument("--ps1-only", action="store_true", help="只生成 ps1 到当前目录")
    # Proxy Guard & fallback proxy options
    ap.add_argument("--proxy-guard", action="store_true", help="Bat proxy qua Toolcase Gateway Proxy Guard (/proxies/next + /proxies/report)")
    ap.add_argument("--proxy-guard-url", default="", help="URL Proxy Guard (mac dinh: %s)" % DEFAULT_PROXY_GUARD_URL)
    ap.add_argument("--proxy-country", default="", help="Ma quoc gia ISO 2 ky tu cho Proxy Guard, hoac nhieu ma cach nhau dau phay de round-robin (vd: VN,US,JP,UK)")
    ap.add_argument("--proxy-strategy", default="", choices=[""] + list(VALID_STRATEGIES), help="Chien luoc xoay proxy (mac dinh lay tu accounts_config.json hoac round_robin)")
    ap.add_argument("--proxy-pool", default="", help="Loc pool Proxy Guard (vd: residential, surfshark, static_ip, hoac all de bo loc)")
    ap.add_argument("--proxy-round-robin", action="store_true", help="Xoay vong qua tung proxy trong pool (mac dinh bat theo accounts_config.json)")
    ap.add_argument("--no-proxy-round-robin", action="store_true", help="Tat round-robin, giu 1 proxy cho den khi loi")
    ap.add_argument("--proxy-tag", default="", help="Loc tag Proxy Guard (vd: residential, static_ip, mobile)")
    ap.add_argument("--proxy-session", default="", help="Session ID sticky cho Proxy Guard")
    ap.add_argument("--proxy-mode", choices=["", "upstream", "module"], default="", help="upstream = dung proxy upstream tu /proxies/next; module = dung :3128 module_proxy")
    ap.add_argument("--proxy", default="", help="Proxy du phong/truc tiep (http://user:pass@host:port, socks5://..., host:port:user:pass)")
    ap.add_argument("--proxy-file", default="", help="File danh sach proxy du phong (moi dong 1 proxy, vd: proxies.txt)")
    ap.add_argument("--rotate-proxy-per-device", action="store_true", help="Xoay proxy moi truoc moi thiet bi (mac dinh xoay theo tai khoan)")
    ap.add_argument("--no-system-proxy", action="store_true", help="Khong cai WinINET system proxy (chi chay local relay)")
    ap.add_argument("--no-proxy", action="store_true", help="Tat proxy ngay ca khi proxy.enabled=true trong accounts_config.json")
    ap.add_argument("--check-proxy", action="store_true", help="Kiem tra lay proxy & exit IP qua local relay roi thoat")
    # Online Redis (Upstash TLS) coordination options
    ap.add_argument("--redis-url", default="", help="Upstash/Redis URL (hoac dat MYASUS_REDIS_URL / redis.url trong accounts_config.json)")
    ap.add_argument("--redis-prefix", default="", help="Key prefix trong Redis (mac dinh: myasus)")
    ap.add_argument("--worker-id", default="", help="Ten worker ID khi chay nhieu may/VM (mac dinh: hostname-pid)")
    ap.add_argument("--no-redis", action="store_true", help="Tat dong bo Redis ngay ca khi redis.enabled=true trong accounts_config.json")
    ap.add_argument("--check-redis", action="store_true", help="Kiem tra ket noi Redis TLS (PING + state hash) roi thoat")
    ap.add_argument("--push-devices", action="store_true", help="Day danh sach devices.txt len Redis de cac may/VM khac tu dong keo ve chay")
    ap.add_argument("--watch-redis", action="store_true", help="Tiep tuc cho Redis 15s/lan de nhan them may moi khi het queue")
    a = ap.parse_args(argv)

    logger = FileLogger(log_path)
    stale_proxy = cleanup_stale_local_wininet_proxy()
    if stale_proxy:
        logger.log(f"[PROXY] Cleaned stale dead WinINET proxy ({stale_proxy}) -> direct")
    if a.ps1_only:
        out = os.path.join(base_dir, "redeem_loop_generated.ps1")
        with open(out, "w", encoding="utf-8-sig") as f:
            f.write(PS_TEMPLATE)
        logger.log("已生成 %s" % out)
        return 0

    otp_cfg_all = load_otp_config(a.gmail_config)
    cfg_proxy = otp_cfg_all.proxy
    cfg_redis = otp_cfg_all.redis
    cli_pg = bool(a.proxy_guard or a.proxy_guard_url or a.proxy_country or a.proxy_pool or a.proxy_tag or a.proxy_round_robin)
    cfg_enabled = bool(cfg_proxy and cfg_proxy.enabled)
    proxy_enabled = (not a.no_proxy) and bool(cli_pg or a.proxy or a.proxy_file or a.check_proxy or cfg_enabled)
    proxy_ctrl = None
    if proxy_enabled:
        eff_use_pg = cli_pg or (bool(cfg_proxy.use_proxy_guard) if cfg_proxy else False) or (a.check_proxy and not a.proxy and not a.proxy_file)
        eff_fb_proxy = a.proxy or (cfg_proxy.fallback_proxy if cfg_proxy else "")
        eff_fb_file = a.proxy_file or (cfg_proxy.fallback_file if cfg_proxy else "")
        if eff_fb_file and not os.path.isabs(eff_fb_file):
            eff_fb_file = os.path.join(base_dir, eff_fb_file)
        env_pg_url = (os.environ.get("PROXY_GUARD_URL") or "").strip()
        env_pg_pool = (os.environ.get("PROXY_GUARD_POOL") or "").strip()
        eff_pool = normalize_proxy_pool(a.proxy_pool or env_pg_pool or (cfg_proxy.pool if cfg_proxy else ""))
        proxy_ctrl = ProxySessionController(
            use_proxy_guard=eff_use_pg,
            proxy_guard_url=(a.proxy_guard_url or env_pg_url or (cfg_proxy.proxy_guard_url if cfg_proxy else "") or DEFAULT_PROXY_GUARD_URL),
            country=(a.proxy_country or (cfg_proxy.country if cfg_proxy else "")),
            strategy=(a.proxy_strategy or (cfg_proxy.strategy if cfg_proxy else "") or "round_robin"),
            pool=eff_pool,
            round_robin=(False if a.no_proxy_round_robin else bool(a.proxy_round_robin or (cfg_proxy.round_robin if cfg_proxy else False))),
            tag=(a.proxy_tag or (cfg_proxy.tag if cfg_proxy else "")),
            session_id=(a.proxy_session or (cfg_proxy.session_id if cfg_proxy else "")),
            mode=(a.proxy_mode or (cfg_proxy.mode if cfg_proxy else "") or "upstream"),
            fallback_proxy=eff_fb_proxy,
            fallback_file=eff_fb_file,
            apply_system_proxy=(not a.no_system_proxy) and (not a.check_proxy) and (cfg_proxy.apply_system_proxy if cfg_proxy else True),
            rotate_per_device=bool(a.rotate_proxy_per_device or (cfg_proxy.rotate_per_device if cfg_proxy else False)),
            logger=logger,
        )

    if a.check_proxy:
        assert proxy_ctrl is not None
        try:
            if not proxy_ctrl.start():
                return 1
            ok_ip, ip_res = proxy_ctrl.verify_exit_ip()
            if ok_ip:
                logger.log("[PROXY CHECK] OK -> exit IP: %s" % ip_res)
                proxy_ctrl.report_result(success=True, status_code=200)
                return 0
            logger.log("[PROXY CHECK] FAIL -> %s" % ip_res)
            proxy_ctrl.report_result(success=False)
            return 1
        finally:
            proxy_ctrl.stop()

    env_redis_url = (os.environ.get("MYASUS_REDIS_URL") or os.environ.get("REDIS_URL") or "").strip()
    eff_redis_url = (a.redis_url or env_redis_url or (cfg_redis.url if cfg_redis else "")).strip()
    redis_enabled = (not a.no_redis) and bool(eff_redis_url) and bool(
        a.redis_url or env_redis_url or a.check_redis or a.push_devices or a.watch_redis or (cfg_redis and cfg_redis.enabled)
    )
    redis_coord = None
    if redis_enabled:
        redis_coord = RedisCoordinator(
            url=eff_redis_url,
            tls=(cfg_redis.tls if cfg_redis else None),
            prefix=(a.redis_prefix or (cfg_redis.prefix if cfg_redis else "myasus")),
            lock_ttl_sec=(cfg_redis.lock_ttl_sec if cfg_redis else 300),
            worker_id=(a.worker_id or (cfg_redis.worker_id if cfg_redis else "")),
            logger=logger,
        )

    if a.check_redis:
        if redis_coord is None:
            logger.log("[REDIS CHECK] Missing Redis URL (--redis-url, MYASUS_REDIS_URL, or accounts_config.json redis.url)")
            return 2
        try:
            ok_r = redis_coord.connect()
            if not ok_r:
                return 1
            remote_cnt = len(redis_coord._client.hgetall_dict(redis_coord.state_hash_key))
            logger.log("[REDIS CHECK] OK -> state_hash=%s entries=%d" % (redis_coord.state_hash_key, remote_cnt))
            return 0
        finally:
            redis_coord.close()

    if a.push_devices:
        if redis_coord is None:
            logger.log("[REDIS PUSH] Missing Redis URL (--redis-url, MYASUS_REDIS_URL, or config/accounts_config.json redis.url)")
            return 2
        if not os.path.exists(a.input):
            logger.log("找不到设备列表文件：%s" % a.input)
            return 2
        push_list = load_devices(a.input, logger=logger)
        if not push_list:
            logger.log("设备列表为空：%s" % a.input)
            return 2
        try:
            if not redis_coord.connect():
                return 1
            redis_coord.push_devices(push_list)
            return 0
        finally:
            redis_coord.close()

    service, state_store, account_store, ui, switcher = build_redeem_service(
        base_dir=base_dir,
        state_file=a.state_file,
        accounts_file=a.accounts_file,
        gmail_config=a.gmail_config,
        max_per_account=a.max_per_account,
        logger=logger,
        proxy_controller=proxy_ctrl,
        cookie_login=(not a.no_cookie_login),
        coordinator=redis_coord,
    )
    eligible_subs = load_eligible_subs(
        resolve_config_path(base_dir, "eligible_models.json"),
        fallback_path=os.path.join(os.path.dirname(base_dir), "eligible_models.json"),
    )

    if a.status:
        print(format_state_summary(state_store.items, state_store.path), flush=True)
        print("", flush=True)
        print(format_account_summary(account_store, state_items=state_store.items), flush=True)
        status_devices = load_devices(a.input, logger=logger) if os.path.exists(a.input) else []
        n_rows = service.refresh_report(a.report_csv, devices=status_devices, eligible_subs=eligible_subs)
        if n_rows:
            print("Report CSV (%d rows): %s" % (n_rows, a.report_csv), flush=True)
        return 0

    if not ui.is_running():
        logger.log("MyASUS 没在运行 —— 先打开并登录，停在會員專屬優惠券页")
        return 3

    if not a.no_engine and not a.dry_run:
        ui.has_competing_injector()
    if not a.dry_run and hasattr(ui, "cleanup_webview2_bloat"):
        ui.cleanup_webview2_bloat(close_errors=True, max_keep_sso=1, kill_orphans=True)

    if proxy_ctrl is not None and not a.dry_run:
        # MyASUS/WebView2 login uses its own TLS stack; Python urllib probe to account.asus.com is reset by CloudFront on VPN IPs.
        ok_proxy, proxy_detail = proxy_ctrl.start_and_verify(check_sso=False)
        if not ok_proxy:
            logger.log(f"[PROXY] Pre-flight check FAILED ({proxy_detail}) -> chay khong proxy (none).")
            proxy_ctrl = None

    if redis_coord is not None and not a.dry_run:
        redis_coord.connect()

    try:
        if a.cn:
            if not re.fullmatch(r"[A-Za-z0-9]{2,8}", a.cn):
                logger.log("--cn 看起来不对：Check Number 一般是 4 位字母数字")
                return 2
            if a.sn and not a.sn.isalnum():
                logger.log("--sn 只能是大写字母和数字")
                return 2
            active_acc = ""
            if a.sn and not a.no_account_switch:
                active_acc, ok_acc = switcher.ensure_for_device(
                    a.sn, max_per_account=a.max_per_account, dry_run=a.dry_run
                )
                if not ok_acc:
                    return 2
            single_opts = BatchOptions(
                cn=a.cn,
                sn=a.sn,
                model=a.model,
                model_override=a.model_override,
                attempts=a.attempts,
                interval=a.interval,
                submit_delay=a.submit_delay,
                dry_run=a.dry_run,
                no_engine=a.no_engine,
                force_reload=(not a.no_reload) and (not a.no_engine) and (not a.dry_run) and bool(a.sn),
                no_reload=a.no_reload,
                inject_timeout=a.inject_timeout,
                reload_wait=a.reload_wait,
                post_reg_wait=a.post_reg_wait,
                transient_retries=max(MIN_CLAIM_OFFER_RETRIES, a.transient_retries),
                transient_delay=a.transient_delay,
                wait_hours=a.wait_hours,
                max_per_account=a.max_per_account,
                no_account_switch=a.no_account_switch,
            )
            rc, _, _ = service.run_single(
                cn=a.cn,
                sn=a.sn,
                model=a.model,
                model_override=a.model_override,
                opts=single_opts,
                output_path=a.output,
                eligible_subs=eligible_subs,
                active_account=active_acc,
            )
            rep_devs = load_devices(a.input, logger=logger) if os.path.exists(a.input) else None
            service.refresh_report(a.report_csv, devices=rep_devs, eligible_subs=eligible_subs)
            return rc

        if not os.path.exists(a.input):
            logger.log("找不到设备列表文件：%s（请传入 --cn 或提供 devices.txt）" % a.input)
            return 2

        all_devices = load_devices(a.input, logger=logger)
        if not all_devices:
            logger.log("设备列表为空：%s" % a.input)
            return 2

        if a.sub != "all":
            devices = [
                d for d in all_devices
                if resolve_model_sub(d.model, eligible_subs, cached_sub=state_store.get(d.sn).get("sub") or "") == a.sub
            ]
        else:
            devices = all_devices
        if not devices:
            logger.log("过滤 --sub %s 后没有待处理设备" % a.sub)
            return 2

        if a.shard:
            m_shard = re.fullmatch(r"\s*(\d+)\s*/\s*(\d+)\s*", a.shard)
            if not m_shard:
                logger.log("--shard phai co dang K/N (vd: 1/3)")
                return 2
            shard_idx = int(m_shard.group(1))
            shard_total = int(m_shard.group(2))
            if shard_total < 1 or shard_idx < 1 or shard_idx > shard_total:
                logger.log("--shard khong hop le (%d/%d): can 1 <= K <= N" % (shard_idx, shard_total))
                return 2
            devices = [d for i, d in enumerate(devices) if (i % shard_total) == (shard_idx - 1)]
            logger.log("Ap dung --shard %d/%d -> con %d thiet bi." % (shard_idx, shard_total, len(devices)))
            if not devices:
                return 0

        batch_opts = BatchOptions(
            model=a.model,
            model_override=a.model_override,
            attempts=a.attempts,
            interval=a.interval,
            submit_delay=a.submit_delay,
            dry_run=a.dry_run,
            no_engine=a.no_engine,
            force_reload=(not a.no_reload) and (not a.dry_run),
            no_reload=a.no_reload,
            inject_timeout=a.inject_timeout,
            reload_wait=a.reload_wait,
            post_reg_wait=a.post_reg_wait,
            transient_retries=max(MIN_CLAIM_OFFER_RETRIES, a.transient_retries),
            transient_delay=a.transient_delay,
            device_delay=a.device_delay,
            wait_hours=a.wait_hours,
            sub_filter=a.sub,
            only_wait24=a.only_wait24,
            only_retry=a.only_retry,
            force_retry=a.force_retry,
            max_per_account=a.max_per_account,
            no_account_switch=a.no_account_switch,
        )
        return service.run_batch(
            devices=devices,
            all_devices=all_devices,
            opts=batch_opts,
            input_path=a.input,
            output_path=a.output,
            report_path=a.report_csv,
            eligible_subs=eligible_subs,
            watch_redis=a.watch_redis,
        )
    finally:
        if not a.dry_run and hasattr(ui, "cleanup_webview2_bloat"):
            ui.cleanup_webview2_bloat(close_errors=True, max_keep_sso=1, kill_orphans=True)
        if redis_coord is not None:
            redis_coord.close()
        if proxy_ctrl is not None:
            proxy_ctrl.stop()
