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


def test_extract_asus_otp_ignores_html_style_numbers_and_parses_vietnamese():
    from app.domain.parsers import extract_asus_otp_from_email

    raw = (
        b"From: ASUS Account <noreply@asus.com>\r\n"
        b"To: asus1@domain.example\r\n"
        b"Subject: ASUS Verification\r\n"
        b"Content-Type: text/html; charset=utf-8\r\n\r\n"
        b"<html><head><style>.box{z-index:100000;color:#333333;}</style></head>"
        b"<body><p>ASUS: M\xc3\xa3 x\xc3\xa1c minh c\xe1\xbb\xa7a b\xe1\xba\xa1n l\xc3\xa0: <b>654321</b></p></body></html>"
    )
    code, _subj, _to = extract_asus_otp_from_email(raw, target_to="asus1@domain.example")
    assert code == "654321"


def test_switcher_refreshes_otp_cursor_after_cookie_login_fallback():
    from app.application.account_switch_usecase import AccountSwitcher

    uid_counter = {"n": 100}
    seen_min_uids = []

    class FakeOtp:
        def snapshot_cursor(self):
            return uid_counter["n"]

        def wait_for_otp(self, *, target_to="", timeout_sec=60.0, poll_interval=3.0, min_uid=None):
            seen_min_uids.append(min_uid)
            return "999888", "ASUS OTP", target_to

    class FakeUi:
        def __init__(self):
            self.logged_in = False

        def is_running(self):
            return True

        def switch_cached_account(self, _t):
            return False, ""

        def probe_current_account(self):
            return "owner@domain.example" if self.logged_in else ""

        def probe_sso_state(self):
            return ("owner@domain.example", "none") if self.logged_in else ("", "otp")

        def logout_current_account(self):
            return True, ""

        def prepare_login_form(self, _e, _p=""):
            return True, "clicked=True"

        def fill_otp_code(self, code):
            if code == "999888":
                self.logged_in = True
                return True
            return False

    def failing_cookie_login(_e, _p):
        # Simulate Camoufox triggering an older OTP email (UID 101) before failing
        uid_counter["n"] = 101
        return False, "LOGIN_TIMEOUT"

    sw = AccountSwitcher(
        state_store=type("S", (), {"items": {"SN1": {"account": "owner@domain.example"}}, "get": lambda self, sn: self.items.get(sn, {})})(),
        account_store=type("A", (), {"accounts": {"owner@domain.example": {"password": "pw"}}, "default_max_devices": 2, "add_or_update": lambda self, *a, **kw: None})(),
        ui=FakeUi(),
        clipboard=type("C", (), {"copy": lambda self, _t: True})(),
        logger=type("L", (), {"log": lambda self, _m: None})(),
        prompter=type("P", (), {"print_line": lambda self, _m: None, "prompt": lambda self, _m: ""})(),
        otp_client=FakeOtp(),
        cookie_login_fn=failing_cookie_login,
    )
    acc, ok = sw.ensure_for_device("SN1", max_per_account=2)
    assert ok is True and acc == "owner@domain.example"
    assert seen_min_uids == [101]


def test_rate_limit_rotate_does_not_poison_residential_pool_or_disable_session():
    from app.infrastructure.proxy_guard import ProxyLease, ProxySessionController

    lease1 = ProxyLease(protocol="socks5", host="gw-us.example.com", port=9521, proxy_id="p_res_1", country="US", pool="residential", source="proxy_guard")
    reported = []

    class FakeClient:
        def lease_next(self, **_kw):
            return None, "HTTP 404: No healthy upstream proxy available in pool 'residential'"

        def report_health(self, proxy_id, *, success, **_kw):
            reported.append((proxy_id, success))

    class FakeRelay:
        port = 59123
        local_url = "http://127.0.0.1:59123"

        def __init__(self):
            self.leases = []

        def set_lease(self, lease):
            self.leases.append(lease.proxy_id)

        def snapshot_and_reset_stats(self):
            return 0, 0, 0, 0

        def stop(self):
            raise AssertionError("relay should not be stopped on soft rate_limit 404")

    ctrl = ProxySessionController(use_proxy_guard=False, pool="residential", round_robin=True, apply_system_proxy=False)
    ctrl._client = FakeClient()
    ctrl._relay = FakeRelay()
    ctrl._started = True
    ctrl._current_lease = lease1

    rotated = ctrl.rotate(reason="rate_limit_60s:asus1@domain.example")
    assert rotated is False
    assert ctrl._disabled_for_session is False
    assert ctrl.active is True
    assert ctrl.current_lease is lease1
    assert "p_res_1" not in ctrl._failed_proxy_ids
    assert reported == []


def test_camoufox_leak_guard_prefs_and_expanded_geo_sync():
    from app.infrastructure.camoufox_signup import (
        CamoufoxAsusAccountDriver,
        PROXY_LEAK_GUARD_PREFS,
        geo_context_kwargs,
    )

    assert PROXY_LEAK_GUARD_PREFS["media.peerconnection.ice.no_host"] is True
    assert PROXY_LEAK_GUARD_PREFS["media.peerconnection.ice.proxy_only_if_behind_proxy"] is True
    assert PROXY_LEAK_GUARD_PREFS["network.trr.mode"] == 5
    assert PROXY_LEAK_GUARD_PREFS["network.dns.disableIPv6"] is True
    assert geo_context_kwargs("SG") == {"locale": "en-SG", "timezone_id": "Asia/Singapore"}
    assert geo_context_kwargs("de") == {"locale": "de-DE", "timezone_id": "Europe/Berlin"}

    drv = CamoufoxAsusAccountDriver(proxy_server="http://127.0.0.1:59123", geo_country="US")
    drv.reset_context(geo_country="JP")
    assert drv.geo_country == "JP"
    assert drv._ctx_kwargs()["timezone_id"] == "Asia/Tokyo"


def test_sticky_session_auto_generates_session_id():
    from app.infrastructure.proxy_guard import ProxySessionController

    ctrl = ProxySessionController(strategy="sticky_session", round_robin=False, apply_system_proxy=False)
    assert ctrl.strategy == "sticky_session"
    assert ctrl.session_id.startswith("sess-") and len(ctrl.session_id) > 8


def test_generate_password_uses_only_asus_safe_symbols():
    from app.domain.policies import generate_password

    allowed_syms = set("!@#$%^?")
    for _ in range(50):
        pw = generate_password(14)
        assert len(pw) == 14
        assert "&" not in pw and "*" not in pw
        syms_used = {ch for ch in pw if not ch.isalnum()}
        assert syms_used and syms_used.issubset(allowed_syms)


def test_ensure_responsive_restarts_myasus_when_not_responding():
    from app.infrastructure.myasus_uia import PowerShellMyAsusUiDriver

    restarted = []
    d = PowerShellMyAsusUiDriver.__new__(PowerShellMyAsusUiDriver)
    d._log = lambda _m: None
    d.is_responding = lambda: False
    d.restart_app = lambda wait_sec=12.0: (restarted.append(wait_sec), True)[-1]

    assert d.ensure_responsive() is True
    assert restarted == [12.0]

    restarted.clear()
    d.is_responding = lambda: True
    assert d.ensure_responsive() is True
    assert restarted == []


def test_probe_sso_state_uses_fast_cdp_without_spawning_powershell_while_login_visible():
    import time as _t
    from app.infrastructure.myasus_uia import PowerShellMyAsusUiDriver

    ps_calls = []
    d = PowerShellMyAsusUiDriver.__new__(PowerShellMyAsusUiDriver)
    d._last_uia_probe_ts = _t.monotonic()
    d.cdp = type("C", (), {"get_sso_view_state": lambda self: "login"})()
    d._run_helper_cmd = lambda args, **_kw: (ps_calls.append(args), (0, "", "sso:login"))[-1]

    acct, st = d.probe_sso_state()
    assert (acct, st) == ("", "login")
    assert ps_calls == []

    # When SSO view closes (cdp returns ""), UIA runs once to confirm logged-in account
    d.cdp = type("C", (), {"get_sso_view_state": lambda self: ""})()
    d._run_helper_cmd = lambda args, **_kw: (ps_calls.append(args), (0, "ok@domain.example", "sso:none"))[-1]
    acct2, st2 = d.probe_sso_state()
    assert (acct2, st2) == ("ok@domain.example", "none")
    assert ps_calls == [["-probeAccountOnly"]]


def test_relay_selective_routing_proxies_asus_and_recaptcha_only():
    from app.infrastructure.proxy_guard import DEFAULT_PROXIED_HOST_SUFFIXES, LocalAuthProxyRelay

    relay = LocalAuthProxyRelay(proxy_only_suffixes=DEFAULT_PROXIED_HOST_SUFFIXES)
    assert relay._is_bypassed("account.asus.com") is False
    assert relay._is_bypassed("asc-appservice-03.asus.com") is False
    assert relay._is_bypassed("www.google.com") is False
    assert relay._is_bypassed("www.gstatic.com") is False
    assert relay._is_bypassed("api.ipify.org") is False
    assert relay._is_bypassed("settings-win.data.microsoft.com") is True
    assert relay._is_bypassed("edge.microsoft.com") is True


def test_api_redeem_batch_service_claims_offer_and_caches_member_token():
    from app.application.api_redeem_usecase import ApiRedeemBatchService
    from app.domain.models import DeviceEntry

    calls = []

    class FakeApi:
        def probe_activity(self, *, sn, model, proxy_url=""):
            calls.append(("probe", sn))
            return {
                "http": 200,
                "json": {
                    "Result": 1,
                    "Events": [{"EventKey": "Gemini_AI_Pro", "RedeemState": 1}],
                },
            }

        def exchange_member_token(self, *, ticket, proxy_url=""):
            calls.append(("token", ticket))
            return {"http": 200, "json": {"Token": "tok-abc-123"}}

        def redeem_event(self, *, sn, model, cn, event_key, token, cusid="", email="", lang="zh-TW", proxy_url=""):
            calls.append(("redeem", sn, token, cusid, event_key))
            return {
                "http": 200,
                "json": {"Result": 1, "RedeemUrl": f"https://one.google.com/offer/{sn.lower()}"},
            }

    class FakeProductsApi:
        def get_login_info(self, _ticket):
            return {"Result": {"LoginInfo": {"Email": "owner@domain.example", "CusId": "CUS999"}}}

    class FakeBrowser:
        def login_account(self, email_addr, password, **_kw):
            calls.append(("camoufox_login", email_addr))
            return True, "logged_in"

        def export_cookies(self):
            return [{"name": "aticket", "value": "a" * 32, "domain": ".asus.com"}]

        def close(self):
            calls.append(("camoufox_close",))

    class FakeState:
        def __init__(self):
            self.items = {
                "SN1": {"status": "registered", "registered": True, "account": "owner@domain.example"},
                "SN2": {"status": "registered", "registered": True, "account": "owner@domain.example"},
            }

        def get(self, sn):
            return dict(self.items.get(sn, {}))

        def record_outcome(self, **kw):
            self.items[kw["sn"]] = {"status": "redeemed", "link": kw["link"], "account": kw["account"]}
            return self.items[kw["sn"]]

        def save(self):
            pass

    links = []
    svc = ApiRedeemBatchService(
        api=FakeApi(),
        products_api=FakeProductsApi(),
        state_store=FakeState(),
        account_store=type("A", (), {"accounts": {"owner@domain.example": {"password": "pw"}}, "sync_from_state_items": lambda self, _x: None})(),
        offer_output=type("O", (), {"append_link": lambda self, _p, sub, link: (links.append((sub, link)), True)[-1]})(),
        report_output=type("R", (), {"write_report": lambda self, *a, **kw: 0})(),
        browser_factory=lambda _r, _g: FakeBrowser(),
        logger=type("L", (), {"log": lambda self, _m: None})(),
        sleep_fn=lambda _s: None,
    )
    devs = [DeviceEntry("SN1", "GA403", "1111"), DeviceEntry("SN2", "GA403", "2222")]
    rc = svc.run_batch(
        devices=devs,
        all_devices=devs,
        output_path="out.csv",
        report_path="rep.csv",
        eligible_subs={"GA403": "pro"},
        device_delay=0,
    )
    assert rc == 0
    assert links == [
        ("pro", "https://one.google.com/offer/sn1"),
        ("pro", "https://one.google.com/offer/sn2"),
    ]
    # /Member/Token + Camoufox login must run ONLY ONCE for both SNs of the same owner account!
    assert [c[0] for c in calls].count("camoufox_login") == 1
    assert [c[0] for c in calls].count("token") == 1
    assert [c[0] for c in calls].count("redeem") == 2


def test_myasus_api_client_uses_exact_dto_schema_for_member_token_and_redeem(monkeypatch):
    import myasus_protocol
    from app.infrastructure.myasus_api_client import MyAsusRedeemApiClient

    captured = []

    def fake_seal(secret, rsa_xml, action, kv, payload, **kw):
        captured.append((action, dict(payload), kw.get("path")))
        return {"http": 200, "json": {"token": "tok-1"}}

    monkeypatch.setattr(myasus_protocol, "seal", fake_seal)
    client = MyAsusRedeemApiClient()
    client._kv_cache = {
        "commonvalidate_secret": "s1",
        "commonvalidate_rsa": "rsa-old",
        "commonredeem_rsa": "rsa-new",
        "member_token_secret": "s2",
        "member_token_rsa": "rsa-tok",
    }

    client.exchange_member_token(ticket="a" * 32)
    client.redeem_event(
        sn="SN1",
        model="GA403",
        cn="ABCD",
        event_key="Gemini_AI_Pro",
        token="tok-1",
        cusid="CUS1",
        email="owner@domain.example",
    )

    assert captured[0][0] == "MemberToken"
    assert captured[0][1] == {"ticket": "a" * 32, "project": "MyASUS"}
    assert captured[1][0] == "CommonRedeem"
    assert captured[1][1]["Reserved"] is None
    assert captured[1][1]["CheckNumber"] == "ABCD"
    assert captured[1][1]["Lang"] == "en"
    assert len(captured[1][1]["TPM"]) == 64
    assert captured[1][1]["TPM"] == captured[1][1]["TPM"].upper()


def test_extract_cusid_from_login_info_jwt_and_cookies():
    import base64
    import json
    from app.domain.policies import (
        extract_cusid_from_cookies,
        extract_cusid_from_jwt,
        extract_cusid_from_login_info,
    )

    assert extract_cusid_from_login_info({"Result": {"LoginInfo": {"CusID": "CUS-777"}}}) == "CUS-777"
    assert extract_cusid_from_login_info({"data": {"user": {"cus_id": "CUS-888"}}}) == "CUS-888"

    payload_b64 = base64.urlsafe_b64encode(json.dumps({"CusID": "JWT-999"}).encode()).decode().rstrip("=")
    assert extract_cusid_from_jwt(f"hdr.{payload_b64}.sig") == "JWT-999"

    assert extract_cusid_from_cookies([
        {"domain": ".asus.com", "name": "SSOAuth", "value": "foo=1&CusID=CK-123&bar=2"}
    ]) == "CK-123"
    # Masked email in `mid` cookie must NOT be treated as a CusID
    assert extract_cusid_from_cookies([
        {"domain": "account.asus.com", "name": "mid", "value": "asu*************@domain.example"}
    ]) == ""
    assert extract_cusid_from_cookies([
        {"domain": "account.asus.com", "name": "eid", "value": "14B7B500-1111-2222-3333-444455556666"}
    ]) == "14B7B500-1111-2222-3333-444455556666"


def test_host_family_does_not_blacklist_generic_backconnect_gateways():
    from app.infrastructure.proxy_guard import _host_family

    assert _host_family("gw-us.bifrostnetwork.cc") == ""
    assert _host_family("1.2.3.4") == ""
    assert _host_family("vn-hcm-v014.prod.surfshark.com") == "vn-hcm.prod.surfshark.com"


def test_camoufox_extract_cusid_intercepts_info_xhr_uuid():
    from app.infrastructure.camoufox_signup import CamoufoxAsusAccountDriver

    drv = CamoufoxAsusAccountDriver.__new__(CamoufoxAsusAccountDriver)
    drv._logger = None

    class FakeResp:
        url = "https://account.asus.com/api/v1/Member/GetUserData"
        headers = {"content-type": "application/json"}

        def text(self):
            return '{"Status":"200","Result":{"CusId":"14b7b500-1111-2222-3333-444455556666"}}'

    class FakePage:
        def __init__(self):
            self._listeners = []

        def evaluate(self, _js):
            return ""

        def on(self, event, fn):
            if event == "response":
                self._listeners.append(fn)

        def remove_listener(self, event, fn):
            if fn in self._listeners:
                self._listeners.remove(fn)

        def goto(self, _url, **_kw):
            for fn in list(self._listeners):
                fn(FakeResp())

        def content(self):
            return "<html></html>"

    drv._page = FakePage()
    assert drv.extract_cusid() == "14B7B500-1111-2222-3333-444455556666"


def test_api_redeem_skips_state4_and_does_not_repeat_camoufox_on_member_token_400():
    from app.application.api_redeem_usecase import ApiRedeemBatchService
    from app.domain.models import DeviceEntry

    calls = []

    class FakeApi:
        def probe_activity(self, *, sn, model, proxy_url=""):
            st = 4 if sn == "SN_STATE4" else 1
            ev = {"EventKey": "Google_AI_Plus", "RedeemState": st}
            if st == 4:
                ev["RequestTime"] = "2026-12-04T17:54:11Z"
            return {"http": 200, "json": {"Result": 1, "Events": [ev]}}

        def exchange_member_token(self, *, ticket, proxy_url=""):
            calls.append(("token", ticket))
            return {"http": 400, "json": {"expires_in": 0, "result": 11, "token": ""}}

        def redeem_event(self, **_kw):
            calls.append(("redeem",))
            return {"http": 200, "json": {}}

    class FakeBrowser:
        def login_account(self, email_addr, password, **_kw):
            calls.append(("camoufox_login", email_addr))
            return True, "logged_in"

        def export_cookies(self):
            return [{"name": "aticket", "value": "b" * 32, "domain": ".asus.com"}]

        def close(self):
            pass

    recorded = []
    published = []

    class FakeCoord:
        active = True

        def sync_state(self, _items, only_sns=None):
            return {}

        def try_claim_device(self, _sn):
            return True

        def release_device(self, _sn):
            pass

        def publish_device_outcome(self, sn, rec):
            published.append((sn, rec))

    class FakeState:
        def __init__(self):
            self.items = {
                "SN_STATE4": {"status": "registered", "registered": True, "account": "u1@domain.example"},
                "SN_STATE1": {"status": "registered", "registered": True, "account": "u2@domain.example"},
            }

        def get(self, sn):
            return dict(self.items.get(sn, {}))

        def record_outcome(self, **kw):
            rec = {"status": "no_offer", "events": kw["events"], "message": kw["message"], "account": kw["account"]}
            recorded.append((kw["sn"], rec))
            self.items[kw["sn"]] = rec
            return rec

        def save(self):
            pass

    svc = ApiRedeemBatchService(
        api=FakeApi(),
        products_api=None,
        state_store=FakeState(),
        account_store=type("A", (), {
            "accounts": {"u1@domain.example": {"password": "pw"}, "u2@domain.example": {"password": "pw"}},
            "sync_from_state_items": lambda self, _x: None,
        })(),
        offer_output=type("O", (), {"append_link": lambda self, *a: True})(),
        report_output=type("R", (), {"write_report": lambda self, *a, **kw: 0})(),
        browser_factory=lambda _r, _g: FakeBrowser(),
        logger=type("L", (), {"log": lambda self, _m: None})(),
        coordinator=FakeCoord(),
        sleep_fn=lambda _s: None,
    )
    devs = [DeviceEntry("SN_STATE4", "M1405YA", "1111"), DeviceEntry("SN_STATE1", "GA403UI", "2222")]
    rc = svc.run_batch(
        devices=devs,
        all_devices=devs,
        output_path="out.csv",
        report_path="rep.csv",
        eligible_subs={"M1405YA": "plus", "GA403UI": "pro"},
        device_delay=0,
    )
    assert rc == 1
    # SN_STATE4 must never trigger Camoufox; SN_STATE1 must trigger Camoufox ONLY ONCE (not twice on HTTP 400).
    assert calls == [
        ("camoufox_login", "u2@domain.example"),
        ("token", "b" * 32),
    ]
    # SN_STATE4 must be cached locally and published to Redis so other VMs skip it.
    assert len(recorded) == 1 and recorded[0][0] == "SN_STATE4"
    assert recorded[0][1]["events"] == ["NO_OFFER"]
    assert "RedeemState=4" in recorded[0][1]["message"]
    assert "RequestTime=2026-12-04T17:54:11Z" in recorded[0][1]["message"]
    assert len(published) == 1 and published[0][0] == "SN_STATE4"


def test_redis_coordinator_account_lock_claim_release_and_close():
    from app.infrastructure.redis_sync import RedisCoordinator

    ops = []
    held = {}

    class FakeClient:
        def set_nx_ex(self, key, val, ttl):
            ops.append(("set_nx_ex", key, val, ttl))
            if key in held:
                return False
            held[key] = val
            return True

        def release_if_owner(self, key, owner):
            ops.append(("release", key, owner))
            if held.get(key) == owner:
                del held[key]
                return True
            return False

        def close(self):
            ops.append(("close",))

    c1 = RedisCoordinator(url="redis://127.0.0.1:6379", prefix="myasus", worker_id="VM1-1")
    c2 = RedisCoordinator(url="redis://127.0.0.1:6379", prefix="myasus", worker_id="VM2-2")
    shared = FakeClient()
    c1._client = shared
    c2._client = shared
    c1._active = True
    c2._active = True

    assert c1.try_claim_account("User@Domain.Example") is True
    # Re-entrant for same worker
    assert c1.try_claim_account("user@domain.example") is True
    # Blocked for another worker while held
    assert c2.try_claim_account("user@domain.example") is False
    assert "myasus:lock:acc:user@domain.example" in held

    c1.close()
    assert "myasus:lock:acc:user@domain.example" not in held
    assert c2.try_claim_account("user@domain.example") is True
    c2.release_account("user@domain.example")
    assert "myasus:lock:acc:user@domain.example" not in held


def test_api_redeem_defers_and_retries_when_account_locked_by_other_vm():
    from app.application.api_redeem_usecase import ApiRedeemBatchService
    from app.domain.models import DeviceEntry

    events = []
    acc_attempts = {"count": 0}
    links = []

    class FakeCoord:
        active = True
        worker_id = "VM-TEST"

        def sync_state(self, local_items, only_sns=None):
            return {}

        def try_claim_device(self, sn):
            events.append(("claim_sn", sn))
            return True

        def release_device(self, sn):
            events.append(("release_sn", sn))

        def try_claim_account(self, email_addr):
            acc_attempts["count"] += 1
            events.append(("claim_acc", email_addr, acc_attempts["count"]))
            # First attempt busy on another VM; second pass succeeds
            return acc_attempts["count"] >= 2

        def release_account(self, email_addr):
            events.append(("release_acc", email_addr))

        def publish_device_outcome(self, sn, rec):
            events.append(("publish", sn, rec.get("status")))

    class FakeApi:
        def probe_activity(self, *, sn, model, proxy_url=""):
            return {
                "http": 200,
                "json": {
                    "Result": 1,
                    "Events": [{"EventKey": "Google_AI_Plus", "RedeemState": 1}],
                },
            }

        def exchange_member_token(self, *, ticket, proxy_url=""):
            return {"http": 200, "json": {"result": 1, "token": "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJ0ZXN0In0.sig1234567890"}}

        def get_user_data_by_ticket(self, *, ticket, proxy_url=""):
            return {"http": 200, "json": {"CusId": "11111111-2222-3333-4444-555555555555"}}

        def redeem_event(self, **kw):
            events.append(("redeem", kw["sn"], kw["email"]))
            return {
                "http": 200,
                "json": {
                    "Result": 1,
                    "RedeemState": 2,
                    "RedeemCode": "https://one.google.com/offer/TESTCODE123",
                },
            }

    class FakeBrowser:
        def login_account(self, email_addr, password, **_kw):
            events.append(("login", email_addr))
            return True, "ok"

        def export_cookies(self):
            return [{"name": "aticket", "value": "c" * 32, "domain": ".asus.com"}]

        def close(self):
            pass

    class FakeState:
        def __init__(self):
            self.items = {
                "SN_DEFER1": {"status": "registered", "registered": True, "account": "shared@domain.example"},
            }

        def get(self, sn):
            return dict(self.items.get(sn, {}))

        def record_outcome(self, **kw):
            rec = {"status": "redeemed", "link": kw.get("link", ""), "account": kw.get("account", "")}
            self.items[kw["sn"]] = rec
            return rec

        def save(self):
            pass

    svc = ApiRedeemBatchService(
        api=FakeApi(),
        products_api=None,
        state_store=FakeState(),
        account_store=type("A", (), {
            "accounts": {"shared@domain.example": {"password": "pw"}},
            "sync_from_state_items": lambda self, _x: None,
        })(),
        offer_output=type("O", (), {"append_link": lambda self, _p, sub, lnk: links.append((sub, lnk)) or True})(),
        report_output=type("R", (), {"write_report": lambda self, *a, **kw: 0})(),
        browser_factory=lambda _r, _g: FakeBrowser(),
        logger=type("L", (), {"log": lambda self, _m: None})(),
        coordinator=FakeCoord(),
        sleep_fn=lambda _s: None,
    )
    devs = [DeviceEntry("SN_DEFER1", "GA403UI", "ABCD")]
    rc = svc.run_batch(
        devices=devs,
        all_devices=devs,
        output_path="out.csv",
        report_path="rep.csv",
        eligible_subs={"GA403UI": "pro"},
        device_delay=0,
    )
    assert rc == 0
    assert links == [("plus", "https://one.google.com/offer/TESTCODE123")]
    # Pass 1 claimed SN, saw account locked, released SN without logging in;
    # Pass 2 claimed SN + account, logged in, redeemed, released account + SN.
    assert ("claim_acc", "shared@domain.example", 1) in events
    assert ("claim_acc", "shared@domain.example", 2) in events
    assert ("release_acc", "shared@domain.example") in events
    assert events.count(("login", "shared@domain.example")) == 1


def test_add_products_batch_skips_no_offer_devices_before_claiming():
    from app.application.product_registration_usecase import add_products_batch
    from app.domain.models import DeviceEntry

    claimed = []
    logs = []

    class FakeCoord:
        active = True

        def pull_devices(self):
            return []

        def push_devices(self, _devs):
            return 0

        def sync_state(self, _items, only_sns=None):
            return {}

        def try_claim_device(self, sn):
            claimed.append(sn)
            return True

        def release_device(self, _sn):
            pass

    class FakeState:
        def __init__(self):
            self.items = {
                "SN_NO_OFFER": {"status": "no_offer", "registered": False},
            }

        def get(self, sn):
            return dict(self.items.get(sn, {}))

        def is_registered(self, sn):
            return bool(self.items.get(sn, {}).get("registered"))

        def save(self):
            pass

    rc = add_products_batch(
        devices=[DeviceEntry("SN_NO_OFFER", "X1605VA", "1234")],
        state_store=FakeState(),
        account_store=type("A", (), {"accounts": {}, "default_max_devices": 2, "sync_from_state_items": lambda self, _x: None})(),
        browser=type("B", (), {})(),
        product_reg_url="https://account.asus.com/registerform.aspx",
        coordinator=FakeCoord(),
        eligible_subs={},
        prompter=type("P", (), {"print_line": lambda self, m: logs.append(m)})(),
    )
    assert rc == 0
    assert claimed == []
    assert any("Khong con SN nao chua dang ky" in m for m in logs)


def test_api_redeem_reuses_single_account_for_unregistered_devices_without_add_products():
    from app.application.api_redeem_usecase import ApiRedeemBatchService
    from app.domain.models import DeviceEntry

    logins = []
    redeems = []
    links = []

    class FakeApi:
        def probe_activity(self, *, sn, model, proxy_url=""):
            return {
                "http": 200,
                "json": {
                    "Result": 1,
                    "Events": [{"EventKey": "Gemini_AI_Pro", "RedeemState": 1}],
                },
            }

        def exchange_member_token(self, *, ticket, proxy_url=""):
            return {"http": 200, "json": {"result": 1, "token": "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJ0ZXN0In0.sig1234567890"}}

        def get_user_data_by_ticket(self, *, ticket, proxy_url=""):
            return {"http": 200, "json": {"CusId": "11111111-2222-3333-4444-555555555555"}}

        def redeem_event(self, **kw):
            redeems.append((kw["sn"], kw["email"], kw["cusid"]))
            return {
                "http": 200,
                "json": {
                    "Result": 1,
                    "RedeemState": 2,
                    "RedeemCode": f"https://one.google.com/offer/OFFER_{kw['sn']}",
                },
            }

    class FakeBrowser:
        def login_account(self, email_addr, password, **_kw):
            logins.append(email_addr)
            return True, "ok"

        def export_cookies(self):
            return [{"name": "aticket", "value": "d" * 32, "domain": ".asus.com"}]

        def close(self):
            pass

    class FakeState:
        def __init__(self):
            # Neither SN has ever been registered via --add-products (empty state)
            self.items = {}

        def get(self, sn):
            return dict(self.items.get(sn, {}))

        def record_outcome(self, **kw):
            rec = {"status": "redeemed", "link": kw.get("link", ""), "account": kw.get("account", "")}
            self.items[kw["sn"]] = rec
            return rec

        def save(self):
            pass

    svc = ApiRedeemBatchService(
        api=FakeApi(),
        products_api=None,
        state_store=FakeState(),
        account_store=type("A", (), {
            "accounts": {
                "pool1@domain.example": {"password": "pw1", "status": "active"},
                "pool2@domain.example": {"password": "pw2", "status": "active"},
            },
            "sync_from_state_items": lambda self, _x: None,
        })(),
        offer_output=type("O", (), {"append_link": lambda self, _p, sub, lnk: links.append((sub, lnk)) or True})(),
        report_output=type("R", (), {"write_report": lambda self, *a, **kw: 0})(),
        browser_factory=lambda _r, _g: FakeBrowser(),
        logger=type("L", (), {"log": lambda self, _m: None})(),
        sleep_fn=lambda _s: None,
    )
    devs = [
        DeviceEntry("SN_UNREG_1", "GA403UI", "1111"),
        DeviceEntry("SN_UNREG_2", "GA403UV", "2222"),
    ]
    rc = svc.run_batch(
        devices=devs,
        all_devices=devs,
        output_path="out.csv",
        report_path="rep.csv",
        eligible_subs={"GA403UI": "pro", "GA403UV": "pro"},
        device_delay=0,
    )
    assert rc == 0
    # Camoufox must login ONLY ONCE and reuse the same cached account for both unregistered SNs
    assert logins == ["pool1@domain.example"]
    assert redeems == [
        ("SN_UNREG_1", "pool1@domain.example", "11111111-2222-3333-4444-555555555555"),
        ("SN_UNREG_2", "pool1@domain.example", "11111111-2222-3333-4444-555555555555"),
    ]
    assert links == [
        ("pro", "https://one.google.com/offer/OFFER_SN_UNREG_1"),
        ("pro", "https://one.google.com/offer/OFFER_SN_UNREG_2"),
    ]


def test_session_cache_store_persists_and_invalidates(tmp_path):
    from app.infrastructure.storage import JsonSessionCacheStore

    p = str(tmp_path / "session_cache.json")
    s1 = JsonSessionCacheStore(p)
    s1.save_session(
        "User@Domain.Example",
        aticket="a" * 32,
        token="jwt.payload.sig",
        cusid="11111111-2222-3333-4444-555555555555",
        token_exp=9999999999.0,
    )
    s2 = JsonSessionCacheStore(p)
    rec = s2.get("user@domain.example")
    assert rec["aticket"] == "a" * 32
    assert rec["token"] == "jwt.payload.sig"
    assert rec["cusid"] == "11111111-2222-3333-4444-555555555555"
    assert rec["token_exp"] == 9999999999.0

    s2.invalidate("user@domain.example")
    s3 = JsonSessionCacheStore(p)
    assert s3.get("user@domain.example") == {}


def test_api_redeem_uses_disk_jwt_and_aticket_cache_without_opening_browser(tmp_path):
    import base64
    import json
    import time
    from app.application.api_redeem_usecase import ApiRedeemBatchService
    from app.domain.models import DeviceEntry
    from app.infrastructure.storage import JsonSessionCacheStore

    def _make_jwt(exp_ts):
        hdr = base64.urlsafe_b64encode(b'{"alg":"HS256"}').decode().rstrip("=")
        pay = base64.urlsafe_b64encode(json.dumps({"exp": exp_ts, "sub": "sub1"}).encode()).decode().rstrip("=")
        return f"{hdr}.{pay}.sig1234567890"

    valid_jwt = _make_jwt(int(time.time()) + 3600)
    expired_jwt = _make_jwt(int(time.time()) - 300)
    refreshed_jwt = _make_jwt(int(time.time()) + 7200)

    cache_path = str(tmp_path / "session_cache.json")
    scache = JsonSessionCacheStore(cache_path)
    scache.save_session(
        "cached@domain.example",
        aticket="e" * 32,
        token=valid_jwt,
        cusid="11111111-2222-3333-4444-555555555555",
        token_exp=time.time() + 3600,
    )

    calls = []

    class FakeApi:
        def probe_activity(self, *, sn, model, proxy_url=""):
            return {"http": 200, "json": {"Result": 1, "Events": [{"EventKey": "Google_AI_Plus", "RedeemState": 1}]}}

        def exchange_member_token(self, *, ticket, proxy_url=""):
            calls.append(("exchange_token", ticket))
            return {"http": 200, "json": {"result": 1, "token": refreshed_jwt}}

        def get_user_data_by_ticket(self, *, ticket, proxy_url=""):
            calls.append(("get_user_data", ticket))
            return {"http": 200, "json": {"CusId": "11111111-2222-3333-4444-555555555555"}}

        def redeem_event(self, **kw):
            calls.append(("redeem", kw["sn"], kw["token"]))
            return {"http": 200, "json": {"Result": 1, "RedeemState": 2, "RedeemCode": f"https://one.google.com/offer/OK_{kw['sn']}"}}

    def _boom_browser(_r, _g):
        raise AssertionError("Camoufox must NOT be opened when JWT or aticket cache is valid")

    class FakeState:
        def __init__(self):
            self.items = {}
        def get(self, sn):
            return dict(self.items.get(sn, {}))
        def record_outcome(self, **kw):
            rec = {"status": "redeemed", "link": kw.get("link", ""), "account": kw.get("account", "")}
            self.items[kw["sn"]] = rec
            return rec
        def save(self):
            pass

    # Tier 1: valid JWT on disk -> 0 browser opens, 0 /Member/Token calls
    svc1 = ApiRedeemBatchService(
        api=FakeApi(),
        products_api=None,
        state_store=FakeState(),
        account_store=type("A", (), {
            "accounts": {"cached@domain.example": {"password": "pw", "status": "active"}},
            "sync_from_state_items": lambda self, _x: None,
        })(),
        offer_output=type("O", (), {"append_link": lambda self, *a: True})(),
        report_output=type("R", (), {"write_report": lambda self, *a, **kw: 0})(),
        browser_factory=_boom_browser,
        logger=type("L", (), {"log": lambda self, _m: None})(),
        session_cache=scache,
        sleep_fn=lambda _s: None,
    )
    dev1 = [DeviceEntry("SN_CACHE_1", "GA403UI", "1111")]
    assert svc1.run_batch(devices=dev1, all_devices=dev1, output_path="o.csv", report_path="r.csv", eligible_subs={"GA403UI": "plus"}, device_delay=0) == 0
    assert calls == [("redeem", "SN_CACHE_1", valid_jwt)]

    # Tier 2: expired JWT + valid aticket on disk -> 0 browser opens, refreshes via /Member/Token
    calls.clear()
    scache.save_session(
        "cached@domain.example",
        aticket="e" * 32,
        token=expired_jwt,
        cusid="11111111-2222-3333-4444-555555555555",
        token_exp=time.time() - 300,
    )
    svc2 = ApiRedeemBatchService(
        api=FakeApi(),
        products_api=None,
        state_store=FakeState(),
        account_store=type("A", (), {
            "accounts": {"cached@domain.example": {"password": "pw", "status": "active"}},
            "sync_from_state_items": lambda self, _x: None,
        })(),
        offer_output=type("O", (), {"append_link": lambda self, *a: True})(),
        report_output=type("R", (), {"write_report": lambda self, *a, **kw: 0})(),
        browser_factory=_boom_browser,
        logger=type("L", (), {"log": lambda self, _m: None})(),
        session_cache=scache,
        sleep_fn=lambda _s: None,
    )
    dev2 = [DeviceEntry("SN_CACHE_2", "GA403UI", "2222")]
    assert svc2.run_batch(devices=dev2, all_devices=dev2, output_path="o.csv", report_path="r.csv", eligible_subs={"GA403UI": "plus"}, device_delay=0) == 0
    assert calls == [
        ("exchange_token", "e" * 32),
        ("redeem", "SN_CACHE_2", refreshed_jwt),
    ]
    assert scache.get("cached@domain.example")["token"] == refreshed_jwt


def test_api_redeem_refreshes_stale_cache_on_http_401(tmp_path):
    import time
    from app.application.api_redeem_usecase import ApiRedeemBatchService
    from app.domain.models import DeviceEntry
    from app.infrastructure.storage import JsonSessionCacheStore

    scache = JsonSessionCacheStore(str(tmp_path / "session_cache.json"))
    scache.save_session(
        "stale@domain.example",
        aticket="f" * 32,
        token="stale.jwt.tok12345",
        cusid="11111111-2222-3333-4444-555555555555",
        token_exp=time.time() + 3600,
    )
    events = []

    class FakeApi:
        def probe_activity(self, *, sn, model, proxy_url=""):
            return {"http": 200, "json": {"Result": 1, "Events": [{"EventKey": "Google_AI_Plus", "RedeemState": 1}]}}

        def get_user_data_by_ticket(self, *, ticket, proxy_url=""):
            return {"http": 200, "json": {"CusId": "99999999-2222-3333-4444-555555555555"}}

        def exchange_member_token(self, *, ticket, proxy_url=""):
            return {"http": 200, "json": {"result": 1, "token": "fresh.jwt.tok99999"}}

        def redeem_event(self, **kw):
            events.append(("redeem", kw["token"]))
            if kw["token"] == "stale.jwt.tok12345":
                return {"http": 401, "json": {"Result": 99}}
            return {"http": 200, "json": {"Result": 1, "RedeemState": 2, "RedeemCode": "https://one.google.com/offer/FRESH1"}}

    class FakeBrowser:
        def login_account(self, email_addr, password, **_kw):
            events.append(("camoufox_login", email_addr))
            return True, "ok"
        def export_cookies(self):
            return [{"name": "aticket", "value": "9" * 32, "domain": ".asus.com"}]
        def close(self):
            pass

    class FakeState:
        def __init__(self):
            self.items = {}
        def get(self, sn):
            return dict(self.items.get(sn, {}))
        def record_outcome(self, **kw):
            rec = {"status": "redeemed", "link": kw.get("link", "")}
            self.items[kw["sn"]] = rec
            return rec
        def save(self):
            pass

    svc = ApiRedeemBatchService(
        api=FakeApi(),
        products_api=None,
        state_store=FakeState(),
        account_store=type("A", (), {
            "accounts": {"stale@domain.example": {"password": "pw", "status": "active"}},
            "sync_from_state_items": lambda self, _x: None,
        })(),
        offer_output=type("O", (), {"append_link": lambda self, *a: True})(),
        report_output=type("R", (), {"write_report": lambda self, *a, **kw: 0})(),
        browser_factory=lambda _r, _g: FakeBrowser(),
        logger=type("L", (), {"log": lambda self, _m: None})(),
        session_cache=scache,
        sleep_fn=lambda _s: None,
    )
    devs = [DeviceEntry("SN_401_RETRY", "GA403UI", "3333")]
    assert svc.run_batch(devices=devs, all_devices=devs, output_path="o.csv", report_path="r.csv", eligible_subs={"GA403UI": "plus"}, device_delay=0) == 0
    assert events == [
        ("redeem", "stale.jwt.tok12345"),
        ("camoufox_login", "stale@domain.example"),
        ("redeem", "fresh.jwt.tok99999"),
    ]
    assert scache.get("stale@domain.example")["token"] == "fresh.jwt.tok99999"


def test_api_redeem_round_robin_caches_and_rotates_three_accounts(tmp_path):
    import base64
    import json
    import time
    from app.application.api_redeem_usecase import ApiRedeemBatchService
    from app.domain.models import DeviceEntry
    from app.infrastructure.storage import JsonSessionCacheStore

    def _make_jwt(sub_val):
        hdr = base64.urlsafe_b64encode(b'{"alg":"HS256"}').decode().rstrip("=")
        pay = base64.urlsafe_b64encode(
            json.dumps({"exp": int(time.time()) + 3600, "sub": sub_val}).encode()
        ).decode().rstrip("=")
        return f"{hdr}.{pay}.sig1234567890"

    scache = JsonSessionCacheStore(str(tmp_path / "session_cache.json"))
    logins = []
    redeems = []

    class FakeApi:
        def probe_activity(self, *, sn, model, proxy_url=""):
            return {"http": 200, "json": {"Result": 1, "Events": [{"EventKey": "Google_AI_Plus", "RedeemState": 1}]}}

        def get_user_data_by_ticket(self, *, ticket, proxy_url=""):
            idx = ticket[0]
            return {"http": 200, "json": {"CusId": f"{idx*8}-2222-3333-4444-555555555555"}}

        def exchange_member_token(self, *, ticket, proxy_url=""):
            return {"http": 200, "json": {"result": 1, "token": _make_jwt(ticket[:4])}}

        def redeem_event(self, **kw):
            redeems.append((kw["sn"], kw["email"]))
            return {"http": 200, "json": {"Result": 1, "RedeemState": 2, "RedeemCode": f"https://one.google.com/offer/RR_{kw['sn']}"}}

    class FakeBrowser:
        def __init__(self):
            self._em = ""

        def login_account(self, email_addr, password, **_kw):
            self._em = email_addr
            logins.append(email_addr)
            return True, "ok"

        def export_cookies(self):
            ch = self._em[3]  # '1', '2', '3'
            return [{"name": "aticket", "value": ch * 32, "domain": ".asus.com"}]

        def close(self):
            pass

    class FakeState:
        def __init__(self):
            self.items = {}
        def get(self, sn):
            return dict(self.items.get(sn, {}))
        def record_outcome(self, **kw):
            rec = {"status": "redeemed", "link": kw.get("link", ""), "account": kw.get("account", "")}
            self.items[kw["sn"]] = rec
            return rec
        def save(self):
            pass

    svc = ApiRedeemBatchService(
        api=FakeApi(),
        products_api=None,
        state_store=FakeState(),
        account_store=type("A", (), {
            "accounts": {
                "acc0_used@domain.example": {"password": "pw0", "status": "active", "devices": ["OLD_SN_1"]},
                "acc1@domain.example": {"password": "pw1", "status": "active", "devices": []},
                "acc2@domain.example": {"password": "pw2", "status": "active", "devices": []},
                "acc3@domain.example": {"password": "pw3", "status": "active", "devices": []},
                "acc4@domain.example": {"password": "pw4", "status": "active", "devices": []},
            },
            "sync_from_state_items": lambda self, _x: None,
        })(),
        offer_output=type("O", (), {"append_link": lambda self, *a: True})(),
        report_output=type("R", (), {"write_report": lambda self, *a, **kw: 0})(),
        browser_factory=lambda _r, _g: FakeBrowser(),
        logger=type("L", (), {"log": lambda self, _m: None})(),
        session_cache=scache,
        sleep_fn=lambda _s: None,
    )
    devs = [DeviceEntry(f"SN_RR_{i}", "GA403UI", f"000{i}") for i in range(1, 7)]
    rc = svc.run_batch(
        devices=devs,
        all_devices=devs,
        output_path="o.csv",
        report_path="r.csv",
        eligible_subs={"GA403UI": "plus"},
        device_delay=0,
        account_pool_size=3,
    )
    assert rc == 0
    # Only 3 logins total for 6 devices, rotating round-robin acc1 -> acc2 -> acc3 -> acc1 -> acc2 -> acc3
    assert logins == ["acc1@domain.example", "acc2@domain.example", "acc3@domain.example"]
    assert redeems == [
        ("SN_RR_1", "acc1@domain.example"),
        ("SN_RR_2", "acc2@domain.example"),
        ("SN_RR_3", "acc3@domain.example"),
        ("SN_RR_4", "acc1@domain.example"),
        ("SN_RR_5", "acc2@domain.example"),
        ("SN_RR_6", "acc3@domain.example"),
    ]
    for em in ("acc1@domain.example", "acc2@domain.example", "acc3@domain.example"):
        assert scache.get(em).get("token")


def test_dashboard_csv_parser_extracts_model_codes_and_skips_missing_cn():
    from app.presentation.dashboard_server import extract_clean_model_code, parse_devices_csv_text

    assert extract_clean_model_code("ASUS ROG Strix G18 G815LR-S9002W") == "G815LR"
    assert extract_clean_model_code("ASUS Chromebook Plus CX34 (CX3402CBA-PQ0144)") == "CX3402CBA"
    assert extract_clean_model_code("GU405AR") == "GU405AR"

    sample = (
        "sn,model,cn\n"
        "T6NRKD01505923E,ASUS ROG Strix G18 G815LR-S9002W,GXA6\n"
        "TAN0CV09Z524439,ASUS Vivobook 15 (X1504ZA-BQ1838W),\n"
        "SBN0CX01R280466,ASUS Vivobook S 15 M5506UA-MA008W,3H19\n"
    )
    entries, skipped_no_cn = parse_devices_csv_text(sample)
    assert skipped_no_cn == 1
    assert [(e.sn, e.model, e.cn) for e in entries] == [
        ("T6NRKD01505923E", "G815LR", "GXA6"),
        ("SBN0CX01R280466", "M5506UA", "3H19"),
    ]


def test_api_redeem_fails_over_on_account_unverified_and_reuses_cached_accounts(tmp_path):
    import base64
    import json
    import time
    from app.application.api_redeem_usecase import ApiRedeemBatchService
    from app.domain.models import DeviceEntry
    from app.infrastructure.storage import JsonSessionCacheStore

    def _make_jwt(sub_val):
        hdr = base64.urlsafe_b64encode(b'{"alg":"HS256"}').decode().rstrip("=")
        pay = base64.urlsafe_b64encode(
            json.dumps({"exp": int(time.time()) + 3600, "sub": sub_val}).encode()
        ).decode().rstrip("=")
        return f"{hdr}.{pay}.sig1234567890"

    scache = JsonSessionCacheStore(str(tmp_path / "session_cache.json"))
    # Simulate an already-verified cached account that was previously recorded in device_state
    scache.save_session(
        "verified_cached@domain.example",
        aticket="a" * 32,
        token=_make_jwt("verified"),
        cusid="11111111-2222-3333-4444-555555555555",
        token_exp=time.time() + 3600,
    )

    redeemed = []

    class FakeApi:
        def probe_activity(self, *, sn, model, proxy_url=""):
            return {"http": 200, "json": {"Result": 1, "Events": [{"EventKey": "Gemini_AI_Pro", "RedeemState": 1}]}}

        def redeem_event(self, **kw):
            redeemed.append((kw["sn"], kw["email"]))
            return {"http": 200, "json": {"Result": 1, "RedeemState": 2, "RedeemCode": "https://one.google.com/offer/FAILOVER_OK"}}

    class FakeBrowser:
        def login_account(self, email_addr, password, **_kw):
            return False, "ACCOUNT_UNVERIFIED"
        def export_cookies(self):
            return []
        def close(self):
            pass

    class FakeState:
        def __init__(self):
            self.items = {
                "OLD_API_SN": {"status": "redeemed", "account": "verified_cached@domain.example"},
            }
        def get(self, sn):
            return dict(self.items.get(sn, {}))
        def record_outcome(self, **kw):
            rec = {"status": "redeemed", "link": kw.get("link", ""), "account": kw.get("account", "")}
            self.items[kw["sn"]] = rec
            return rec
        def save(self):
            pass

    svc = ApiRedeemBatchService(
        api=FakeApi(),
        products_api=None,
        state_store=FakeState(),
        account_store=type("A", (), {
            "accounts": {
                "unverified_acc@domain.example": {"password": "pw1", "status": "active", "devices": []},
                "verified_cached@domain.example": {"password": "pw2", "status": "active", "devices": ["OLD_API_SN"]},
            },
            "sync_from_state_items": lambda self, _x: None,
            "remove": lambda self, _em: None,
        })(),
        offer_output=type("O", (), {"append_link": lambda self, *a: True})(),
        report_output=type("R", (), {"write_report": lambda self, *a, **kw: 0})(),
        browser_factory=lambda _r, _g: FakeBrowser(),
        logger=type("L", (), {"log": lambda self, _m: None})(),
        session_cache=scache,
        sleep_fn=lambda _s: None,
    )
    devs = [DeviceEntry("SN_FAILOVER_1", "G814PM", "Z8BB")]
    rc = svc.run_batch(
        devices=devs,
        all_devices=devs,
        output_path="o.csv",
        report_path="r.csv",
        eligible_subs={"G814PM": "pro"},
        device_delay=0,
        account_pool_size=2,
    )
    assert rc == 0
    assert redeemed == [("SN_FAILOVER_1", "verified_cached@domain.example")]





def test_other_account_status_removed_unblocked_and_dropped_in_redis_sync():
    from app.domain.models import DeviceStatus
    from app.domain.policies import apply_outcome_to_record, evaluate_device_eligibility
    from app.infrastructure.redis_sync import _merge_device_records

    assert not hasattr(DeviceStatus, "OTHER_ACCOUNT")

    should_run, _why = evaluate_device_eligibility(
        {"status": "other_account", "registered": False},
        "1234",
    )
    assert should_run is True

    out = apply_outcome_to_record(
        {},
        sn="SN_LEGACY",
        model="GA403UI",
        cn="1234",
        sub="pro",
        events=["OTHER_ACCOUNT"],
        message="already registered",
    )
    assert out.get("status") != "other_account"

    assert _merge_device_records({"status": "other_account"}, None) == {}
    assert _merge_device_records(None, {"status": "other_account"}) == {}
    assert _merge_device_records(
        {"status": "other_account", "updated_ts": 999999},
        {"status": "registered", "updated_ts": 100},
    )["status"] == "registered"












