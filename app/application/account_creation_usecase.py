# -*- coding: utf-8 -*-
"""Interactive / automated ASUS account creation use case."""

import time
from typing import Callable, Optional

from app.application.ports import (
    AccountStorePort,
    ClipboardPort,
    MyAsusUiPort,
    OtpProviderPort,
    UserPromptPort,
)
from app.domain.models import DEFAULT_MAX_DEVICES, OtpConfig
from app.domain.policies import (
    build_timestamped_account_email,
    generate_password,
    is_placeholder_password,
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
    on_form_error_cb: Optional[Callable[[str], None]] = None,
    max_form_retries: int = 2,
) -> int:
    """Guide user through ASUS SSO sign-up (pausing for visible reCAPTCHA) and fetch IMAP OTP."""
    email_domain = (cfg.email_domain or "").strip().lower()
    prefix = (cfg.email_prefix or "asus").strip()
    fixed_email = normalize_email(custom_email)

    password = (custom_password or cfg.default_account_password or "").strip()
    if is_placeholder_password(password):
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
                prompter.print_line(
                    "[MyASUS] Email '%s' da duoc dang ky ASUS/ROG truoc do -> danh dau 'existing' va thu email ke tiep..."
                    % email_addr
                )
                account_store.add_or_update(
                    email_addr,
                    max_devices=max_devices,
                    status="existing",
                    note="already registered as ASUS/ROG account",
                )
                if fixed_email:
                    prompter.print_line("[ERR] Email chi dinh '%s' da ton tai tren ASUS." % email_addr)
                    return 1
                email_addr = _pick_next_email()
                prompter.print_line("[RETRY] Thu email moi: %s" % email_addr)
                clipboard.copy(email_addr)
            if ui_prepared:
                break
            if form_try < max_form_attempts - 1:
                prompter.print_line(
                    "[RETRY %d/%d] Form dang ky chua san sang (%s) -> dang tai lai trang & thu lai..."
                    % (form_try + 1, max_form_retries, ui_detail or "not_ready")
                )
                if callable(on_form_error_cb):
                    try:
                        on_form_error_cb(ui_detail or "form_error")
                    except Exception:
                        pass
                restart_fn = getattr(ui, "restart_app", None)
                if ui_detail == "PAGE_ERROR_PROXY_FAILED" and callable(restart_fn):
                    prompter.print_line("[MyASUS] Dang khoi dong lai MyASUS de xoa cache proxy WebView2...")
                    try:
                        restart_fn()
                    except Exception:
                        pass
                    time.sleep(1.5)
                    continue
                recovered_cdp = False
                recover_fn = getattr(ui, "recover_error_page", None)
                if callable(recover_fn):
                    try:
                        recovered_cdp = bool(recover_fn())
                    except Exception:
                        pass
                if ui.is_running():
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

    prompter.print_line(
        "\n[IMAP] Dang TU DONG lang nghe OTP gui toi %s (khong can nhan Enter; timeout %.0fs)..."
        % (email_addr, cfg.otp_timeout_sec)
    )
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
            "[TIMEOUT %.0fs] Chua thay OTP cho %s. Nhan [Enter] de cho tiep, nhap ma OTP thu cong, hoac go 'q' de huy: "
            % (cfg.otp_timeout_sec, email_addr)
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
