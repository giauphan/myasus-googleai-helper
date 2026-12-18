# -*- coding: utf-8 -*-
"""Shared CLI composition-root helpers (Proxy Guard, Redis coordination, Camoufox factory)."""

import argparse
import os
import time
from typing import Optional

from app.domain.models import ProxyConfig, RedisConfig
from app.infrastructure.camoufox_signup import CamoufoxAsusAccountDriver, DEFAULT_ASUS_SIGNUP_URL
from app.infrastructure.proxy_guard import (
    DEFAULT_PROXY_GUARD_URL,
    ProxySessionController,
    VALID_STRATEGIES,
    normalize_proxy_pool,
)
from app.infrastructure.redis_sync import RedisCoordinator


class ConsolePrintLogger:
    """Lightweight stdout logger implementing LoggerPort for interactive/account CLI flows."""

    def log(self, message: str) -> None:
        print(f"[{time.strftime('%H:%M:%S')}] {message}", flush=True)


def add_proxy_cli_arguments(
    ap: argparse.ArgumentParser,
    *,
    include_rotate_per_device: bool = False,
) -> None:
    """Register shared Proxy Guard & fallback proxy CLI options on an ArgumentParser."""
    ap.add_argument("--proxy-guard", action="store_true", help="Bat proxy qua Toolcase Gateway Proxy Guard (/proxies/next + /proxies/report)")
    ap.add_argument("--proxy-guard-url", default="", help="URL Proxy Guard (mac dinh: %s)" % DEFAULT_PROXY_GUARD_URL)
    ap.add_argument("--proxy-guard-api-key", default="", help="API Key / Bearer token cho Proxy Guard (hoac dat PROXY_GUARD_API_KEY / proxy.api_key)")
    ap.add_argument("--proxy-country", default="", help="Ma quoc gia ISO 2 ky tu cho Proxy Guard, hoac nhieu ma cach nhau dau phay de round-robin (vd: VN,US,JP,UK)")
    ap.add_argument("--proxy-region", default="", help="Vung Proxy Guard khi khong ep country (vd: NA, EU, APAC)")
    ap.add_argument("--proxy-strategy", default="", choices=[""] + list(VALID_STRATEGIES), help="Chien luoc xoay proxy (vd: cost_bandit, p2c_peak_ewma, dynamic_clean, clean_strict, round_robin...)")
    ap.add_argument("--proxy-pool", default="", help="Loc pool Proxy Guard (vd: residential, surfshark, static_ip, hoac all de bo loc)")
    ap.add_argument("--proxy-dynamic-clean", action="store_true", help="Bat Dynamic Clean tiering (uu tien static_ip, het moi tran sang top-5%% residential)")
    ap.add_argument("--proxy-round-robin", action="store_true", help="Xoay vong qua tung proxy trong pool (mac dinh bat theo accounts_config.json)")
    ap.add_argument("--no-proxy-round-robin", action="store_true", help="Tat round-robin, giu 1 proxy cho den khi loi")
    ap.add_argument("--proxy-tag", default="", help="Loc tag Proxy Guard (vd: residential, static_ip, mobile)")
    ap.add_argument("--proxy-session", default="", help="Session ID sticky cho Proxy Guard")
    ap.add_argument("--proxy-mode", choices=["", "upstream", "module"], default="", help="Che do proxy (upstream/module)")
    ap.add_argument("--proxy", default="", help="Proxy du phong/truc tiep (http://user:pass@host:port, socks5://..., host:port:user:pass)")
    ap.add_argument("--proxy-file", default="", help="File danh sach proxy du phong (moi dong 1 proxy, vd: proxies.txt)")
    if include_rotate_per_device:
        ap.add_argument("--rotate-proxy-per-device", action="store_true", help="Xoay proxy moi truoc moi thiet bi (mac dinh xoay theo tai khoan)")
    ap.add_argument("--no-system-proxy", action="store_true", help="Khong cai WinINET system proxy (chi chay local relay)")
    ap.add_argument("--no-proxy", action="store_true", help="Tat proxy ngay ca khi proxy.enabled=true trong accounts_config.json")
    ap.add_argument("--allow-direct", action="store_true", help="Cho phep fallback chay direct neu Proxy Guard/proxy loi (mac dinh bat buoc dung proxy)")
    ap.add_argument("--check-proxy", action="store_true", help="Kiem tra lay proxy & exit IP qua local relay roi thoat")


def build_proxy_controller_from_args(
    args,
    cfg_proxy: Optional[ProxyConfig],
    *,
    base_cfg_dir: str,
    force_no_system_proxy: bool = False,
    force_require_proxy: bool = False,
    logger=None,
) -> Optional[ProxySessionController]:
    """Build a configured ProxySessionController from CLI flags, env vars, and accounts_config.json."""
    cli_pg = bool(
        getattr(args, "proxy_guard", False)
        or getattr(args, "proxy_guard_url", "")
        or getattr(args, "proxy_country", "")
        or getattr(args, "proxy_region", "")
        or getattr(args, "proxy_pool", "")
        or getattr(args, "proxy_dynamic_clean", False)
        or getattr(args, "proxy_tag", "")
        or getattr(args, "proxy_round_robin", False)
    )
    cfg_enabled = bool(cfg_proxy and cfg_proxy.enabled)
    proxy_enabled = (not getattr(args, "no_proxy", False)) and bool(
        force_require_proxy
        or cli_pg
        or getattr(args, "proxy", "")
        or getattr(args, "proxy_file", "")
        or getattr(args, "check_proxy", False)
        or cfg_enabled
    )
    if not proxy_enabled:
        return None

    eff_use_pg = (
        cli_pg
        or (bool(cfg_proxy.use_proxy_guard) if cfg_proxy else False)
        or (force_require_proxy and not getattr(args, "proxy", "") and not getattr(args, "proxy_file", ""))
        or (bool(getattr(args, "check_proxy", False)) and not getattr(args, "proxy", "") and not getattr(args, "proxy_file", ""))
    )
    eff_fb_proxy = getattr(args, "proxy", "") or (cfg_proxy.fallback_proxy if cfg_proxy else "")
    eff_fb_file = getattr(args, "proxy_file", "") or (cfg_proxy.fallback_file if cfg_proxy else "")
    if eff_fb_file and not os.path.isabs(eff_fb_file):
        eff_fb_file = os.path.join(base_cfg_dir, eff_fb_file)
    env_pg_url = (os.environ.get("PROXY_GUARD_URL") or "").strip()
    env_pg_key = (os.environ.get("PROXY_GUARD_API_KEY") or os.environ.get("PROXY_GUARD_TOKEN") or "").strip()
    env_pg_pool = (os.environ.get("PROXY_GUARD_POOL") or "").strip()
    env_pg_region = (os.environ.get("PROXY_GUARD_REGION") or "").strip().upper()
    raw_pool = (getattr(args, "proxy_pool", "") or env_pg_pool or (cfg_proxy.pool if cfg_proxy else "")).strip()
    eff_dynamic_clean = bool(getattr(args, "proxy_dynamic_clean", False) or (cfg_proxy.dynamic_clean if cfg_proxy else False))
    if raw_pool.lower() == "auto":
        eff_pool = ""
        eff_dynamic_clean = True
    else:
        eff_pool = normalize_proxy_pool(raw_pool)
        if not eff_pool and not eff_dynamic_clean and eff_use_pg:
            eff_dynamic_clean = True
    eff_round_robin = (
        False
        if getattr(args, "no_proxy_round_robin", False)
        else bool(getattr(args, "proxy_round_robin", False) or (cfg_proxy.round_robin if cfg_proxy else False))
    )
    apply_sys = (
        (not getattr(args, "no_system_proxy", False))
        and (not getattr(args, "check_proxy", False))
        and (not force_no_system_proxy)
        and (cfg_proxy.apply_system_proxy if cfg_proxy else True)
    )
    rotate_per_device = bool(
        getattr(args, "rotate_proxy_per_device", False)
        or (cfg_proxy.rotate_per_device if cfg_proxy else False)
    )
    return ProxySessionController(
        use_proxy_guard=eff_use_pg,
        proxy_guard_url=(
            getattr(args, "proxy_guard_url", "")
            or env_pg_url
            or (cfg_proxy.proxy_guard_url if cfg_proxy else "")
            or DEFAULT_PROXY_GUARD_URL
        ),
        api_key=(
            getattr(args, "proxy_guard_api_key", "")
            or env_pg_key
            or (cfg_proxy.api_key if cfg_proxy else "")
        ),
        country=(getattr(args, "proxy_country", "") or (cfg_proxy.country if cfg_proxy else "")),
        region=(getattr(args, "proxy_region", "") or env_pg_region or (cfg_proxy.region if cfg_proxy else "")),
        strategy=(getattr(args, "proxy_strategy", "") or (cfg_proxy.strategy if cfg_proxy else "") or "round_robin"),
        pool=eff_pool,
        dynamic_clean=eff_dynamic_clean,
        round_robin=eff_round_robin,
        tag=(getattr(args, "proxy_tag", "") or (cfg_proxy.tag if cfg_proxy else "")),
        session_id=(getattr(args, "proxy_session", "") or (cfg_proxy.session_id if cfg_proxy else "")),
        mode=(getattr(args, "proxy_mode", "") or (cfg_proxy.mode if cfg_proxy else "") or "upstream"),
        fallback_proxy=eff_fb_proxy,
        fallback_file=eff_fb_file,
        apply_system_proxy=apply_sys,
        rotate_per_device=rotate_per_device,
        logger=logger,
    )


def build_redis_coordinator_from_args(
    args,
    cfg_redis: Optional[RedisConfig],
    *,
    force_enable: bool = False,
    logger=None,
) -> Optional[RedisCoordinator]:
    """Build a configured RedisCoordinator from CLI flags, env vars, and accounts_config.json."""
    if getattr(args, "no_redis", False):
        return None
    cli_url = (getattr(args, "redis_url", "") or "").strip()
    env_url = (os.environ.get("MYASUS_REDIS_URL") or os.environ.get("REDIS_URL") or "").strip()
    cfg_url = (cfg_redis.url if cfg_redis else "").strip()
    eff_url = cli_url or env_url or cfg_url
    if not eff_url:
        return None
    enabled = bool(
        force_enable
        or cli_url
        or env_url
        or getattr(args, "check_redis", False)
        or getattr(args, "push_devices", False)
        or getattr(args, "watch_redis", False)
        or (cfg_redis and cfg_redis.enabled)
    )
    if not enabled:
        return None
    cli_prefix = (getattr(args, "redis_prefix", "") or "").strip()
    cli_worker = (getattr(args, "worker_id", "") or "").strip()
    return RedisCoordinator(
        url=eff_url,
        tls=(cfg_redis.tls if cfg_redis else None),
        prefix=(cli_prefix or (cfg_redis.prefix if cfg_redis else "myasus") or "myasus"),
        lock_ttl_sec=(cfg_redis.lock_ttl_sec if cfg_redis else 300),
        worker_id=(cli_worker or (cfg_redis.worker_id if cfg_redis else "")),
        logger=logger,
    )


def build_camoufox_driver(
    *,
    headless: bool = False,
    signup_url: str = DEFAULT_ASUS_SIGNUP_URL,
    proxy_controller=None,
    logger=None,
) -> CamoufoxAsusAccountDriver:
    """Create a Camoufox browser adapter bound to the active proxy relay if present."""
    relay_url = ""
    geo_country = ""
    if proxy_controller is not None and proxy_controller.active:
        relay_url = proxy_controller.local_proxy_url
        geo_country = proxy_controller.current_country
    return CamoufoxAsusAccountDriver(
        signup_url=signup_url,
        headless=headless,
        proxy_server=relay_url,
        geo_country=geo_country,
        logger=logger,
    )
