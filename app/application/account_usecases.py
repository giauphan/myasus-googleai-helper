# -*- coding: utf-8 -*-
"""Account management and MyASUS account-switching use cases."""

import re
import threading
import time
from typing import Callable, Optional, Tuple

_RATE_LIMIT_TEXT_RE = re.compile(
    r"RATE_LIMIT_WAIT_60S|sso:rate_limit|\brate_limit\b|"
    r"目前系統無法完成驗證|請稍候.*分鐘|請稍後.*分鐘|"
    r"unable to complete verification|try again in \d+ minute|too many attempts",
    re.IGNORECASE,
)


def is_rate_limit_detail(detail: str) -> bool:
    """Return True if a UI detail/error indicates ASUS temporary verification lock."""
    return bool(detail and _RATE_LIMIT_TEXT_RE.search(detail))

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
    normalize_sn,
    resolve_model_sub,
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
    on_form_error_cb: Optional[Callable[[str], None]] = None,
    max_form_retries: int = 2,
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
        max_form_attempts = max(1, int(max_form_retries) + 1)
        for form_try in range(max_form_attempts):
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
                break
            if form_try + 1 < max_form_attempts:
                prompter.print_line(
                    "[WARN] Form dang ky loi (%s) -> xoay proxy/tai lai trang & thu lai (%d/%d)..."
                    % (ui_detail or "timeout", form_try + 1, max_form_attempts - 1)
                )
                if callable(on_form_error_cb):
                    try:
                        on_form_error_cb(ui_detail or "form_error")
                    except Exception:
                        pass
                if ui_detail == "PAGE_ERROR_PROXY_FAILED" and hasattr(ui, "restart_app"):
                    prompter.print_line("[MyASUS] Dang khoi dong lai MyASUS de xoa cache proxy WebView2...")
                    try:
                        ui.restart_app()
                    except Exception:
                        pass
                    time.sleep(1.5)
                    continue
                recovered_cdp = False
                try:
                    cdp_obj = getattr(ui, "cdp", None)
                    if cdp_obj is not None and hasattr(cdp_obj, "recover_error_page"):
                        recovered_cdp = bool(cdp_obj.recover_error_page())
                except Exception:
                    pass
                if ui is not None and ui.is_running():
                    try:
                        ui.logout_current_account()
                    except Exception:
                        pass
                time.sleep(3.0 if recovered_cdp else 2.0)

    if ui_prepared:
        prompter.print_line("\n[MyASUS] Da tu dien form dang ky (%s)." % (ui_detail or "OK"))
        prompter.print_line("Chi can kiem tra Birthday/checkbox (neu thieu) -> bam '加入帳號'")
    else:
        msg_hint = ui_detail or ("Chua tim thay form dang ky." if ui_active else "MyASUS/cua so dang ky chua mo.")
        prompter.print_line("\n[MyASUS UI] %s" % msg_hint)
        if auto_confirm:
            prompter.print_line("[ERR] Form dang ky chua mo/loi sau khi thu lai -> bo qua luot nay (khong cho OTP 120s).")
            return 1
        clipboard.copy(email_addr)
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
    if ui is not None and ui.is_running():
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
        otp_timeout_sec: float = 60.0,
        otp_poll_interval_sec: float = 3.0,
        default_password: str = "",
        managed_domain: str = "",
        on_account_rotate: Optional[Callable[[str], None]] = None,
        cookie_login_fn: Optional[Callable[[str, str], Tuple[bool, str]]] = None,
    ):
        self.state_store = state_store
        self.account_store = account_store
        self.ui = ui
        self.clipboard = clipboard
        self.logger = logger
        self.prompter = prompter
        self.create_account_cb = create_account_cb
        self.otp_client = otp_client
        self.otp_timeout_sec = float(otp_timeout_sec or 60.0)
        self.otp_poll_interval_sec = float(otp_poll_interval_sec or 3.0)
        self.default_password = (default_password or "").strip()
        self.managed_domain = (managed_domain or "").strip().lstrip("@").lower()
        self.on_account_rotate = on_account_rotate
        self.cookie_login_fn = cookie_login_fn
        self._cookie_login_failed = set()
        self._skipped_owners = set()
        self._delivered_otps = set()
        self._rate_limit_until = 0.0
        self._rate_limit_cooldown_sec = 65.0

    def _wait_pending_rate_limit(self, email_label: str) -> None:
        rem = self._rate_limit_until - time.time()
        if rem > 0.5:
            self.logger.log(
                "[RATE-LIMIT] Cho not %.0fs truoc khi dang nhap '%s' de tranh bi khoa xac minh..."
                % (rem, email_label)
            )
            self._notify_account_rotate("rate_limit_cooldown:%s" % email_label)
            time.sleep(rem)
        self._rate_limit_until = 0.0

    def _cooldown_and_retry_login(self, email_addr: str, password: str) -> Tuple[bool, str, Optional[int]]:
        cd = max(0.0, float(self._rate_limit_cooldown_sec))
        self.logger.log(
            "[RATE-LIMIT] ASUS yeu cau cho 1 phut (目前系統無法完成驗證) -> tam nghi %.0fs roi thu dang nhap lai '%s'..."
            % (cd, email_addr)
        )
        if getattr(self.ui, "cdp", None) is not None and hasattr(self.ui.cdp, "clear_asus_sso_data"):
            try:
                self.ui.cdp.clear_asus_sso_data()
            except Exception:
                pass
        self._notify_account_rotate("rate_limit_60s:%s" % email_addr)
        if cd > 0:
            time.sleep(cd)
        self._rate_limit_until = 0.0
        fresh_cursor = self._snapshot_otp_cursor()
        prepped, detail = self.ui.prepare_login_form(email_addr, password)
        return prepped, (detail or ""), fresh_cursor

    def _complete_pw_login_after_switch(
        self,
        email_addr: str,
        password: str,
        prepped: bool,
        ui_detail: str,
        otp_cursor: Optional[int],
        *,
        max_wait_sec: float = 22.0,
    ) -> Tuple[bool, str]:
        rate_limit_handled = False
        net_err_tries = 0
        while (not prepped) and str(ui_detail or "").startswith("PAGE_ERROR_") and net_err_tries < 3:
            net_err_tries += 1
            is_proxy_dead = "PROXY_FAILED" in str(ui_detail)
            self.logger.log(
                "[PROXY] Trang loi mang khi dang nhap '%s' (%s) -> xoay sang IP proxy khac & tai lai trang (%d/3)..."
                % (email_addr, ui_detail, net_err_tries)
            )
            self._notify_account_rotate(
                ("proxy_err:%s" if is_proxy_dead else "login_net_err:%s") % email_addr
            )
            if is_proxy_dead and hasattr(self.ui, "restart_app"):
                try:
                    self.ui.restart_app()
                except Exception:
                    pass
                time.sleep(1.5)
            else:
                try:
                    cdp_obj = getattr(self.ui, "cdp", None)
                    if cdp_obj is not None and hasattr(cdp_obj, "recover_error_page"):
                        cdp_obj.recover_error_page()
                except Exception:
                    pass
                time.sleep(1.0)
            fresh_cur = self._snapshot_otp_cursor()
            if fresh_cur is not None:
                otp_cursor = fresh_cur
            prepped, ui_detail = self.ui.prepare_login_form(email_addr, password)
        if is_rate_limit_detail(ui_detail):
            rate_limit_handled = True
            prepped, ui_detail, fresh_cur = self._cooldown_and_retry_login(email_addr, password)
            if fresh_cur is not None:
                otp_cursor = fresh_cur
        elif not prepped:
            self.logger.log(
                "Form dang nhap cho '%s' chua xac nhan (%s) -> thu click that bang UIA..."
                % (email_addr, ui_detail or "-")
            )
            prepped, ui_detail = self.ui.prepare_login_form(email_addr, password)
            if is_rate_limit_detail(ui_detail):
                rate_limit_handled = True
                prepped, ui_detail, fresh_cur = self._cooldown_and_retry_login(email_addr, password)
                if fresh_cur is not None:
                    otp_cursor = fresh_cur

        auto_acc = self._auto_wait_login_when_pw_known(
            email_addr,
            otp_cursor,
            password=password,
            max_wait_sec=max_wait_sec,
            rate_limit_retried=rate_limit_handled,
        )
        return (auto_acc == normalize_email(email_addr)), ui_detail

    def _notify_account_rotate(self, reason: str) -> None:
        if callable(self.on_account_rotate):
            try:
                self.on_account_rotate(reason)
            except Exception as exc:
                self.logger.log("[PROXY] Rotate callback error (%s): %s" % (reason, exc))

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
        rate_limit_retried: bool = False,
    ) -> str:
        """Wait for clicked Login to complete redirect, retry on rate limit or still-on-login, or auto-fill Gmail OTP."""
        norm_target = normalize_email(target_email)
        if not self.ui.is_running():
            return ""
        started_at = time.time()
        cur0, sso_state = self._probe_account_and_sso()
        if cur0 == norm_target:
            return cur0

        deadline = started_at + max(12.0, float(max_wait_sec))
        otp_delivered = False
        otp_exp_retried = False
        extended_for_otp = False
        retried_click = False
        rl_handled = bool(rate_limit_retried)
        last_click_ts = started_at

        while time.time() < deadline:
            if sso_state == "rate_limit":
                if not rl_handled and password:
                    rl_handled = True
                    _, rl_detail, fresh_cur = self._cooldown_and_retry_login(norm_target, password)
                    if fresh_cur is not None:
                        otp_cursor = fresh_cur
                    last_click_ts = time.time()
                    if is_rate_limit_detail(rl_detail):
                        self._rate_limit_until = time.time() + max(0.0, float(self._rate_limit_cooldown_sec))
                        break
                    deadline = max(deadline, time.time() + 22.0)
                    cur0_after, sso_state = self._probe_account_and_sso()
                    if cur0_after == norm_target:
                        return cur0_after
                    continue
                self._rate_limit_until = time.time() + max(0.0, float(self._rate_limit_cooldown_sec))
                self._notify_account_rotate("rate_limit_60s:%s" % norm_target)
                break

            if sso_state == "otp_expired":
                if not otp_exp_retried and password:
                    otp_exp_retried = True
                    self.logger.log("[OTP] Ma xac minh da het han tren WebView2 -> xoa cache account.asus.com, xoay proxy & dang nhap lai...")
                    if getattr(self.ui, "cdp", None) is not None and hasattr(self.ui.cdp, "clear_asus_sso_data"):
                        try:
                            self.ui.cdp.clear_asus_sso_data()
                        except Exception:
                            pass
                    self._notify_account_rotate("otp_expired:%s" % norm_target)
                    fresh_cur = self._snapshot_otp_cursor()
                    if fresh_cur is not None:
                        otp_cursor = fresh_cur
                    otp_delivered = False
                    self.ui.prepare_login_form(norm_target, password)
                    last_click_ts = time.time()
                    deadline = max(deadline, time.time() + 25.0)
                    cur0_after, sso_state = self._probe_account_and_sso()
                    if cur0_after == norm_target:
                        return cur0_after
                    continue
                break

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
            if sso_state == "rate_limit":
                continue
            if not otp_delivered and sso_state == "login" and (time.time() - last_click_ts) >= 8.0:
                if not retried_click and password:
                    retried_click = True
                    last_click_ts = time.time()
                    self.logger.log("MyASUS van o form dang nhap cho '%s' -> tu dong thu bam '登入' lai 1 lan..." % norm_target)
                    det_r = ""
                    try:
                        _, det_r = self.ui.prepare_login_form(norm_target, password)
                    except Exception:
                        det_r = ""
                    if is_rate_limit_detail(det_r):
                        if not rl_handled:
                            rl_handled = True
                            _, rl_detail2, fresh_cur2 = self._cooldown_and_retry_login(norm_target, password)
                            if fresh_cur2 is not None:
                                otp_cursor = fresh_cur2
                            last_click_ts = time.time()
                            if is_rate_limit_detail(rl_detail2):
                                self._rate_limit_until = time.time() + max(0.0, float(self._rate_limit_cooldown_sec))
                                break
                            deadline = max(deadline, time.time() + 22.0)
                            continue
                        self._rate_limit_until = time.time() + max(0.0, float(self._rate_limit_cooldown_sec))
                        break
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

        # Preferred: log in with a real browser (Camoufox, auto Gmail OTP), then hand its cookies to MyASUS's
        # WebView2 so MyASUS signs in without typing the email/password form. Falls back to the form below.
        if self.cookie_login_fn is not None and password and norm_target not in self._cookie_login_failed:
            self.logger.log("[COOKIE-LOGIN] Dang nhap '%s' bang Camoufox roi nap cookie vao MyASUS..." % norm_target)
            try:
                ok_ck, det_ck = self.cookie_login_fn(norm_target, password)
            except Exception as exc:
                ok_ck, det_ck = False, "EXC:%s" % exc
            if ok_ck:
                self.logger.log("[COOKIE-LOGIN] MyASUS da dang nhap '%s' bang cookie." % norm_target)
                return True, False, norm_target
            self.logger.log(
                "[COOKIE-LOGIN] That bai (%s) -> dung form email/mat khau nhu cu." % (det_ck or "unknown")
            )
            if "ACCOUNT_UNVERIFIED" not in str(det_ck or ""):
                self._cookie_login_failed.add(norm_target)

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
        self._wait_pending_rate_limit(owner)
        self._notify_account_rotate("switch_owner:%s" % owner)
        pw = self._resolve_password(owner)
        otp_cursor = self._snapshot_otp_cursor()
        switched, prepped, ui_detail = self._try_switch_or_prepare_login(owner, pw, cur)
        if switched:
            self.logger.log("Da chuyen nhanh sang tai khoan cu '%s' qua MyASUS SSO." % owner)
            self._touch_account(owner, max_per_account)
            return owner, True

        if pw:
            logged_in, ui_detail = self._complete_pw_login_after_switch(
                owner, pw, prepped, ui_detail, otp_cursor
            )
            if logged_in:
                self.logger.log("Da tu dong dang nhap '%s' thanh cong." % owner)
                self._touch_account(owner, max_per_account)
                return owner, True
            if "ACCOUNT_UNVERIFIED" in (ui_detail or ""):
                if hasattr(self.account_store, "remove"):
                    self.account_store.remove(owner)
                self.logger.log("[REMOVE] Tai khoan '%s' chua xac minh (ACCOUNT_UNVERIFIED) -> da XOA khoi accounts.json & bo qua SN=%s." % (owner, sn))
                self._skipped_owners.add(owner)
                return normalize_email(self.ui.probe_current_account()), False
            self.logger.log(
                "[WARN] Khong the tu dong dang nhap tai khoan cu '%s' sau khi da click that (%s) -> bo qua SN=%s."
                % (owner, ui_detail or "timeout", sn)
            )
            self._notify_account_rotate("login_fail:%s" % owner)
            self._skipped_owners.add(owner)
            return normalize_email(self.ui.probe_current_account()), False

        self.logger.log(
            "[WARN] Tai khoan cu '%s' chua co mat khau trong accounts.json -> bo qua SN=%s (them password vao accounts.json de tu dong dang nhap)."
            % (owner, sn)
        )
        self._skipped_owners.add(owner)
        return normalize_email(self.ui.probe_current_account()), False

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
            self._wait_pending_rate_limit(c_email)
            self._notify_account_rotate("switch_account:%s" % c_email)
            c_pw = cand.get("password") or self._resolve_password(c_email)
            otp_cursor = self._snapshot_otp_cursor()
            switched, prepped, ui_detail = self._try_switch_or_prepare_login(c_email, c_pw, cur)
            if switched:
                self.logger.log("Da chuyen nhanh sang tai khoan '%s' qua MyASUS SSO." % c_email)
                self._touch_account(c_email, max_per_account)
                return c_email, True

            if c_pw:
                logged_in2, ui_detail = self._complete_pw_login_after_switch(
                    c_email, c_pw, prepped, ui_detail, otp_cursor
                )
                if logged_in2:
                    self.logger.log("Da tu dong dang nhap '%s' thanh cong." % c_email)
                    self._touch_account(c_email, max_per_account)
                    return normalize_email(c_email), True
                if "ACCOUNT_UNVERIFIED" in (ui_detail or ""):
                    if hasattr(self.account_store, "remove"):
                        self.account_store.remove(c_email)
                    self.logger.log("[REMOVE] Tai khoan '%s' chua xac minh (ACCOUNT_UNVERIFIED) -> da XOA khoi accounts.json." % c_email)
                else:
                    self.logger.log(
                        "[WARN] Khong the tu dong dang nhap tai khoan '%s' sau khi da click that (%s) -> chuyen sang tao tai khoan moi."
                        % (c_email, ui_detail or "timeout")
                    )
                    self._notify_account_rotate("login_fail:%s" % c_email)
            else:
                self.logger.log(
                    "[WARN] Tai khoan '%s' chua co mat khau trong accounts.json -> chuyen sang tao tai khoan moi."
                    % c_email
                )

        if cur:
            self.ui.logout_current_account()
        self.prompter.print_line("\n=== CAN TAI KHOAN ASUS MOI (max %d may/tai khoan) ===" % max_per_account)
        new_email_hint = ""
        otp_cursor_post = self._snapshot_otp_cursor()
        if self.create_account_cb is not None:
            self._notify_account_rotate("create_account")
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


def add_products_batch(
    *,
    devices,
    state_store: StateStorePort,
    account_store: AccountStorePort,
    browser,
    product_reg_url: str,
    eligible_subs: dict = None,
    otp_client: Optional[OtpProviderPort] = None,
    otp_timeout_sec: float = 120.0,
    otp_poll_interval: float = 3.0,
    default_password: str = "",
    max_devices: int = DEFAULT_MAX_DEVICES,
    limit: int = 0,
    coordinator=None,
    on_account_rotate: Optional[Callable[[str], None]] = None,
    prompter: Optional[UserPromptPort] = None,
) -> int:
    """Register unregistered SNs from devices.txt to available accounts via Camoufox, syncing state + Redis."""
    def _say(msg: str) -> None:
        if prompter is not None:
            prompter.print_line(msg)
        else:
            print(msg, flush=True)

    subs_map = eligible_subs or {}
    merged_devices = list(devices or [])
    local_count = len(merged_devices)
    redis_added = 0
    if coordinator is not None and getattr(coordinator, "active", False):
        if merged_devices and hasattr(coordinator, "push_devices"):
            coordinator.push_devices(merged_devices)
        if hasattr(coordinator, "pull_devices"):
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
        if coordinator is not None and getattr(coordinator, "active", False):
            if not coordinator.try_claim_device(sn):
                _say(f"[{idx}/{len(queue)}] SKIP {sn}: dang duoc worker khac xu ly tren Redis.")
                continue
            claimed = True

        try:
            # Ensure we are logged into an account that still has a free slot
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
                if coordinator is not None and getattr(coordinator, "active", False) and rec_out:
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
                if coordinator is not None and getattr(coordinator, "active", False) and rec_out:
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
                if coordinator is not None and getattr(coordinator, "active", False) and rec_out:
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
