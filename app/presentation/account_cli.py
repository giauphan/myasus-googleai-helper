# -*- coding: utf-8 -*-
"""CLI controller and formatting helpers for ASUS account & Gmail IMAP management."""

import argparse
from concurrent.futures import ThreadPoolExecutor
import os
import sys
import time

from app.application.account_usecases import create_account_interactive
from app.domain.models import DEFAULT_MAX_DEVICES
from app.domain.policies import normalize_email, normalize_sn
from app.infrastructure.gmail_imap import ConsolePrompter, GmailImapOtpProvider, WindowsClipboard
from app.infrastructure.myasus_uia import PowerShellMyAsusUiDriver
from app.infrastructure.storage import (
    JsonAccountStore,
    JsonDeviceStateStore,
    load_eligible_subs,
    load_otp_config,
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
            os.path.join(base_dir, "eligible_models.json"),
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
    ap.add_argument("--count", type=int, default=1, help="So tai khoan ASUS can tao lien tiep khi dung --create-account (mac dinh 1)")
    ap.add_argument("--add", default="", help="Them thu cong mot tai khoan ASUS co san vao pool (email)")
    ap.add_argument("--password", default="", help="Mat khau cho --add hoac --create-account")
    a = ap.parse_args(argv)

    base_dir = os.path.dirname(os.path.abspath(a.accounts)) or os.getcwd()
    if a.doctor:
        return run_parallel_doctor(base_dir, a.config, a.accounts, a.max_devices)

    pool = JsonAccountStore(a.accounts, default_max_devices=a.max_devices)
    if a.list or (not a.test_imap and not a.wait_otp and not a.create_account and not a.add):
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

    if a.create_account:
        base_dir = os.path.dirname(os.path.abspath(a.accounts)) or os.getcwd()
        ui = PowerShellMyAsusUiDriver(base_dir=base_dir, stop_file=os.path.join(base_dir, "redeem.stop"))
        total = max(1, int(a.count or 1))
        prompter = ConsolePrompter()
        created = 0
        for idx in range(total):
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
            )
            if rc != 0:
                if total > 1:
                    prompter.print_line("[STOP] Dung sau %d/%d tai khoan." % (created, total))
                return rc
            created += 1
            if idx + 1 < total:
                pool.load()
                if ui.is_running():
                    prompter.print_line("[MyASUS] Dong popup 'Remember ASUS ID' (neu co) & dang xuat de tao tai khoan tiep...")
                    ui.logout_current_account()
                    time.sleep(1.0)
        if total > 1:
            prompter.print_line("\n[DONE] Da tao thanh cong %d/%d tai khoan." % (created, total))
        return 0
    return 0
