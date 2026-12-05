# -*- coding: utf-8 -*-
"""Account management and MyASUS account-switching use cases."""

from typing import Callable, Optional, Tuple

from app.application.ports import (
    AccountStorePort,
    ClipboardPort,
    LoggerPort,
    MyAsusUiPort,
    OtpProviderPort,
    StateStorePort,
    UserPromptPort,
)
from app.domain.models import DEFAULT_MAX_DEVICES, OtpConfig
from app.domain.policies import (
    build_account_email,
    can_account_accept_device,
    count_account_devices,
    generate_password,
    next_email_index,
    normalize_email,
)


def create_account_interactive(
    *,
    cfg: OtpConfig,
    otp_client: OtpProviderPort,
    account_store: AccountStorePort,
    clipboard: ClipboardPort,
    prompter: UserPromptPort,
    max_devices: int = DEFAULT_MAX_DEVICES,
    custom_email: str = "",
    custom_password: str = "",
) -> int:
    """Guide user through ASUS SSO sign-up (pausing for visible reCAPTCHA) and fetch IMAP OTP."""
    email_domain = (cfg.email_domain or "").strip().lower()
    prefix = (cfg.email_prefix or "asus").strip()
    email_addr = normalize_email(custom_email)
    if not email_addr:
        idx = next_email_index(
            account_store.accounts,
            base_email=cfg.gmail_user,
            email_domain=email_domain,
            prefix=prefix,
        )
        email_addr = build_account_email(
            base_email=cfg.gmail_user,
            email_domain=email_domain,
            prefix=prefix,
            index=idx,
        )

    password = (custom_password or cfg.default_account_password or "").strip()
    if not password or password == "ChangeMe_StrongPass!2026":
        password = generate_password()

    prompter.print_line("\n=== Assisted ASUS Account Registration (max %d devices) ===" % max_devices)
    prompter.print_line("Email   : %s" % email_addr)
    prompter.print_line("Password: %s" % password)
    if clipboard.copy(email_addr):
        prompter.print_line("[CLIPBOARD] Da copy EMAIL vao clipboard.")

    baseline_uid = otp_client.snapshot_cursor()
    prompter.print_line("\nBuoc 1: Tren cua so MyASUS / trinh duyet ASUS -> bam '立即註冊' (Sign up).")
    prompter.print_line("Buoc 2: Dan Email + Password, hoan thanh Google reCAPTCHA thu cong va bam gui ma OTP.")
    prompter.print_line("Password (de dan khi can): %s" % password)
    prompter.prompt("Sau khi bam gui ma OTP qua email, nhan [Enter] de tool tu doc OTP tu Gmail IMAP...")

    prompter.print_line("[IMAP] Dang cho ma OTP gui toi %s (timeout %.0fs)..." % (email_addr, cfg.otp_timeout_sec))
    code, subj, _to_hdr = otp_client.wait_for_otp(
        target_to=email_addr,
        timeout_sec=cfg.otp_timeout_sec,
        poll_interval=cfg.otp_poll_interval_sec,
        min_uid=baseline_uid,
    )
    if not code:
        prompter.print_line("[TIMEOUT] Khong thay email OTP ASUS cho %s." % email_addr)
        return 1

    copied = clipboard.copy(code)
    prompter.print_line("[OTP] Nhan duoc ma: %s%s (subject=%s)" % (
        code, " [da copy vao clipboard]" if copied else "", subj))
    ans = prompter.prompt("Nhap ma OTP tren vao form ASUS & hoan tat dang ky. Luu tai khoan vao accounts.json? [Y/n]: ").strip().lower()
    if ans in ("n", "no"):
        prompter.print_line("Da huy luu.")
        return 1
    account_store.add_or_update(email_addr, password=password, max_devices=max_devices, status="active")
    prompter.print_line("[OK] Da luu %s vao %s (max_devices=%d)." % (email_addr, account_store.path, max_devices))
    return 0


class AccountSwitcher:
    """Enforces old-owner affinity for wait_24h/owned SNs and max-N limit for new SNs."""

    def __init__(
        self,
        *,
        state_store: StateStorePort,
        account_store: AccountStorePort,
        ui: MyAsusUiPort,
        clipboard: ClipboardPort,
        logger: LoggerPort,
        prompter: UserPromptPort,
        create_account_cb: Optional[Callable[[], int]] = None,
    ):
        self.state_store = state_store
        self.account_store = account_store
        self.ui = ui
        self.clipboard = clipboard
        self.logger = logger
        self.prompter = prompter
        self.create_account_cb = create_account_cb

    def ensure_for_device(
        self,
        sn: str,
        *,
        max_per_account: int,
        current_acc: str = "",
        dry_run: bool = False,
    ) -> Tuple[str, bool]:
        srec = self.state_store.get(sn)
        owner = normalize_email(srec.get("account") or "")
        if max_per_account <= 0 and not owner:
            return current_acc or self.ui.probe_current_account(), True

        cur = normalize_email(current_acc or self.ui.probe_current_account())
        if owner:
            return self._switch_to_owner(sn, owner, cur, max_per_account=max_per_account, dry_run=dry_run)

        if (
            max_per_account > 0
            and cur
            and can_account_accept_device(
                self.account_store.accounts,
                cur,
                sn,
                state_items=self.state_store.items,
                max_devices=max_per_account,
                default_max_devices=self.account_store.default_max_devices,
            )
        ):
            self.account_store.add_or_update(cur, max_devices=max_per_account)
            return cur, True

        if dry_run:
            return cur, True

        return self._rotate_to_fresh_account(sn, cur, max_per_account=max_per_account)

    def _switch_to_owner(
        self, sn: str, owner: str, cur: str, *, max_per_account: int, dry_run: bool
    ) -> Tuple[str, bool]:
        if cur == owner:
            self.account_store.add_or_update(owner, max_devices=max(1, max_per_account))
            return owner, True
        if dry_run:
            self.logger.log("[dry-run] SN=%s yeu cau chuyen ve tai khoan cu %s (hien tai: %s)" % (sn, owner, cur or "-"))
            return owner, True

        self.logger.log("SN=%s thuoc tai khoan cu %s (hien dang dang nhap: %s) -> dang xuat de chuyen tai khoan..." % (
            sn, owner, cur or "chua dang nhap"))
        if cur:
            self.ui.logout_current_account()
        pw = self.account_store.accounts.get(owner, {}).get("password", "")
        self.prompter.print_line("\n=== CHUYEN VE TAI KHOAN CU CHO %s ===" % sn)
        self.prompter.print_line("Can dang nhap lai tai khoan : %s" % owner)
        if pw:
            self.prompter.print_line("Mat khau (trong accounts.json): %s" % pw)
            if self.clipboard.copy(pw):
                self.prompter.print_line("[CLIPBOARD] Da copy mat khau vao clipboard.")
        elif self.clipboard.copy(owner):
            self.prompter.print_line("[CLIPBOARD] Da copy email vao clipboard.")

        while True:
            ans = self.prompter.prompt(
                "Dang nhap '%s' tren MyASUS (xong reCAPTCHA neu co) roi nhan [Enter] (hoac go 'skip' de bo qua SN nay): " % owner
            ).strip().lower()
            if ans == "skip":
                return cur, False
            cur2 = self.ui.probe_current_account()
            if cur2 == owner or (not cur2 and ans == ""):
                return cur2 or owner, True
            if cur2 and cur2 != owner:
                self.prompter.print_line("[WARN] MyASUS dang dang nhap '%s', khong phai '%s'!" % (cur2, owner))

    def _rotate_to_fresh_account(self, sn: str, cur: str, *, max_per_account: int) -> Tuple[str, bool]:
        used_n = count_account_devices(self.account_store.accounts, cur, state_items=self.state_store.items) if cur else 0
        if cur:
            self.logger.log("Tai khoan '%s' da dat gioi han %d/%d thiet bi -> dang xuat de doi sang tai khoan moi..." % (
                cur, used_n, max_per_account))
            self.ui.logout_current_account()

        cand = self.account_store.next_available_account(
            sn, state_items=self.state_store.items, max_devices=max_per_account, exclude=[cur]
        )
        if cand:
            c_email = cand["email"]
            c_pw = cand.get("password", "")
            cnt = count_account_devices(self.account_store.accounts, c_email, state_items=self.state_store.items)
            self.prompter.print_line("\n=== CHUYEN SANG TAI KHOAN CON TRONG SLOT ===")
            self.prompter.print_line("Email   : %s (%d/%d may)" % (c_email, cnt, max_per_account))
            if c_pw:
                self.prompter.print_line("Password: %s" % c_pw)
                self.clipboard.copy(c_pw)
                self.prompter.print_line("[CLIPBOARD] Da copy mat khau vao clipboard.")
            else:
                self.clipboard.copy(c_email)
            ans = self.prompter.prompt(
                "Dang nhap '%s' tren MyASUS (hoan thanh reCAPTCHA neu co) roi nhan [Enter] (go 'skip' de bo qua): " % c_email
            ).strip().lower()
            if ans == "skip":
                return "", False
            cur2 = self.ui.probe_current_account() or c_email
            self.account_store.add_or_update(cur2, max_devices=max_per_account)
            return cur2, True

        self.prompter.print_line("\n=== CAN TAI KHOAN ASUS MOI (max %d may/tai khoan) ===" % max_per_account)
        if self.create_account_cb is not None:
            ans_new = self.prompter.prompt(
                "Khong con tai khoan trong slot trong accounts.json. Tao tai khoan moi bang Gmail IMAP OTP? [Y/n/skip]: "
            ).strip().lower()
            if ans_new == "skip":
                return "", False
            if ans_new in ("", "y", "yes"):
                self.create_account_cb()
                self.account_store.load()
                new_cand = self.account_store.next_available_account(
                    sn, state_items=self.state_store.items, max_devices=max_per_account, exclude=[cur]
                )
                if new_cand and new_cand.get("password"):
                    self.clipboard.copy(new_cand["password"])
                    self.prompter.print_line("[CLIPBOARD] Da copy mat khau tai khoan moi (%s)." % new_cand["email"])

        ans2 = self.prompter.prompt(
            "Dang nhap tai khoan ASUS moi tren MyASUS (hoan thanh reCAPTCHA neu co) roi nhan [Enter] (hoac 'skip'): "
        ).strip().lower()
        if ans2 == "skip":
            return "", False
        cur3 = self.ui.probe_current_account()
        if cur3:
            self.account_store.add_or_update(cur3, max_devices=max_per_account)
        return cur3, True
