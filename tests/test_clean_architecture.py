# -*- coding: utf-8 -*-
"""Clean Architecture boundary guardrail tests and usecase/bootstrap unit tests."""

import argparse
import ast
import pathlib
import re

ROOT = pathlib.Path(__file__).resolve().parents[1]
APP = ROOT / "app"


def _imported_modules(path: pathlib.Path):
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    mods = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                mods.append(alias.name)
        elif isinstance(node, ast.ImportFrom) and node.module:
            mods.append(node.module)
    return mods


def test_clean_architecture_layer_dependency_rules():
    forbidden_domain_prefixes = (
        "app.application",
        "app.infrastructure",
        "app.presentation",
        "winreg",
        "ctypes",
        "subprocess",
        "imaplib",
        "sqlite3",
        "playwright",
        "camoufox",
    )
    for p in sorted((APP / "domain").glob("*.py")):
        for mod in _imported_modules(p):
            assert not any(
                mod == f or mod.startswith(f + ".") for f in forbidden_domain_prefixes
            ), f"Domain file {p.name} violates dependency rule by importing {mod}"

    forbidden_app_prefixes = (
        "app.infrastructure",
        "app.presentation",
        "winreg",
        "subprocess",
        "urllib.request",
        "imaplib",
        "sqlite3",
        "playwright",
        "camoufox",
    )
    for p in sorted((APP / "application").glob("*.py")):
        for mod in _imported_modules(p):
            assert not any(
                mod == f or mod.startswith(f + ".") for f in forbidden_app_prefixes
            ), f"Application file {p.name} violates dependency rule by importing {mod}"
        txt = p.read_text(encoding="utf-8")
        assert ".cdp" not in txt, f"Application file {p.name} reaches into concrete .cdp attribute"
        assert "._relay" not in txt, f"Application file {p.name} reaches into concrete ._relay attribute"

    for p in sorted((APP / "infrastructure").glob("*.py")):
        for mod in _imported_modules(p):
            assert not (
                mod == "app.presentation" or mod.startswith("app.presentation.")
            ), f"Infrastructure file {p.name} violates dependency rule by importing {mod}"

    for p in sorted((APP / "presentation").glob("*.py")):
        mods = _imported_modules(p)
        assert "winreg" not in mods, f"Presentation file {p.name} directly imports winreg"
        txt = p.read_text(encoding="utf-8")
        assert not re.search(r"\._relay\b|\._client\b", txt), (
            f"Presentation file {p.name} reaches into private adapter internals (._relay / ._client)"
        )


def test_account_usecases_facade_preserves_exports():
    from app.application import account_usecases, account_creation_usecase, account_switch_usecase, product_registration_usecase

    assert account_usecases.create_account_interactive is account_creation_usecase.create_account_interactive
    assert account_usecases.AccountSwitcher is account_switch_usecase.AccountSwitcher
    assert account_usecases.is_rate_limit_detail is account_switch_usecase.is_rate_limit_detail
    assert account_usecases.add_products_batch is product_registration_usecase.add_products_batch


def test_cookie_login_usecase_reads_public_proxy_port_properties_and_closes_browser():
    from app.application.cookie_login_usecase import execute_cookie_login

    events = []

    class FakeProxy:
        active = True
        local_proxy_url = "http://127.0.0.1:59999"
        current_country = "VN"

    class FakeBrowser:
        def login_account(self, email_addr, password, **_kw):
            events.append(("browser_login", email_addr))
            return True, "ok"

        def export_cookies(self):
            events.append(("export_cookies",))
            return [{"name": "aticket", "value": "a" * 32, "domain": ".asus.com"}]

        def close(self):
            events.append(("browser_close",))

    class FakeUi:
        def login_via_cookies(self, email_addr, password, cookies):
            events.append(("ui_cookies", email_addr, len(cookies)))
            return True, "cookie_login_ok"

    seen_factory = []

    def factory(relay_url, geo_country):
        seen_factory.append((relay_url, geo_country))
        return FakeBrowser()

    ok, detail, count = execute_cookie_login(
        email_addr="u@domain.example",
        password="pw",
        login_url="https://account.asus.com/tw/product_reg.aspx",
        otp_client=None,
        otp_timeout_sec=30.0,
        otp_poll_interval_sec=2.0,
        browser_factory=factory,
        ui=FakeUi(),
        proxy_controller=FakeProxy(),
    )
    assert ok is True
    assert detail == "cookie_login_ok"
    assert count == 1
    assert seen_factory == [("http://127.0.0.1:59999", "VN")]
    assert [e[0] for e in events] == ["browser_login", "export_cookies", "browser_close", "ui_cookies"]


def test_manage_registered_products_deletes_and_preserves_redeemed_cache():
    from app.application.product_management_usecase import manage_registered_products

    class FakeApi:
        def get_login_info(self, _ticket):
            return {"Result": {"LoginInfo": {"Email": "owner@domain.example"}}}

        def list_products(self, _ticket):
            return [
                {"sn": "SN_KEEP", "model": "GA403", "brand_id": 1},
                {"sn": "SN_RED", "model": "G815", "brand_id": 1},
                {"sn": "SN_WAIT", "model": "X1504", "brand_id": 0},
            ]

        def delete_product(self, _ticket, sn):
            return True, {"StatusCode": 0, "Message": "SUCCESS", "sn": sn}

    class FakeResolver:
        def resolve_ticket(self, _explicit=""):
            return "a" * 32, "cdp"

    class FakeAccountStore:
        def __init__(self):
            self.path = "accounts.json"
            self.default_max_devices = 2
            self.accounts = {
                "owner@domain.example": {"devices": ["SN_KEEP", "SN_RED", "SN_WAIT"]},
            }
            self.saved = 0

        def save(self):
            self.saved += 1

    class FakeStateStore:
        def __init__(self):
            self.items = {
                "SN_RED": {"status": "redeemed", "registered": True, "account": "owner@domain.example"},
                "SN_WAIT": {"status": "wait_24h", "registered": True, "account": "owner@domain.example"},
            }
            self.saved = 0

        def save(self):
            self.saved += 1

    class FakePrompter:
        def __init__(self):
            self.lines = []

        def prompt(self, _text):
            return ""

        def print_line(self, text):
            self.lines.append(text)

    pool = FakeAccountStore()
    state = FakeStateStore()
    prompter = FakePrompter()

    rc = manage_registered_products(
        api=FakeApi(),
        ticket_resolver=FakeResolver(),
        account_store=pool,
        state_store=state,
        prompter=prompter,
        account_arg="owner@domain.example",
        delete_all=True,
        keep_sn="SN_KEEP",
    )
    assert rc == 0
    assert pool.accounts["owner@domain.example"]["devices"] == ["SN_KEEP"]
    assert pool.saved == 1
    assert state.items["SN_RED"]["status"] == "redeemed"
    assert state.items["SN_RED"]["registered"] is False
    assert state.items["SN_RED"]["account"] == ""
    assert "SN_WAIT" not in state.items
    assert state.saved == 1


def test_cli_bootstrap_builds_proxy_and_redis_uniformly():
    from app.domain.models import ProxyConfig, RedisConfig
    from app.presentation.cli_bootstrap import (
        add_proxy_cli_arguments,
        build_proxy_controller_from_args,
        build_redis_coordinator_from_args,
    )

    ap = argparse.ArgumentParser()
    add_proxy_cli_arguments(ap, include_rotate_per_device=True)
    args = ap.parse_args(["--proxy-guard", "--proxy-pool", "residential", "--no-proxy-round-robin"])
    args.redis_url = ""
    args.redis_prefix = "p"
    args.worker_id = "w1"
    args.no_redis = False
    args.check_redis = False
    args.push_devices = False
    args.watch_redis = False

    ctrl = build_proxy_controller_from_args(args, ProxyConfig(enabled=True), base_cfg_dir=".")
    assert ctrl is not None
    assert ctrl.pool == "residential"
    assert ctrl.round_robin is False
    assert ctrl.local_proxy_url == ""

    rcoord = build_redis_coordinator_from_args(args, RedisConfig(enabled=True, url="redis://127.0.0.1:6379"))
    assert rcoord is not None
    assert rcoord.worker_id == "w1"


def test_import_cookies_prioritizes_asus_targets_uses_network_setcookies_and_expands_domain(monkeypatch):
    import app.infrastructure.webview2_cdp as cdp_mod

    cdp = cdp_mod.WebView2CdpClient()
    monkeypatch.setattr(
        cdp,
        "list_targets",
        lambda timeout=1.0: [
            {"id": "dt", "type": "page", "url": "devtools://devtools/bundled/inspector.html", "webSocketDebuggerUrl": "ws://dt"},
            {"id": "err", "type": "page", "url": "chrome-error://chromewebdata/", "webSocketDebuggerUrl": "ws://err"},
            {"id": "asc", "type": "webview", "url": "https://asc-appservice-03.asus.com/login", "webSocketDebuggerUrl": "ws://asc"},
        ],
    )
    rpc_calls = []

    def fake_rpc(ws_url, method, params=None, timeout=12.0):
        rpc_calls.append((ws_url, method, params))
        return {}

    monkeypatch.setattr(cdp_mod, "_cdp_rpc", fake_rpc)
    sent = cdp.import_cookies([
        {"name": "aticket", "value": "a" * 32, "domain": "account.asus.com", "path": "/", "httpOnly": False, "secure": True},
        {"name": "SSOAuth", "value": "auth1=xyz", "domain": ".asus.com", "path": "/", "httpOnly": True, "secure": True},
    ])
    assert sent == 3
    assert len(rpc_calls) == 1
    ws_used, method_used, params_used = rpc_calls[0]
    assert ws_used == "ws://asc"
    assert method_used == "Network.setCookies"
    domains = [(c["name"], c["domain"]) for c in params_used["cookies"]]
    assert ("aticket", "account.asus.com") in domains
    assert ("aticket", ".asus.com") in domains
    assert ("SSOAuth", ".asus.com") in domains


def test_recover_error_page_never_calls_location_reload(monkeypatch):
    from app.infrastructure.webview2_cdp import WebView2CdpClient

    cdp = WebView2CdpClient()
    monkeypatch.setattr(
        cdp,
        "list_targets",
        lambda timeout=1.0: [
            {"id": "p1", "type": "page", "url": "https://asc-appservice-03.asus.com/", "webSocketDebuggerUrl": "ws://p1"},
            {"id": "e1", "type": "page", "url": "chrome-error://chromewebdata/", "webSocketDebuggerUrl": "ws://e1"},
        ],
    )
    js_scripts = []

    def fake_eval(ws_url, js_code, timeout=15.0):
        js_scripts.append((ws_url, js_code))
        return True

    monkeypatch.setattr(cdp, "_eval_js", fake_eval)
    assert cdp.recover_error_page() is True
    assert len(js_scripts) == 1
    assert js_scripts[0][0] == "ws://e1"
    assert "location.reload" not in js_scripts[0][1]


def test_login_via_cookies_refreshes_user_center_before_form_submit(monkeypatch):
    import time as _t
    from app.infrastructure.myasus_uia import PowerShellMyAsusUiDriver

    monkeypatch.setattr(_t, "sleep", lambda _s: None)
    d = PowerShellMyAsusUiDriver.__new__(PowerShellMyAsusUiDriver)
    calls = []
    state = {"acct": "old@domain.example"}

    class Cdp:
        def is_available(self):
            return True

        def import_cookies(self, cookies):
            calls.append("import")
            return len(cookies)

    d.cdp = Cdp()
    d.base_dir = "."
    d._log = lambda _m: None
    d.probe_current_account = lambda: state["acct"]
    d.logout_current_account = lambda: (calls.append("logout"), state.update({"acct": ""}), (True, ""))[-1]
    d.refresh_user_center = lambda: (calls.append("refresh_tab"), state.update({"acct": "new@domain.example"}), True)[-1]
    d.prepare_login_form = lambda _e, _p="": (calls.append("prepare"), (True, "ok"))[-1]

    ok, det = d.login_via_cookies("new@domain.example", "pw", [{"name": "aticket"}])
    assert ok is True and det == "cookie_login_ok"
    assert calls == ["logout", "import", "refresh_tab"]

