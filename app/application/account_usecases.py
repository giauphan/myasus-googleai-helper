# -*- coding: utf-8 -*-
"""Account management and MyASUS account-switching use cases."""

import threading
import time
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
from app.domain.models import DEFAULT_MAX_DEVICES, DeviceStatus, OtpConfig
from app.domain.policies import (
    build_timestamped_account_email,
    can_account_accept_device,
    count_account_devices,
    generate_password,
    normalize_email,
)


def create_account_interactive(
    *,
    cfg: OtpConfig,
    otp_client: OtpProviderPort,
    account_store: AccountStorePort,
    clipboard: ClipboardPort,
    prompter: UserPromptPort,
    ui: Optional[MyAsusUiPort] = None,
    max_devices: int = DEFAULT_MAX_DEVICES,
    custom_email: str = "",
    custom_password: str = "",
    auto_confirm: bool = False,
) -> int:
    """Guide user through ASUS SSO sign-up (pausing for visible reCAPTCHA) and fetch IMAP OTP."""
    email_domain = (cfg.email_domain or "").strip().lower()
    prefix = (cfg.email_prefix or "asus").strip()
    fixed_email = normalize_email(custom_email)

    password = (custom_password or cfg.default_account_password or "").strip()
    if not password or password == "ChangeMe_StrongPass!2026":
        password = generate_password()

    def _pick_next_email() -> str:
        if fixed_email:
            return fixed_email
        return build_timestamped_account_email(
            account_store.accounts,
            base_email=cfg.gmail_user,
            email_domain=email_domain,
            prefix=prefix,
        )

    email_addr = _pick_next_email()
    prompter.print_line("\n=== Assisted ASUS Account Registration (max %d devices) ===" % max_devices)
    prompter.print_line("Email   : %s" % email_addr)
    prompter.print_line("Password: %s" % password)
    if clipboard.copy(email_addr):
        prompter.print_line("[CLIPBOARD] Da copy EMAIL vao clipboard.")

    baseline_uid = otp_client.snapshot_cursor()
    ui_active = bool(ui is not None and ui.is_running())
    ui_prepared = False
    ui_detail = ""
    if ui is not None:
        if ui_active and normalize_email(ui.probe_current_account()):
            prompter.print_line("[MyASUS] Dang dang xuat tai khoan hien tai de mo form dang ky...")
            ui.logout_current_account()
        max_email_tries = 1 if fixed_email else 20
        for _try in range(max_email_tries):
            ui_prepared, ui_detail = ui.prepare_register_form(email_addr, password)
            if ui_prepared or ui_detail != "EMAIL_EXISTS":
                break
            prompter.print_line("[MyASUS] Email '%s' da duoc dang ky ASUS/ROG truoc do -> danh dau 'existing' va thu email ke tiep..." % email_addr)
            account_store.add_or_update(
                email_addr,
                max_devices=max_devices,
                status="existing",
                note="already registered as ASUS/ROG account",
            )
            if fixed_email:
                return 1
            email_addr = _pick_next_email()
            prompter.print_line("Email moi: %s" % email_addr)
            clipboard.copy(email_addr)
        if ui_detail == "EMAIL_EXISTS":
            prompter.print_line("[ERR] Khong tim duoc email chua dang ky sau %d lan thu." % max_email_tries)
            return 1

    if ui_prepared:
        prompter.print_line("\n[MyASUS] Da tu dien form dang ky (%s)." % (ui_detail or "OK"))
        prompter.print_line("Chi can kiem tra Birthday/checkbox (neu thieu) -> bam '加入帳號'")
    else:
        clipboard.copy(email_addr)
        msg_hint = ui_detail or ("Chua tim thay form dang ky." if ui_active else "MyASUS/cua so dang ky chua mo.")
        prompter.print_line("\n[MyASUS UI] %s" % msg_hint)
        prompter.print_line("Buoc 1: Tren MyASUS / trinh duyet ASUS -> mo '立即註冊' (Sign up).")
        prompter.print_line("Buoc 2: Dan Email + Password, chon Birthday, tick checkbox va bam '加入帳號'.")
        prompter.print_line("Password (de dan khi can): %s" % password)

    prompter.print_line("\n[IMAP] Dang TU DONG lang nghe OTP gui toi %s (khong can nhan Enter; timeout %.0fs)..." % (
        email_addr, cfg.otp_timeout_sec))
    code = ""
    subj = ""
    while not code:
        code, subj, _to_hdr = otp_client.wait_for_otp(
            target_to=email_addr,
            timeout_sec=cfg.otp_timeout_sec,
            poll_interval=cfg.otp_poll_interval_sec,
            min_uid=baseline_uid,
        )
        if code:
            break
        retry_ans = prompter.prompt(
            "[TIMEOUT %.0fs] Chua thay OTP cho %s. Nhan [Enter] de cho tiep, nhap ma OTP thu cong, hoac go 'q' de huy: " % (
                cfg.otp_timeout_sec, email_addr)
        ).strip()
        if retry_ans.lower() in ("q", "quit", "skip", "n", "no"):
            return 1
        if retry_ans.isdigit() and 4 <= len(retry_ans) <= 8:
            code = retry_ans
            subj = "manual-input"
            break

    filled_ui = False
    if ui_active and ui is not None:
        filled_ui = ui.fill_otp_code(code)
    copied = clipboard.copy(code)
    tags = []
    if filled_ui:
        tags.append("da tu dien & submit OTP")
    if copied:
        tags.append("da copy vao clipboard")
    tag_str = (" [" + ", ".join(tags) + "]") if tags else ""
    prompter.print_line("[OTP] Nhan duoc ma: %s%s (subject=%s)" % (code, tag_str, subj))
    if auto_confirm:
        if ui is not None and filled_ui:
            norm_new = normalize_email(email_addr)
            wait_end = time.time() + 12.0
            while time.time() < wait_end:
                if normalize_email(ui.probe_current_account()) == norm_new:
                    break
                time.sleep(1.5)
    else:
        ans = prompter.prompt("Hoan tat xac thuc OTP tren form ASUS. Luu tai khoan vao accounts.json? [Y/n]: ").strip().lower()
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
        otp_client: Optional[OtpProviderPort] = None,
        otp_timeout_sec: float = 120.0,
        otp_poll_interval_sec: float = 3.0,
        default_password: str = "",
        managed_domain: str = "",
    ):
        self.state_store = state_store
        self.account_store = account_store
        self.ui = ui
        self.clipboard = clipboard
        self.logger = logger
        self.prompter = prompter
        self.create_account_cb = create_account_cb
        self.otp_client = otp_client
        self.otp_timeout_sec = float(otp_timeout_sec or 120.0)
        self.otp_poll_interval_sec = float(otp_poll_interval_sec or 3.0)
        self.default_password = (default_password or "").strip()
        self.managed_domain = (managed_domain or "").strip().lstrip("@").lower()
        self._skipped_owners = set()
        self._delivered_otps = set()

    def _probe_account_and_sso(self) -> Tuple[str, str]:
        probe_fn = getattr(self.ui, "probe_sso_state", None)
        if callable(probe_fn):
            try:
                acct, sso_state = probe_fn()
                return normalize_email(acct), (sso_state or "none")
            except Exception:
                pass
        return normalize_email(self.ui.probe_current_account()), "none"

    def _snapshot_otp_cursor(self) -> Optional[int]:
        if self.otp_client is None:
            return None
        try:
            return self.otp_client.snapshot_cursor()
        except Exception:
            return None

    def _deliver_login_otp(self, target_email: str, code: str, subj: str) -> None:
        norm_target = normalize_email(target_email)
        self._delivered_otps.add((norm_target, code))
        filled = False
        try:
            filled = self.ui.fill_otp_code(code)
        except Exception:
            filled = False
        copied = self.clipboard.copy(code)
        tags = []
        if filled:
            tags.append("da tu dien & submit OTP")
        if copied:
            tags.append("da copy vao clipboard")
        tag_str = (" [" + ", ".join(tags) + "]") if tags else ""
        self.prompter.print_line(
            "\n[OTP LOGIN] Ma OTP cho %s: %s%s (subject=%s) -> dang cho MyASUS hoan tat dang nhap (hoac nhan [Enter]):"
            % (target_email, code, tag_str, subj)
        )

    def _fetch_and_fill_login_otp(self, target_email: str, baseline_uid: Optional[int]) -> bool:
        if self.otp_client is None:
            self.prompter.print_line("[WARN] Chua cau hinh Gmail IMAP trong accounts_config.json.")
            return False
        self.prompter.print_line("[IMAP] Dang quet ma OTP dang nhap cho %s..." % target_email)
        try:
            code, subj, _ = self.otp_client.wait_for_otp(
                target_to=target_email,
                timeout_sec=min(45.0, self.otp_timeout_sec),
                poll_interval=self.otp_poll_interval_sec,
                min_uid=baseline_uid,
            )
        except Exception as exc:
            self.prompter.print_line("[WARN] Loi doc Gmail IMAP: %s" % exc)
            return False
        if not code:
            self.prompter.print_line("[TIMEOUT] Chua thay email OTP dang nhap cho %s." % target_email)
            return False
        self._deliver_login_otp(target_email, code, subj)
        return True

    def _prompt_with_auto_otp(self, target_email: str, prompt_text: str, baseline_uid: Optional[int]) -> str:
        """Wait for user prompt while watching Gmail IMAP in background for any login OTP."""
        if self.otp_client is None or baseline_uid is None:
            return self.prompter.prompt(prompt_text)

        stop_ev = threading.Event()
        norm_target = normalize_email(target_email)

        def _watcher():
            if stop_ev.wait(1.2):
                return
            elapsed = 1.2
            while not stop_ev.is_set() and elapsed < self.otp_timeout_sec:
                try:
                    code, subj, _ = self.otp_client.wait_for_otp(
                        target_to=target_email,
                        timeout_sec=4.0,
                        poll_interval=2.0,
                        min_uid=baseline_uid,
                    )
                except Exception:
                    return
                if stop_ev.is_set():
                    return
                if code and (norm_target, code) not in self._delivered_otps:
                    self._deliver_login_otp(target_email, code, subj)
                    return
                if code:
                    if stop_ev.wait(2.5):
                        return
                    elapsed += 2.5
                else:
                    elapsed += 4.0

        t = threading.Thread(target=_watcher, name="login-otp-watcher", daemon=True)
        t.start()
        p_until = getattr(self.prompter, "prompt_until", None)
        try:
            if callable(p_until):
                return p_until(prompt_text, stop_check=lambda: normalize_email(self.ui.probe_current_account()) == norm_target)
            return self.prompter.prompt(prompt_text)
        finally:
            stop_ev.set()

    def _auto_wait_login_when_pw_known(
        self,
        target_email: str,
        otp_cursor: Optional[int],
        password: str = "",
        max_wait_sec: float = 22.0,
    ) -> str:
        """Wait for clicked Login to complete redirect, retry click once if still on login, or auto-fill Gmail OTP."""
        norm_target = normalize_email(target_email)
        if not self.ui.is_running():
            return ""
        started_at = time.time()
        cur0, sso_state = self._probe_account_and_sso()
        if cur0 == norm_target:
            return cur0

        deadline = started_at + max(12.0, float(max_wait_sec))
        otp_delivered = False
        extended_for_otp = False
        retried_click = False
        last_click_ts = started_at

        while time.time() < deadline:
            if sso_state == "otp" and self.otp_client is not None and otp_cursor is not None and not extended_for_otp:
                extended_for_otp = True
                deadline = max(deadline, time.time() + min(60.0, self.otp_timeout_sec))
                self.logger.log("MyASUS yeu cau OTP dang nhap cho '%s' -> dang tu dong doi ma OTP tu Gmail..." % norm_target)

            if self.otp_client is not None and otp_cursor is not None and not otp_delivered:
                try:
                    code, _subj, _ = self.otp_client.wait_for_otp(
                        target_to=norm_target,
                        timeout_sec=3.5,
                        poll_interval=1.5,
                        min_uid=otp_cursor,
                    )
                except Exception:
                    code = ""
                if code and (norm_target, code) not in self._delivered_otps:
                    otp_delivered = True
                    self._delivered_otps.add((norm_target, code))
                    filled = False
                    try:
                        filled = self.ui.fill_otp_code(code)
                    except Exception:
                        filled = False
                    self.clipboard.copy(code)
                    self.logger.log(
                        "Da tu dong lay%s OTP (%s) cho '%s'."
                        % (", dien & submit" if filled else " & copy", code, norm_target)
                    )
                    deadline = max(deadline, time.time() + 18.0)
            else:
                time.sleep(1.5)

            cur_now, sso_state = self._probe_account_and_sso()
            if cur_now == norm_target:
                return cur_now
            if not otp_delivered and sso_state == "login" and (time.time() - last_click_ts) >= 8.0:
                if not retried_click and password:
                    retried_click = True
                    last_click_ts = time.time()
                    self.logger.log("MyASUS van o form dang nhap cho '%s' -> tu dong thu bam '登入' lai 1 lan..." % norm_target)
                    try:
                        self.ui.prepare_login_form(norm_target, password)
                    except Exception:
                        pass
                    deadline = max(deadline, time.time() + 14.0)
                    continue
                break
        return ""

    def _resolve_password(self, email_addr: str) -> str:
        norm = normalize_email(email_addr)
        pw = (self.account_store.accounts.get(norm, {}).get("password") or "").strip()
        if pw:
            return pw
        if self.default_password and self.default_password != "ChangeMe_StrongPass!2026":
            return self.default_password
        return ""

    def _touch_account(self, email_addr: str, max_per_account: int) -> None:
        norm = normalize_email(email_addr)
        if not norm:
            return
        limit = None if norm in self.account_store.accounts else max(1, max_per_account)
        self.account_store.add_or_update(norm, max_devices=limit)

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
        if owner and owner in self._skipped_owners:
            self.logger.log("Bo qua SN=%s vi tai khoan cu '%s' da duoc chon skip trong phien nay." % (sn, owner))
            return normalize_email(current_acc), False

        if max_per_account <= 0 and not owner:
            return current_acc or self.ui.probe_current_account(), True

        cur = normalize_email(current_acc or self.ui.probe_current_account())
        if owner:
            return self._switch_to_owner(sn, owner, cur, max_per_account=max_per_account, dry_run=dry_run)

        if srec.get("status") == DeviceStatus.OTHER_ACCOUNT:
            return cur, True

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
            self._touch_account(cur, max_per_account)
            return cur, True

        if dry_run:
            return cur, True

        return self._rotate_to_fresh_account(sn, cur, max_per_account=max_per_account)

    def _try_switch_or_prepare_login(self, target_email: str, password: str, cur: str) -> Tuple[bool, bool, str]:
        """Try switching via cached SSO dropdown first; otherwise logout and prefill login form."""
        norm_target = normalize_email(target_email)
        switched, cur_after = self.ui.switch_cached_account(norm_target)
        cur_after_norm = normalize_email(cur_after)
        if switched and (cur_after_norm or normalize_email(self.ui.probe_current_account())) == norm_target:
            return True, False, norm_target

        active = cur_after_norm or normalize_email(cur)
        if active and active != norm_target:
            self.ui.logout_current_account()

        prepped, detail_or_acc = self.ui.prepare_login_form(norm_target, password)
        maybe_acc = normalize_email(detail_or_acc)
        if "@" in maybe_acc and " " not in maybe_acc and maybe_acc == norm_target:
            return True, True, maybe_acc
        return False, prepped, (detail_or_acc or "")

    def _switch_to_owner(
        self, sn: str, owner: str, cur: str, *, max_per_account: int, dry_run: bool
    ) -> Tuple[str, bool]:
        if cur == owner:
            self._touch_account(owner, max_per_account)
            return owner, True
        if dry_run:
            self.logger.log("[dry-run] SN=%s yeu cau chuyen ve tai khoan cu %s (hien tai: %s)" % (sn, owner, cur or "-"))
            return owner, True

        self.logger.log("SN=%s thuoc tai khoan cu %s (hien dang dang nhap: %s) -> dang chuyen tai khoan..." % (
            sn, owner, cur or "chua dang nhap"))
        pw = self._resolve_password(owner)
        otp_cursor = self._snapshot_otp_cursor()
        switched, prepped, ui_detail = self._try_switch_or_prepare_login(owner, pw, cur)
        if switched:
            self.logger.log("Da chuyen nhanh sang tai khoan cu '%s' qua MyASUS SSO." % owner)
            self._touch_account(owner, max_per_account)
            return owner, True

        if pw and prepped:
            auto_acc = self._auto_wait_login_when_pw_known(owner, otp_cursor, password=pw)
            if auto_acc == owner:
                self.logger.log("Da tu dong dang nhap '%s' thanh cong." % owner)
                self._touch_account(owner, max_per_account)
                return owner, True

        self.prompter.print_line("\n=== CHUYEN VE TAI KHOAN CU CHO %s ===" % sn)
        self.prompter.print_line("Can dang nhap lai tai khoan : %s" % owner)
        if pw:
            self.clipboard.copy(pw)
        elif self.clipboard.copy(owner):
            self.prompter.print_line("[CLIPBOARD] Da copy email vao clipboard (go 'pw:<mat_khau>' de luu & tu dien password).")
        if prepped:
            self.prompter.print_line("[MyASUS] Da tu dien Email%s (%s)." % (
                " + Password + Remember me" if pw else " + Remember me", ui_detail or "OK"))
        elif ui_detail:
            self.prompter.print_line("[MyASUS UI] %s" % ui_detail)
        if not pw and self.otp_client is not None:
            self.prompter.print_line("[IMAP] Dang tu dong canh OTP dang nhap cho %s." % owner)

        while True:
            hint_opts = "go 'otp' quet OTP, 'skip' bo qua" if pw else "go 'otp' quet OTP, 'pw:<pass>' dien pass, 'skip' bo qua"
            raw_ans = self._prompt_with_auto_otp(
                owner,
                "Bam '登入' cho '%s' tren MyASUS roi nhan [Enter] (%s): " % (owner, hint_opts),
                otp_cursor,
            ).strip()
            low_ans = raw_ans.lower()
            if low_ans == "skip":
                self._skipped_owners.add(owner)
                return normalize_email(self.ui.probe_current_account()), False
            if low_ans == "otp":
                self._fetch_and_fill_login_otp(owner, otp_cursor)
                continue
            if raw_ans.startswith("pw:") and len(raw_ans) > 3:
                pw = raw_ans[3:].strip()
                self.account_store.add_or_update(owner, password=pw)
                self.clipboard.copy(pw)
                otp_cursor = self._snapshot_otp_cursor()
                ok_fill, det = self.ui.prepare_login_form(owner, pw)
                self.prompter.print_line("[OK] Da luu password cho %s va %s (%s)." % (
                    owner, "tu dien & bam 登入 tren MyASUS" if ok_fill else "copy vao clipboard", det or "OK"))
                if ok_fill:
                    auto_after_pw = self._auto_wait_login_when_pw_known(owner, otp_cursor, password=pw)
                    if auto_after_pw == owner:
                        self.logger.log("Da tu dong dang nhap '%s' thanh cong." % owner)
                        self._touch_account(owner, max_per_account)
                        return owner, True
                continue
            cur2 = normalize_email(self.ui.probe_current_account())
            if cur2 == owner or low_ans == "force":
                resolved = cur2 or owner
                self._touch_account(resolved, max_per_account)
                return resolved, True
            if cur2 and cur2 != owner:
                self.prompter.print_line("[WARN] MyASUS dang dang nhap '%s', khong phai '%s'!" % (cur2, owner))
            else:
                self.prompter.print_line("[WARN] Chua thay '%s' dang nhap tren MyASUS (bam '登入' & dong popup Remember ID, hoac go 'force' / 'skip')." % owner)

    def _rotate_to_fresh_account(self, sn: str, cur: str, *, max_per_account: int) -> Tuple[str, bool]:
        used_n = count_account_devices(self.account_store.accounts, cur, state_items=self.state_store.items) if cur else 0
        if cur:
            self.logger.log("Tai khoan '%s' da dat gioi han %d/%d thiet bi -> dang doi sang tai khoan khac..." % (
                cur, used_n, max_per_account))

        cand = self.account_store.next_available_account(
            sn, state_items=self.state_store.items, max_devices=max_per_account, exclude=[cur]
        )
        if cand:
            c_email = cand["email"]
            c_pw = cand.get("password") or self._resolve_password(c_email)
            otp_cursor = self._snapshot_otp_cursor()
            switched, prepped, ui_detail = self._try_switch_or_prepare_login(c_email, c_pw, cur)
            if switched:
                self.logger.log("Da chuyen nhanh sang tai khoan '%s' qua MyASUS SSO." % c_email)
                self._touch_account(c_email, max_per_account)
                return c_email, True

            if c_pw and prepped:
                auto_acc2 = self._auto_wait_login_when_pw_known(c_email, otp_cursor, password=c_pw)
                if auto_acc2 == normalize_email(c_email):
                    self.logger.log("Da tu dong dang nhap '%s' thanh cong." % c_email)
                    self._touch_account(c_email, max_per_account)
                    return normalize_email(c_email), True

            cnt = count_account_devices(self.account_store.accounts, c_email, state_items=self.state_store.items)
            self.prompter.print_line("\n=== CHUYEN SANG TAI KHOAN CON TRONG SLOT ===")
            self.prompter.print_line("Email   : %s (%d/%d may)" % (c_email, cnt, max_per_account))
            if c_pw:
                self.clipboard.copy(c_pw)
            else:
                self.clipboard.copy(c_email)
            if prepped:
                self.prompter.print_line("[MyASUS] Da tu dien Email%s (%s)." % (
                    " + Password + Remember me" if c_pw else " + Remember me", ui_detail or "OK"))
            elif ui_detail:
                self.prompter.print_line("[MyASUS UI] %s" % ui_detail)
            if not c_pw and self.otp_client is not None:
                self.prompter.print_line("[IMAP] Dang tu dong canh OTP dang nhap cho %s." % c_email)
            while True:
                ans = self._prompt_with_auto_otp(
                    c_email,
                    "Bam '登入' cho '%s' tren MyASUS roi nhan [Enter] (go 'otp' quet lai OTP, 'skip' de bo qua): " % c_email,
                    otp_cursor,
                ).strip().lower()
                if ans == "skip":
                    return normalize_email(self.ui.probe_current_account()), False
                if ans == "otp":
                    self._fetch_and_fill_login_otp(c_email, otp_cursor)
                    continue
                cur2 = normalize_email(self.ui.probe_current_account())
                if cur2 and can_account_accept_device(
                    self.account_store.accounts, cur2, sn,
                    state_items=self.state_store.items, max_devices=max_per_account,
                    default_max_devices=self.account_store.default_max_devices,
                ):
                    self._touch_account(cur2, max_per_account)
                    return cur2, True
                if ans == "force":
                    self._touch_account(c_email, max_per_account)
                    return c_email, True
                self.prompter.print_line("[WARN] Chua thay tai khoan hop le dang nhap (hien tai: %s). Hoan tat dang nhap roi Enter, hoac go 'force'/'skip'." % (cur2 or "chua dang nhap"))

        if cur:
            self.ui.logout_current_account()
        self.prompter.print_line("\n=== CAN TAI KHOAN ASUS MOI (max %d may/tai khoan) ===" % max_per_account)
        new_email_hint = ""
        otp_cursor_post = self._snapshot_otp_cursor()
        if self.create_account_cb is not None:
            self.logger.log("Khong con tai khoan trong slot trong accounts.json -> tu dong tao tai khoan ASUS moi bang Gmail IMAP OTP...")
            try:
                self.create_account_cb()
            except Exception as exc:
                self.prompter.print_line("[WARN] Khong the tao tai khoan tu dong: %s" % exc)
            self.account_store.load()
            cur_post = normalize_email(self.ui.probe_current_account())
            if (
                cur_post
                and cur_post != cur
                and can_account_accept_device(
                    self.account_store.accounts,
                    cur_post,
                    sn,
                    state_items=self.state_store.items,
                    max_devices=max_per_account,
                    default_max_devices=self.account_store.default_max_devices,
                )
            ):
                self._touch_account(cur_post, max_per_account)
                self.logger.log("MyASUS da dang nhap san vao tai khoan moi '%s'." % cur_post)
                return cur_post, True
            new_cand = self.account_store.next_available_account(
                sn, state_items=self.state_store.items, max_devices=max_per_account, exclude=[cur]
            )
            if new_cand:
                new_email = new_cand["email"]
                new_email_hint = new_email
                new_pw = new_cand.get("password") or self._resolve_password(new_email)
                otp_cursor_post = self._snapshot_otp_cursor()
                if new_pw:
                    self.clipboard.copy(new_pw)
                    self.prompter.print_line("[CLIPBOARD] Da copy mat khau tai khoan moi (%s)." % new_email)
                prepped_new, _det_new = self.ui.prepare_login_form(new_email, new_pw)
                if new_pw and prepped_new:
                    auto_new = self._auto_wait_login_when_pw_known(new_email, otp_cursor_post, password=new_pw)
                    if auto_new == normalize_email(new_email):
                        self.logger.log("Da tu dong dang nhap tai khoan moi '%s' thanh cong." % new_email)
                        self._touch_account(new_email, max_per_account)
                        return normalize_email(new_email), True
                # Re-check in case post-registration redirect finished during prepare_login_form
                cur_post2 = normalize_email(self.ui.probe_current_account())
                if (
                    cur_post2
                    and cur_post2 != cur
                    and can_account_accept_device(
                        self.account_store.accounts,
                        cur_post2,
                        sn,
                        state_items=self.state_store.items,
                        max_devices=max_per_account,
                        default_max_devices=self.account_store.default_max_devices,
                    )
                ):
                    self._touch_account(cur_post2, max_per_account)
                    self.logger.log("MyASUS da dang nhap vao tai khoan moi '%s'." % cur_post2)
                    return cur_post2, True

        def _is_new_account_ready() -> bool:
            c_now = normalize_email(self.ui.probe_current_account())
            return bool(
                c_now
                and c_now != cur
                and can_account_accept_device(
                    self.account_store.accounts,
                    c_now,
                    sn,
                    state_items=self.state_store.items,
                    max_devices=max_per_account,
                    default_max_devices=self.account_store.default_max_devices,
                )
            )

        while True:
            prompt_msg = "Hoan tat dang nhap tai khoan ASUS moi tren MyASUS roi nhan [Enter] (hoac 'skip'): "
            if new_email_hint and self.otp_client is not None and otp_cursor_post is not None:
                ans2 = self._prompt_with_auto_otp(new_email_hint, prompt_msg, otp_cursor_post).strip().lower()
            else:
                p_until = getattr(self.prompter, "prompt_until", None)
                if callable(p_until):
                    ans2 = p_until(prompt_msg, stop_check=_is_new_account_ready).strip().lower()
                else:
                    ans2 = self.prompter.prompt(prompt_msg).strip().lower()
            if ans2 == "skip":
                return normalize_email(self.ui.probe_current_account()), False
            cur3 = normalize_email(self.ui.probe_current_account())
            if cur3 and can_account_accept_device(
                self.account_store.accounts, cur3, sn,
                state_items=self.state_store.items, max_devices=max_per_account,
                default_max_devices=self.account_store.default_max_devices,
            ):
                self._touch_account(cur3, max_per_account)
                return cur3, True
            if ans2 == "force" and cur3:
                self._touch_account(cur3, max_per_account)
                return cur3, True
            self.prompter.print_line("[WARN] Chua phat hien tai khoan moi tren MyASUS (hien tai: %s). Dang nhap xong nhan Enter hoac go 'skip'." % (cur3 or "chua dang nhap"))
