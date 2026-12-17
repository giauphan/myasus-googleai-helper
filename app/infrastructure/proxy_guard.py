# -*- coding: utf-8 -*-
"""Proxy Guard (v1.42.0) client, local auth/SOCKS5 relay, and Windows WinINET proxy manager.

Follows:
  - docs/PROXY_GUARD_API_PAYLOAD_REFERENCE.md
  - docs/PROXY_GUARD_INTEGRATION.md
  - modules/proxy-guard/README.md

Provides:
  - ProxyGuardClient: POST /proxies/next, POST /proxies/report, POST /proxies/test, GET /proxies/list
  - LocalAuthProxyRelay: stdlib 127.0.0.1 HTTP/CONNECT relay supporting upstream HTTP(S) auth
    and SOCKS5 (RFC 1928 + RFC 1929) without triggering Windows credential popups in MyASUS/WebView2.
  - WindowsSystemProxyManager: sets HKCU WinINET ProxyServer with localhost/CDP/gateway bypass
    and broadcasts InternetSetOptionW refresh, with guaranteed RAII + atexit restore.
  - ProxySessionController: orchestrates Proxy Guard leases, local fallback proxies, per-account
    or per-device rotation, exit-IP verification, and /proxies/report health telemetry.
"""

import atexit
import base64
import ctypes
from dataclasses import dataclass
import http.client
import json
import os
import re
import secrets
import select
import socket
import ssl
import struct
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Dict, List, Optional, Tuple


_PLACEHOLDER_PROXY_GUARD_URL = "https://domain.example/custom/proxy-guard"
_PLACEHOLDER_HOSTS = ("domain.example", "example.com", "example.org", "your-gateway", "your_domain")


def is_placeholder_proxy_guard_url(url: str) -> bool:
    s = (url or "").strip().lower()
    return (not s) or any(p in s for p in _PLACEHOLDER_HOSTS)


def sanitize_proxy_guard_url(url: str) -> str:
    """Resolve Proxy Guard URL from explicit value or PROXY_GUARD_URL env without hardcoding private domains."""
    s = (url or "").strip().rstrip("/")
    env_url = (os.environ.get("PROXY_GUARD_URL") or "").strip().rstrip("/")
    if is_placeholder_proxy_guard_url(s):
        if env_url and not is_placeholder_proxy_guard_url(env_url):
            return env_url
        return s or _PLACEHOLDER_PROXY_GUARD_URL
    return s


DEFAULT_PROXY_GUARD_URL = sanitize_proxy_guard_url(
    os.environ.get("PROXY_GUARD_URL") or _PLACEHOLDER_PROXY_GUARD_URL
)

VALID_STRATEGIES = (
    "cost_bandit",
    "p2c_peak_ewma",
    "dynamic_clean",
    "clean_strict",
    "round_robin",
    "sticky_session",
    "lowest_failures",
    "random",
)

_LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}


@dataclass
class ProxyLease:
    """Normalized upstream proxy lease returned by Proxy Guard or parsed from a fallback list."""

    proxy_id: str
    protocol: str
    host: str
    port: int
    username: str = ""
    password: str = ""
    country: str = ""
    pool: str = ""
    strategy_applied: str = ""
    source: str = "proxy_guard"

    def masked_url(self) -> str:
        proto = (self.protocol or "http").lower()
        if self.username:
            return f"{proto}://{self.username}:***@{self.host}:{self.port}"
        return f"{proto}://{self.host}:{self.port}"

    def full_url(self) -> str:
        proto = (self.protocol or "http").lower()
        if self.username:
            u = urllib.parse.quote(self.username, safe="")
            p = urllib.parse.quote(self.password or "", safe="")
            return f"{proto}://{u}:{p}@{self.host}:{self.port}"
        return f"{proto}://{self.host}:{self.port}"


def parse_country_list(country: str) -> List[str]:
    """Parse comma/semicolon-separated country codes into an ordered unique uppercase list."""
    out: List[str] = []
    seen = set()
    for part in str(country or "").replace(";", ",").split(","):
        code = part.strip().upper()
        if code and code not in seen:
            seen.add(code)
            out.append(code)
    return out


def normalize_proxy_pool(pool: str) -> str:
    """Normalize a proxy pool selector; 'all'/'any'/'none' clears pool filtering."""
    s = str(pool or "").strip()
    if s.lower() in ("all", "any", "none", "-"):
        return ""
    return s


def _ip_subnet24(text: str) -> str:
    """Extract IPv4 /24 prefix (a.b.c) from an IP string or JSON snippet like '{"ip":"83.97.112.25"}'."""
    m = re.search(r"\b(\d{1,3}\.\d{1,3}\.\d{1,3})\.\d{1,3}\b", str(text or ""))
    return m.group(1) if m else ""


def _host_family(host: str) -> str:
    """Normalize numbered VPN cluster hosts (e.g. vn-hcm-v014.prod.surfshark.com -> vn-hcm.prod.surfshark.com).

    Returns empty string for generic backconnect gateways (e.g. gw-us.bifrostnetwork.cc) so a single
    failed residential session never blacklists the entire provider gateway.
    """
    h = (host or "").strip().lower()
    if not h:
        return ""
    if re.search(r"-v\d+(?=\.)", h):
        return re.sub(r"-v\d+(?=\.)", "", h)
    return ""


def parse_proxy_url(raw: str, *, source: str = "direct_url") -> Optional[ProxyLease]:
    """Parse http(s)://user:pass@host:port, socks5(h)://..., host:port:user:pass, or host:port."""
    s = (raw or "").strip()
    if not s or s.startswith("#"):
        return None

    # Shorthand host:port:user:pass (when no scheme present)
    if "://" not in s:
        parts = s.split(":")
        if len(parts) == 4 and parts[1].isdigit():
            host, port_s, user, pw = parts
            return ProxyLease(
                proxy_id=f"{host}:{port_s}",
                protocol="http",
                host=host.strip(),
                port=int(port_s),
                username=user,
                password=pw,
                source=source,
            )
        if len(parts) == 2 and parts[1].isdigit():
            host, port_s = parts
            return ProxyLease(
                proxy_id=f"{host}:{port_s}",
                protocol="http",
                host=host.strip(),
                port=int(port_s),
                source=source,
            )
        s = "http://" + s

    parsed = urllib.parse.urlparse(s)
    if not parsed.hostname or not parsed.port:
        return None
    proto = (parsed.scheme or "http").lower()
    if proto == "socks5h":
        proto = "socks5"
    user = urllib.parse.unquote(parsed.username) if parsed.username else ""
    pw = urllib.parse.unquote(parsed.password) if parsed.password else ""
    return ProxyLease(
        proxy_id=f"{parsed.hostname}:{parsed.port}",
        protocol=proto,
        host=parsed.hostname,
        port=int(parsed.port),
        username=user,
        password=pw,
        source=source,
    )


def load_proxy_file(path: str) -> List[ProxyLease]:
    """Load fallback proxies from a text file (one proxy per line, '#' comments ignored)."""
    out: List[ProxyLease] = []
    if not path or not os.path.exists(path):
        return out
    with open(path, "r", encoding="utf-8-sig", errors="replace") as f:
        for line in f:
            lease = parse_proxy_url(line, source="proxy_file")
            if lease is not None:
                out.append(lease)
    return out


def _doh_resolve_a(host: str, timeout: float = 5.0) -> str:
    """Resolve an A record via Cloudflare 1.1.1.1 DoH (by IP) when system DNS fails (Errno 11001)."""
    if not host or host.replace(".", "").isdigit() or ":" in host:
        return host
    try:
        q = urllib.parse.urlencode({"name": host, "type": "A"})
        req = urllib.request.Request(
            f"https://1.1.1.1/dns-query?{q}",
            headers={"Accept": "application/dns-json", "User-Agent": "myasus-googleai-helper"},
        )
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8", "replace"))
        for ans in (data.get("Answer") or []):
            if int(ans.get("type") or 0) == 1 and ans.get("data"):
                return str(ans["data"]).strip()
    except Exception:
        pass
    return ""


def _create_tcp_with_doh(host: str, port: int, timeout: float = 15.0) -> socket.socket:
    try:
        return socket.create_connection((host, port), timeout=timeout)
    except socket.gaierror:
        ip = _doh_resolve_a(host, timeout=min(5.0, timeout))
        if not ip:
            raise
        return socket.create_connection((ip, port), timeout=timeout)


def _dial_upstream_http_proxy(lease: ProxyLease, timeout: float = 15.0) -> socket.socket:
    """Connect to an HTTP or HTTPS (TLS-over-TCP, e.g. Surfshark :443) upstream proxy."""
    sock = _create_tcp_with_doh(lease.host, lease.port, timeout=timeout)
    if (lease.protocol or "").lower() == "https":
        try:
            ctx = ssl.create_default_context()
            tls_sock = ctx.wrap_socket(sock, server_hostname=lease.host)
            tls_sock.settimeout(timeout)
            return tls_sock
        except Exception:
            try:
                sock.close()
            except Exception:
                pass
            raise
    sock.settimeout(timeout)
    return sock


class ProxyGuardClient:
    """REST client for Toolcase Gateway Proxy Guard (v1.42.0)."""

    def __init__(self, base_url: str = DEFAULT_PROXY_GUARD_URL, timeout: float = 12.0, api_key: str = ""):
        self.base_url = sanitize_proxy_guard_url(base_url or DEFAULT_PROXY_GUARD_URL)
        self.timeout = float(timeout or 12.0)
        self.api_key = (
            (api_key or "").strip()
            or (os.environ.get("PROXY_GUARD_API_KEY") or "").strip()
            or (os.environ.get("PROXY_GUARD_TOKEN") or "").strip()
        )
        # Always bypass system proxy when talking to Proxy Guard itself to prevent loops.
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def _request_via_doh(
        self,
        method: str,
        url: str,
        headers: Dict[str, str],
        data_bytes: Optional[bytes],
        timeout: float,
    ) -> Tuple[int, Dict[str, Any]]:
        parsed = urllib.parse.urlparse(url)
        host = parsed.hostname or ""
        ip = _doh_resolve_a(host, timeout=5.0)
        if not ip:
            raise socket.gaierror(11001, f"getaddrinfo failed for {host}")
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        path_q = parsed.path or "/"
        if parsed.query:
            path_q += "?" + parsed.query
        req_headers = dict(headers)
        req_headers["Host"] = host if port in (80, 443) else f"{host}:{port}"

        class _SniHttpsConn(http.client.HTTPSConnection):
            def connect(self_conn):
                raw = socket.create_connection((ip, port), self_conn.timeout, self_conn.source_address)
                ctx = ssl.create_default_context()
                self_conn.sock = ctx.wrap_socket(raw, server_hostname=host)

        conn = (
            _SniHttpsConn(ip, port, timeout=timeout)
            if parsed.scheme == "https"
            else http.client.HTTPConnection(ip, port, timeout=timeout)
        )
        try:
            conn.request(method.upper(), path_q, body=data_bytes, headers=req_headers)
            resp = conn.getresponse()
            raw = resp.read().decode("utf-8", "replace")
            try:
                parsed_body = json.loads(raw) if raw.strip() else {}
            except Exception:
                parsed_body = {"error": raw[:200]}
            return int(resp.status), (parsed_body if isinstance(parsed_body, dict) else {"result": parsed_body})
        finally:
            conn.close()

    def _request_json(
        self,
        method: str,
        path: str,
        payload: Optional[Dict[str, Any]] = None,
        timeout: Optional[float] = None,
    ) -> Tuple[int, Dict[str, Any]]:
        if is_placeholder_proxy_guard_url(self.base_url):
            return 0, {
                "error": (
                    "PROXY_GUARD_URL chua duoc cau hinh (dang la placeholder). "
                    "Hay dat PROXY_GUARD_URL trong config/.env hoac proxy.proxy_guard_url trong config/accounts_config.json."
                )
            }
        url = self.base_url + "/" + path.lstrip("/")
        data_bytes = None
        headers = {
            "Accept": "application/json",
            "User-Agent": "myasus-googleai-helper/proxy-guard-client",
        }
        if self.api_key:
            if self.api_key.lower().startswith("bearer "):
                raw_tok = self.api_key[7:].strip()
                headers["Authorization"] = self.api_key
                if raw_tok:
                    headers["X-API-Key"] = raw_tok
            else:
                headers["X-API-Key"] = self.api_key
                headers["Authorization"] = f"Bearer {self.api_key}"
        if payload is not None:
            data_bytes = json.dumps(payload).encode("utf-8")
            headers["Content-Type"] = "application/json"
        eff_timeout = timeout or self.timeout
        last_err = ""
        for attempt in range(2):
            req = urllib.request.Request(url, data=data_bytes, headers=headers, method=method.upper())
            try:
                with self._opener.open(req, timeout=eff_timeout) as resp:
                    raw = resp.read().decode("utf-8", "replace")
                    return int(getattr(resp, "status", 200)), (json.loads(raw) if raw.strip() else {})
            except urllib.error.HTTPError as he:
                raw = ""
                try:
                    raw = he.read().decode("utf-8", "replace")
                except Exception:
                    pass
                try:
                    parsed = json.loads(raw) if raw.strip() else {"error": str(he)}
                except Exception:
                    parsed = {"error": raw or str(he)}
                return int(he.code), parsed
            except urllib.error.URLError as ue:
                last_err = str(ue)
                if isinstance(getattr(ue, "reason", None), socket.gaierror) or "11001" in last_err or "getaddrinfo" in last_err:
                    try:
                        return self._request_via_doh(method, url, headers, data_bytes, eff_timeout)
                    except Exception as doh_exc:
                        last_err = f"{ue} (DoH fallback: {doh_exc})"
                if attempt == 0:
                    time.sleep(0.4)
            except Exception as exc:
                last_err = str(exc)
                if attempt == 0:
                    time.sleep(0.4)
        return 0, {"error": f"{url} -> {last_err}"}

    def lease_next(
        self,
        *,
        country: str = "",
        region: str = "",
        strategy: str = "",
        session_id: str = "",
        tag: str = "",
        preferred_id: str = "",
        exclude_ids: Optional[List[str]] = None,
        provider: str = "",
        pool: str = "",
        dynamic_clean: bool = False,
        mode: str = "upstream",
    ) -> Tuple[Optional[ProxyLease], str]:
        """Call POST /proxies/next and return (ProxyLease | None, detail)."""
        body: Dict[str, Any] = {}
        country_codes = parse_country_list(country)
        if country_codes:
            body["country"] = country_codes[0]
        elif region and region.strip():
            body["region"] = region.strip().upper()
        if strategy:
            body["strategy"] = strategy.strip()
        if session_id:
            body["session_id"] = session_id.strip()
        if tag:
            body["tag"] = tag.strip()
        if preferred_id:
            body["preferred_id"] = preferred_id.strip()
        if exclude_ids:
            clean_excl = [str(x).strip() for x in exclude_ids if str(x).strip()]
            if clean_excl:
                body["exclude_ids"] = clean_excl
        if provider:
            body["provider"] = provider.strip()
        if pool:
            body["pool"] = pool.strip()
        if dynamic_clean:
            body["dynamic_clean"] = True

        status, data = self._request_json("POST", "/proxies/next", payload=body)
        if status != 200 or not isinstance(data, dict):
            err = data.get("error") if isinstance(data, dict) else str(data)
            return None, f"HTTP {status}: {err or 'unavailable'}"

        strat = str(data.get("strategy_applied") or strategy or "")
        proxy_obj = data.get("proxy") if isinstance(data.get("proxy"), dict) else {}
        proxy_id = str(proxy_obj.get("id") or "")
        resolved_country = str(proxy_obj.get("country") or country or "")
        resolved_pool = str(proxy_obj.get("pool_name") or proxy_obj.get("pool") or pool or "")

        if mode == "module":
            mod = data.get("module_proxy") if isinstance(data.get("module_proxy"), dict) else {}
            host = str(mod.get("server_address") or mod.get("host") or "")
            port = int(mod.get("port") or 0)
            if host and port > 0:
                return (
                    ProxyLease(
                        proxy_id=proxy_id or f"{host}:{port}",
                        protocol=str(mod.get("protocol") or "http").lower(),
                        host=host,
                        port=port,
                        username=str(mod.get("account") or mod.get("username") or ""),
                        password=str(mod.get("password") or ""),
                        country=resolved_country,
                        pool=resolved_pool,
                        strategy_applied=strat,
                        source="module_proxy",
                    ),
                    "ok",
                )

        # Default: direct upstream proxy leased by Proxy Guard
        host = str(proxy_obj.get("host") or "")
        port = int(proxy_obj.get("port") or 0)
        auth = proxy_obj.get("auth") if isinstance(proxy_obj.get("auth"), dict) else {}
        username = str(auth.get("username") or "")
        password = str(auth.get("password") or "")
        protocol = str(proxy_obj.get("protocol") or "http").lower()

        if not host or port <= 0:
            # Fallback to proxy.url or playwright_config
            raw_url = str(proxy_obj.get("url") or "")
            if raw_url:
                parsed = parse_proxy_url(raw_url, source="proxy_guard")
                if parsed is not None:
                    parsed.proxy_id = proxy_id or parsed.proxy_id
                    parsed.country = resolved_country
                    parsed.pool = resolved_pool
                    parsed.strategy_applied = strat
                    return parsed, "ok"
            pw_cfg = data.get("playwright_config") if isinstance(data.get("playwright_config"), dict) else {}
            srv = str(pw_cfg.get("server") or "")
            parsed = parse_proxy_url(srv, source="proxy_guard")
            if parsed is not None:
                parsed.username = str(pw_cfg.get("username") or parsed.username)
                parsed.password = str(pw_cfg.get("password") or parsed.password)
                parsed.proxy_id = proxy_id or parsed.proxy_id
                parsed.country = resolved_country
                parsed.pool = resolved_pool
                parsed.strategy_applied = strat
                return parsed, "ok"
            return None, "proxy-guard response missing host/port"

        if protocol == "socks5h":
            protocol = "socks5"
        return (
            ProxyLease(
                proxy_id=proxy_id or f"{host}:{port}",
                protocol=protocol,
                host=host,
                port=port,
                username=username,
                password=password,
                country=resolved_country,
                pool=resolved_pool,
                strategy_applied=strat,
                source="proxy_guard",
            ),
            "ok",
        )

    def report_health(
        self,
        proxy_id: str,
        *,
        success: bool,
        provider: str = "",
        status_code: Optional[int] = None,
        rate_limited: bool = False,
        auth_error: bool = False,
        forwarded_requests: int = 0,
        bytes_tx: int = 0,
        bytes_rx: int = 0,
    ) -> bool:
        """Report health & optional traffic telemetry to POST /proxies/report."""
        if not proxy_id:
            return False
        body: Dict[str, Any] = {
            "id": proxy_id,
            "success": bool(success),
        }
        if provider:
            body["provider"] = provider.strip()
        if status_code is not None:
            body["status_code"] = int(status_code)
        if rate_limited:
            body["rate_limited"] = True
        if auth_error:
            body["auth_error"] = True
        if forwarded_requests > 0:
            body["forwarded_requests"] = int(forwarded_requests)
        if bytes_tx > 0:
            body["bytes_tx"] = int(bytes_tx)
        if bytes_rx > 0:
            body["bytes_rx"] = int(bytes_rx)
        status, _ = self._request_json("POST", "/proxies/report", payload=body, timeout=6.0)
        return status == 200

    def list_proxies(self) -> Tuple[int, Dict[str, Any]]:
        return self._request_json("GET", "/proxies/list")

    def test_proxy(
        self,
        *,
        proxy_id: str = "",
        url: str = "",
        target_url: str = "http://api.ipify.org?format=json",
    ) -> Tuple[int, Dict[str, Any]]:
        body: Dict[str, Any] = {"target_url": target_url}
        if proxy_id:
            body["id"] = proxy_id
        if url:
            body["url"] = url
        return self._request_json("POST", "/proxies/test", payload=body, timeout=20.0)


def _recv_until(sock: socket.socket, marker: bytes, max_bytes: int = 65536) -> bytes:
    buf = bytearray()
    while marker not in buf:
        chunk = sock.recv(4096)
        if not chunk:
            break
        buf.extend(chunk)
        if len(buf) >= max_bytes:
            break
    return bytes(buf)


def _recv_exact(sock: socket.socket, n: int) -> bytes:
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise EOFError("socket closed during handshake")
        buf.extend(chunk)
    return bytes(buf)


def _dial_socks5(lease: ProxyLease, dst_host: str, dst_port: int, timeout: float = 15.0) -> socket.socket:
    """Open a TCP tunnel to dst_host:dst_port through an upstream SOCKS5 proxy (RFC 1928 + RFC 1929)."""
    sock = socket.create_connection((lease.host, lease.port), timeout=timeout)
    try:
        sock.settimeout(timeout)
        has_auth = bool(lease.username)
        methods = b"\x00\x02" if has_auth else b"\x00"
        sock.sendall(bytes([0x05, len(methods)]) + methods)
        ver, chosen = _recv_exact(sock, 2)
        if ver != 0x05 or chosen == 0xFF:
            raise OSError(f"SOCKS5 auth negotiation failed (ver={ver}, method={chosen})")
        if chosen == 0x02:
            u_b = (lease.username or "").encode("utf-8")
            p_b = (lease.password or "").encode("utf-8")
            sock.sendall(bytes([0x01, len(u_b)]) + u_b + bytes([len(p_b)]) + p_b)
            aver, astatus = _recv_exact(sock, 2)
            if aver != 0x01 or astatus != 0x00:
                raise PermissionError(f"SOCKS5 authentication rejected (status={astatus})")

        host_b = dst_host.encode("idna")
        req = bytes([0x05, 0x01, 0x00, 0x03, len(host_b)]) + host_b + struct.pack("!H", int(dst_port))
        sock.sendall(req)
        hdr = _recv_exact(sock, 4)
        if hdr[0] != 0x05 or hdr[1] != 0x00:
            raise OSError(f"SOCKS5 CONNECT failed (rep={hdr[1]})")
        atyp = hdr[3]
        if atyp == 0x01:
            _recv_exact(sock, 4 + 2)
        elif atyp == 0x03:
            alen = _recv_exact(sock, 1)[0]
            _recv_exact(sock, alen + 2)
        elif atyp == 0x04:
            _recv_exact(sock, 16 + 2)
        return sock
    except Exception:
        try:
            sock.close()
        except Exception:
            pass
        raise


def _parse_host_port(authority: str, default_port: int) -> Tuple[str, int]:
    s = (authority or "").strip()
    if s.startswith("["):
        end = s.find("]")
        host = s[1:end] if end > 0 else s
        rest = s[end + 1 :] if end > 0 else ""
        if rest.startswith(":") and rest[1:].isdigit():
            return host, int(rest[1:])
        return host, default_port
    if ":" in s:
        h, p = s.rsplit(":", 1)
        if p.isdigit():
            return h, int(p)
    return s, default_port


DEFAULT_PROXIED_HOST_SUFFIXES = (
    "asus.com",
    "asus.com.cn",
    "google.com",
    "gstatic.com",
    "googleapis.com",
    "recaptcha.net",
    "ipify.org",
    "ipinfo.io",
    "icanhazip.com",
    "ifconfig.me",
    "amazonaws.com",
    "httpbin.org",
)


class LocalAuthProxyRelay:
    """Local 127.0.0.1 HTTP/CONNECT proxy relay that injects upstream auth or dials SOCKS5."""

    def __init__(
        self,
        initial_lease: Optional[ProxyLease] = None,
        bypass_hosts: Optional[List[str]] = None,
        proxy_only_suffixes: Optional[Tuple[str, ...]] = None,
    ):
        self._lock = threading.Lock()
        self._lease: Optional[ProxyLease] = initial_lease
        self._bypass_hosts = set(_LOOPBACK_HOSTS)
        if bypass_hosts:
            for h in bypass_hosts:
                if h:
                    self._bypass_hosts.add(h.strip().lower())
        self._proxy_only_suffixes = tuple(
            s.strip().lower().lstrip(".") for s in (proxy_only_suffixes or ()) if s and s.strip()
        )
        self._srv: Optional[socket.socket] = None
        self._port: int = 0
        self._stop_ev = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._tunnels_lock = threading.Lock()
        self._active_tunnels = set()
        self._stats_lock = threading.Lock()
        self._forwarded = 0
        self._bytes_tx = 0
        self._bytes_rx = 0
        self._last_upstream_status = 0

    @property
    def port(self) -> int:
        return self._port

    @property
    def local_address(self) -> str:
        return f"127.0.0.1:{self._port}"

    @property
    def local_url(self) -> str:
        return f"http://127.0.0.1:{self._port}"

    def set_lease(self, lease: Optional[ProxyLease], *, drop_existing_tunnels: bool = True) -> None:
        def _key(l: Optional[ProxyLease]):
            return None if l is None else (l.protocol, l.host, l.port, l.username, l.password, l.proxy_id)

        with self._lock:
            changed = _key(self._lease) != _key(lease)
            self._lease = lease
        if drop_existing_tunnels and changed:
            self.close_active_tunnels()

    def close_active_tunnels(self) -> int:
        """Close pooled CONNECT tunnels so browsers/WebView2 reconnect through the newly leased proxy IP."""
        with self._tunnels_lock:
            pairs = list(self._active_tunnels)
            self._active_tunnels.clear()
        for pair in pairs:
            for s in pair:
                try:
                    s.shutdown(socket.SHUT_RDWR)
                except Exception:
                    pass
                try:
                    s.close()
                except Exception:
                    pass
        return len(pairs)

    def get_lease(self) -> Optional[ProxyLease]:
        with self._lock:
            return self._lease

    def snapshot_and_reset_stats(self) -> Tuple[int, int, int, int]:
        with self._stats_lock:
            res = (self._forwarded, self._bytes_tx, self._bytes_rx, self._last_upstream_status)
            self._forwarded = 0
            self._bytes_tx = 0
            self._bytes_rx = 0
            self._last_upstream_status = 0
            return res

    def start(self) -> int:
        if self._srv is not None:
            return self._port
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind(("127.0.0.1", 0))
        srv.listen(64)
        srv.settimeout(0.5)
        self._srv = srv
        self._port = int(srv.getsockname()[1])
        self._stop_ev.clear()
        self._thread = threading.Thread(target=self._accept_loop, name="local-proxy-relay", daemon=True)
        self._thread.start()
        return self._port

    def stop(self) -> None:
        self._stop_ev.set()
        srv = self._srv
        self._srv = None
        if srv is not None:
            try:
                srv.close()
            except Exception:
                pass
        self.close_active_tunnels()

    def _accept_loop(self) -> None:
        while not self._stop_ev.is_set() and self._srv is not None:
            try:
                client, _addr = self._srv.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            try:
                client.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            except OSError:
                pass
            t = threading.Thread(target=self._handle_client, args=(client,), daemon=True)
            t.start()

    def _record_tx_rx(self, tx: int, rx: int) -> None:
        with self._stats_lock:
            self._bytes_tx += tx
            self._bytes_rx += rx

    def _pipe(self, a: socket.socket, b: socket.socket) -> None:
        pair = (a, b)
        with self._tunnels_lock:
            self._active_tunnels.add(pair)
        try:
            self._pipe_loop(a, b)
        finally:
            with self._tunnels_lock:
                self._active_tunnels.discard(pair)

    _MAX_PIPE_BUF = 262144
    _PIPE_IDLE_TIMEOUT_SEC = 180.0

    def _pipe_loop(self, a: socket.socket, b: socket.socket) -> None:
        """Buffered bidirectional pump. Never drops data when a peer is slow (non-blocking send -> keep in buffer)."""
        a.setblocking(False)
        b.setblocking(False)
        bufs = {a: bytearray(), b: bytearray()}  # bytes waiting to be written INTO the keyed socket
        eof = {a: False, b: False}
        last_activity = time.monotonic()
        retry_errors = (BlockingIOError, ssl.SSLWantReadError, ssl.SSLWantWriteError)

        def peer(sock):
            return b if sock is a else a

        try:
            while not self._stop_ev.is_set():
                if time.monotonic() - last_activity > self._PIPE_IDLE_TIMEOUT_SEC:
                    return
                # A side closed and everything it sent has been delivered -> tunnel is finished.
                if (eof[a] and not bufs[b]) or (eof[b] and not bufs[a]):
                    return
                rl = [s for s in (a, b) if not eof[s] and len(bufs[peer(s)]) < self._MAX_PIPE_BUF]
                wl = [s for s in (a, b) if bufs[s]]
                if not rl and not wl:
                    return
                tls_ready = [s for s in rl if hasattr(s, "pending") and s.pending() > 0]
                r_ready, w_ready, _ = select.select(rl, wl, [], 0.0 if tls_ready else 1.5)
                for s in tls_ready:
                    if s not in r_ready:
                        r_ready.append(s)

                for s in w_ready:
                    buf = bufs[s]
                    while buf:
                        try:
                            n = s.send(memoryview(buf)[:65536])
                        except retry_errors:
                            break
                        except OSError:
                            return
                        if n <= 0:
                            break
                        del buf[:n]
                        last_activity = time.monotonic()
                        if s is b:
                            self._record_tx_rx(n, 0)
                        else:
                            self._record_tx_rx(0, n)

                for s in r_ready:
                    dst_buf = bufs[peer(s)]
                    while len(dst_buf) < self._MAX_PIPE_BUF:
                        try:
                            chunk = s.recv(65536)
                        except retry_errors:
                            break
                        except OSError:
                            return
                        if not chunk:
                            eof[s] = True
                            break
                        dst_buf.extend(chunk)
                        last_activity = time.monotonic()
                        if not (hasattr(s, "pending") and s.pending() > 0):
                            break
        except Exception:
            return

    def _is_bypassed(self, host: str) -> bool:
        hl = (host or "").strip().lower()
        if hl in self._bypass_hosts or hl.endswith(".local"):
            return True
        if self._proxy_only_suffixes:
            return not any(hl == suf or hl.endswith("." + suf) for suf in self._proxy_only_suffixes)
        return False

    def _handle_client(self, client: socket.socket) -> None:
        upstream: Optional[socket.socket] = None
        try:
            client.settimeout(15.0)
            raw = _recv_until(client, b"\r\n\r\n")
            if not raw:
                return
            sep_idx = raw.find(b"\r\n\r\n")
            if sep_idx < 0:
                return
            head_bytes = raw[:sep_idx]
            rest_bytes = raw[sep_idx + 4 :]
            lines = head_bytes.decode("latin-1", "replace").split("\r\n")
            if not lines:
                return
            req_parts = lines[0].split(" ", 2)
            if len(req_parts) < 3:
                return
            method, target, version = req_parts
            lease = self.get_lease()

            if method.upper() == "CONNECT":
                dst_host, dst_port = _parse_host_port(target, 443)
                if lease is None or self._is_bypassed(dst_host):
                    upstream = socket.create_connection((dst_host, dst_port), timeout=15.0)
                    client.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                elif lease.protocol == "socks5":
                    upstream = _dial_socks5(lease, dst_host, dst_port, timeout=15.0)
                    client.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                else:
                    out_lines = [f"CONNECT {dst_host}:{dst_port} {version}", f"Host: {dst_host}:{dst_port}"]
                    if lease.username:
                        tok = base64.b64encode(f"{lease.username}:{lease.password}".encode("utf-8")).decode("ascii")
                        out_lines.append(f"Proxy-Authorization: Basic {tok}")
                    out_lines.append("Proxy-Connection: Keep-Alive")
                    connect_req = ("\r\n".join(out_lines) + "\r\n\r\n").encode("latin-1")

                    resp_raw = b""
                    for dial_try in range(2):
                        try:
                            upstream = _dial_upstream_http_proxy(lease, timeout=15.0)
                            upstream.sendall(connect_req)
                            resp_raw = _recv_until(upstream, b"\r\n\r\n")
                            if resp_raw:
                                break
                            raise EOFError("empty CONNECT response")
                        except (OSError, EOFError, ssl.SSLError):
                            if upstream is not None:
                                try:
                                    upstream.close()
                                except Exception:
                                    pass
                                upstream = None
                            if dial_try == 1:
                                raise
                            time.sleep(0.2)

                    first_line = resp_raw.split(b"\r\n", 1)[0].decode("latin-1", "replace")
                    parts = first_line.split(" ", 2)
                    code = int(parts[1]) if len(parts) >= 2 and parts[1].isdigit() else 502
                    with self._stats_lock:
                        self._last_upstream_status = code
                    if code != 200:
                        if code in (401, 407) or b"proxy-authenticate" in resp_raw.lower():
                            # Strip upstream 407/Proxy-Authenticate so WebView2/browsers never pop up
                            # a credential prompt for 127.0.0.1.
                            with self._stats_lock:
                                self._last_upstream_status = 407
                            client.sendall(b"HTTP/1.1 502 Bad Gateway\r\nConnection: close\r\n\r\n")
                        else:
                            client.sendall(resp_raw or b"HTTP/1.1 502 Bad Gateway\r\n\r\n")
                        return
                    client.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                    extra_idx = resp_raw.find(b"\r\n\r\n")
                    if extra_idx >= 0 and len(resp_raw) > extra_idx + 4:
                        client.sendall(resp_raw[extra_idx + 4 :])

                with self._stats_lock:
                    self._forwarded += 1
                try:
                    upstream.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                except OSError:
                    pass
                if rest_bytes:
                    upstream.sendall(rest_bytes)
                self._pipe(client, upstream)
                return

            # Plain HTTP request forwarding
            parsed_url = urllib.parse.urlparse(target)
            dst_host = parsed_url.hostname or ""
            dst_port = parsed_url.port or 80
            if not dst_host:
                for ln in lines[1:]:
                    if ln.lower().startswith("host:"):
                        dst_host, dst_port = _parse_host_port(ln.split(":", 1)[1], 80)
                        break
            if not dst_host:
                client.sendall(b"HTTP/1.1 400 Bad Request\r\n\r\n")
                return

            if lease is None or self._is_bypassed(dst_host) or lease.protocol == "socks5":
                if lease is not None and lease.protocol == "socks5" and not self._is_bypassed(dst_host):
                    upstream = _dial_socks5(lease, dst_host, dst_port, timeout=15.0)
                else:
                    upstream = socket.create_connection((dst_host, dst_port), timeout=15.0)
                path_q = parsed_url.path or "/"
                if parsed_url.query:
                    path_q += "?" + parsed_url.query
                fwd_lines = [f"{method} {path_q} {version}"]
                for ln in lines[1:]:
                    if not ln.lower().startswith(("proxy-connection:", "proxy-authorization:")):
                        fwd_lines.append(ln)
                upstream.sendall(("\r\n".join(fwd_lines) + "\r\n\r\n").encode("latin-1") + rest_bytes)
            else:
                upstream = _dial_upstream_http_proxy(lease, timeout=15.0)
                fwd_lines = [lines[0]]
                for ln in lines[1:]:
                    if not ln.lower().startswith(("proxy-authorization:", "proxy-connection:", "connection:")):
                        fwd_lines.append(ln)
                fwd_lines.append("Connection: close")
                if lease.username:
                    tok = base64.b64encode(f"{lease.username}:{lease.password}".encode("utf-8")).decode("ascii")
                    fwd_lines.append(f"Proxy-Authorization: Basic {tok}")
                upstream.sendall(("\r\n".join(fwd_lines) + "\r\n\r\n").encode("latin-1") + rest_bytes)
                up_resp = _recv_until(upstream, b"\r\n\r\n")
                if up_resp:
                    u_first = up_resp.split(b"\r\n", 1)[0].decode("latin-1", "replace")
                    u_parts = u_first.split(" ", 2)
                    u_code = int(u_parts[1]) if len(u_parts) >= 2 and u_parts[1].isdigit() else 200
                    with self._stats_lock:
                        self._last_upstream_status = u_code
                    if u_code in (401, 407) or b"proxy-authenticate" in up_resp.lower():
                        with self._stats_lock:
                            self._last_upstream_status = 407
                        client.sendall(b"HTTP/1.1 502 Bad Gateway\r\nConnection: close\r\n\r\n")
                        return
                    client.sendall(up_resp)

            with self._stats_lock:
                self._forwarded += 1
            self._pipe(client, upstream)
        except PermissionError:
            with self._stats_lock:
                self._last_upstream_status = 407
            try:
                client.sendall(b"HTTP/1.1 502 Bad Gateway\r\nConnection: close\r\n\r\n")
            except Exception:
                pass
        except Exception:
            try:
                client.sendall(b"HTTP/1.1 502 Bad Gateway\r\n\r\n")
            except Exception:
                pass
        finally:
            for s in (upstream, client):
                if s is not None:
                    try:
                        s.close()
                    except Exception:
                        pass


def cleanup_stale_local_wininet_proxy() -> Optional[str]:
    """If WinINET ProxyEnable=1 (or DefaultConnectionSettings) points to a dead 127.0.0.1:<port> relay, disable it."""
    if sys.platform != "win32":
        return None
    try:
        import winreg
    except Exception:
        return None
    reg_path = r"Software\Microsoft\Windows\CurrentVersion\Internet Settings"
    cleaned: Optional[str] = None
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, reg_path, 0, winreg.KEY_READ | winreg.KEY_WRITE) as key:
            try:
                enabled = int(winreg.QueryValueEx(key, "ProxyEnable")[0])
            except FileNotFoundError:
                enabled = 0
            try:
                server = str(winreg.QueryValueEx(key, "ProxyServer")[0] or "").strip()
            except FileNotFoundError:
                server = ""
            m_local = re.search(r"(?:^|[;=])(?:127\.0\.0\.1|localhost):(\d+)", server, re.IGNORECASE)
            if enabled == 1 and m_local:
                port = int(m_local.group(1))
                alive = False
                if port > 0:
                    try:
                        with socket.create_connection(("127.0.0.1", port), timeout=0.25):
                            alive = True
                    except OSError:
                        alive = False
                if not alive:
                    winreg.SetValueEx(key, "ProxyEnable", 0, winreg.REG_DWORD, 0)
                    try:
                        winreg.DeleteValue(key, "ProxyServer")
                    except FileNotFoundError:
                        pass
                    cleaned = server or f"127.0.0.1:{port}"

        # Also clear stale manual-proxy bit (0x02) in Connections\DefaultConnectionSettings if it references 127.0.0.1/localhost
        try:
            conn_path = reg_path + r"\Connections"
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, conn_path, 0, winreg.KEY_READ | winreg.KEY_WRITE) as ckey:
                raw_val, vtype = winreg.QueryValueEx(ckey, "DefaultConnectionSettings")
                if isinstance(raw_val, (bytes, bytearray)) and len(raw_val) > 8:
                    buf = bytearray(raw_val)
                    if (buf[8] & 0x02) and (b"127.0.0.1" in buf or b"localhost" in buf):
                        # Only clear if we just cleaned or ProxyEnable is 0
                        if cleaned or enabled != 1:
                            buf[8] &= ~0x02
                            winreg.SetValueEx(ckey, "DefaultConnectionSettings", 0, vtype, bytes(buf))
                            if not cleaned:
                                cleaned = "DefaultConnectionSettings(127.0.0.1)"
        except Exception:
            pass

        if cleaned:
            try:
                wininet = ctypes.windll.wininet
                wininet.InternetSetOptionW(0, 39, 0, 0)
                wininet.InternetSetOptionW(0, 37, 0, 0)
            except Exception:
                pass
        return cleaned
    except Exception:
        return None


def force_disable_wininet_proxy() -> Optional[str]:
    """Unconditionally turn off HKCU WinINET proxy (ProxyEnable=0 + DefaultConnectionSettings) and notify Windows."""
    if sys.platform != "win32":
        return None
    try:
        import winreg
    except Exception:
        return None
    reg_path = r"Software\Microsoft\Windows\CurrentVersion\Internet Settings"
    disabled_parts: List[str] = []
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, reg_path, 0, winreg.KEY_READ | winreg.KEY_WRITE) as key:
            try:
                enabled = int(winreg.QueryValueEx(key, "ProxyEnable")[0])
            except FileNotFoundError:
                enabled = 0
            try:
                server = str(winreg.QueryValueEx(key, "ProxyServer")[0] or "").strip()
            except FileNotFoundError:
                server = ""
            if enabled != 0:
                winreg.SetValueEx(key, "ProxyEnable", 0, winreg.REG_DWORD, 0)
                disabled_parts.append(f"ProxyEnable=0 (was {server or '1'})")
            if server:
                try:
                    winreg.DeleteValue(key, "ProxyServer")
                except FileNotFoundError:
                    pass
        try:
            conn_path = reg_path + r"\Connections"
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, conn_path, 0, winreg.KEY_READ | winreg.KEY_WRITE) as ckey:
                raw_val, vtype = winreg.QueryValueEx(ckey, "DefaultConnectionSettings")
                if isinstance(raw_val, (bytes, bytearray)) and len(raw_val) > 8:
                    buf = bytearray(raw_val)
                    if buf[8] & 0x02:
                        buf[8] &= ~0x02
                        winreg.SetValueEx(ckey, "DefaultConnectionSettings", 0, vtype, bytes(buf))
                        disabled_parts.append("DefaultConnectionSettings=direct")
        except Exception:
            pass
        if disabled_parts:
            try:
                wininet = ctypes.windll.wininet
                wininet.InternetSetOptionW(0, 39, 0, 0)
                wininet.InternetSetOptionW(0, 37, 0, 0)
            except Exception:
                pass
            return ", ".join(disabled_parts)
        return None
    except Exception:
        return None


class WindowsSystemProxyManager:
    """Applies and restores HKCU WinINET system proxy so MyASUS & WebView2 use the local relay."""

    _REG_PATH = r"Software\Microsoft\Windows\CurrentVersion\Internet Settings"
    _INTERNET_OPTION_REFRESH = 37
    _INTERNET_OPTION_SETTINGS_CHANGED = 39

    def __init__(self):
        self._saved = False
        self._applied = False
        self._orig_enable: Optional[int] = None
        self._orig_server: Optional[str] = None
        self._orig_override: Optional[str] = None
        atexit.register(self.restore)

    def _notify_wininet(self) -> None:
        if sys.platform != "win32":
            return
        try:
            wininet = ctypes.windll.wininet
            wininet.InternetSetOptionW(0, self._INTERNET_OPTION_SETTINGS_CHANGED, 0, 0)
            wininet.InternetSetOptionW(0, self._INTERNET_OPTION_REFRESH, 0, 0)
        except Exception:
            pass

    def apply(self, proxy_server: str, bypass_hosts: Optional[List[str]] = None) -> bool:
        if sys.platform != "win32":
            return False
        try:
            import winreg
        except Exception:
            return False

        cleanup_stale_local_wininet_proxy()
        overrides = ["<local>", "127.0.0.1", "localhost", "*.local"]
        if bypass_hosts:
            for h in bypass_hosts:
                hl = (h or "").strip().lower()
                if hl and hl not in overrides:
                    overrides.append(hl)
        override_str = ";".join(overrides)

        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, self._REG_PATH, 0, winreg.KEY_READ | winreg.KEY_WRITE) as key:
                if not self._saved:
                    try:
                        self._orig_enable = int(winreg.QueryValueEx(key, "ProxyEnable")[0])
                    except FileNotFoundError:
                        self._orig_enable = None
                    try:
                        self._orig_server = str(winreg.QueryValueEx(key, "ProxyServer")[0])
                    except FileNotFoundError:
                        self._orig_server = None
                    try:
                        self._orig_override = str(winreg.QueryValueEx(key, "ProxyOverride")[0])
                    except FileNotFoundError:
                        self._orig_override = None
                    self._saved = True

                winreg.SetValueEx(key, "ProxyEnable", 0, winreg.REG_DWORD, 1)
                winreg.SetValueEx(key, "ProxyServer", 0, winreg.REG_SZ, proxy_server)
                winreg.SetValueEx(key, "ProxyOverride", 0, winreg.REG_SZ, override_str)
            self._applied = True
            self._notify_wininet()
            return True
        except Exception:
            return False

    def restore(self) -> None:
        if not self._applied or sys.platform != "win32":
            return
        self._applied = False
        try:
            import winreg
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, self._REG_PATH, 0, winreg.KEY_WRITE) as key:
                if self._orig_enable is None:
                    try:
                        winreg.DeleteValue(key, "ProxyEnable")
                    except FileNotFoundError:
                        pass
                else:
                    winreg.SetValueEx(key, "ProxyEnable", 0, winreg.REG_DWORD, int(self._orig_enable))

                if self._orig_server is None:
                    try:
                        winreg.DeleteValue(key, "ProxyServer")
                    except FileNotFoundError:
                        pass
                else:
                    winreg.SetValueEx(key, "ProxyServer", 0, winreg.REG_SZ, self._orig_server)

                if self._orig_override is None:
                    try:
                        winreg.DeleteValue(key, "ProxyOverride")
                    except FileNotFoundError:
                        pass
                else:
                    winreg.SetValueEx(key, "ProxyOverride", 0, winreg.REG_SZ, self._orig_override)
            self._notify_wininet()
        except Exception:
            pass


class ProxySessionController:
    """Manages Proxy Guard leasing, fallback pool, local relay, WinINET routing, and health reporting."""

    def __init__(
        self,
        *,
        use_proxy_guard: bool = False,
        proxy_guard_url: str = DEFAULT_PROXY_GUARD_URL,
        api_key: str = "",
        country: str = "",
        region: str = "",
        strategy: str = "round_robin",
        tag: str = "",
        session_id: str = "",
        mode: str = "upstream",
        provider: str = "asus",
        pool: str = "",
        dynamic_clean: bool = False,
        fallback_proxy: str = "",
        fallback_file: str = "",
        apply_system_proxy: bool = True,
        rotate_per_device: bool = False,
        round_robin: bool = False,
        logger=None,
    ):
        self.use_proxy_guard = bool(use_proxy_guard)
        self.proxy_guard_url = sanitize_proxy_guard_url(proxy_guard_url or DEFAULT_PROXY_GUARD_URL)
        self.api_key = (
            (api_key or "").strip()
            or (os.environ.get("PROXY_GUARD_API_KEY") or "").strip()
            or (os.environ.get("PROXY_GUARD_TOKEN") or "").strip()
        )
        self.countries: List[str] = parse_country_list(country)
        self.country = ",".join(self.countries)
        self.region = (region or "").strip().upper()
        self._country_idx = 0
        raw_strategy = (strategy or "").strip()
        self.strategy = raw_strategy if raw_strategy in VALID_STRATEGIES else "round_robin"
        self.tag = (tag or "").strip()
        self.session_id = (session_id or "").strip()
        self.mode = (mode or "upstream").strip().lower()
        self.provider = (provider or "asus").strip()
        self.pool = normalize_proxy_pool(pool)
        self.dynamic_clean = bool(dynamic_clean)
        self.apply_system_proxy = bool(apply_system_proxy)
        self.rotate_per_device = bool(rotate_per_device)
        self.round_robin = bool(round_robin)
        self._rr_used: List[str] = []
        if self.round_robin and not raw_strategy:
            self.strategy = "round_robin"
        if self.strategy == "sticky_session" and not self.session_id:
            self.session_id = f"sess-{secrets.token_hex(6)}"
        self.logger = logger
        self._failed_proxy_ids: List[str] = []
        self._failed_host_families = set()
        self._failed_subnets = set()
        self._empty_countries = set()
        self._seen_countries = set()
        self._disabled_for_session = False

        self._client = ProxyGuardClient(self.proxy_guard_url, api_key=self.api_key) if self.use_proxy_guard else None
        self._fallbacks: List[ProxyLease] = []
        if fallback_proxy:
            p = parse_proxy_url(fallback_proxy, source="direct_url")
            if p is not None:
                self._fallbacks.append(p)
        if fallback_file:
            self._fallbacks.extend(load_proxy_file(fallback_file))
        self._fb_idx = 0

        gw_host = urllib.parse.urlparse(self.proxy_guard_url).hostname or ""
        self._bypass_hosts = [h for h in (gw_host,) if h]
        proxy_all = os.environ.get("MYASUS_PROXY_ALL_TRAFFIC", "").strip() == "1"
        relay_scope = None if (proxy_all or not self.apply_system_proxy) else DEFAULT_PROXIED_HOST_SUFFIXES
        self._relay = LocalAuthProxyRelay(
            bypass_hosts=self._bypass_hosts,
            proxy_only_suffixes=relay_scope,
        )
        self._win_proxy = WindowsSystemProxyManager()
        self._started = False
        self._current_lease: Optional[ProxyLease] = None

    @property
    def active(self) -> bool:
        return self._started and self._current_lease is not None

    @property
    def current_lease(self) -> Optional[ProxyLease]:
        return self._current_lease

    @property
    def local_proxy_url(self) -> str:
        return self._relay.local_url if self.active else ""

    @property
    def current_country(self) -> str:
        return (self._current_lease.country if self._current_lease is not None else "") or ""

    def _log(self, msg: str) -> None:
        if self.logger:
            self.logger.log(msg)
        else:
            print(msg, flush=True)

    def _mark_lease_failed(self, lease: Optional[ProxyLease], detail: str = "") -> None:
        if lease is None:
            return
        if lease.proxy_id and lease.proxy_id not in self._failed_proxy_ids:
            self._failed_proxy_ids.append(lease.proxy_id)
            if len(self._failed_proxy_ids) > 50:
                self._failed_proxy_ids = self._failed_proxy_ids[-50:]
        is_res_pool = "residential" in ((lease.pool or self.pool or "").lower())
        if not is_res_pool:
            fam = _host_family(lease.host)
            if fam:
                self._failed_host_families.add(fam)
        sub = _ip_subnet24(detail) or ("" if is_res_pool else _ip_subnet24(lease.host))
        if sub:
            self._failed_subnets.add(sub)

    def _is_blocked_range(self, lease: Optional[ProxyLease]) -> bool:
        if lease is None:
            return False
        if lease.proxy_id and lease.proxy_id in self._failed_proxy_ids:
            return True
        fam = _host_family(lease.host)
        if fam and fam in self._failed_host_families:
            return True
        sub = _ip_subnet24(lease.host)
        if sub and sub in self._failed_subnets:
            return True
        return False

    def _pick_lease(
        self,
        session_override: str = "",
        extra_exclude_ids: Optional[List[str]] = None,
    ) -> Tuple[Optional[ProxyLease], str]:
        """Pick a lease; in round-robin mode never reuse a proxy until every proxy in the pool has been used once."""
        if not self.round_robin:
            return self._pick_lease_once(session_override, extra_exclude_ids)
        excl = list(dict.fromkeys(list(extra_exclude_ids or []) + list(self._rr_used)))
        lease, src = self._pick_lease_once(session_override, excl)
        if lease is None and self._rr_used:
            self._rr_used = []
            self._log("[PROXY] Round-robin: da di het pool -> bat dau vong moi.")
            lease, src = self._pick_lease_once(session_override, list(extra_exclude_ids or []))
        if lease is not None and lease.proxy_id and lease.proxy_id not in self._rr_used:
            self._rr_used.append(lease.proxy_id)
            if len(self._rr_used) > 200:
                self._rr_used = self._rr_used[-200:]
        return lease, src

    def _pick_lease_once(
        self,
        session_override: str = "",
        extra_exclude_ids: Optional[List[str]] = None,
    ) -> Tuple[Optional[ProxyLease], str]:
        if self._client is not None:
            targets = list(self.countries) if self.countries else [""]
            n = len(targets)
            start_idx = self._country_idx % n
            self._country_idx += 1
            # Build ordered candidate list for this pick, plus "" (any country) fallback at the end if specific countries fail
            ordered_targets = [targets[(start_idx + off) % n] for off in range(n)]
            if "" not in ordered_targets:
                ordered_targets.append("")
            temp_excl = [x for x in (extra_exclude_ids or []) if x]
            last_detail = ""
            for step_i, target_country in enumerate(ordered_targets):
                if target_country and target_country in self._empty_countries:
                    continue
                if step_i > 0:
                    if step_i < n:
                        self._country_idx = (start_idx + step_i + 1) % n
                    self._log("[PROXY] Trying next round-robin country: %s" % (target_country or "any"))
                # Skip up to 2 proxies belonging to an already-failed host family / IP range per country
                for _skip in range(2):
                    eff_excl = list(dict.fromkeys(list(self._failed_proxy_ids) + temp_excl))
                    lease, detail = self._client.lease_next(
                        country=target_country,
                        region=self.region,
                        strategy=self.strategy,
                        session_id=session_override or self.session_id,
                        tag=self.tag,
                        exclude_ids=eff_excl,
                        provider=self.provider,
                        pool=self.pool,
                        dynamic_clean=self.dynamic_clean,
                        mode=self.mode,
                    )
                    if lease is None:
                        last_detail = detail
                        if target_country and target_country not in self._seen_countries and detail.startswith("HTTP 404:"):
                            self._empty_countries.add(target_country)
                        break
                    if target_country:
                        self._seen_countries.add(target_country)
                    if self._is_blocked_range(lease):
                        self._log("[PROXY] Skipping blocked IP/host range: %s (family=%s)" % (lease.proxy_id, _host_family(lease.host)))
                        if lease.proxy_id not in self._failed_proxy_ids:
                            self._failed_proxy_ids.append(lease.proxy_id)
                        last_detail = f"blocked range {_host_family(lease.host)}"
                        continue
                    return lease, "proxy_guard"
                if last_detail.startswith("HTTP 0:"):
                    break
            self._log("[PROXY] Proxy Guard lease failed (%s) -> checking local fallback..." % last_detail)

        if self._fallbacks:
            lease = self._fallbacks[self._fb_idx % len(self._fallbacks)]
            self._fb_idx += 1
            return lease, lease.source
        return None, "no_proxy"

    def start(self, *, defer_system_proxy: bool = False) -> bool:
        if self._disabled_for_session:
            return False
        lease, src = self._pick_lease()
        if lease is None:
            self._log("[PROXY] Khong lay duoc proxy nao (pool rong hoac loi ket noi) -> chay direct.")
            return False
        self._current_lease = lease
        self._relay.set_lease(lease)
        port = self._relay.start()
        self._started = True
        if self.apply_system_proxy and not defer_system_proxy:
            ok_sys = self._win_proxy.apply(f"127.0.0.1:{port}", bypass_hosts=self._bypass_hosts)
            sys_tag = f"WinINET=127.0.0.1:{port}" if ok_sys else "WinINET=FAILED"
        elif self.apply_system_proxy and defer_system_proxy:
            sys_tag = "WinINET=pending_verify"
        else:
            sys_tag = "WinINET=disabled"
        self._log(
            "[PROXY] Active [%s]: %s (id=%s country=%s pool=%s strategy=%s) | local=%s"
            % (
                src,
                lease.masked_url(),
                lease.proxy_id,
                lease.country or "-",
                lease.pool or self.pool or "-",
                lease.strategy_applied or "-",
                sys_tag,
            )
        )
        return True

    def rotate(
        self,
        reason: str = "",
        session_id: str = "",
        *,
        mark_failed: bool = False,
        exclude_current: bool = False,
    ) -> bool:
        if self._disabled_for_session:
            return False
        if not self._started:
            return self.start()
        reason_low = (reason or "").strip().lower()
        # Only actual proxy/network/auth failures should poison Proxy Guard health or blacklist the node.
        # ASUS app-level rate_limit_60s / login_fail should rotate to a fresh session/IP WITHOUT
        # marking the healthy residential gateway dead (which caused HTTP 404 on the whole pool).
        is_proxy_health_fail = bool(
            mark_failed
            or reason_low.startswith(("login_net_err", "form_err", "preflight_fail", "auth_fail", "proxy_err"))
        )
        is_soft_rotate_reason = bool(
            reason_low.startswith(("login_fail", "rate_limit"))
        )
        want_different_ip = bool(
            exclude_current
            or is_proxy_health_fail
            or is_soft_rotate_reason
            or self.round_robin
            or reason_low.startswith(("create_account", "add_products", "switch_owner", "switch_account"))
        )
        # Flush any recorded stats for the previous lease before rotating.
        prev = self._current_lease
        if prev is not None and is_proxy_health_fail:
            self._mark_lease_failed(prev)
        if prev is not None and self._client is not None and prev.source in ("proxy_guard", "module_proxy"):
            fwd, tx, rx, last_st = self._relay.snapshot_and_reset_stats()
            if is_proxy_health_fail:
                eff_fail_code = 429 if "429" in reason_low else (last_st or None)
                self._client.report_health(
                    prev.proxy_id,
                    success=False,
                    provider=self.provider,
                    status_code=eff_fail_code,
                    auth_error=(last_st == 407),
                    rate_limited=(eff_fail_code in (403, 429)),
                    forwarded_requests=fwd,
                    bytes_tx=tx,
                    bytes_rx=rx,
                )
            elif fwd > 0 or last_st in (403, 407, 429):
                self._client.report_health(
                    prev.proxy_id,
                    success=(last_st not in (403, 407, 429)),
                    provider=self.provider,
                    status_code=(last_st or None),
                    auth_error=(last_st == 407),
                    rate_limited=(last_st in (403, 429)),
                    forwarded_requests=fwd,
                    bytes_tx=tx,
                    bytes_rx=rx,
                )

        extra_excl = [prev.proxy_id] if (want_different_ip and prev is not None and prev.proxy_id) else None
        max_rot_tries = 1 if (reason_low.startswith("preflight_fail") or self._relay.port <= 0 or self._client is None) else 5
        for rot_try in range(max_rot_tries):
            lease, src = self._pick_lease(session_override=session_id, extra_exclude_ids=extra_excl)
            if lease is None:
                break
            self._current_lease = lease
            self._relay.set_lease(lease)
            self._log(
                "[PROXY] Rotated (%s) -> [%s] %s (id=%s country=%s pool=%s strategy=%s)"
                % (
                    reason or "next",
                    src,
                    lease.masked_url(),
                    lease.proxy_id,
                    lease.country or "-",
                    lease.pool or self.pool or "-",
                    lease.strategy_applied or "-",
                )
            )
            if max_rot_tries <= 1:
                return True
            if (lease.username or "").strip().lower().startswith("-country-"):
                ok_ip, ip_res = False, f"malformed proxy username {lease.username!r} (407)"
                last_st_override = 407
            else:
                last_st_override = 0
                ok_ip, ip_res = self.verify_exit_ip(sso_url="", timeout=6.0)
            if ok_ip:
                sub = _ip_subnet24(ip_res)
                if not (sub and sub in self._failed_subnets):
                    return True
                ip_res = f"exit IP subnet {sub}.0/24 already failed"
            self._log(f"[PROXY] Rotated lease failed pre-login check ({ip_res}) -> skipping & trying next proxy...")
            self._mark_lease_failed(lease, detail=ip_res)
            fwd, tx, rx, last_st = self._relay.snapshot_and_reset_stats()
            eff_st = last_st_override or last_st
            if lease.source in ("proxy_guard", "module_proxy"):
                self._client.report_health(
                    lease.proxy_id,
                    success=False,
                    provider=self.provider,
                    status_code=(eff_st or None),
                    auth_error=(eff_st == 407),
                    rate_limited=(eff_st in (403, 429)),
                    forwarded_requests=fwd,
                    bytes_tx=tx,
                    bytes_rx=rx,
                )
            if rot_try + 1 < max_rot_tries:
                extra_excl = [lease.proxy_id] if lease.proxy_id else extra_excl
        if max_rot_tries > 1:
            if not is_proxy_health_fail and prev is not None:
                # Keep the existing working proxy active rather than dropping permanently to direct IP
                # when Proxy Guard temporarily has no alternative healthy lease (HTTP 404).
                self._current_lease = prev
                self._relay.set_lease(prev)
                self._log("[PROXY] Khong co proxy moi tam thoi -> giu nguyen proxy hien tai (%s), KHONG tat sang direct." % (prev.proxy_id or prev.host))
                return False
            self._log("[PROXY] Tat ca proxy khi xoay deu loi pre-login check -> tam giu/bo qua luot xoay (khong khoa vinh vien ca phien).")
            if is_proxy_health_fail:
                self.stop()
        return False

    def report_result(
        self,
        *,
        success: bool,
        status_code: Optional[int] = None,
        rate_limited: bool = False,
        auth_error: bool = False,
    ) -> None:
        lease = self._current_lease
        if lease is None or self._client is None or lease.source not in ("proxy_guard", "module_proxy"):
            return
        fwd, tx, rx, last_st = self._relay.snapshot_and_reset_stats()
        eff_code = status_code if status_code is not None else (last_st or None)
        eff_auth = auth_error or (eff_code == 407)
        eff_rl = rate_limited or (eff_code in (403, 429))
        eff_ok = bool(success and not eff_auth and not eff_rl)
        if not eff_ok:
            self._mark_lease_failed(lease)
        self._client.report_health(
            lease.proxy_id,
            success=eff_ok,
            provider=self.provider,
            status_code=eff_code,
            rate_limited=eff_rl,
            auth_error=eff_auth,
            forwarded_requests=fwd,
            bytes_tx=tx,
            bytes_rx=rx,
        )

    def verify_exit_ip(
        self,
        target_url: str = "https://api.ipify.org?format=json",
        sso_url: str = "https://account.asus.com/",
        timeout: float = 12.0,
    ) -> Tuple[bool, str]:
        """Probe exit IP and ASUS login/signup site through the local relay."""
        if not self._started:
            return False, "proxy relay not started"
        opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({"http": self._relay.local_url, "https": self._relay.local_url})
        )
        try:
            with opener.open(target_url, timeout=timeout) as resp:
                ip_body = resp.read().decode("utf-8", "replace").strip()
        except Exception as exc:
            return False, f"ip_check failed: {exc}"

        if sso_url:
            req = urllib.request.Request(
                sso_url,
                headers={
                    "User-Agent": (
                        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
                    )
                },
            )
            try:
                with opener.open(req, timeout=timeout) as sso_resp:
                    status = int(getattr(sso_resp, "status", 200) or 200)
                    html = sso_resp.read(32768).decode("utf-8", "replace")
                if status >= 400:
                    return False, f"asus_sso HTTP {status} ({ip_body})"
                low = html.lower()
                if "just a moment..." in low or "access denied" in low:
                    return False, f"asus_sso blocked ({ip_body})"
                if "asus" not in low and "txtmail" not in low and "loginform" not in low:
                    return False, f"asus_sso unexpected body ({ip_body})"
                return True, f"{ip_body} | asus_sso=HTTP {status}"
            except Exception as exc:
                return False, f"asus_sso failed ({ip_body}): {exc}"
        return True, ip_body

    def start_and_verify(
        self,
        *,
        max_attempts: Optional[int] = None,
        check_sso: bool = True,
    ) -> Tuple[bool, str]:
        """Start proxy session and verify exit IP (+ optional ASUS SSO reachability); only apply WinINET after PASS."""
        if not self.start(defer_system_proxy=True):
            self._disabled_for_session = True
            self._log("[PROXY] Khong lay duoc proxy nao -> tat proxy (none), chay direct.")
            return False, "khong lay duoc proxy nao"
        eff_attempts = max_attempts if (max_attempts is not None and max_attempts > 0) else max(5 if self.pool else 3, len(self.countries))
        sso_probe_url = "https://account.asus.com/" if check_sso else ""
        last_err = "unknown"
        for attempt in range(1, eff_attempts + 1):
            if self._current_lease and (self._current_lease.username or "").strip().lower().startswith("-country-"):
                ok_ip, ip_res = False, f"malformed proxy username {self._current_lease.username!r} (407)"
            else:
                ok_ip, ip_res = self.verify_exit_ip(sso_url=sso_probe_url)
            if ok_ip:
                sub = _ip_subnet24(ip_res)
                if sub and sub in self._failed_subnets:
                    ok_ip = False
                    ip_res = f"exit IP subnet {sub}.0/24 already failed"
                else:
                    if self.apply_system_proxy:
                        ok_sys = self._win_proxy.apply(f"127.0.0.1:{self._relay.port}", bypass_hosts=self._bypass_hosts)
                        self._log("[PROXY] WinINET applied: %s" % (f"127.0.0.1:{self._relay.port}" if ok_sys else "FAILED"))
                    self._log("[PROXY] Pre-flight check PASS (attempt %d/%d): %s" % (attempt, eff_attempts, ip_res))
                    return True, ip_res
            last_err = ip_res or "verify failed"
            self._mark_lease_failed(self._current_lease, detail=last_err)
            self.report_result(success=False)
            self._log("[PROXY] Pre-flight check FAIL (attempt %d/%d): %s" % (attempt, eff_attempts, last_err))
            if attempt < eff_attempts:
                if not self.rotate(reason=f"preflight_fail:{attempt}"):
                    break
                if self._current_lease and self._current_lease.proxy_id in self._failed_proxy_ids:
                    self._log("[PROXY] Proxy Guard returned already-failed ID (%s) -> het proxy khac trong pool." % self._current_lease.proxy_id)
                    break
        self._disabled_for_session = True
        self.stop()
        self._log("[PROXY] Tat ca proxy deu loi -> tat proxy (none), chay direct.")
        return False, last_err

    def stop(self) -> None:
        if self._started:
            self._win_proxy.restore()
            self._relay.stop()
            self._started = False
            self._log("[PROXY] Da tat local proxy relay va khoi phuc cau hinh mang Windows.")
