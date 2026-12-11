# -*- coding: utf-8 -*-
"""CLI controller and formatting helpers for ASUS account & Gmail IMAP management."""

import argparse
from concurrent.futures import ThreadPoolExecutor
import os
import sys
import time

from app.application.account_usecases import (
    AccountSwitcher,
    add_products_batch,
    create_account_interactive,
)
from app.domain.models import DEFAULT_MAX_DEVICES
from app.domain.policies import normalize_email, normalize_sn
from app.infrastructure.asus_products_api import AsusProductsApiClient, extract_ticket_from_input
from app.infrastructure.camoufox_signup import (
    CamoufoxAsusAccountDriver,
    DEFAULT_ASUS_PRODUCT_REG_URL,
    DEFAULT_ASUS_SIGNUP_URL,
    TW_ASUS_PRODUCT_REG_URL,
    TW_ASUS_SIGNUP_URL,
)
from app.infrastructure.gmail_imap import ConsolePrompter, GmailImapOtpProvider, WindowsClipboard
from app.infrastructure.myasus_uia import PowerShellMyAsusUiDriver
from app.infrastructure.proxy_guard import (
    DEFAULT_PROXY_GUARD_URL,
    ProxySessionController,
    VALID_STRATEGIES,
    cleanup_stale_local_wininet_proxy,
    force_disable_wininet_proxy,
    normalize_proxy_pool,
)
from app.infrastructure.redis_sync import RedisCoordinator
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
        reg_val = ""
        try:
            import winreg
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Policies\Microsoft\Edge\WebView2\AdditionalBrowserArguments") as k:
                reg_val, _ = winreg.QueryValueEx(k, "*")
        except Exception:
            pass
        cdp = WebView2CdpClient()
        targets = cdp.list_targets(timeout=1.0)
        sso = cdp.find_asus_sso_targets()
        status = "OK" if sso else ("WARN" if (targets or reg_val) else "INFO")
        return status, f"port={cdp.port} targets={len(targets)} sso_pages={len(sso)} reg_policy={bool(reg_val)}"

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
            if c.default_account_password and c.default_account_password != "ChangeMe_StrongPass!2026":
                cfg_pw = c.default_account_password
        active = [k for k, v in pool.accounts.items() if v.get("status", "active") == "active"]
        missing_pw = [] if cfg_pw else [k for k in active if not v_pw(pool.accounts[k])]
        cand = pool.next_available_account(state_items=state.items if state else None, max_devices=max_devices)
        st = "WARN" if missing_pw else "OK"
        return st, f"active={len(active)} open_slot={bool(cand)} default_pw={bool(cfg_pw)} missing_pw={missing_pw or 'none'}"

    def v_pw(rec: dict) -> bool:
        return bool((rec.get("password") or "").strip())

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


def _resolve_aticket(explicit_ticket: str):
    if explicit_ticket:
        t = extract_ticket_from_input(explicit_ticket)
        if t:
            return t, "cli"
        return "", "invalid-cli"
    cdp = WebView2CdpClient()
    t, src = cdp.extract_asus_ticket()
    if t:
        return t, src
    return "", ""


def _extract_email_from_login_info(info: dict) -> str:
    res_obj = info.get("Result") if isinstance(info, dict) else None
    if isinstance(res_obj, dict):
        login_info = res_obj.get("LoginInfo") or res_obj
        if isinstance(login_info, dict):
            for key in ("Email", "ASUSID", "Account"):
                val = normalize_email(str(login_info.get(key) or ""))
                if "@" in val:
                    return val
    return ""


def _run_product_action(
    *,
    base_dir: str,
    config_path: str,
    pool: JsonAccountStore,
    account_arg: str,
    ticket_arg: str,
    website: str,
    list_products: bool,
    delete_product: str,
    delete_all: bool,
    keep_sn: str,
    dry_run: bool,
) -> int:
    target_account = normalize_email(account_arg)
    api = AsusProductsApiClient(website=website)

    ticket, src = _resolve_aticket(ticket_arg)
    acc_email = ""
    if ticket:
        try:
            acc_email = _extract_email_from_login_info(api.get_login_info(ticket))
        except Exception:
            acc_email = ""

    # If --account is specified and current ticket is missing or belongs to another account,
    # automatically switch/login MyASUS into target_account and re-extract aticket via CDP.
    if target_account and not ticket_arg and (not ticket or (acc_email and acc_email != target_account)):
        ui = PowerShellMyAsusUiDriver(base_dir=base_dir, stop_file=os.path.join(base_dir, "redeem.stop"))
        if ui.is_running():
            print(f"[SWITCH] Switching MyASUS to '{target_account}' to obtain its ASUS aticket...")
            otp_client = None
            default_pw = ""
            if os.path.exists(config_path):
                try:
                    otp_cfg = load_otp_config(config_path)
                    default_pw = otp_cfg.default_account_password or ""
                    otp_client = GmailImapOtpProvider.from_config(otp_cfg)
                except Exception:
                    pass
            state_file = os.path.join(base_dir, "device_state.json")
            state_store = JsonDeviceStateStore(state_file)
            prompter = ConsolePrompter()

            class _PrintLogger:
                def log(self, msg: str) -> None:
                    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)

            switcher = AccountSwitcher(
                state_store=state_store,
                account_store=pool,
                ui=ui,
                clipboard=WindowsClipboard(),
                logger=_PrintLogger(),
                prompter=prompter,
                otp_client=otp_client,
                default_password=default_pw,
            )
            cur_acc = normalize_email(ui.probe_current_account())
            resolved, ok_sw = switcher._switch_to_owner(
                "DELETE_PRODUCTS",
                target_account,
                cur_acc,
                max_per_account=pool.default_max_devices,
                dry_run=False,
            )
            if not ok_sw or normalize_email(resolved) != target_account:
                print(f"[ERR] Khong the chuyen sang tai khoan '{target_account}' tren MyASUS.")
                return 1
            for _ in range(5):
                ticket, src = _resolve_aticket("")
                if ticket:
                    try:
                        acc_email = _extract_email_from_login_info(api.get_login_info(ticket))
                    except Exception:
                        acc_email = ""
                    if not acc_email or acc_email == target_account:
                        break
                time.sleep(1.0)

    if not ticket:
        print(
            "[ERR] Khong tim thay ASUS aticket (32-hex). Hay dang nhap tai khoan tren MyASUS/account.asus.com "
            "(CDP port 9222) hoac truyen --ticket <aticket|cookie|path_to_har>."
        )
        return 1

    if target_account and acc_email and acc_email != target_account:
        print(
            f"[ERR] Safety stop: aticket thuoc ve '{acc_email}', KHONG phai '{target_account}'. "
            "Hay dang nhap dung tai khoan hoac truyen dung --ticket cua tai khoan do."
        )
        return 1

    effective_acc = acc_email or target_account
    print(f"[TICKET] source={src} ticket={ticket[:8]}...{ticket[-4:]} account={effective_acc or '(unknown)'}")

    if list_products or delete_all:
        try:
            products = api.list_products(ticket)
        except Exception as exc:
            print(f"[ERR] GetMyProducts failed: {exc}")
            return 1
        print(f"=== Registered Products ({len(products)}) ===")
        if not products:
            print("  (none)")
        else:
            for idx, item in enumerate(products, 1):
                brand_lbl = "ROG" if item["brand_id"] == 1 else "ASUS"
                print(f"  [{idx:2d}] {item['sn']:<16} {brand_lbl:<4} {item['model']}")
        if list_products and not delete_all and not delete_product:
            return 0
    else:
        products = []

    target_sns = []
    if delete_product:
        for raw_sn in delete_product.replace(";", ",").split(","):
            s = normalize_sn(raw_sn)
            if s and s not in target_sns:
                target_sns.append(s)
    elif delete_all:
        keep_set = {normalize_sn(x) for x in keep_sn.replace(";", ",").split(",") if normalize_sn(x)}
        for item in products:
            s = normalize_sn(item.get("sn") or "")
            if s and s not in keep_set and s not in target_sns:
                target_sns.append(s)

    if not target_sns:
        print("[INFO] Khong co SN nao can xoa.")
        return 0

    deleted_ok = []
    failed = []
    for sn in target_sns:
        if dry_run:
            print(f"  [DRY-RUN] Would delete SN={sn}")
            continue
        try:
            ok, resp = api.delete_product(ticket, sn)
        except Exception as exc:
            print(f"  [FAIL] SN={sn}: {exc}")
            failed.append(sn)
            continue
        if ok:
            print(f"  [OK  ] Deleted SN={sn} (StatusCode={resp.get('StatusCode')}, Message={resp.get('Message')})")
            deleted_ok.append(sn)
        else:
            print(f"  [FAIL] SN={sn}: {resp}")
            failed.append(sn)

    if deleted_ok:
        deleted_set = set(deleted_ok)
        changed = False
        for email_key, rec in pool.accounts.items():
            if effective_acc and normalize_email(email_key) != effective_acc:
                continue
            devs = rec.get("devices") or []
            new_devs = [d for d in devs if normalize_sn(d) not in deleted_set]
            if len(new_devs) != len(devs):
                rec["devices"] = new_devs
                changed = True
        if changed:
            pool.save()
            print(f"[SYNC] Updated {pool.path}: removed {len(deleted_ok)} deleted SN(s) from local pool.")

        state_file = os.path.join(base_dir, "device_state.json")
        if os.path.exists(state_file):
            state_store = JsonDeviceStateStore(state_file)
            reset_sns = []
            kept_redeemed = []
            state_dirty = False
            for sn in deleted_ok:
                rec = state_store.items.get(sn)
                if not rec:
                    continue
                if rec.get("status") == "redeemed":
                    # Keep redeemed status & link cached so redeem_worker never re-adds it to another account,
                    # but clear old registration binding so playgamelade7 stays cleared (0/2).
                    if rec.get("registered") or rec.get("account"):
                        rec["registered"] = False
                        rec["account"] = ""
                        state_dirty = True
                    kept_redeemed.append(sn)
                    continue
                if effective_acc and rec.get("account") and normalize_email(rec.get("account")) != effective_acc:
                    continue
                del state_store.items[sn]
                reset_sns.append(sn)
                state_dirty = True
            if state_dirty:
                state_store.save()
            if reset_sns:
                print(
                    f"[SYNC] Reset {len(reset_sns)} SN(s) in {state_file} back to 'new' "
                    f"so redeem_worker.py will re-register them on fresh accounts: {', '.join(reset_sns)}"
                )
            if kept_redeemed:
                print(
                    f"[SYNC] Kept {len(kept_redeemed)} already-redeemed SN(s) cached as 'redeemed' "
                    f"(will NOT be added to any other account): {', '.join(kept_redeemed)}"
                )

    print(f"Summary: deleted={len(deleted_ok)}, failed={len(failed)}" + (" (dry-run)" if dry_run else ""))
    return 0 if not failed else 1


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
    ap.add_argument("--proxy-guard", action="store_true", help="Bat proxy qua Toolcase Gateway Proxy Guard")
    ap.add_argument("--proxy-guard-url", default="", help="URL Proxy Guard (mac dinh: %s)" % DEFAULT_PROXY_GUARD_URL)
    ap.add_argument("--proxy-country", default="", help="Ma quoc gia ISO 2 ky tu cho Proxy Guard, hoac nhieu ma cach nhau dau phay de round-robin (vd: VN,US,JP,UK)")
    ap.add_argument("--proxy-strategy", default="", choices=[""] + list(VALID_STRATEGIES), help="Chien luoc xoay proxy")
    ap.add_argument("--proxy-pool", default="", help="Loc pool Proxy Guard (vd: residential, surfshark, static_ip, hoac all de bo loc)")
    ap.add_argument("--proxy-round-robin", action="store_true", help="Xoay vong qua tung proxy trong pool (mac dinh bat theo accounts_config.json)")
    ap.add_argument("--no-proxy-round-robin", action="store_true", help="Tat round-robin, giu 1 proxy cho den khi loi")
    ap.add_argument("--proxy-tag", default="", help="Loc tag Proxy Guard (vd: residential, static_ip)")
    ap.add_argument("--proxy-session", default="", help="Session ID sticky cho Proxy Guard")
    ap.add_argument("--proxy-mode", choices=["", "upstream", "module"], default="", help="Che do proxy (upstream/module)")
    ap.add_argument("--proxy", default="", help="Proxy du phong/truc tiep")
    ap.add_argument("--proxy-file", default="", help="File danh sach proxy du phong")
    ap.add_argument("--no-system-proxy", action="store_true", help="Khong cai WinINET system proxy")
    ap.add_argument("--no-proxy", action="store_true", help="Tat proxy ngay ca khi proxy.enabled=true trong accounts_config.json")
    ap.add_argument("--check-proxy", action="store_true", help="Kiem tra lay proxy & exit IP roi thoat")
    a = ap.parse_args(argv)

    cfg_proxy = load_otp_config(a.config).proxy
    cli_pg = bool(a.proxy_guard or a.proxy_guard_url or a.proxy_country or a.proxy_pool or a.proxy_tag or a.proxy_round_robin)
    cfg_enabled = bool(cfg_proxy and cfg_proxy.enabled)
    proxy_enabled = (not a.no_proxy) and bool(cli_pg or a.proxy or a.proxy_file or a.check_proxy or cfg_enabled)
    proxy_ctrl = None
    if proxy_enabled:
        base_cfg_dir = infer_project_root(a.config)
        eff_use_pg = cli_pg or (bool(cfg_proxy.use_proxy_guard) if cfg_proxy else False) or (a.check_proxy and not a.proxy and not a.proxy_file)
        eff_fb_proxy = a.proxy or (cfg_proxy.fallback_proxy if cfg_proxy else "")
        eff_fb_file = a.proxy_file or (cfg_proxy.fallback_file if cfg_proxy else "")
        if eff_fb_file and not os.path.isabs(eff_fb_file):
            eff_fb_file = os.path.join(base_cfg_dir, eff_fb_file)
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
            apply_system_proxy=(not a.no_system_proxy) and (not a.check_proxy) and (not a.camoufox) and (not a.add_products) and (not a.cookie_login) and (cfg_proxy.apply_system_proxy if cfg_proxy else True),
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
        try:
            rc_prod = _run_product_action(
                base_dir=base_dir,
                config_path=a.config,
                pool=pool,
                account_arg=a.account,
                ticket_arg=a.ticket,
                website=a.website,
                list_products=a.list_products,
                delete_product=a.delete_product,
                delete_all=a.delete_all_products,
                keep_sn=a.keep_sn,
                dry_run=a.dry_run,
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

    cfg = load_otp_config(a.config)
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
        relay_url = proxy_ctrl._relay.local_url if (proxy_ctrl is not None and proxy_ctrl.active) else ""
        entry_url = (a.product_reg_url or "").strip() or (TW_ASUS_PRODUCT_REG_URL if a.tw else DEFAULT_ASUS_PRODUCT_REG_URL)
        browser = CamoufoxAsusAccountDriver(headless=a.headless, proxy_server=relay_url)
        try:
            ok_login, det = browser.login_account(
                email_target,
                pw,
                login_url=entry_url,
                otp_client=otp_client,
                otp_timeout_sec=cfg.otp_timeout_sec,
                otp_poll_interval=cfg.otp_poll_interval_sec,
            )
            if not ok_login:
                print("[ERR] Camoufox dang nhap that bai: %s" % det)
                return 1
            cookies = browser.export_cookies()
        finally:
            browser.close()
            if proxy_ctrl is not None:
                proxy_ctrl.stop()
        print("[COOKIE-LOGIN] Lay duoc %d cookie *.asus.com tu Camoufox." % len(cookies))
        ui = PowerShellMyAsusUiDriver(base_dir=base_dir, stop_file=os.path.join(base_dir, "redeem.stop"))
        ok_my, det_my = ui.login_via_cookies(email_target, pw, cookies)
        print("[COOKIE-LOGIN] %s -> %s (%s)" % (email_target, "OK" if ok_my else "FAIL", det_my))
        if ok_my:
            print("Tiep theo: python .\\redeem_worker.py --proxy-guard --device-delay 3 --post-reg-wait 5 --transient-retries 2 --transient-delay 8")
        return 0 if ok_my else 1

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
            # Camoufox uses real Firefox TLS; skip Python urllib sso_url probe (CloudFront resets urllib on VPN IPs).
            ok_proxy, proxy_detail = proxy_ctrl.start_and_verify(check_sso=False)
            if not ok_proxy:
                prompter.print_line(f"[PROXY] Pre-flight check FAILED ({proxy_detail}) -> chay khong proxy (none).")
                proxy_ctrl = None

        redis_coord = None
        if not a.no_redis:
            env_redis_url = (os.environ.get("MYASUS_REDIS_URL") or os.environ.get("REDIS_URL") or "").strip()
            cfg_redis = cfg.redis
            eff_redis_url = env_redis_url or (cfg_redis.url if (cfg_redis and cfg_redis.enabled) else "")
            if eff_redis_url:
                redis_coord = RedisCoordinator(
                    url=eff_redis_url,
                    prefix=(cfg_redis.prefix if cfg_redis else "myasus") or "myasus",
                    lock_ttl_sec=(cfg_redis.lock_ttl_sec if cfg_redis else 300),
                )
                redis_coord.connect()

        eff_reg_url = (a.product_reg_url or "").strip() or (TW_ASUS_PRODUCT_REG_URL if a.tw else DEFAULT_ASUS_PRODUCT_REG_URL)
        relay_url = proxy_ctrl._relay.local_url if (proxy_ctrl is not None and proxy_ctrl.active) else ""
        browser = CamoufoxAsusAccountDriver(
            headless=a.headless,
            proxy_server=relay_url,
        )
        prompter.print_line("[CAMOUFOX] Add Products -> %s%s" % (eff_reg_url, f" (proxy={relay_url})" if relay_url else " (direct)"))

        def _on_add_products_rotate(reason: str) -> bool:
            nonlocal proxy_ctrl
            if proxy_ctrl is None or not proxy_ctrl.active:
                return False
            rotated = proxy_ctrl.rotate(reason=reason, exclude_current=True)
            if rotated:
                browser.reset_context()
                return True
            if "proxy_err" in (reason or "").lower() or "PAGE_ERROR_PROXY_FAILED" in (reason or ""):
                proxy_ctrl.stop()
                proxy_ctrl = None
                browser.close()
                browser.proxy_server = ""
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
            relay_url = proxy_ctrl._relay.local_url if (proxy_ctrl is not None and proxy_ctrl.active) else ""
            ui = CamoufoxAsusAccountDriver(
                signup_url=eff_signup_url,
                headless=a.headless,
                proxy_server=relay_url,
            )
            prompter.print_line("[CAMOUFOX] Su dung %s%s" % (eff_signup_url, f" (proxy={relay_url})" if relay_url else " (direct)"))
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
                        if hasattr(ui, "close"):
                            ui.close()
                        ui.proxy_server = ""
                        prompter.print_line("[PROXY] Camoufox loi proxy -> da TAT proxy & chuyen sang direct.")
                    return
                if "RATE_LIMIT_WAIT_60S" in (reason or ""):
                    if proxy_ctrl is not None and proxy_ctrl.active:
                        rotated = proxy_ctrl.rotate(reason="rate_limit_60s:signup")
                        if a.camoufox and hasattr(ui, "reset_context"):
                            ui.reset_context()
                        if rotated:
                            prompter.print_line("[PROXY] ASUS rate-limit 1 phut -> da doi sang IP proxy moi & reset session.")
                            return
                    prompter.print_line("[RATE-LIMIT] ASUS bao cho 1 phut (khong co IP proxy moi) -> tam nghi 65s...")
                    time.sleep(65.0)
                    return
                if proxy_ctrl is not None and proxy_ctrl.active:
                    proxy_ctrl.report_result(success=False)
                    proxy_ctrl.rotate(reason=f"form_err:{reason}")
                    if a.camoufox and hasattr(ui, "reset_context"):
                        ui.reset_context()

            while created < total:
                idx = created
                if (idx > 0 or consecutive_fails > 0) and proxy_ctrl is not None and proxy_ctrl.active:
                    proxy_ctrl.rotate(reason=f"create_account:{idx + 1}", exclude_current=True)
                    if a.camoufox and hasattr(ui, "reset_context"):
                        ui.reset_context()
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
                        prompter.print_line("[RETRY] Luot tao tai khoan %d/%d loi -> thu lai voi proxy moi (lan %d/3)..." % (
                            idx + 1, total, consecutive_fails))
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
            if a.camoufox and hasattr(ui, "close"):
                ui.close()
            if proxy_ctrl is not None:
                proxy_ctrl.stop()
    return 0
