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
        time.sleep(0.4)
        assert len(relay._active_tunnels) == 1
        relay.set_lease(_lease("a", port=port_up))
        time.sleep(0.2)
        assert len(relay._active_tunnels) == 1
        relay.set_lease(l2)
        time.sleep(0.6)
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
