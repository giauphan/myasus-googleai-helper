# -*- coding: utf-8 -*-
"""Domain entities, constants, and value objects."""

from dataclasses import dataclass, field
from typing import Dict, List, Optional

DEFAULT_WAIT_HOURS = 24.0
DEFAULT_MAX_DEVICES = 2
MIN_CLAIM_OFFER_RETRIES = 2
PLACEHOLDER_ACCOUNT_PASSWORD = "ChangeMe_StrongPass!2026"


class DeviceStatus:
    NEW = "new"
    REGISTERED = "registered"
    REDEEMED = "redeemed"
    WAIT_24H = "wait_24h"
    INVALID_CN = "invalid_cn"
    INVALID_SN = "invalid_sn"
    NO_OFFER = "no_offer"
    RETRY_LATER = "retry_later"


OWNED_STATES = (
    DeviceStatus.REDEEMED,
    DeviceStatus.WAIT_24H,
    DeviceStatus.REGISTERED,
    DeviceStatus.RETRY_LATER,
)


@dataclass(frozen=True)
class DeviceEntry:
    sn: str
    model: str
    cn: str


@dataclass(frozen=True)
class WorkerRunResult:
    exit_code: int
    link: str = ""
    events: tuple = ()
    message: str = ""
    current_account: str = ""
    raw_lines: tuple = ()


@dataclass
class StatusReportRow:
    sn: str
    model: str
    sub_type: str
    status: str
    short_message: str


@dataclass
class ProxyConfig:
    enabled: bool = False
    use_proxy_guard: bool = True
    proxy_guard_url: str = "https://domain.example/custom/proxy-guard"
    api_key: str = ""
    country: str = ""
    region: str = ""
    strategy: str = "round_robin"
    pool: str = ""
    dynamic_clean: bool = False
    tag: str = ""
    session_id: str = ""
    mode: str = "upstream"
    fallback_proxy: str = ""
    fallback_file: str = ""
    rotate_per_device: bool = False
    round_robin: bool = True
    apply_system_proxy: bool = True


@dataclass
class RedisConfig:
    enabled: bool = False
    url: str = ""
    tls: bool = True
    prefix: str = "myasus"
    lock_ttl_sec: int = 300
    worker_id: str = ""


@dataclass
class OtpConfig:
    imap_host: str = "imap.gmail.com"
    imap_port: int = 993
    gmail_user: str = ""
    gmail_app_password: str = ""
    email_domain: str = ""
    email_prefix: str = "asus"
    default_account_password: str = ""
    max_devices_per_account: int = DEFAULT_MAX_DEVICES
    otp_timeout_sec: float = 60.0
    otp_poll_interval_sec: float = 3.0
    proxy: ProxyConfig = field(default_factory=ProxyConfig)
    redis: RedisConfig = field(default_factory=RedisConfig)


@dataclass
class BatchOptions:
    cn: str = ""
    sn: str = ""
    model: str = ""
    model_override: str = ""
    attempts: int = 0
    interval: float = 0.3
    submit_delay: float = 0.8
    dry_run: bool = False
    no_engine: bool = False
    force_reload: bool = True
    no_reload: bool = False
    inject_timeout: float = 120.0
    reload_wait: int = 12
    post_reg_wait: float = 8.0
    transient_retries: int = MIN_CLAIM_OFFER_RETRIES
    transient_delay: float = 8.0
    device_delay: float = 4.0
    wait_hours: float = DEFAULT_WAIT_HOURS
    sub_filter: str = "all"
    only_wait24: bool = False
    only_retry: bool = False
    force_retry: bool = False
    max_per_account: int = DEFAULT_MAX_DEVICES
    no_account_switch: bool = False
    redis_pull_devices: bool = False
    skip_ineligible: bool = True
