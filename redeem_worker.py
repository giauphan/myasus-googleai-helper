# -*- coding: utf-8 -*-
"""Backward-compatible CLI entrypoint and facade for MyASUS redeem automation."""

import os
import sys

from app.application.account_usecases import AccountSwitcher
from app.application.redeem_usecases import RedeemBatchService
from app.domain.models import BatchOptions, DEFAULT_MAX_DEVICES, DEFAULT_WAIT_HOURS
from app.domain.parsers import extract_google_offer_url
from app.infrastructure.browser_history import BrowserHistoryOfferFinder
from app.infrastructure.gmail_imap import ConsolePrompter, GmailImapOtpProvider, WindowsClipboard
from app.infrastructure.memory_patcher import DeviceInjectSubprocessPatcher
from app.infrastructure.myasus_uia import PS_TEMPLATE, PowerShellMyAsusUiDriver
from app.infrastructure.storage import (
    CsvAndXlsxOfferStore,
    CsvStatusReportStore,
    FileLogger,
    JsonAccountStore,
    JsonDeviceStateStore,
    load_devices as _load_devices_entries,
    load_eligible_subs as _load_eligible,
    load_otp_config,
    read_saved_activation_link,
)
from app.presentation.redeem_cli import run_redeem_cli

HERE = os.path.dirname(os.path.abspath(sys.executable if getattr(sys, "frozen", False) else __file__))
STOP_FILE = os.path.join(HERE, "redeem.stop")
LOG_FILE = os.path.join(HERE, "logs", "redeem_worker.log")
ENGINE = os.path.join(HERE, "device_inject.py")
DEFAULT_DEVICES_FILE = os.path.join(HERE, "devices.txt")
DEFAULT_OUTPUT_CSV = os.path.join(HERE, "asus-gemini", "asus subscriptuon gemini.csv")
DEFAULT_REPORT_CSV = os.path.join(HERE, "asus-gemini", "device_status_report.csv")
DEFAULT_STATE_FILE = os.path.join(HERE, "device_state.json")
ELIGIBLE_MODELS_FILE = os.path.join(os.path.dirname(HERE), "eligible_models.json")

_DEFAULT_LOGGER = FileLogger(LOG_FILE)
_DEFAULT_OFFER_STORE = CsvAndXlsxOfferStore(logger=_DEFAULT_LOGGER)


def log(msg):
    _DEFAULT_LOGGER.log(msg)


def find_recent_browser_offer_link(since_ts):
    return BrowserHistoryOfferFinder().find_recent_offer_link(since_ts)


def append_link_to_csv(csv_path, sub, link):
    return _DEFAULT_OFFER_STORE._append_csv(csv_path, sub, link)


def append_link_to_xlsx(xlsx_path, sub, link):
    return _DEFAULT_OFFER_STORE._append_xlsx(xlsx_path, sub, link)


def append_link_to_output(output_path, sub, link):
    return _DEFAULT_OFFER_STORE.append_link(output_path, sub, link)


def load_devices(path=DEFAULT_DEVICES_FILE):
    return [(d.sn, d.model, d.cn) for d in _load_devices_entries(path, logger=_DEFAULT_LOGGER)]


def load_eligible_subs(path=None):
    local_file = os.path.join(HERE, "eligible_models.json")
    primary = path or (local_file if os.path.exists(local_file) else ELIGIBLE_MODELS_FILE)
    return _load_eligible(primary, fallback_path=ELIGIBLE_MODELS_FILE)


def run_one_device(cn, sn, model, model_override, attempts, interval, submit_delay,
                   dry_run, no_engine, output_path, eligible_subs,
                   discover_models=None, force_reload=False, inject_timeout=25.0, reload_wait=12,
                   state_cache=None, wait_hours=DEFAULT_WAIT_HOURS,
                   post_reg_wait=8.0, transient_retries=2, transient_delay=8.0,
                   account_pool=None, active_account="", max_per_account=DEFAULT_MAX_DEVICES):
    state = state_cache or JsonDeviceStateStore(DEFAULT_STATE_FILE)
    pool = account_pool or JsonAccountStore(os.path.join(HERE, "accounts.json"), default_max_devices=max(1, max_per_account))
    ui = PowerShellMyAsusUiDriver(
        base_dir=HERE,
        stop_file=STOP_FILE,
        logger=_DEFAULT_LOGGER,
        browser_history=BrowserHistoryOfferFinder(),
    )
    cfg_path = os.path.join(HERE, "accounts_config.json")
    otp_cfg = load_otp_config(cfg_path) if os.path.exists(cfg_path) else None
    login_otp = None
    if otp_cfg is not None:
        try:
            login_otp = GmailImapOtpProvider.from_config(otp_cfg)
        except Exception:
            login_otp = None
    svc = RedeemBatchService(
        state_store=state,
        account_store=pool,
        offer_output=_DEFAULT_OFFER_STORE,
        report_output=CsvStatusReportStore(),
        patcher=DeviceInjectSubprocessPatcher(ENGINE, logger=_DEFAULT_LOGGER),
        ui=ui,
        logger=_DEFAULT_LOGGER,
        account_switcher=AccountSwitcher(
            state_store=state,
            account_store=pool,
            ui=ui,
            clipboard=WindowsClipboard(),
            logger=_DEFAULT_LOGGER,
            prompter=ConsolePrompter(),
            otp_client=login_otp,
            default_password=(otp_cfg.default_account_password if otp_cfg else ""),
            managed_domain=(otp_cfg.email_domain if otp_cfg else ""),
        ),
        saved_link_reader=lambda dev_sn: read_saved_activation_link(HERE, dev_sn),
    )
    opts = BatchOptions(
        cn=cn,
        sn=sn,
        model=model,
        model_override=model_override,
        attempts=attempts,
        interval=interval,
        submit_delay=submit_delay,
        dry_run=dry_run,
        no_engine=no_engine,
        force_reload=force_reload,
        inject_timeout=inject_timeout,
        reload_wait=reload_wait,
        post_reg_wait=post_reg_wait,
        transient_retries=transient_retries,
        transient_delay=transient_delay,
        wait_hours=wait_hours,
        max_per_account=max_per_account,
    )
    return svc.run_single(
        cn=cn,
        sn=sn,
        model=model,
        model_override=model_override,
        opts=opts,
        output_path=output_path,
        eligible_subs=eligible_subs,
        discover_models=discover_models,
        active_account=active_account,
    )


def main():
    return run_redeem_cli(HERE)


if __name__ == "__main__":
    sys.exit(main() or 0)
