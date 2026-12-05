# -*- coding: utf-8 -*-
"""CLI controller and formatting helpers for ASUS account & Gmail IMAP management."""

import argparse
import os
import sys
import time

from app.application.account_usecases import create_account_interactive
from app.domain.models import DEFAULT_MAX_DEVICES
from app.domain.policies import normalize_email, normalize_sn
from app.infrastructure.gmail_imap import ConsolePrompter, GmailImapOtpProvider, WindowsClipboard
from app.infrastructure.myasus_uia import PowerShellMyAsusUiDriver
from app.infrastructure.storage import JsonAccountStore, load_otp_config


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
        tag = "FULL" if len(devs) >= limit else "OPEN"
        lines.append("  %-34s [%d/%d %-4s] (%s) devices=%s" % (
            norm, len(devs), limit, tag, rec.get("status", "active"),
            ",".join(devs) if devs else "-",
        ))
    return "\n".join(lines)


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
    ap.add_argument("--test-imap", action="store_true", help="Kiem tra ket noi Gmail IMAP")
    ap.add_argument("--wait-otp", action="store_true", help="Cho va lay ma OTP ASUS tu Gmail IMAP")
    ap.add_argument("--to", default="", help="Loc OTP gui den dia chi email cu the (alias)")
    ap.add_argument("--create-account", action="store_true", help="Tao tai khoan ASUS moi (ho tro OTP + dung cho reCAPTCHA)")
    ap.add_argument("--count", type=int, default=1, help="So tai khoan ASUS can tao lien tiep khi dung --create-account (mac dinh 1)")
    ap.add_argument("--add", default="", help="Them thu cong mot tai khoan ASUS co san vao pool (email)")
    ap.add_argument("--password", default="", help="Mat khau cho --add hoac --create-account")
    a = ap.parse_args(argv)

    pool = JsonAccountStore(a.accounts, default_max_devices=a.max_devices)
    if a.list or (not a.test_imap and not a.wait_otp and not a.create_account and not a.add):
        print(format_account_summary(pool))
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
