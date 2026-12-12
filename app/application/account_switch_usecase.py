# -*- coding: utf-8 -*-
"""MyASUS runtime account switching, rate-limit cooldown, and login OTP use case."""

import re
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
from app.domain.models import DeviceStatus
from app.domain.policies import (
    can_account_accept_device,
    count_account_devices,
    is_placeholder_password,
    normalize_email,
)

_RATE_LIMIT_TEXT_RE = re.compile(
    r"RATE_LIMIT_WAIT_60S|sso:rate_limit|\brate_limit\b|"
    r"目前系統無法完成驗證|請稍候.*分鐘|請稍後.*分鐘|"
    r"unable to complete verification|try again in \d+ minute|too many attempts",
    re.IGNORECASE,
)


def is_rate_limit_detail(detail: str) -> bool:
    """Return True if a UI detail/error indicates ASUS temporary verification lock."""
    return bool(detail and _RATE_LIMIT_TEXT_RE.search(detail))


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

    def _clear_ui_sso_data(self) -> None:
        fn = getattr(self.ui, "clear_sso_data", None)
        if callable(fn):
            try:
                fn()
            except Exception:
                pass

    def _recover_ui_error_page(self) -> bool:
        fn = getattr(self.ui, "recover_error_page", None)
        if callable(fn):
            try:
                return bool(fn())
            except Exception:
                return False
        return False

    def _restart_ui_app(self) -> None:
        fn = getattr(self.ui, "restart_app", None)
        if callable(fn):
            try:
                fn()
            except Exception:
                pass

    def _ensure_ui_responsive(self) -> None:
        fn = getattr(self.ui, "ensure_responsive", None)
        if callable(fn):
            try:
                fn()
            except Exception:
                pass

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
        self._clear_ui_sso_data()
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
            if is_proxy_dead:
                self._restart_ui_app()
                time.sleep(1.5)
            else:
                self._recover_ui_error_page()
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
            fresh_cur_retry = self._snapshot_otp_cursor()
            if fresh_cur_retry is not None:
                otp_cursor = fresh_cur_retry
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
        otp_client = getattr(self, "otp_client", None)
        if otp_client is None:
            return None
        try:
            return otp_client.snapshot_cursor()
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
                    self._clear_ui_sso_data()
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
                    fresh_cur_reclick = self._snapshot_otp_cursor()
                    if fresh_cur_reclick is not None:
                        otp_cursor = fresh_cur_reclick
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
        if not is_placeholder_password(self.default_password):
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

    def switch_to_account(
        self,
        target_email: str,
        *,
        max_per_account: int,
        sn_context: str = "SWITCH",
        dry_run: bool = False,
    ) -> Tuple[str, bool]:
        """Public entry point to switch MyASUS to a known owner account."""
        norm_target = normalize_email(target_email)
        cur = normalize_email(self.ui.probe_current_account())
        return self._switch_to_owner(
            sn_context,
            norm_target,
            cur,
            max_per_account=max_per_account,
            dry_run=dry_run,
        )

    def _try_switch_or_prepare_login(self, target_email: str, password: str, cur: str) -> Tuple[bool, bool, str]:
        """Try switching via cached SSO dropdown first; otherwise try cookie login or prefill login form."""
        norm_target = normalize_email(target_email)
        switched, cur_after = self.ui.switch_cached_account(norm_target)
        cur_after_norm = normalize_email(cur_after)
        if switched and (cur_after_norm or normalize_email(self.ui.probe_current_account())) == norm_target:
            return True, False, norm_target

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

        # Always snapshot IMAP UID right before submitting MyASUS login form so an older OTP
        # from Camoufox cookie-login or an earlier attempt can never be picked up as expired.
        self._last_prepare_otp_cursor = self._snapshot_otp_cursor()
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
        self._ensure_ui_responsive()
        self._wait_pending_rate_limit(owner)
        self._notify_account_rotate("switch_owner:%s" % owner)
        pw = self._resolve_password(owner)
        self._last_prepare_otp_cursor = None
        otp_cursor = self._snapshot_otp_cursor()
        switched, prepped, ui_detail = self._try_switch_or_prepare_login(owner, pw, cur)
        if getattr(self, "_last_prepare_otp_cursor", None) is not None:
            otp_cursor = self._last_prepare_otp_cursor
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
            self._ensure_ui_responsive()
            self._wait_pending_rate_limit(c_email)
            self._notify_account_rotate("switch_account:%s" % c_email)
            c_pw = cand.get("password") or self._resolve_password(c_email)
            self._last_prepare_otp_cursor = None
            otp_cursor = self._snapshot_otp_cursor()
            switched, prepped, ui_detail = self._try_switch_or_prepare_login(c_email, c_pw, cur)
            if getattr(self, "_last_prepare_otp_cursor", None) is not None:
                otp_cursor = self._last_prepare_otp_cursor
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
