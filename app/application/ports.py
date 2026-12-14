# -*- coding: utf-8 -*-
"""Abstract ports (Protocol interfaces) separating Application from Infrastructure."""

from typing import Callable, Dict, List, Optional, Protocol, Tuple

from app.domain.models import DeviceEntry, OtpConfig, WorkerRunResult


class LoggerPort(Protocol):
    def log(self, message: str) -> None: ...


class StateStorePort(Protocol):
    items: Dict[str, dict]

    def get(self, sn: str) -> dict: ...
    def is_registered(self, sn: str) -> bool: ...
    def record_outcome(
        self,
        sn: str,
        model: str,
        cn: str,
        sub: str,
        events,
        link: str = "",
        wait_hours: float = 24.0,
        message: str = "",
        account: str = "",
    ) -> dict: ...


class AccountStorePort(Protocol):
    path: str
    default_max_devices: int
    accounts: Dict[str, dict]

    def load(self) -> None: ...
    def save(self) -> None: ...
    def add_or_update(
        self,
        email_addr: str,
        password: str = "",
        max_devices: Optional[int] = None,
        status: str = "active",
        note: str = "",
    ) -> dict: ...
    def sync_from_state_items(self, state_items: Dict[str, dict]) -> None: ...
    def bind_device(self, email_addr: str, sn: str) -> None: ...
    def next_available_account(
        self,
        sn: str = "",
        state_items: Optional[Dict[str, dict]] = None,
        max_devices: Optional[int] = None,
        exclude=(),
    ) -> Optional[dict]: ...


class OtpProviderPort(Protocol):
    def test_connection(self) -> int: ...
    def snapshot_cursor(self) -> int: ...
    def wait_for_otp(
        self,
        target_to: str = "",
        timeout_sec: float = 60.0,
        poll_interval: float = 3.0,
        min_uid: Optional[int] = None,
    ) -> Tuple[str, str, str]: ...


class ClipboardPort(Protocol):
    def copy(self, text: str) -> bool: ...


class BrowserHistoryPort(Protocol):
    def find_recent_offer_link(self, since_ts: float) -> str: ...


class OfferOutputPort(Protocol):
    def append_link(self, output_path: str, sub: str, link: str) -> bool: ...


class ReportOutputPort(Protocol):
    def write_report(
        self,
        report_path: str,
        state_items: Dict[str, dict],
        devices=None,
        eligible_subs=None,
    ) -> int: ...


class MemoryPatcherPort(Protocol):
    def patch_device(
        self,
        sn: str,
        model: str,
        model_override: str,
        discover_models=None,
        timeout: float = 120.0,
    ) -> Tuple[object, bool]: ...
    def close(self) -> None: ...


class ProxySessionPort(Protocol):
    @property
    def active(self) -> bool: ...
    @property
    def rotate_per_device(self) -> bool: ...
    @property
    def local_proxy_url(self) -> str: ...
    @property
    def current_country(self) -> str: ...
    def start(self) -> bool: ...
    def start_and_verify(
        self,
        *,
        max_attempts: Optional[int] = None,
        check_sso: bool = True,
    ) -> Tuple[bool, str]: ...
    def verify_exit_ip(self, sso_url: str = "") -> Tuple[bool, str]: ...
    def rotate(
        self,
        reason: str = "",
        session_id: str = "",
        exclude_current: bool = False,
    ) -> bool: ...
    def report_result(
        self,
        *,
        success: bool,
        status_code: Optional[int] = None,
        rate_limited: bool = False,
        auth_error: bool = False,
    ) -> None: ...
    def stop(self) -> None: ...


class CoordinationPort(Protocol):
    @property
    def active(self) -> bool: ...
    @property
    def worker_id(self) -> str: ...
    def connect(self) -> bool: ...
    def count_state_entries(self) -> int: ...
    def sync_state(self, local_items: Dict[str, dict], only_sns=None) -> Dict[str, dict]: ...
    def try_claim_device(self, sn: str) -> bool: ...
    def release_device(self, sn: str) -> None: ...
    def try_claim_account(self, email_addr: str) -> bool: ...
    def release_account(self, email_addr: str) -> None: ...
    def publish_device_outcome(self, sn: str, record: dict) -> None: ...
    def push_devices(self, devices: List[DeviceEntry]) -> int: ...
    def pull_devices(self) -> List[DeviceEntry]: ...
    def close(self) -> None: ...


class MyAsusUiPort(Protocol):
    def is_running(self) -> bool: ...
    def is_responding(self) -> bool: ...
    def ensure_responsive(self) -> bool: ...
    def has_competing_injector(self) -> bool: ...
    def probe_current_account(self) -> str: ...
    def probe_sso_state(self) -> Tuple[str, str]: ...
    def clear_sso_data(self) -> bool: ...
    def recover_error_page(self) -> bool: ...
    def refresh_user_center(self) -> bool: ...
    def restart_app(self, wait_sec: float = 12.0) -> bool: ...
    def cleanup_webview2_bloat(
        self,
        *,
        close_errors: bool = True,
        max_keep_sso: int = 1,
        kill_orphans: bool = True,
    ) -> int: ...
    def logout_current_account(self) -> Tuple[bool, str]: ...
    def switch_cached_account(self, email_addr: str) -> Tuple[bool, str]: ...
    def prepare_login_form(self, email_addr: str, password: str = "") -> Tuple[bool, str]: ...
    def prepare_register_form(self, email_addr: str, password: str) -> Tuple[bool, str]: ...
    def login_via_cookies(
        self,
        email_addr: str,
        password: str,
        cookies,
        wait_sec: float = 30.0,
    ) -> Tuple[bool, str]: ...
    def fill_otp_code(self, code: str) -> bool: ...
    def run_redeem_attempt(
        self,
        *,
        cn: str,
        sn: str,
        attempts: int,
        interval: float,
        submit_delay: float,
        dry_run: bool,
        force_reload: bool,
        expected_sub: str,
        reload_wait: int,
        skip_registration: bool,
        post_reg_wait: float,
        transient_retries: int,
        transient_delay: float,
        on_line: Optional[Callable[[str], None]] = None,
    ) -> WorkerRunResult: ...


class ProductRegistrationBrowserPort(Protocol):
    def is_running(self) -> bool: ...
    def probe_current_account(self) -> str: ...
    def probe_sso_state(self) -> Tuple[str, str]: ...
    def export_cookies(self) -> list: ...
    def logout_current_account(self) -> Tuple[bool, str]: ...
    def reset_context(self, *, geo_country: Optional[str] = None) -> bool: ...
    def set_proxy_server(self, proxy_server: str) -> None: ...
    def login_account(
        self,
        email_addr: str,
        password: str,
        *,
        login_url: str = "",
        otp_client: Optional[OtpProviderPort] = None,
        otp_timeout_sec: float = 60.0,
        otp_poll_interval: float = 3.0,
    ) -> Tuple[bool, str]: ...
    def register_product(
        self,
        sn: str,
        *,
        cn: str = "",
        product_reg_url: str = "",
    ) -> Tuple[str, str]: ...
    def close(self) -> None: ...


class ProductsApiPort(Protocol):
    def get_login_info(self, aticket: str) -> dict: ...
    def list_products(self, aticket: str) -> list: ...
    def delete_product(self, aticket: str, sn: str) -> Tuple[bool, dict]: ...


class SsoTicketResolverPort(Protocol):
    def resolve_ticket(self, explicit_ticket: str = "") -> Tuple[str, str]: ...


class RedeemApiPort(Protocol):
    def probe_activity(self, *, sn: str, model: str, proxy_url: str = "") -> dict: ...
    def exchange_member_token(self, *, ticket: str, proxy_url: str = "") -> dict: ...
    def redeem_event(
        self,
        *,
        sn: str,
        model: str,
        cn: str,
        event_key: str,
        token: str,
        cusid: str = "",
        email: str = "",
        lang: str = "zh-TW",
        proxy_url: str = "",
    ) -> dict: ...


class UserPromptPort(Protocol):
    def prompt(self, text: str) -> str: ...
    def print_line(self, text: str) -> None: ...


class SessionCachePort(Protocol):
    def get(self, email_addr: str) -> dict: ...
    def save_session(
        self,
        email_addr: str,
        *,
        aticket: str = "",
        token: str = "",
        cusid: str = "",
        token_exp: float = 0.0,
    ) -> dict: ...
    def invalidate(self, email_addr: str) -> None: ...
    def mark_used(self, email_addr: str) -> None: ...
