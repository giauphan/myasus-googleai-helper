# -*- coding: utf-8 -*-
"""Unit tests for proxy round-robin selection, tunnel drop on rotation, and 407 popup suppression."""

import json
import socket
import threading
import time

from app.infrastructure.proxy_guard import LocalAuthProxyRelay, ProxyLease, ProxySessionController
from app.infrastructure.storage import load_otp_config


def _lease(pid, host="127.0.0.1", port=1, **kw):
    return ProxyLease(proxy_id=pid, protocol="http", host=host, port=port, **kw)


def _controller(**kw):
    kw.setdefault("use_proxy_guard", False)
    kw.setdefault("apply_system_proxy", False)
    return ProxySessionController(**kw)


def _fake_pool(ctrl, ids, hard_missing=()):
    calls = []

    def once(session_override="", extra_exclude_ids=None):
        ex = set(extra_exclude_ids or [])
        calls.append(sorted(ex))
        for i in ids:
            if i not in ex and i not in hard_missing:
                return _lease(i, host="h" + i), "proxy_guard"
        return None, "no_proxy"

    ctrl._pick_lease_once = once
    return calls


def test_round_robin_cycles_without_reuse_until_pool_exhausted():
    ctrl = _controller(round_robin=True, pool="residential")
    _fake_pool(ctrl, ["p1", "p2", "p3"])
    order = [ctrl._pick_lease()[0].proxy_id for _ in range(7)]
    assert order == ["p1", "p2", "p3", "p1", "p2", "p3", "p1"]


def test_default_mode_keeps_same_proxy():
    ctrl = _controller(pool="residential")
    _fake_pool(ctrl, ["p1", "p2", "p3"])
    assert [ctrl._pick_lease()[0].proxy_id for _ in range(3)] == ["p1", "p1", "p1"]


def test_round_robin_does_not_force_rotate_per_device():
    ctrl = _controller(round_robin=True)
    assert ctrl.strategy == "round_robin"
    assert ctrl.rotate_per_device is False
    assert _controller(round_robin=True, rotate_per_device=True).rotate_per_device is True


def test_round_robin_skips_failed_ids_even_after_reset():
    ctrl = _controller(round_robin=True)
    _fake_pool(ctrl, ["p1", "p2"], hard_missing=("p2",))
    assert [ctrl._pick_lease()[0].proxy_id for _ in range(3)] == ["p1", "p1", "p1"]


def test_round_robin_returns_none_when_pool_empty():
    ctrl = _controller(round_robin=True)
    _fake_pool(ctrl, [])
    assert ctrl._pick_lease()[0] is None


def test_rotate_excludes_current_lease_in_round_robin():
    ctrl = _controller(round_robin=True)
    ctrl._started = True
    ctrl._current_lease = _lease("p1")
    seen = []

    def once(session_override="", extra_exclude_ids=None):
        seen.append(list(extra_exclude_ids or []))
        return _lease("p2"), "proxy_guard"

    ctrl._pick_lease_once = once
    ctrl._relay.set_lease = lambda lease: None
    ctrl.verify_exit_ip = lambda sso_url="", timeout=7.0: (True, '{"ip":"203.0.113.9"}')
    assert ctrl.rotate(reason="device:SN1") is True
    assert "p1" in seen[0]
    assert ctrl._current_lease.proxy_id == "p2"


def test_config_defaults_round_robin_true(tmp_path):
    assert load_otp_config(str(tmp_path / "missing.json")).proxy.round_robin is True
    cfg = tmp_path / "c.json"
    cfg.write_text(json.dumps({"proxy": {"round_robin": False}}), encoding="utf-8")
    assert load_otp_config(str(cfg)).proxy.round_robin is False
    cfg.write_text(json.dumps({"proxy": {}}), encoding="utf-8")
    assert load_otp_config(str(cfg)).proxy.round_robin is True


def _wait_until(cond, timeout=5.0):
    end = time.time() + timeout
    while time.time() < end and not cond():
        time.sleep(0.05)
    return cond()


def _tunnel_upstream():
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(4)

    def run():
        while True:
            try:
                c, _ = srv.accept()
            except Exception:
                return

            def handle(c=c):
                try:
                    c.recv(4096)
                    c.sendall(b"HTTP/1.1 200 OK\r\n\r\n")
                    while c.recv(4096):
                        pass
                except Exception:
                    pass

            threading.Thread(target=handle, daemon=True).start()

    threading.Thread(target=run, daemon=True).start()
    return srv


def test_relay_closes_tunnels_only_when_lease_changes():
    srv = _tunnel_upstream()
    port_up = srv.getsockname()[1]
    l1, l2 = _lease("a", port=port_up), _lease("b", port=port_up)
    relay = LocalAuthProxyRelay(initial_lease=l1)
    rport = relay.start()
    try:
        c = socket.create_connection(("127.0.0.1", rport), timeout=5)
        c.sendall(b"CONNECT account.asus.com:443 HTTP/1.1\r\nHost: account.asus.com:443\r\n\r\n")
        assert b"200" in c.recv(4096)
        _wait_until(lambda: len(relay._active_tunnels) == 1)
        assert len(relay._active_tunnels) == 1
        relay.set_lease(_lease("a", port=port_up))
        time.sleep(0.3)
        assert len(relay._active_tunnels) == 1
        relay.set_lease(l2)
        _wait_until(lambda: len(relay._active_tunnels) == 0)
        assert len(relay._active_tunnels) == 0
        c.settimeout(3)
        assert c.recv(10) == b""
    finally:
        relay.stop()
        srv.close()


def test_relay_never_leaks_407_to_browser():
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(4)
    up_port = srv.getsockname()[1]
    stop = threading.Event()

    def serve():
        srv.settimeout(0.3)
        while not stop.is_set():
            try:
                c, _ = srv.accept()
            except Exception:
                continue
            try:
                c.recv(4096)
                c.sendall(b'HTTP/1.1 407 Proxy Authentication Required\r\nProxy-Authenticate: Basic realm="x"\r\nContent-Length: 0\r\n\r\n')
            finally:
                c.close()

    threading.Thread(target=serve, daemon=True).start()
    relay = LocalAuthProxyRelay(initial_lease=_lease("bad", port=up_port, username="u", password="p"))
    rport = relay.start()
    try:
        for req in (
            b"CONNECT account.asus.com:443 HTTP/1.1\r\nHost: account.asus.com:443\r\n\r\n",
            b"GET http://api.ipify.org/ HTTP/1.1\r\nHost: api.ipify.org\r\n\r\n",
        ):
            with socket.create_connection(("127.0.0.1", rport), timeout=5) as s:
                s.sendall(req)
                resp = s.recv(4096).decode("latin-1", "replace")
            assert "407" not in resp and "Proxy-Authenticate" not in resp
            assert "502 Bad Gateway" in resp
        assert relay.snapshot_and_reset_stats()[3] == 407
    finally:
        stop.set()
        relay.stop()
        srv.close()


def test_webview_cleanup_never_closes_myasus_targets_by_default(monkeypatch):
    import os
    from app.infrastructure.webview2_cdp import WebView2CdpClient

    os.environ.pop("MYASUS_CLOSE_DUP_SSO", None)
    os.environ.pop("MYASUS_NO_WEBVIEW_CLEANUP", None)
    client = WebView2CdpClient(port=9222)
    targets = [
        {"id": "e1", "type": "page", "url": "chrome-error://chromewebdata/", "title": "", "webSocketDebuggerUrl": "ws://e"},
        {"id": "s1", "type": "page", "url": "https://account.asus.com/tw/loginform.aspx", "title": "ASUS Account", "webSocketDebuggerUrl": "ws://1"},
        {"id": "s2", "type": "page", "url": "https://account.asus.com/tw/signup.aspx", "title": "ASUS Account", "webSocketDebuggerUrl": "ws://2"},
    ]
    closed = []
    client.list_targets = lambda timeout=1.0: targets
    client.close_target = lambda tid, ws="": (closed.append(tid) or True)
    assert client.cleanup_extra_sso_targets(close_errors=True, max_keep_sso=0) == 0
    assert closed == []
    os.environ["MYASUS_CLOSE_DUP_SSO"] = "1"
    try:
        assert client.cleanup_extra_sso_targets(keep_ws="ws://1", close_errors=True, max_keep_sso=1) == 2
        assert set(closed) == {"e1", "s2"}
        os.environ["MYASUS_NO_WEBVIEW_CLEANUP"] = "1"
        closed.clear()
        assert client.cleanup_extra_sso_targets(close_errors=True, max_keep_sso=0) == 0
        assert closed == []
    finally:
        os.environ.pop("MYASUS_CLOSE_DUP_SSO", None)
        os.environ.pop("MYASUS_NO_WEBVIEW_CLEANUP", None)


def test_playwright_cookies_to_cdp_filters_and_maps():
    from app.infrastructure.webview2_cdp import playwright_cookies_to_cdp

    raw = [
        {"name": "aticket", "value": "abc", "domain": ".asus.com", "path": "/", "expires": 1900000000.5,
         "httpOnly": True, "secure": True, "sameSite": "Lax"},
        {"name": "sess", "value": "x", "domain": "account.asus.com", "path": "/tw", "expires": -1,
         "httpOnly": False, "secure": False, "sameSite": "None"},
        {"name": "other", "value": "y", "domain": ".google.com", "path": "/", "expires": -1},
        {"name": "", "value": "z", "domain": ".asus.com"},
        {"name": "fake", "value": "q", "domain": "notasus.com"},
    ]
    out = playwright_cookies_to_cdp(raw)
    assert [c["name"] for c in out] == ["aticket", "sess"]
    assert out[0]["expires"] == 1900000000.5 and out[0]["sameSite"] == "Lax" and out[0]["httpOnly"] is True
    assert "expires" not in out[1]
    assert out[1]["sameSite"] == "None" and out[1]["secure"] is True


def _bare_driver(logged_after_import, cdp_ok=True, import_count=3):
    from app.infrastructure.myasus_uia import PowerShellMyAsusUiDriver

    d = PowerShellMyAsusUiDriver.__new__(PowerShellMyAsusUiDriver)
    calls = []

    class Cdp:
        def is_available(self):
            return cdp_ok

        def import_cookies(self, cookies):
            calls.append(("import", len(cookies)))
            return import_count

    state = {"acct": "old@domain.example"}
    d.cdp = Cdp()
    d._log = lambda m: None
    d.probe_current_account = lambda: state["acct"]

    def logout():
        calls.append(("logout",))
        state["acct"] = ""
        return True, ""

    def prepare(email, pw=""):
        calls.append(("prepare", email))
        if logged_after_import:
            state["acct"] = email
        return True, "clicked=True"

    d.logout_current_account = logout
    d.prepare_login_form = prepare
    return d, calls


def test_login_via_cookies_orders_logout_before_import_and_confirms(monkeypatch):
    import time as _t

    monkeypatch.setattr(_t, "sleep", lambda s: None)
    d, calls = _bare_driver(logged_after_import=True)
    ok, det = d.login_via_cookies("new@domain.example", "pw", [{"name": "a"}], wait_sec=5)
    assert ok and det == "cookie_login_ok"
    assert [c[0] for c in calls] == ["logout", "import", "prepare"]


def test_login_via_cookies_failure_modes(monkeypatch):
    import time as _t

    monkeypatch.setattr(_t, "sleep", lambda s: None)
    d, _ = _bare_driver(logged_after_import=True)
    assert d.login_via_cookies("a@domain.example", "pw", [])[1] == "NO_COOKIES"
    d, _ = _bare_driver(logged_after_import=True, cdp_ok=False)
    assert d.login_via_cookies("a@domain.example", "pw", [{"name": "a"}])[1].startswith("CDP_UNAVAILABLE")
    d, _ = _bare_driver(logged_after_import=True, import_count=0)
    assert d.login_via_cookies("a@domain.example", "pw", [{"name": "a"}])[1] == "CDP_COOKIE_IMPORT_FAILED"
    d, _ = _bare_driver(logged_after_import=False)
    ok, det = d.login_via_cookies("a@domain.example", "pw", [{"name": "a"}], wait_sec=5)
    assert not ok and det.startswith("COOKIE_LOGIN_NOT_CONFIRMED")


def test_relay_delivers_full_large_response_to_slow_reader():
    total = 4_000_000
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(2)
    up = srv.getsockname()[1]

    def serve():
        c, _ = srv.accept()
        c.recv(4096)
        c.sendall(b"HTTP/1.1 200 OK\r\n\r\n")
        c.sendall(b"x" * total)
        time.sleep(0.3)
        c.close()

    threading.Thread(target=serve, daemon=True).start()
    relay = LocalAuthProxyRelay(initial_lease=_lease("a", port=up))
    rport = relay.start()
    try:
        c = socket.create_connection(("127.0.0.1", rport), timeout=10)
        c.sendall(b"CONNECT account.asus.com:443 HTTP/1.1\r\nHost: account.asus.com:443\r\n\r\n")
        hdr = b""
        while b"\r\n\r\n" not in hdr:
            hdr += c.recv(1)
        time.sleep(0.8)  # slow browser: let the relay's socket buffers fill up
        got = 0
        c.settimeout(5)
        while True:
            d = c.recv(65536)
            if not d:
                break
            got += len(d)
        assert got == total, (got, total)
    finally:
        relay.stop()
        srv.close()


def _switcher_for_cookie_tests(cookie_fn):
    from app.application.account_usecases import AccountSwitcher

    sw = AccountSwitcher.__new__(AccountSwitcher)
    calls = []

    class Ui:
        def switch_cached_account(self, t):
            return False, ""

        def probe_current_account(self):
            return ""

        def logout_current_account(self):
            calls.append("logout")
            return True, ""

        def prepare_login_form(self, e, p=""):
            calls.append("prepare_form")
            return True, "clicked=True"

    sw.ui = Ui()
    sw.logger = type("L", (), {"log": lambda self, m: None})()
    sw.cookie_login_fn = cookie_fn
    sw._cookie_login_failed = set()
    return sw, calls


def test_switcher_prefers_cookie_login_and_skips_email_form():
    sw, calls = _switcher_for_cookie_tests(lambda e, p: (True, "cookie_login_ok"))
    switched, prepped, acc = sw._try_switch_or_prepare_login("A@Domain.Example", "pw", "")
    assert (switched, prepped, acc) == (True, False, "a@domain.example")
    assert calls == []


def test_switcher_falls_back_to_email_form_and_remembers_failure():
    seen = []

    def fn(e, p):
        seen.append(e)
        return False, "COOKIE_LOGIN_NOT_CONFIRMED"

    sw, calls = _switcher_for_cookie_tests(fn)
    sw._try_switch_or_prepare_login("a@domain.example", "pw", "")
    assert "prepare_form" in calls
    calls.clear()
    sw._try_switch_or_prepare_login("a@domain.example", "pw", "")
    assert seen == ["a@domain.example"]  # not retried for the same account after a failure
    assert "prepare_form" in calls


def test_switcher_without_password_or_fn_uses_form_only():
    sw, calls = _switcher_for_cookie_tests(None)
    sw._try_switch_or_prepare_login("a@domain.example", "pw", "")
    assert calls == ["prepare_form"]
    sw2, calls2 = _switcher_for_cookie_tests(lambda e, p: (True, "x"))
    sw2._try_switch_or_prepare_login("a@domain.example", "", "")
    assert calls2 == ["prepare_form"]


def test_camoufox_context_matches_proxy_country():
    from app.infrastructure.camoufox_signup import CamoufoxAsusAccountDriver, geo_context_kwargs

    assert geo_context_kwargs("vn") == {"locale": "vi-VN", "timezone_id": "Asia/Ho_Chi_Minh"}
    assert geo_context_kwargs("XX") == {}
    d = CamoufoxAsusAccountDriver(proxy_server="http://127.0.0.1:1", geo_country="us")
    kw = d._ctx_kwargs()
    assert kw["proxy"] == {"server": "http://127.0.0.1:1"}
    assert kw["locale"] == "en-US" and kw["timezone_id"] == "America/New_York"
    direct = CamoufoxAsusAccountDriver(geo_country="us")
    assert direct._ctx_kwargs() == {}  # no proxy -> keep the real machine locale/timezone


class _FakeRedisClient:
    def __init__(self, state=None, devices=None):
        self.hashes = {"myasus:state": dict(state or {}), "myasus:devices": dict(devices or {})}
        self.calls = []

    def hgetall_dict(self, key):
        self.calls.append(("HGETALL", key))
        return dict(self.hashes[key])

    def hmget_dict(self, key, fields):
        self.calls.append(("HMGET", key, tuple(fields)))
        return {f: self.hashes[key][f] for f in fields if f in self.hashes[key]}

    def hmset_fields(self, key, mapping):
        self.calls.append(("HSET", key, tuple(sorted(mapping))))
        self.hashes[key].update(mapping)
        return len(mapping)


def _coord(client):
    from app.infrastructure.redis_sync import RedisCoordinator

    c = RedisCoordinator.__new__(RedisCoordinator)
    c.prefix = "myasus"
    c._client = client
    c._active = True
    c._claimed_sns = set()
    c._worker_id = "t"
    c.lock_ttl_sec = 30
    c.logger = type("L", (), {"log": lambda self, m: None})()
    return c


def test_sync_state_scoped_reads_only_requested_serials():
    import json as _json

    remote = {
        "SN1": _json.dumps({"status": "redeemed", "link": "https://one.google.com/offer/X"}),
        "OTHER1": _json.dumps({"status": "wait_24h"}),
        "OTHER2": _json.dumps({"status": "registered"}),
    }
    client = _FakeRedisClient(state=remote)
    coord = _coord(client)
    local = {"SN1": {"status": "new"}, "SN2": {"status": "registered", "updated_ts": 5}, "LOCALONLY": {"status": "new"}}
    merged = coord.sync_state(local, only_sns=["sn1", "SN2"])
    assert all(c[0] != "HGETALL" for c in client.calls), client.calls
    assert merged["SN1"]["status"] == "redeemed"          # remote redeemed wins
    assert merged["SN2"]["status"] == "registered"
    assert merged["LOCALONLY"] == {"status": "new"}        # untouched, not pushed
    assert "OTHER1" not in merged and "OTHER2" not in merged
    pushed = [c for c in client.calls if c[0] == "HSET"][0][2]
    assert pushed == ("SN2",)                              # only the changed in-scope record is written


def test_sync_state_without_scope_keeps_full_download():
    client = _FakeRedisClient(state={"A": '{"status":"new"}'})
    coord = _coord(client)
    coord.sync_state({}, only_sns=None)
    assert ("HGETALL", "myasus:state") in client.calls


def test_push_devices_checks_only_local_serials():
    from app.domain.models import DeviceEntry

    client = _FakeRedisClient(devices={"X1": "{}", "X2": "{}", "X3": "{}"})
    coord = _coord(client)
    n = coord.push_devices([DeviceEntry(sn="a1", model="m", cn="c1")])
    assert n == 1
    assert all(c[0] != "HGETALL" for c in client.calls)
    assert any(c[0] == "HMGET" and c[2] == ("A1",) for c in client.calls)


def test_redeem_batch_does_not_pull_redis_devices_by_default():
    from app.application.redeem_usecases import RedeemBatchService
    from app.domain.models import BatchOptions, DeviceEntry

    pulled = []

    class Coord:
        active = True

        def pull_devices(self):
            pulled.append(1)
            return [DeviceEntry(sn="REMOTE1", model="M", cn="CCCC")]

        def push_devices(self, d):
            return 0

        def sync_state(self, items, only_sns=None):
            self.scope = list(only_sns or [])
            return dict(items)

        def try_claim_device(self, sn):
            return True

        def release_device(self, sn):
            pass

    svc = RedeemBatchService.__new__(RedeemBatchService)
    svc.coordinator = Coord()
    logs = []
    svc.logger = type("L", (), {"log": lambda self, m: logs.append(m)})()
    svc.state_store = type("S", (), {"items": {}, "save": lambda self: None, "get": lambda self, sn: {}})()
    svc.account_store = type("A", (), {"sync_from_state_items": lambda self, i: None})()
    svc.saved_link_reader = None
    svc.sleep_fn = lambda s: None
    svc.ui = None
    local = [DeviceEntry(sn="LOCAL1", model="M", cn="AAAA")]
    try:
        svc.run_batch(
            devices=[], all_devices=local, opts=BatchOptions(dry_run=True), input_path="i", output_path="o",
            report_path="r", eligible_subs={}, watch_redis=False,
        )
    except Exception:
        pass  # the rest of the batch needs a full service; only the Redis pulling decision matters here
    assert pulled == []
    assert svc.coordinator.scope == ["LOCAL1"]


def test_redeem_cli_entry_defaults_to_redis_only():
    import importlib.util
    import os

    spec = importlib.util.spec_from_file_location("redeem_cli_entry", os.path.join(os.getcwd(), "redeem_cli.py"))
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    assert m.build_argv(["--proxy-guard", "--device-delay", "3"]) == ["--proxy-guard", "--device-delay", "3", "--redis-only"]
    assert m.build_argv(["--redis-pull-devices"]) == ["--redis-pull-devices"]  # merge mode keeps devices.txt
    assert m.build_argv(["--cn", "ABCD", "--sn", "X"]) == ["--cn", "ABCD", "--sn", "X"]
    assert m.build_argv(["--status"]) == ["--status"]
    assert m.build_argv(["--check-redis"]) == ["--check-redis"]
    assert m.build_argv(["--no-redis"]) == ["--no-redis"]


def _run_batch_with_models(opts, eligible, devices, coordinator_active=True):
    from app.application.redeem_usecases import RedeemBatchService

    published = []

    class Coord:
        active = coordinator_active

        def pull_devices(self):
            return []

        def push_devices(self, d):
            return 0

        def sync_state(self, items, only_sns=None):
            return dict(items)

        def publish_device_outcome(self, sn, rec):
            published.append((sn, rec.get("status")))

        def try_claim_device(self, sn):
            return True

        def release_device(self, sn):
            pass

    class Store:
        def __init__(self):
            self.items = {}
            self.path = "x"

        def get(self, sn):
            return dict(self.items.get(sn, {}))

        def save(self):
            pass

        def record_outcome(self, sn, model, cn, sub, events, link="", wait_hours=24, message="", account=""):
            self.items[sn] = {"status": "no_offer" if "NO_OFFER" in events else "x", "message": message, "model": model}
            return self.items[sn]

    svc = RedeemBatchService.__new__(RedeemBatchService)
    svc.coordinator = Coord()
    svc.logger = type("L", (), {"log": lambda self, m: None})()
    svc.state_store = Store()
    svc.account_store = type("A", (), {"sync_from_state_items": lambda self, i: None})()
    svc.saved_link_reader = None
    svc.sleep_fn = lambda s: None
    svc.ui = None
    svc.refresh_report = lambda *a, **k: 0
    try:
        svc.run_batch(devices=devices, all_devices=devices, opts=opts, input_path="i", output_path="o",
                      report_path="r", eligible_subs=eligible)
    except Exception:
        pass
    return svc.state_store.items, published


def test_ineligible_models_are_marked_no_offer_once_and_shared():
    from app.domain.models import BatchOptions, DeviceEntry

    devs = [DeviceEntry(sn="GOOD1", model="E1504GA", cn="AAAA"), DeviceEntry(sn="BAD1", model="CX1405CTA", cn="BBBB")]
    items, published = _run_batch_with_models(BatchOptions(), {"E1504GA": "plus"}, devs)
    assert items["BAD1"]["status"] == "no_offer"
    assert "GOOD1" not in items
    assert published == [("BAD1", "no_offer")]


def test_ineligible_marking_has_safety_switches():
    from app.domain.models import BatchOptions, DeviceEntry

    devs = [DeviceEntry(sn="BAD1", model="CX1405CTA", cn="BBBB")]
    assert _run_batch_with_models(BatchOptions(skip_ineligible=False), {"E1504GA": "plus"}, devs)[0] == {}
    assert _run_batch_with_models(BatchOptions(force_retry=True), {"E1504GA": "plus"}, devs)[0] == {}
    assert _run_batch_with_models(BatchOptions(dry_run=True), {"E1504GA": "plus"}, devs)[0] == {}
    # eligible list failed to load -> never mass-mark everything as no_offer
    assert _run_batch_with_models(BatchOptions(), {}, devs)[0] == {}


def test_claim_refuses_no_offer_serials_from_redis():
    import json as _json

    client = _FakeRedisClient(state={"SN9": _json.dumps({"status": "no_offer"})})
    coord = _coord(client)
    client.set_nx_ex = lambda k, v, ttl: True
    client.execute = lambda *a: _json.dumps({"status": "no_offer"}) if a[0] == "HGET" else 1
    client.release_if_owner = lambda k, o: True
    assert coord.try_claim_device("sn9") is False
