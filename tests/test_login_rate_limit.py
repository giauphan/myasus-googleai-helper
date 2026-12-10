# -*- coding: utf-8 -*-
"""Unit tests for ASUS verification rate-limit detection, cooldown, and login retry."""

import time

from app.application.account_usecases import AccountSwitcher, is_rate_limit_detail


class _DummyStateStore:
    def __init__(self, owners):
        self.items = {sn: {"account": acc, "status": "wait_24h"} for sn, acc in owners.items()}

    def get(self, sn):
        return dict(self.items.get(sn, {}))


class _DummyAccountStore:
    def __init__(self, accounts):
        self.accounts = dict(accounts)
        self.default_max_devices = 1

    def add_or_update(self, email, **_kw):
        self.accounts.setdefault(email, {}).update(_kw)

    def next_available_account(self, *_a, **_kw):
        return None


class _DummyLogger:
    def __init__(self):
        self.lines = []

    def log(self, msg):
        self.lines.append(msg)


class _DummyClipboard:
    def copy(self, _text):
        return True


class _DummyPrompter:
    def print_line(self, _msg):
        pass

    def prompt(self, _msg):
        return ""


def _make_switcher(ui, owners, accounts, rotate_events):
    sw = AccountSwitcher(
        state_store=_DummyStateStore(owners),
        account_store=_DummyAccountStore(accounts),
        ui=ui,
        clipboard=_DummyClipboard(),
        logger=_DummyLogger(),
        prompter=_DummyPrompter(),
        on_account_rotate=rotate_events.append,
    )
    sw._rate_limit_cooldown_sec = 0.01
    return sw


def test_is_rate_limit_detail_variants():
    assert is_rate_limit_detail("RATE_LIMIT_WAIT_60S")
    assert is_rate_limit_detail("sso:rate_limit")
    assert is_rate_limit_detail("err=目前系統無法完成驗證。請稍候 1 分鐘再嘗試，感謝您的理解。")
    assert is_rate_limit_detail("Unable to complete verification, please try again in 1 minute.")
    assert not is_rate_limit_detail("win=MyASUS mail=True pw=True btn=True() clicked=True")
    assert not is_rate_limit_detail("")


def test_auto_wait_detects_live_rate_limit_cools_down_and_logs_in():
    rotate_events = []

    class _FakeUi:
        def __init__(self):
            self.logged_in = False
            self.prepare_calls = 0
            self.probe_calls = 0

        def is_running(self):
            return True

        def switch_cached_account(self, _target):
            return False, ""

        def logout_current_account(self):
            return True, ""

        def prepare_login_form(self, _email, _pw=""):
            self.prepare_calls += 1
            if self.prepare_calls >= 2:
                self.logged_in = True
                return True, "clicked=True"
            return True, "clicked=True"

        def probe_sso_state(self):
            self.probe_calls += 1
            if self.logged_in:
                return "asus1@domain.example", "none"
            return "", "rate_limit"

        def probe_current_account(self):
            return "asus1@domain.example" if self.logged_in else ""

    ui = _FakeUi()
    sw = _make_switcher(
        ui,
        {"SN1": "asus1@domain.example"},
        {"asus1@domain.example": {"password": "pw"}},
        rotate_events,
    )
    acc, ok = sw.ensure_for_device("SN1", max_per_account=1)
    assert ok is True
    assert acc == "asus1@domain.example"
    assert ui.prepare_calls == 2
    assert "rate_limit_60s:asus1@domain.example" in rotate_events


def test_in_loop_retry_respects_rate_limit_return_and_cross_device_cooldown(monkeypatch):
    rotate_events = []

    class _FakeUi:
        def __init__(self):
            self.prepare_calls = 0
            self.logged_in = False

        def is_running(self):
            return True

        def switch_cached_account(self, _target):
            return False, ""

        def logout_current_account(self):
            return True, ""

        def prepare_login_form(self, email, _pw=""):
            self.prepare_calls += 1
            if email == "asus1@domain.example" and self.prepare_calls == 2:
                return False, "RATE_LIMIT_WAIT_60S: 目前系統無法完成驗證"
            if email == "asus1@domain.example" and self.prepare_calls == 3:
                return False, "RATE_LIMIT_WAIT_60S: persistent"
            if email == "asus2@domain.example":
                self.logged_in = True
                return True, "clicked=True"
            return True, "clicked=True"

        def probe_sso_state(self):
            if self.logged_in:
                return "asus2@domain.example", "none"
            return "", "login"

        def probe_current_account(self):
            return "asus2@domain.example" if self.logged_in else ""

    orig_sleep = time.sleep
    monkeypatch.setattr(time, "sleep", lambda _s: orig_sleep(0.001))
    ui = _FakeUi()
    sw = _make_switcher(
        ui,
        {"SN1": "asus1@domain.example", "SN2": "asus2@domain.example"},
        {
            "asus1@domain.example": {"password": "pw"},
            "asus2@domain.example": {"password": "pw"},
        },
        rotate_events,
    )
    sw._rate_limit_cooldown_sec = 65.0
    # Trigger retry >= 8s cleanly without waiting 8 real seconds
    base_time = time.time()
    ticks = iter([base_time + i * 5.0 for i in range(40)])
    monkeypatch.setattr(time, "time", lambda: next(ticks))

    acc1, ok1 = sw.ensure_for_device("SN1", max_per_account=1)
    assert ok1 is False
    assert acc1 == ""
    assert "rate_limit_60s:asus1@domain.example" in rotate_events

    acc2, ok2 = sw.ensure_for_device("SN2", max_per_account=1)
    assert ok2 is True
    assert acc2 == "asus2@domain.example"
    assert any(ev.startswith("rate_limit_cooldown:asus2@domain.example") for ev in rotate_events)
