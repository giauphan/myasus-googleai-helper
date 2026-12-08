# -*- coding: utf-8 -*-
"""Backward-compatible CLI entrypoint and facade for ASUS accounts & Gmail IMAP OTP."""

import json
import os
import sys

from app.application.account_usecases import create_account_interactive
from app.domain.models import DEFAULT_MAX_DEVICES, OtpConfig
from app.domain.parsers import extract_asus_otp_from_email
from app.domain.policies import (
    account_owns_device,
    build_account_email,
    can_account_accept_device,
    count_account_devices,
    generate_password,
    next_email_index,
)
from app.infrastructure.gmail_imap import ConsolePrompter, GmailImapOtpProvider, WindowsClipboard
from app.infrastructure.myasus_uia import PowerShellMyAsusUiDriver
from app.infrastructure.storage import JsonAccountStore, load_otp_config, resolve_config_path
from app.presentation.account_cli import format_account_summary, run_account_cli

HERE = os.path.dirname(os.path.abspath(sys.executable if getattr(sys, "frozen", False) else __file__))
DEFAULT_CONFIG_FILE = resolve_config_path(HERE, "accounts_config.json")
DEFAULT_ACCOUNTS_FILE = resolve_config_path(HERE, "accounts.json")


def copy_to_clipboard(text):
    return WindowsClipboard().copy(text)


def load_gmail_config(path=DEFAULT_CONFIG_FILE):
    if not os.path.exists(path):
        return {}
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def build_gmail_alias(base_email, prefix, index):
    return build_account_email(base_email=base_email, email_domain="", prefix=prefix, index=index)


class GmailOtpClient(GmailImapOtpProvider):
    """Backward-compatible Gmail IMAP OTP client wrapper."""

    @classmethod
    def from_config(cls, cfg):
        if isinstance(cfg, OtpConfig):
            return super().from_config(cfg)
        raw = cfg or {}
        otp_cfg = OtpConfig(
            imap_host=raw.get("imap_host", "imap.gmail.com"),
            imap_port=int(raw.get("imap_port", 993) or 993),
            gmail_user=raw.get("gmail_user", ""),
            gmail_app_password=raw.get("gmail_app_password", ""),
            email_domain=raw.get("email_domain", ""),
            email_prefix=raw.get("email_prefix") or raw.get("alias_prefix") or "asus",
            default_account_password=raw.get("default_account_password", ""),
            max_devices_per_account=int(raw.get("max_devices_per_account", DEFAULT_MAX_DEVICES) or DEFAULT_MAX_DEVICES),
            otp_timeout_sec=float(raw.get("otp_timeout_sec", 120.0) or 120.0),
            otp_poll_interval_sec=float(raw.get("otp_poll_interval_sec", 3.0) or 3.0),
        )
        return super().from_config(otp_cfg)


class AccountPool(JsonAccountStore):
    """Backward-compatible AccountPool facade delegating rules to app.domain.policies."""

    def sync_from_state_cache(self, state_cache):
        if state_cache:
            self.sync_from_state_items(state_cache.items)

    def count_devices(self, email_addr, state_cache=None):
        return count_account_devices(self.accounts, email_addr, state_items=state_cache.items if state_cache else None)

    def owns_device(self, email_addr, sn, state_cache=None):
        return account_owns_device(self.accounts, email_addr, sn, state_items=state_cache.items if state_cache else None)

    def can_use_for_device(self, email_addr, sn, state_cache=None, max_devices=None):
        return can_account_accept_device(
            self.accounts,
            email_addr,
            sn,
            state_items=state_cache.items if state_cache else None,
            max_devices=max_devices,
            default_max_devices=self.default_max_devices,
        )

    def next_available_account(self, sn="", state_cache=None, max_devices=None, exclude=()):
        return super().next_available_account(
            sn=sn,
            state_items=state_cache.items if state_cache else None,
            max_devices=max_devices,
            exclude=exclude,
        )

    def next_email_index(self, base_email="", email_domain="", prefix="asus"):
        return next_email_index(self.accounts, base_email=base_email, email_domain=email_domain, prefix=prefix)

    def next_alias_index(self, base_email, prefix="asus"):
        return self.next_email_index(base_email=base_email, email_domain="", prefix=prefix)

    def format_summary(self, state_cache=None):
        return format_account_summary(self, state_items=state_cache.items if state_cache else None)


def interactive_create_account(config_path, accounts_path, max_devices=DEFAULT_MAX_DEVICES, custom_email="", custom_password=""):
    cfg = load_otp_config(config_path)
    ui = PowerShellMyAsusUiDriver(base_dir=HERE, stop_file=os.path.join(HERE, "redeem.stop"))
    return create_account_interactive(
        cfg=cfg,
        otp_client=GmailImapOtpProvider.from_config(cfg),
        account_store=JsonAccountStore(accounts_path, default_max_devices=max_devices),
        clipboard=WindowsClipboard(),
        prompter=ConsolePrompter(),
        ui=ui,
        max_devices=max_devices,
        custom_email=custom_email,
        custom_password=custom_password,
    )


def main():
    return run_account_cli(DEFAULT_CONFIG_FILE, DEFAULT_ACCOUNTS_FILE)


if __name__ == "__main__":
    sys.exit(main() or 0)
