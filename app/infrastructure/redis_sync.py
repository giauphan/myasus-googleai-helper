# -*- coding: utf-8 -*-
"""Zero-dependency stdlib RESP2 TLS Redis client & distributed multi-VM coordinator.

Supports Upstash Redis (`redis://...` with `--tls` / `rediss://...`) for:
  - Cross-VM device state synchronization (`<prefix>:state` hash)
  - Atomic per-SN claiming (`SET <prefix>:lock:sn:<SN> <worker_id> NX EX <ttl>`)
  - Safe owner-checked lock release (`EVAL`)
"""

import json
import os
import socket
import ssl
import threading
import time
import urllib.parse
from typing import Any, Dict, List, Optional, Tuple

from app.domain.models import DeviceEntry


class RedisError(RuntimeError):
    """Raised when Redis returns an error reply or fails to connect."""


class _RespReader:
    def __init__(self, sock: socket.socket):
        self._sock = sock
        self._buf = bytearray()

    def _fill(self) -> None:
        chunk = self._sock.recv(16384)
        if not chunk:
            raise EOFError("Redis connection closed")
        self._buf.extend(chunk)

    def read_line(self) -> bytes:
        while True:
            idx = self._buf.find(b"\r\n")
            if idx >= 0:
                line = bytes(self._buf[:idx])
                del self._buf[: idx + 2]
                return line
            self._fill()

    def read_exact(self, n: int) -> bytes:
        while len(self._buf) < n:
            self._fill()
        out = bytes(self._buf[:n])
        del self._buf[:n]
        return out

    def read_value(self) -> Any:
        line = self.read_line()
        if not line:
            raise RedisError("Empty RESP line")
        prefix = chr(line[0])
        rest = line[1:]
        if prefix == "+":
            return rest.decode("utf-8", "replace")
        if prefix == "-":
            raise RedisError(rest.decode("utf-8", "replace"))
        if prefix == ":":
            return int(rest)
        if prefix == "$":
            length = int(rest)
            if length < 0:
                return None
            data = self.read_exact(length)
            crlf = self.read_exact(2)
            if crlf != b"\r\n":
                raise RedisError("Malformed RESP bulk string")
            return data.decode("utf-8", "replace")
        if prefix == "*":
            count = int(rest)
            if count < 0:
                return None
            return [self.read_value() for _ in range(count)]
        raise RedisError(f"Unsupported RESP prefix: {prefix!r}")


def _encode_cmd(*parts: Any) -> bytes:
    out = [f"*{len(parts)}\r\n".encode("ascii")]
    for p in parts:
        b = str(p).encode("utf-8")
        out.append(f"${len(b)}\r\n".encode("ascii"))
        out.append(b + b"\r\n")
    return b"".join(out)


class Resp2RedisClient:
    """Thread-safe pure-stdlib RESP2 client with TLS support (compatible with Upstash Redis)."""

    def __init__(self, url: str, *, tls: Optional[bool] = None, timeout: float = 10.0):
        self.url = (url or "").strip()
        if not self.url:
            raise ValueError("Redis URL is empty")
        if "://" not in self.url:
            self.url = "rediss://" + self.url
        parsed = urllib.parse.urlparse(self.url)
        self.host = parsed.hostname or ""
        self.port = int(parsed.port or 6379)
        self.username = urllib.parse.unquote(parsed.username) if parsed.username else ""
        self.password = urllib.parse.unquote(parsed.password) if parsed.password else ""
        path_db = (parsed.path or "").lstrip("/")
        self.db = int(path_db) if path_db.isdigit() else 0
        scheme = (parsed.scheme or "redis").lower()
        if tls is None:
            self.use_tls = (scheme == "rediss") or self.host.lower().endswith(".upstash.io")
        else:
            self.use_tls = bool(tls) or (scheme == "rediss")
        self.timeout = float(timeout or 10.0)
        self._lock = threading.Lock()
        self._sock: Optional[socket.socket] = None
        self._reader: Optional[_RespReader] = None

    def masked_url(self) -> str:
        proto = "rediss" if self.use_tls else "redis"
        user_part = f"{self.username}:***@" if (self.username or self.password) else ""
        return f"{proto}://{user_part}{self.host}:{self.port}"

    def _connect(self) -> None:
        self._close_unlocked()
        raw = socket.create_connection((self.host, self.port), timeout=self.timeout)
        raw.settimeout(self.timeout)
        if self.use_tls:
            ctx = ssl.create_default_context()
            sock: socket.socket = ctx.wrap_socket(raw, server_hostname=self.host)
            sock.settimeout(self.timeout)
        else:
            sock = raw
        self._sock = sock
        self._reader = _RespReader(sock)
        if self.password:
            if self.username:
                self._raw_cmd("AUTH", self.username, self.password)
            else:
                self._raw_cmd("AUTH", self.password)
        if self.db > 0:
            self._raw_cmd("SELECT", self.db)

    def _close_unlocked(self) -> None:
        s = self._sock
        self._sock = None
        self._reader = None
        if s is not None:
            try:
                s.close()
            except Exception:
                pass

    def close(self) -> None:
        with self._lock:
            self._close_unlocked()

    def _raw_cmd(self, *parts: Any) -> Any:
        assert self._sock is not None and self._reader is not None
        self._sock.sendall(_encode_cmd(*parts))
        return self._reader.read_value()

    def execute(self, *parts: Any) -> Any:
        with self._lock:
            for attempt in range(2):
                try:
                    if self._sock is None:
                        self._connect()
                    return self._raw_cmd(*parts)
                except RedisError:
                    raise
                except (OSError, EOFError, ssl.SSLError):
                    self._close_unlocked()
                    if attempt == 1:
                        raise

    def ping(self) -> str:
        return str(self.execute("PING") or "")

    def get(self, key: str) -> Optional[str]:
        val = self.execute("GET", key)
        return None if val is None else str(val)

    def set_nx_ex(self, key: str, value: str, ttl_sec: int) -> bool:
        res = self.execute("SET", key, value, "NX", "EX", max(10, int(ttl_sec)))
        return res == "OK"

    def release_if_owner(self, key: str, owner: str) -> bool:
        lua = (
            "if redis.call('get', KEYS[1]) == ARGV[1] then "
            "return redis.call('del', KEYS[1]) else return 0 end"
        )
        res = self.execute("EVAL", lua, 1, key, owner)
        return int(res or 0) > 0

    def hgetall_dict(self, key: str) -> Dict[str, str]:
        arr = self.execute("HGETALL", key)
        if not isinstance(arr, list):
            return {}
        out: Dict[str, str] = {}
        for i in range(0, len(arr) - 1, 2):
            out[str(arr[i])] = "" if arr[i + 1] is None else str(arr[i + 1])
        return out

    def hmget_dict(self, key: str, fields: List[str]) -> Dict[str, str]:
        """Read only the given hash fields (HMGET, chunked) instead of dumping the whole hash."""
        out: Dict[str, str] = {}
        flds = [f for f in fields if f]
        for i in range(0, len(flds), 200):
            chunk = flds[i : i + 200]
            arr = self.execute("HMGET", key, *chunk)
            if not isinstance(arr, list):
                continue
            for name, val in zip(chunk, arr):
                if val is not None:
                    out[name] = str(val)
        return out

    def hset(self, key: str, field: str, value: str) -> int:
        return int(self.execute("HSET", key, field, value) or 0)

    def hmset_fields(self, key: str, mapping: Dict[str, str]) -> int:
        if not mapping:
            return 0
        args: List[Any] = ["HSET", key]
        for k, v in mapping.items():
            args.append(k)
            args.append(v)
        return int(self.execute(*args) or 0)

    def hdel_fields(self, key: str, fields: List[str]) -> int:
        flds = [f for f in fields if f]
        if not flds:
            return 0
        deleted = 0
        for i in range(0, len(flds), 200):
            chunk = flds[i : i + 200]
            deleted += int(self.execute("HDEL", key, *chunk) or 0)
        return deleted


def _merge_device_records(local_rec: Optional[dict], remote_rec: Optional[dict]) -> dict:
    """Merge local and remote device_state records safely (redeemed always wins)."""
    l_rec = dict(local_rec or {})
    r_rec = dict(remote_rec or {})
    if (l_rec.get("status") or "").strip().lower() == "other_account":
        l_rec = {}
    if (r_rec.get("status") or "").strip().lower() == "other_account":
        r_rec = {}
    if not l_rec:
        return r_rec
    if not r_rec:
        return l_rec

    l_st = l_rec.get("status") or ""
    r_st = r_rec.get("status") or ""
    if l_st == "redeemed" and r_st != "redeemed":
        return l_rec
    if r_st == "redeemed" and l_st != "redeemed":
        return r_rec
    if l_st == "redeemed" and r_st == "redeemed":
        if l_rec.get("link") and not r_rec.get("link"):
            return l_rec
        return r_rec if r_rec.get("link") else l_rec

    l_ts = float(l_rec.get("updated_ts") or l_rec.get("wait_until_ts") or 0)
    r_ts = float(r_rec.get("updated_ts") or r_rec.get("wait_until_ts") or 0)
    return r_rec if r_ts >= l_ts else l_rec


class RedisCoordinator:
    """Coordinates device claiming & shared device_state across multiple VMs using Upstash Redis."""

    def __init__(
        self,
        *,
        url: str,
        tls: Optional[bool] = None,
        prefix: str = "myasus",
        lock_ttl_sec: int = 300,
        worker_id: str = "",
        logger=None,
    ):
        self.prefix = (prefix or "myasus").strip(":") or "myasus"
        self.lock_ttl_sec = max(30, int(lock_ttl_sec or 300))
        self._worker_id = (worker_id or "").strip() or f"{socket.gethostname()}-{os.getpid()}"
        self.logger = logger
        self._client = Resp2RedisClient(url, tls=tls)
        self._active = False
        self._claimed_sns = set()
        self._claimed_accounts = set()

    @property
    def active(self) -> bool:
        return self._active

    @property
    def worker_id(self) -> str:
        return self._worker_id

    @property
    def state_hash_key(self) -> str:
        return f"{self.prefix}:state"

    @property
    def devices_hash_key(self) -> str:
        return f"{self.prefix}:devices"

    def _sn_lock_key(self, sn: str) -> str:
        return f"{self.prefix}:lock:sn:{(sn or '').strip().upper()}"

    def _acc_lock_key(self, email_addr: str) -> str:
        return f"{self.prefix}:lock:acc:{(email_addr or '').strip().lower()}"

    def _log(self, msg: str) -> None:
        if self.logger:
            self.logger.log(msg)
        else:
            print(msg, flush=True)

    def connect(self) -> bool:
        try:
            pong = self._client.ping()
            self._active = (pong.upper() == "PONG")
            if self._active:
                self._log(
                    "[REDIS] Connected %s (prefix=%s worker=%s)"
                    % (self._client.masked_url(), self.prefix, self._worker_id)
                )
            return self._active
        except Exception as exc:
            self._active = False
            self._log("[REDIS] Connection failed (%s): %s -> running local-only" % (self._client.masked_url(), exc))
            return False

    def count_state_entries(self) -> int:
        if not self._active:
            return 0
        return len(self._client.hgetall_dict(self.state_hash_key))

    def sync_state(self, local_items: Dict[str, dict], only_sns=None) -> Dict[str, dict]:
        """Merge Redis state with local_items and push newer local records back.

        With only_sns, just those SNs are read from / written to Redis (HMGET) instead of downloading the whole
        shared state hash; all other local records are returned untouched.
        """
        if not self._active:
            return dict(local_items)
        scope = None
        if only_sns is not None:
            scope = {str(s).strip().upper() for s in only_sns if str(s).strip()}
        try:
            if scope is None:
                raw_remote = self._client.hgetall_dict(self.state_hash_key)
            else:
                raw_remote = self._client.hmget_dict(self.state_hash_key, sorted(scope))
        except Exception as exc:
            self._log("[REDIS] State sync read warning: %s" % exc)
            return dict(local_items)

        remote_items: Dict[str, dict] = {}
        for sn, js in raw_remote.items():
            try:
                rec = json.loads(js)
                if isinstance(rec, dict):
                    remote_items[sn.strip().upper()] = rec
            except Exception:
                continue

        merged: Dict[str, dict] = dict(local_items) if scope is not None else {}
        to_push: Dict[str, str] = {}
        to_delete: List[str] = []
        all_sns = (set(local_items.keys()) | set(remote_items.keys())) if scope is None else scope
        for sn in all_sns:
            l_rec = local_items.get(sn)
            r_rec = remote_items.get(sn)
            m_rec = _merge_device_records(l_rec, r_rec)
            if m_rec:
                merged[sn] = m_rec
            else:
                merged.pop(sn, None)
                if isinstance(r_rec, dict) and (r_rec.get("status") or "").strip().lower() == "other_account":
                    to_delete.append(sn)
            if m_rec and m_rec != r_rec:
                to_push[sn] = json.dumps(m_rec, ensure_ascii=False)

        if to_delete:
            try:
                self._client.hdel_fields(self.state_hash_key, to_delete)
            except Exception as exc:
                self._log("[REDIS] State sync purge warning: %s" % exc)
        if to_push:
            try:
                self._client.hmset_fields(self.state_hash_key, to_push)
            except Exception as exc:
                self._log("[REDIS] State sync push warning: %s" % exc)

        self._log(
            "[REDIS] State synced: remote=%d, local=%d, merged=%d (pushed=%d)"
            % (len(remote_items), len(local_items), len(merged), len(to_push))
        )
        return merged

    def try_claim_device(self, sn: str) -> bool:
        """Atomically claim an SN via SET NX EX, and verify remote state isn't already terminal."""
        if not self._active:
            return True
        norm_sn = (sn or "").strip().upper()
        if not norm_sn:
            return False
        lock_key = self._sn_lock_key(norm_sn)
        try:
            if not self._client.set_nx_ex(lock_key, self._worker_id, self.lock_ttl_sec):
                return False
            self._claimed_sns.add(norm_sn)
            # Double-check latest remote state in case another worker finished this SN seconds ago
            raw = self._client.execute("HGET", self.state_hash_key, norm_sn)
            if isinstance(raw, str) and raw.strip():
                rec = json.loads(raw)
                st = rec.get("status") or ""
                until_ts = float(rec.get("wait_until_ts") or 0)
                if st in ("redeemed", "invalid_cn", "invalid_sn", "no_offer") or (st == "wait_24h" and until_ts > time.time()):
                    self.release_device(norm_sn)
                    return False
            return True
        except Exception as exc:
            self._log("[REDIS] Claim warning SN=%s: %s (proceeding locally)" % (norm_sn, exc))
            return True

    def release_device(self, sn: str) -> None:
        if not self._active:
            return
        norm_sn = (sn or "").strip().upper()
        self._claimed_sns.discard(norm_sn)
        try:
            self._client.release_if_owner(self._sn_lock_key(norm_sn), self._worker_id)
        except Exception:
            pass

    def try_claim_account(self, email_addr: str) -> bool:
        """Atomically claim an ASUS account lock so two VMs do not concurrently login / fetch OTP."""
        if not self._active:
            return True
        norm = (email_addr or "").strip().lower()
        if not norm:
            return False
        if norm in self._claimed_accounts:
            return True
        lock_key = self._acc_lock_key(norm)
        try:
            if not self._client.set_nx_ex(lock_key, self._worker_id, self.lock_ttl_sec):
                return False
            self._claimed_accounts.add(norm)
            return True
        except Exception as exc:
            self._log("[REDIS] Account claim warning acc=%s: %s (proceeding locally)" % (norm, exc))
            return True

    def release_account(self, email_addr: str) -> None:
        if not self._active:
            return
        norm = (email_addr or "").strip().lower()
        self._claimed_accounts.discard(norm)
        try:
            self._client.release_if_owner(self._acc_lock_key(norm), self._worker_id)
        except Exception:
            pass

    def publish_device_outcome(self, sn: str, record: dict) -> None:
        if not self._active or not isinstance(record, dict):
            return
        if (record.get("status") or "").strip().lower() == "other_account":
            return
        norm_sn = (sn or "").strip().upper()
        if not norm_sn:
            return
        rec = dict(record)
        rec.setdefault("updated_ts", time.time())
        rec["worker_id"] = self._worker_id
        try:
            self._client.hset(self.state_hash_key, norm_sn, json.dumps(rec, ensure_ascii=False))
        except Exception as exc:
            self._log("[REDIS] Publish state warning SN=%s: %s" % (norm_sn, exc))

    def push_devices(self, devices: List[DeviceEntry]) -> int:
        """Push/merge DeviceEntry items into Redis <prefix>:devices hash so all VMs share one list."""
        if not self._active or not devices:
            return 0
        try:
            existing = self._client.hmget_dict(
                self.devices_hash_key, [(d.sn or "").strip().upper() for d in devices]
            )
        except Exception as exc:
            self._log("[REDIS] Read devices warning: %s" % exc)
            existing = {}

        to_push: Dict[str, str] = {}
        for d in devices:
            sn = (d.sn or "").strip().upper()
            if not sn:
                continue
            payload = json.dumps(
                {"sn": sn, "model": (d.model or "").strip().upper(), "cn": (d.cn or "").strip().upper()},
                ensure_ascii=False,
                separators=(",", ":"),
            )
            if existing.get(sn) != payload:
                to_push[sn] = payload
        if to_push:
            try:
                self._client.hmset_fields(self.devices_hash_key, to_push)
                self._log("[REDIS] Pushed/updated %d device(s) to %s" % (len(to_push), self.devices_hash_key))
            except Exception as exc:
                self._log("[REDIS] Push devices warning: %s" % exc)
                return 0
        return len(to_push)

    def pull_devices(self) -> List[DeviceEntry]:
        """Pull all shared devices from Redis <prefix>:devices hash."""
        if not self._active:
            return []
        try:
            raw = self._client.hgetall_dict(self.devices_hash_key)
        except Exception as exc:
            self._log("[REDIS] Pull devices warning: %s" % exc)
            return []
        out: List[DeviceEntry] = []
        for sn_k in sorted(raw.keys()):
            try:
                obj = json.loads(raw[sn_k])
                if not isinstance(obj, dict):
                    continue
                sn = (obj.get("sn") or sn_k).strip().upper()
                model = (obj.get("model") or "").strip().upper()
                cn = (obj.get("cn") or "").strip().upper()
                if sn and cn:
                    out.append(DeviceEntry(sn=sn, model=model, cn=cn))
            except Exception:
                continue
        return out

    def pull_all_state(self) -> Dict[str, dict]:
        """Pull all device state records from Redis <prefix>:state hash."""
        if not self._active:
            return {}
        try:
            raw = self._client.hgetall_dict(self.state_hash_key)
        except Exception as exc:
            self._log("[REDIS] Pull all state warning: %s" % exc)
            return {}
        out: Dict[str, dict] = {}
        for sn_k, js in raw.items():
            try:
                rec = json.loads(js)
                if isinstance(rec, dict):
                    out[sn_k.strip().upper()] = rec
            except Exception:
                continue
        return out

    def delete_device(self, sn: str) -> None:
        """Delete an SN from both <prefix>:devices and <prefix>:state hashes."""
        if not self._active:
            return
        norm_sn = (sn or "").strip().upper()
        if not norm_sn:
            return
        try:
            self._client.execute("HDEL", self.devices_hash_key, norm_sn)
            self._client.execute("HDEL", self.state_hash_key, norm_sn)
        except Exception as exc:
            self._log("[REDIS] Delete device warning SN=%s: %s" % (norm_sn, exc))

    def close(self) -> None:
        for sn in list(self._claimed_sns):
            self.release_device(sn)
        for acc in list(self._claimed_accounts):
            self.release_account(acc)
        self._active = False
        self._client.close()
