# -*- coding: utf-8 -*-
"""CLI controller and formatting helpers for ASUS account & Gmail IMAP management."""

import argparse
from concurrent.futures import ThreadPoolExecutor
import os
import sys
import time

from app.application.account_creation_usecase import create_account_interactive
from app.application.account_switch_usecase import AccountSwitcher
from app.application.cookie_login_usecase import execute_cookie_login
from app.application.product_management_usecase import manage_registered_products
from app.application.product_registration_usecase import add_products_batch
from app.domain.models import DEFAULT_MAX_DEVICES
from app.domain.policies import is_placeholder_password, normalize_email, normalize_sn
from app.infrastructure.asus_products_api import AsusProductsApiClient, CdpTicketResolver
from app.infrastructure.camoufox_signup import (
    DEFAULT_ASUS_PRODUCT_REG_URL,
    DEFAULT_ASUS_SIGNUP_URL,
    TW_ASUS_PRODUCT_REG_URL,
    TW_ASUS_SIGNUP_URL,
)
from app.infrastructure.gmail_imap import ConsolePrompter, GmailImapOtpProvider, WindowsClipboard
from app.infrastructure.myasus_uia import PowerShellMyAsusUiDriver
from app.infrastructure.proxy_guard import cleanup_stale_local_wininet_proxy, force_disable_wininet_proxy
from app.infrastructure.storage import (
    JsonAccountStore,
    JsonDeviceStateStore,
    infer_project_root,
    load_devices,
    load_dotenv,
    load_eligible_subs,
    load_otp_config,
    resolve_config_path,
)
from app.infrastructure.webview2_cdp import WebView2CdpClient
from app.presentation.cli_bootstrap import (
    ConsolePrintLogger,
    add_proxy_cli_arguments,
    build_camoufox_driver,
    build_proxy_controller_from_args,
    build_redis_coordinator_from_args,
)


def format_account_summary(account_store: JsonAccountStore, state_items=None) -> str:
    lines = ["=== ASUS Account Pool (%s) ===" % account_store.path]
    if not account_store.accounts:
        lines.append("  (empty — add accounts via account_manager.py --create-account or --add)")
        return "\n".join(lines)
    for norm, rec in sorted(account_store.accounts.items()):
        devs = sorted(set(rec.get("devices") or []))
        if state_items:
            for sn, srec in state_items.items():
                if normalize_email(srec.get("account") or "") == norm and srec.get("registered"):
                    nsn = normalize_sn(sn)
                    if nsn not in devs:
                        devs.append(nsn)
        limit = int(rec.get("max_devices") or account_store.default_max_devices)
        st = rec.get("status", "active")
        if st != "active":
            tag = "SKIP"
        else:
            tag = "FULL" if len(devs) >= limit else "OPEN"
        pw_tag = "pw=Y" if rec.get("password") else "pw=N"
        lines.append("  %-34s [%d/%d %-4s] (%s, %s) devices=%s" % (
            norm, len(devs), limit, tag, st, pw_tag,
            ",".join(devs) if devs else "-",
        ))
    return "\n".join(lines)


def run_parallel_doctor(base_dir: str, config_path: str, accounts_path: str, max_devices: int) -> int:
    """Run 5 independent health checks concurrently to pinpoint environment/UI/account issues fast."""
    t0 = time.time()

    def _chk_myasus():
        ui = PowerShellMyAsusUiDriver(base_dir=base_dir, stop_file=os.path.join(base_dir, "redeem.stop"))
        running = ui.is_running()
        acc = ui.probe_current_account() if running else ""
        return "OK" if running else "WARN", f"running={running}, signed_in={acc or '(none)'}"

    def _chk_cdp():
        return WebView2CdpClient().probe_doctor_status()

    def _chk_imap():
        if not os.path.exists(config_path):
            return "WARN", f"missing {config_path}"
        try:
            cfg = load_otp_config(config_path)
            n = GmailImapOtpProvider.from_config(cfg).test_connection()
            return "OK", f"user={cfg.gmail_user} domain={cfg.email_domain or '(alias)'} inbox={n}"
        except Exception as exc:
            return "ERR", str(exc)

    def _chk_accounts():
        pool = JsonAccountStore(accounts_path, default_max_devices=max_devices)
        state_path = os.path.join(base_dir, "device_state.json")
        state = JsonDeviceStateStore(state_path) if os.path.exists(state_path) else None
        cfg_pw = ""
        if os.path.exists(config_path):
            c = load_otp_config(config_path)
            if not is_placeholder_password(c.default_account_password):
                cfg_pw = c.default_account_password
        active = [k for k, v in pool.accounts.items() if v.get("status", "active") == "active"]
        missing_pw = [] if cfg_pw else [k for k in active if not (pool.accounts[k].get("password") or "").strip()]
        cand = pool.next_available_account(state_items=state.items if state else None, max_devices=max_devices)
        st = "WARN" if missing_pw else "OK"
        return st, f"active={len(active)} open_slot={bool(cand)} default_pw={bool(cfg_pw)} missing_pw={missing_pw or 'none'}"

    def _chk_models():
        subs = load_eligible_subs(
            resolve_config_path(base_dir, "eligible_models.json"),
            fallback_path=os.path.join(os.path.dirname(base_dir), "eligible_models.json"),
        )
        pro_n = sum(1 for v in subs.values() if v == "pro")
        plus_n = sum(1 for v in subs.values() if v == "plus")
        return ("OK" if subs else "ERR"), f"total={len(subs)} (pro={pro_n}, plus={plus_n})"

    checks = [
        ("myasus_uia", _chk_myasus),
        ("webview2_cdp", _chk_cdp),
        ("gmail_imap", _chk_imap),
        ("account_pool", _chk_accounts),
        ("eligible_models", _chk_models),
    ]
    print("=== Parallel System Doctor (5 concurrent workers) ===", flush=True)
    has_err = False
    with ThreadPoolExecutor(max_workers=len(checks)) as ex:
        futs = [(name, ex.submit(fn)) for name, fn in checks]
        for name, fut in futs:
            try:
                lvl, msg = fut.result(timeout=20.0)
            except Exception as exc:
                lvl, msg = "ERR", str(exc)
            if lvl == "ERR":
                has_err = True
            print("  [%-4s] %-16s %s" % (lvl, name, msg), flush=True)
    print("Completed in %.2fs." % (time.time() - t0), flush=True)
    return 1 if has_err else 0


def run_account_cli(default_config_file: str, default_accounts_file: str, argv=None) -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    root_dir = infer_project_root(default_accounts_file)
    load_dotenv(os.path.join(root_dir, "config", ".env"))
    load_dotenv(os.path.join(root_dir, ".env"))
    stale_proxy = cleanup_stale_local_wininet_proxy()
    if stale_proxy:
        print(f"[PROXY] Cleaned stale dead WinINET proxy ({stale_proxy}) -> direct")

    ap = argparse.ArgumentParser(description="Quan ly tai khoan ASUS (max 2 may/acc) & doc OTP Gmail IMAP")
    ap.add_argument("--config", default=default_config_file, help="File cau hinh Gmail IMAP (accounts_config.json)")
    ap.add_argument("--accounts", default=default_accounts_file, help="File danh sach tai khoan ASUS (accounts.json)")
    ap.add_argument("--max-devices", type=int, default=DEFAULT_MAX_DEVICES, help="So thiet bi toi da moi tai khoan (mac dinh 2)")
    ap.add_argument("--list", action="store_true", help="Liet ke cac tai khoan ASUS va so thiet bi da gan")
    ap.add_argument("--doctor", action="store_true", help="Chay song song 5 worker kiem tra MyASUS, CDP, IMAP, accounts, models")
    ap.add_argument("--test-imap", action="store_true", help="Kiem tra ket noi Gmail IMAP")
    ap.add_argument("--wait-otp", action="store_true", help="Cho va lay ma OTP ASUS tu Gmail IMAP")
    ap.add_argument("--to", default="", help="Loc OTP gui den dia chi email cu the (alias)")
    ap.add_argument("--create-account", action="store_true", help="Tao tai khoan ASUS moi (ho tro OTP + dung cho reCAPTCHA)")
    ap.add_argument("--add-products", action="store_true", help="Dang ky hang loat SN tu devices.txt vao cac tai khoan trong accounts.json bang Camoufox (tach rieng khoi redeem_worker.py)")
    ap.add_argument("--devices", default="", help="File devices.txt cho --add-products (mac dinh: devices.txt)")
    ap.add_argument("--limit", type=int, default=0, help="Gioi han so SN dang ky trong 1 luot --add-products (0 = khong gioi han)")
    ap.add_argument("--product-reg-url", default="", help="URL trang dang ky san pham cho --add-products (mac dinh: .../vn/product_reg.aspx hoac .../tw/product_reg.aspx khi dung --tw)")
    ap.add_argument("--no-redis", action="store_true", help="Tat dong bo Redis cho --add-products")
    ap.add_argument("--cookie-login", action="store_true", help="Dang nhap tai khoan (--account) bang Camoufox (tu dong OTP) roi nap cookie *.asus.com vao WebView2 cua MyASUS de MyASUS tu dang nhap (thu nghiem)")
    ap.add_argument("--camoufox", action="store_true", help="Dung trinh duyet Camoufox mo https://account.asus.com/vn/signup.aspx de tao tai khoan (khong can MyASUS UI)")
    ap.add_argument("--tw", action="store_true", help="Dung trang dang ky ASUS Taiwan (https://account.asus.com/tw/signup.aspx) cho --camoufox")
    ap.add_argument("--signup-url", default="", help="URL trang dang ky ASUS cho --camoufox (mac dinh: %s)" % DEFAULT_ASUS_SIGNUP_URL)
    ap.add_argument("--headless", action="store_true", help="Chay Camoufox o che do an (khong khuyen nghi neu can bam reCAPTCHA)")
    ap.add_argument("--count", type=int, default=1, help="So tai khoan ASUS can tao lien tiep khi dung --create-account (mac dinh 1)")
    ap.add_argument("--add", default="", help="Them thu cong mot tai khoan ASUS co san vao pool (email)")
    ap.add_argument("--password", default="", help="Mat khau cho --add hoac --create-account")
    ap.add_argument("--list-products", action="store_true", help="Liet ke cac SN da dang ky tren tai khoan ASUS (GetMyProducts)")
    ap.add_argument("--delete-product", default="", help="Xoa 1 hoac nhieu SN khoi tai khoan ASUS (vd: SN1,SN2)")
    ap.add_argument("--delete-all-products", action="store_true", help="Xoa toan bo SN da dang ky tren tai khoan ASUS")
    ap.add_argument("--keep-sn", default="", help="Giu lai cac SN nay khi dung --delete-all-products (vd: SN1,SN2)")
    ap.add_argument("--account", default="", help="Email tai khoan ASUS muc tieu (tu dong chuyen sang tai khoan nay & kiem tra khop aticket)")
    ap.add_argument("--ticket", default="", help="ASUS aticket 32-hex (hoac cookie / duong dan file .har); bo trong de tu lay qua WebView2 CDP")
    ap.add_argument("--website", default="vn", help="Ma website ASUS cho GetMyProducts (mac dinh: vn)")
    ap.add_argument("--dry-run", action="store_true", help="Chi xem truoc danh sach SN se xoa, khong goi DeleteMyRegProduct")
    add_proxy_cli_arguments(ap, include_rotate_per_device=False)
    a = ap.parse_args(argv)

    cfg = load_otp_config(a.config)
    base_cfg_dir = infer_project_root(a.config)
    proxy_ctrl = build_proxy_controller_from_args(
        a,
        cfg.proxy,
        base_cfg_dir=base_cfg_dir,
        force_no_system_proxy=bool(a.camoufox or a.add_products or a.cookie_login),
    )

    if a.check_proxy:
        assert proxy_ctrl is not None
        try:
            if not proxy_ctrl.start():
                return 1
            ok_ip, ip_res = proxy_ctrl.verify_exit_ip()
            print(f"[PROXY CHECK] {'OK' if ok_ip else 'FAIL'} -> {ip_res}")
            proxy_ctrl.report_result(success=ok_ip, status_code=(200 if ok_ip else None))
            return 0 if ok_ip else 1
        finally:
            proxy_ctrl.stop()

    base_dir = infer_project_root(a.accounts)
    if a.doctor:
        return run_parallel_doctor(base_dir, a.config, a.accounts, a.max_devices)

    pool = JsonAccountStore(a.accounts, default_max_devices=a.max_devices)
    if a.list_products or a.delete_product or a.delete_all_products:
        if proxy_ctrl is not None:
            ok_proxy, proxy_detail = proxy_ctrl.start_and_verify()
            if not ok_proxy:
                print(f"[PROXY] Pre-flight check FAILED ({proxy_detail}) -> chay khong proxy (none).")
                proxy_ctrl = None
        state_file = os.path.join(base_dir, "device_state.json")
        state_store = JsonDeviceStateStore(state_file) if os.path.exists(state_file) else None
        ui = PowerShellMyAsusUiDriver(base_dir=base_dir, stop_file=os.path.join(base_dir, "redeem.stop"))
        prompter = ConsolePrompter()

        def _make_switcher() -> AccountSwitcher:
            otp_cli = None
            try:
                otp_cli = GmailImapOtpProvider.from_config(cfg)
            except Exception:
                pass
            return AccountSwitcher(
                state_store=state_store or JsonDeviceStateStore(state_file),
                account_store=pool,
                ui=ui,
                clipboard=WindowsClipboard(),
                logger=ConsolePrintLogger(),
                prompter=prompter,
                otp_client=otp_cli,
                default_password=cfg.default_account_password or "",
            )

        try:
            rc_prod = manage_registered_products(
                api=AsusProductsApiClient(website=a.website),
                ticket_resolver=CdpTicketResolver(WebView2CdpClient()),
                account_store=pool,
                state_store=state_store,
                prompter=prompter,
                account_arg=a.account,
                ticket_arg=a.ticket,
                list_products=a.list_products,
                delete_product=a.delete_product,
                delete_all=a.delete_all_products,
                keep_sn=a.keep_sn,
                dry_run=a.dry_run,
                ui=ui,
                switcher_factory=_make_switcher,
            )
            if proxy_ctrl is not None and proxy_ctrl.active:
                proxy_ctrl.report_result(success=(rc_prod == 0), status_code=(200 if rc_prod == 0 else None))
            return rc_prod
        finally:
            if proxy_ctrl is not None:
                proxy_ctrl.stop()

    if a.list or (not a.test_imap and not a.wait_otp and not a.create_account and not a.add and not a.add_products and not a.cookie_login):
        state_file = os.path.join(base_dir, "device_state.json")
        state_items = JsonDeviceStateStore(state_file).items if os.path.exists(state_file) else None
        print(format_account_summary(pool, state_items=state_items))
        return 0

    if a.add:
        pool.add_or_update(a.add, password=a.password, max_devices=a.max_devices)
        print("[OK] Saved %s -> %s" % (normalize_email(a.add), a.accounts))
        return 0

    otp_client = GmailImapOtpProvider.from_config(cfg)

    if a.test_imap:
        n = otp_client.test_connection()
        print("[OK] Gmail IMAP connected (%s, INBOX messages=%d)" % (otp_client.gmail_user, n))
        return 0

    clipboard = WindowsClipboard()
    if a.wait_otp:
        print("[IMAP] Dang quet OTP moi nhat%s..." % (" cho " + a.to if a.to else ""))
        code, subj, to_hdr = otp_client.wait_for_otp(
            target_to=a.to,
            timeout_sec=cfg.otp_timeout_sec,
            poll_interval=cfg.otp_poll_interval_sec,
        )
        if not code:
            print("[TIMEOUT] Khong nhan duoc OTP.")
            return 1
        clipboard.copy(code)
        print("OTP=%s (to=%s, subject=%s) [copied]" % (code, to_hdr, subj))
        return 0

    if a.cookie_login:
        email_target = normalize_email(a.account)
        if not email_target:
            print("[ERR] --cookie-login can --account <email>")
            return 2
        rec = pool.accounts.get(email_target) or {}
        pw = (rec.get("password") or a.password or cfg.default_account_password or "").strip()
        if not pw:
            print("[ERR] Khong co mat khau cho %s (them vao accounts.json hoac dung --password)." % email_target)
            return 2
        prompter = ConsolePrompter()
        if proxy_ctrl is not None:
            ok_proxy, proxy_detail = proxy_ctrl.start_and_verify(check_sso=False)
            if not ok_proxy:
                prompter.print_line(f"[PROXY] Pre-flight check FAILED ({proxy_detail}) -> chay khong proxy (none).")
                proxy_ctrl = None
        entry_url = (a.product_reg_url or "").strip() or (TW_ASUS_PRODUCT_REG_URL if a.tw else DEFAULT_ASUS_PRODUCT_REG_URL)
        ui = PowerShellMyAsusUiDriver(base_dir=base_dir, stop_file=os.path.join(base_dir, "redeem.stop"))
        try:
            ok_my, det_my, cookie_cnt = execute_cookie_login(
                email_addr=email_target,
                password=pw,
                login_url=entry_url,
                otp_client=otp_client,
                otp_timeout_sec=cfg.otp_timeout_sec,
                otp_poll_interval_sec=cfg.otp_poll_interval_sec,
                browser_factory=lambda relay_url, geo_country: build_camoufox_driver(
                    headless=a.headless,
                    proxy_controller=proxy_ctrl,
                ),
                ui=ui,
                proxy_controller=proxy_ctrl,
            )
            if cookie_cnt:
                print("[COOKIE-LOGIN] Lay duoc %d cookie *.asus.com tu Camoufox." % cookie_cnt)
            print("[COOKIE-LOGIN] %s -> %s (%s)" % (email_target, "OK" if ok_my else "FAIL", det_my))
            if ok_my:
                print("Tiep theo: python .\\redeem_worker.py --proxy-guard --device-delay 3 --post-reg-wait 5 --transient-retries 2 --transient-delay 8")
            return 0 if ok_my else 1
        finally:
            if proxy_ctrl is not None:
                proxy_ctrl.stop()

    if a.add_products:
        base_dir = infer_project_root(a.accounts)
        devices_path = a.devices or os.path.join(base_dir, "devices.txt")
        state_file = os.path.join(base_dir, "device_state.json")
        state_store = JsonDeviceStateStore(state_file)
        eligible_subs = load_eligible_subs(
            resolve_config_path(base_dir, "eligible_models.json"),
            fallback_path=os.path.join(os.path.dirname(base_dir), "eligible_models.json"),
        )
        all_devices = load_devices(devices_path)
        prompter = ConsolePrompter()

        if proxy_ctrl is not None:
            ok_proxy, proxy_detail = proxy_ctrl.start_and_verify(check_sso=False)
            if not ok_proxy:
                prompter.print_line(f"[PROXY] Pre-flight check FAILED ({proxy_detail}) -> chay khong proxy (none).")
                proxy_ctrl = None

        redis_coord = build_redis_coordinator_from_args(a, cfg.redis, force_enable=True)
        if redis_coord is not None:
            redis_coord.connect()

        eff_reg_url = (a.product_reg_url or "").strip() or (TW_ASUS_PRODUCT_REG_URL if a.tw else DEFAULT_ASUS_PRODUCT_REG_URL)
        browser = build_camoufox_driver(headless=a.headless, proxy_controller=proxy_ctrl)
        relay_label = proxy_ctrl.local_proxy_url if (proxy_ctrl is not None and proxy_ctrl.active) else ""
        prompter.print_line("[CAMOUFOX] Add Products -> %s%s" % (eff_reg_url, f" (proxy={relay_label})" if relay_label else " (direct)"))

        def _on_add_products_rotate(reason: str) -> bool:
            nonlocal proxy_ctrl
            if proxy_ctrl is None or not proxy_ctrl.active:
                return False
            rotated = proxy_ctrl.rotate(reason=reason, exclude_current=True)
            if rotated:
                browser.reset_context(geo_country=proxy_ctrl.current_country)
                return True
            if "proxy_err" in (reason or "").lower() or "PAGE_ERROR_PROXY_FAILED" in (reason or ""):
                proxy_ctrl.stop()
                proxy_ctrl = None
                browser.close()
                browser.set_proxy_server("")
                prompter.print_line("[PROXY] Camoufox loi proxy -> da TAT proxy & chuyen sang direct.")
            return False

        try:
            return add_products_batch(
                devices=all_devices,
                state_store=state_store,
                account_store=pool,
                browser=browser,
                product_reg_url=eff_reg_url,
                eligible_subs=eligible_subs,
                otp_client=otp_client,
                otp_timeout_sec=cfg.otp_timeout_sec,
                otp_poll_interval=cfg.otp_poll_interval_sec,
                default_password=cfg.default_account_password,
                max_devices=a.max_devices,
                limit=a.limit,
                coordinator=redis_coord,
                on_account_rotate=(
                    _on_add_products_rotate
                    if (proxy_ctrl is not None and proxy_ctrl.active)
                    else None
                ),
                prompter=prompter,
            )
        finally:
            browser.close()
            if redis_coord is not None:
                redis_coord.close()
            if proxy_ctrl is not None:
                proxy_ctrl.stop()

    if a.create_account:
        base_dir = infer_project_root(a.accounts)
        total = max(1, int(a.count or 1))
        prompter = ConsolePrompter()
        created = 0
        if proxy_ctrl is not None:
            ok_proxy, proxy_detail = proxy_ctrl.start_and_verify(check_sso=(not a.camoufox))
            if not ok_proxy:
                prompter.print_line(f"[PROXY] Pre-flight check FAILED ({proxy_detail}) -> chay khong proxy (none).")
                proxy_ctrl = None
        if a.camoufox:
            eff_signup_url = (a.signup_url or "").strip() or (TW_ASUS_SIGNUP_URL if a.tw else DEFAULT_ASUS_SIGNUP_URL)
            ui = build_camoufox_driver(
                headless=a.headless,
                signup_url=eff_signup_url,
                proxy_controller=proxy_ctrl,
            )
            relay_label = proxy_ctrl.local_proxy_url if (proxy_ctrl is not None and proxy_ctrl.active) else ""
            prompter.print_line("[CAMOUFOX] Su dung %s%s" % (eff_signup_url, f" (proxy={relay_label})" if relay_label else " (direct)"))
        else:
            ui = PowerShellMyAsusUiDriver(base_dir=base_dir, stop_file=os.path.join(base_dir, "redeem.stop"))
        try:
            consecutive_fails = 0

            def _on_form_err(reason: str) -> None:
                nonlocal proxy_ctrl
                if "PAGE_ERROR_PROXY_FAILED" in (reason or ""):
                    if proxy_ctrl is not None:
                        if proxy_ctrl.active:
                            proxy_ctrl.report_result(success=False)
                        proxy_ctrl.stop()
                        proxy_ctrl = None
                    if not a.camoufox:
                        off_res = force_disable_wininet_proxy()
                        prompter.print_line(
                            "[PROXY] Phat hien loi proxy (ERR_PROXY_CONNECTION_FAILED) -> da TAT proxy (%s) & chuyen sang direct."
                            % (off_res or "direct")
                        )
                    else:
                        ui.close()
                        ui.set_proxy_server("")
                        prompter.print_line("[PROXY] Camoufox loi proxy -> da TAT proxy & chuyen sang direct.")
                    return
                if "RATE_LIMIT_WAIT_60S" in (reason or ""):
                    if proxy_ctrl is not None and proxy_ctrl.active:
                        rotated = proxy_ctrl.rotate(reason="rate_limit_60s:signup")
                        if a.camoufox:
                            ui.reset_context(geo_country=proxy_ctrl.current_country)
                        if rotated:
                            prompter.print_line("[PROXY] ASUS rate-limit 1 phut -> da doi sang IP proxy moi & reset session.")
                            return
                    prompter.print_line("[RATE-LIMIT] ASUS bao cho 1 phut (khong co IP proxy moi) -> tam nghi 65s...")
                    time.sleep(65.0)
                    return
                if proxy_ctrl is not None and proxy_ctrl.active:
                    proxy_ctrl.report_result(success=False)
                    proxy_ctrl.rotate(reason=f"form_err:{reason}")
                    if a.camoufox:
                        ui.reset_context(geo_country=proxy_ctrl.current_country)

            while created < total:
                idx = created
                if (idx > 0 or consecutive_fails > 0) and proxy_ctrl is not None and proxy_ctrl.active:
                    proxy_ctrl.rotate(reason=f"create_account:{idx + 1}", exclude_current=True)
                    if a.camoufox:
                        ui.reset_context(geo_country=proxy_ctrl.current_country)
                if total > 1:
                    prompter.print_line("\n========== TAO TAI KHOAN %d/%d ==========" % (idx + 1, total))
                rc = create_account_interactive(
                    cfg=cfg,
                    otp_client=otp_client,
                    account_store=pool,
                    clipboard=clipboard,
                    prompter=prompter,
                    ui=ui,
                    max_devices=a.max_devices,
                    custom_password=a.password,
                    auto_confirm=True,
                    on_form_error_cb=_on_form_err,
                )
                if proxy_ctrl is not None and proxy_ctrl.active:
                    proxy_ctrl.report_result(success=(rc == 0), status_code=(200 if rc == 0 else None))
                if rc != 0:
                    consecutive_fails += 1
                    if total > 1 and consecutive_fails <= 3:
                        prompter.print_line(
                            "[RETRY] Luot tao tai khoan %d/%d loi -> thu lai voi proxy moi (lan %d/3)..."
                            % (idx + 1, total, consecutive_fails)
                        )
                        time.sleep(1.5)
                        continue
                    if total > 1:
                        prompter.print_line("[STOP] Dung sau %d/%d tai khoan." % (created, total))
                    return rc
                consecutive_fails = 0
                created += 1
                if created < total:
                    pool.load()
                    if a.camoufox:
                        ui.logout_current_account()
                    elif ui.is_running():
                        prompter.print_line("[MyASUS] Dong popup 'Remember ASUS ID' (neu co) & dang xuat de tao tai khoan tiep...")
                        ui.logout_current_account()
                        time.sleep(1.0)
            if total > 1:
                prompter.print_line("\n[DONE] Da tao thanh cong %d/%d tai khoan." % (created, total))
            return 0
        finally:
            if a.camoufox:
                ui.close()
            if proxy_ctrl is not None:
                proxy_ctrl.stop()
    return 0
