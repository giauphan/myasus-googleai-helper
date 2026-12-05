# -*- coding: utf-8 -*-
"""Backward-compatible facade for device state persistence, scheduling rules, and CSV reporting."""

from app.domain.models import DEFAULT_WAIT_HOURS
from app.domain.policies import (
    build_status_report_rows as _build_rows,
    evaluate_device_eligibility,
    short_status_message,
)
from app.infrastructure.storage import CsvStatusReportStore, JsonDeviceStateStore
from app.presentation.redeem_cli import format_state_summary as _format_summary

DeviceStateCache = JsonDeviceStateStore


def should_process_device(cache, sn, cn, only_wait24=False, only_retry=False, force_retry=False, now=None):
    return evaluate_device_eligibility(
        cache.get(sn),
        cn,
        only_wait24=only_wait24,
        only_retry=only_retry,
        force_retry=force_retry,
        now=now,
    )


def format_state_summary(cache):
    return _format_summary(cache.items, cache.path)


def build_status_report_rows(cache, devices=None, eligible_subs=None):
    return _build_rows(cache.items, devices=devices, eligible_subs=eligible_subs)


def write_status_report_csv(csv_path, cache, devices=None, eligible_subs=None):
    return CsvStatusReportStore().write_report(
        csv_path,
        cache.items,
        devices=devices,
        eligible_subs=eligible_subs,
    )
