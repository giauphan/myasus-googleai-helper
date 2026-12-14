# -*- coding: utf-8 -*-
"""Zero-dependency local HTTP dashboard server for managing MyASUS devices, offers, accounts, and jobs."""

import argparse
from collections import Counter, deque
import csv
import io
import json
import os
import re
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Dict, List, Optional, Tuple
import webbrowser

from app.application.api_redeem_usecase import _extract_jwt_exp
from app.domain.models import DEFAULT_MAX_DEVICES, DeviceEntry
from app.domain.policies import (
    count_account_devices,
    normalize_email,
    normalize_sn,
    resolve_model_sub,
)
from app.infrastructure.storage import (
    JsonAccountStore,
    JsonDeviceStateStore,
    JsonSessionCacheStore,
    load_devices,
    load_dotenv,
    load_eligible_subs,
    load_otp_config,
    resolve_config_path,
)
from app.presentation.cli_bootstrap import build_redis_coordinator_from_args
from app.presentation.dashboard_ui import DASHBOARD_HTML

_MODEL_CODE_RE = re.compile(
    r"\b([A-Z]{1,3}\d{3,4}[A-Z]{1,4}\d?)(?:-[A-Z0-9._]+)?\b"
)


def extract_clean_model_code(raw_model: str) -> str:
    """Extract ASUS short model code (e.g. G815LR, CX3402CBA, M5506UA) from a marketing name."""
    s = (raw_model or "").strip().upper()
    if not s:
        return ""
    if re.fullmatch(r"[A-Z0-9]{4,12}", s):
        return s
    matches = _MODEL_CODE_RE.findall(s)
    for m in reversed(matches):
        if any(ch.isalpha() for ch in m) and any(ch.isdigit() for ch in m):
            return m
    return s.split()[0]


def parse_devices_csv_text(csv_text: str) -> Tuple[List[DeviceEntry], int]:
    """Parse pasted sn,model,cn lines. Skips rows missing a Check Number (CN). Returns (entries, skipped_no_cn)."""
    entries: List[DeviceEntry] = []
    skipped_no_cn = 0
    seen = set()
    reader = csv.reader(io.StringIO(csv_text or ""))
    for row in reader:
        if not row or not any(c.strip() for c in row):
            continue
        sn_raw = row[0].strip()
        if not sn_raw or sn_raw.startswith("#") or sn_raw.startswith("-") or sn_raw.lower() == "sn":
            continue
        sn = normalize_sn(sn_raw)
        if not sn or len(sn) < 8 or sn in seen:
            continue
        model_raw = row[1].strip() if len(row) > 1 else ""
        cn = (row[2].strip() if len(row) > 2 else "").upper()
        if not cn:
            skipped_no_cn += 1
            continue
        seen.add(sn)
        entries.append(DeviceEntry(sn=sn, model=extract_clean_model_code(model_raw), cn=cn))
    return entries, skipped_no_cn


class _JobManager:
    def __init__(self, base_dir: str):
        self.base_dir = base_dir
        self._lock = threading.Lock()
        self._proc: Optional[subprocess.Popen] = None
        self._cmd: str = ""
        self._exit_code: Optional[int] = None
        self._lines: deque = deque(maxlen=600)

    def start(self, argv: List[str]) -> Tuple[bool, str]:
        with self._lock:
            if self._proc is not None and self._proc.poll() is None:
                return False, "Dang co 1 job khac dang chay (hay dung job truoc)."
            self._lines.clear()
            self._exit_code = None
            full_cmd = [sys.executable, "-u"] + argv
            self._cmd = " ".join(argv)
            env = dict(os.environ)
            env["PYTHONIOENCODING"] = "utf-8"
            try:
                self._proc = subprocess.Popen(
                    full_cmd,
                    cwd=self.base_dir,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    env=env,
                )
            except Exception as exc:
                return False, str(exc)
            t = threading.Thread(target=self._reader_loop, args=(self._proc,), daemon=True)
            t.start()
            return True, "started"

    def _reader_loop(self, proc: subprocess.Popen) -> None:
        try:
            assert proc.stdout is not None
            for line in proc.stdout:
                with self._lock:
                    self._lines.append(line.rstrip("\r\n"))
        except Exception as exc:
            with self._lock:
                self._lines.append(f"[DASHBOARD] Log reader error: {exc}")
        finally:
            rc = proc.wait()
            with self._lock:
                self._exit_code = rc

    def stop(self) -> str:
        with self._lock:
            if self._proc is None or self._proc.poll() is not None:
                return "Khong co job nao dang chay."
            try:
                self._proc.terminate()
                self._lines.append("[DASHBOARD] Da gui tin hieu dung job.")
                return "Da gui lenh dung job."
            except Exception as exc:
                return f"Loi dung job: {exc}"

    def status(self) -> dict:
        with self._lock:
            running = self._proc is not None and self._proc.poll() is None
            return {
                "running": running,
                "pid": self._proc.pid if (self._proc is not None and running) else None,
                "cmd": self._cmd,
                "exit_code": None if running else self._exit_code,
                "lines": list(self._lines),
            }


class DashboardBackend:
    def __init__(self, base_dir: str):
        self.base_dir = base_dir
        load_dotenv(os.path.join(base_dir, "config", ".env"))
        load_dotenv(os.path.join(base_dir, ".env"))
        self.devices_path = os.path.join(base_dir, "devices.txt")
        self.state_path = os.path.join(base_dir, "device_state.json")
        self.accounts_path = resolve_config_path(base_dir, "accounts.json")
        self.gmail_cfg_path = resolve_config_path(base_dir, "accounts_config.json")
        self.session_cache_path = os.path.join(base_dir, "config", "session_cache.json")
        self.eligible_subs = load_eligible_subs(
            resolve_config_path(base_dir, "eligible_models.json"),
            fallback_path=os.path.join(os.path.dirname(base_dir), "eligible_models.json"),
        )
        self.jobs = _JobManager(base_dir)
        self._lock = threading.Lock()

    def _connect_redis(self):
        otp_cfg = load_otp_config(self.gmail_cfg_path)
        dummy_args = argparse.Namespace(redis_url="", redis_prefix="", worker_id="", no_redis=False)
        coord = build_redis_coordinator_from_args(dummy_args, otp_cfg.redis, force_enable=False, logger=None)
        if coord is not None and coord.connect():
            return coord
        return None

    def get_overview(self) -> dict:
        with self._lock:
            local_devs = load_devices(self.devices_path) if os.path.exists(self.devices_path) else []
            state_store = JsonDeviceStateStore(self.state_path)
            dev_map: Dict[str, DeviceEntry] = {normalize_sn(d.sn): d for d in local_devs}
            state_map: Dict[str, dict] = {normalize_sn(k): dict(v) for k, v in state_store.items.items()}

            redis_ok = False
            coord = self._connect_redis()
            if coord is not None:
                try:
                    redis_ok = True
                    for d in coord.pull_devices():
                        dev_map[normalize_sn(d.sn)] = d
                    remote_state = coord.pull_all_state()
                    for sn, rec in remote_state.items():
                        state_map[normalize_sn(sn)] = rec
                finally:
                    coord.close()

            all_sns = sorted(set(dev_map.keys()) | set(state_map.keys()))
            counts = Counter()
            offer_tiers = Counter()
            offer_used_counts = Counter()
            offers = []
            devices = []

            for sn in all_sns:
                d = dev_map.get(sn)
                r = state_map.get(sn) or {}
                model = (r.get("model") or (d.model if d else "") or "-").strip().upper()
                cn = ((d.cn if d else "") or r.get("cn") or "").strip().upper()
                status = (r.get("status") or ("redeemed" if r.get("link") else "unprocessed")).strip().lower()
                tier = resolve_model_sub(model, self.eligible_subs, cached_sub=r.get("sub") or "") or "ineligible"
                link = str(r.get("link") or "").strip()
                acc = normalize_email(r.get("account") or "")
                msg = str(r.get("message") or "").strip()
                ts = str(r.get("redeemed_at") or r.get("updated_at") or "").strip()

                counts[status] += 1
                devices.append({
                    "sn": sn,
                    "model": model,
                    "cn": cn,
                    "tier": tier,
                    "status": status,
                    "account": acc,
                    "link": link,
                    "message": msg,
                    "updated_at": ts,
                })
                if status == "redeemed" or link:
                    eff_sub = (r.get("sub") or tier or "plus").lower()
                    is_used = bool(r.get("offer_used"))
                    used_at = str(r.get("offer_used_at") or "").strip()
                    offer_tiers[eff_sub] += 1
                    offer_used_counts["used" if is_used else "unused"] += 1
                    offers.append({
                        "time": ts,
                        "sn": sn,
                        "model": model,
                        "sub": eff_sub,
                        "link": link,
                        "account": acc,
                        "used": is_used,
                        "used_at": used_at,
                    })

            offers.sort(key=lambda x: (x["time"], x["sn"]), reverse=True)

            acc_store = JsonAccountStore(self.accounts_path, default_max_devices=DEFAULT_MAX_DEVICES)
            acc_store.sync_from_state_items(state_map)
            scache = JsonSessionCacheStore(self.session_cache_path)
            now_ts = time.time()

            sessions_out = []
            for em, srec in sorted(scache.sessions.items()):
                tok = str(srec.get("token") or "")
                exp = float(srec.get("token_exp") or _extract_jwt_exp(tok) or 0.0)
                jwt_valid = bool(tok and srec.get("cusid") and exp > now_ts + 60.0)
                rem_min = max(0, int((exp - now_ts) / 60.0)) if jwt_valid else 0
                sessions_out.append({
                    "email": em,
                    "cusid": str(srec.get("cusid") or ""),
                    "jwt_valid": jwt_valid,
                    "rem_min": rem_min,
                    "updated_at": str(srec.get("updated_at") or ""),
                })

            accounts_out = []
            zero_active = 0
            with_devs = 0
            for em, rec in sorted(acc_store.accounts.items()):
                st_a = str((rec or {}).get("status") or "active").lower()
                dcnt = count_account_devices(acc_store.accounts, em, state_items=state_map)
                if st_a == "active" and dcnt == 0:
                    zero_active += 1
                if dcnt > 0:
                    with_devs += 1
                accounts_out.append({
                    "email": em,
                    "status": st_a,
                    "device_count": dcnt,
                    "cached": em in scache.sessions,
                })

            return {
                "redis_connected": redis_ok,
                "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                "total_devices": len(all_sns),
                "counts": dict(counts),
                "offer_tiers": dict(offer_tiers),
                "offer_used_counts": dict(offer_used_counts),
                "offers": offers,
                "devices": devices,
                "sessions": sessions_out,
                "accounts": accounts_out,
                "accounts_summary": {
                    "total": len(acc_store.accounts),
                    "zero_product_active": zero_active,
                    "with_devices": with_devs,
                },
            }

    def export_offers_csv(self) -> str:
        ov = self.get_overview()
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(["time", "sn", "model", "sub", "used", "used_at", "link", "account"])
        for o in ov["offers"]:
            w.writerow([o["time"], o["sn"], o["model"], o["sub"], "yes" if o.get("used") else "no", o.get("used_at") or "", o["link"], o["account"]])
        return buf.getvalue()

    def mark_offer_used(self, sn: str, used: bool) -> dict:
        norm_sn = normalize_sn(sn)
        if not norm_sn:
            return {"ok": False, "error": "SN khong duoc rong"}
        with self._lock:
            st = JsonDeviceStateStore(self.state_path)
            coord = self._connect_redis()
            rec = dict(st.get(norm_sn) or {})
            if coord is not None:
                try:
                    remote_all = coord.pull_all_state()
                    if norm_sn in remote_all:
                        rec = dict(remote_all[norm_sn])
                except Exception:
                    pass
            if not rec:
                if coord is not None:
                    coord.close()
                return {"ok": False, "error": f"Khong tim thay SN {norm_sn}"}
            now_str = time.strftime("%Y-%m-%d %H:%M:%S")
            rec["offer_used"] = bool(used)
            if used:
                rec["offer_used_at"] = now_str
            else:
                rec.pop("offer_used_at", None)
            rec["updated_at"] = now_str
            rec["updated_ts"] = time.time()
            st.items[norm_sn] = rec
            st.save()
            if coord is not None:
                try:
                    coord.publish_device_outcome(norm_sn, rec)
                finally:
                    coord.close()
            return {"ok": True, "sn": norm_sn, "used": bool(used), "used_at": rec.get("offer_used_at", "")}

    def add_devices(self, csv_text: str) -> dict:
        parsed, skipped_no_cn = parse_devices_csv_text(csv_text)
        with self._lock:
            existing = {normalize_sn(d.sn): d for d in (load_devices(self.devices_path) if os.path.exists(self.devices_path) else [])}
            to_add = [d for d in parsed if d.sn not in existing]
            dups = len(parsed) - len(to_add)

            if to_add:
                needs_nl = False
                if os.path.exists(self.devices_path):
                    with open(self.devices_path, "rb") as f:
                        data = f.read()
                    needs_nl = len(data) > 0 and not data.endswith(b"\n")
                with open(self.devices_path, "a", encoding="utf-8", newline="\n") as f:
                    if needs_nl:
                        f.write("\n")
                    for d in to_add:
                        f.write(f"{d.sn},{d.model},{d.cn}\n")

            pushed = 0
            coord = self._connect_redis()
            if coord is not None:
                try:
                    if to_add:
                        pushed = coord.push_devices(to_add)
                finally:
                    coord.close()

            tiers = Counter(resolve_model_sub(d.model, self.eligible_subs) or "ineligible" for d in to_add)
            return {
                "ok": True,
                "added": len(to_add),
                "duplicates": dups,
                "skipped_no_cn": skipped_no_cn,
                "pushed_redis": pushed,
                "tiers": dict(tiers),
            }

    def update_cn(self, sn: str, model: str, new_cn: str) -> dict:
        norm_sn = normalize_sn(sn)
        norm_cn = (new_cn or "").strip().upper()
        norm_model = extract_clean_model_code(model)
        if not norm_sn or not norm_cn:
            return {"ok": False, "error": "SN va CN khong duoc rong"}
        with self._lock:
            # Update devices.txt
            if os.path.exists(self.devices_path):
                with open(self.devices_path, encoding="utf-8-sig") as f:
                    lines = f.readlines()
                replaced = False
                new_lines = []
                for line in lines:
                    if norm_sn in line.upper() and "," in line:
                        parts = [p.strip() for p in line.strip().split(",")]
                        if parts and normalize_sn(parts[0]) == norm_sn:
                            eff_m = norm_model or (parts[1] if len(parts) > 1 else "")
                            new_lines.append(f"{norm_sn},{eff_m},{norm_cn}\n")
                            replaced = True
                            continue
                    new_lines.append(line)
                if not replaced:
                    new_lines.append(f"{norm_sn},{norm_model},{norm_cn}\n")
                with open(self.devices_path, "w", encoding="utf-8", newline="\n") as f:
                    f.writelines(new_lines)

            st = JsonDeviceStateStore(self.state_path)
            rec = dict(st.get(norm_sn) or {})
            old_cn = str(rec.get("cn") or "")
            if norm_model:
                rec["model"] = norm_model
            rec["cn"] = norm_cn
            rec["status"] = "retry_later"
            if old_cn and old_cn != norm_cn:
                rec["failed_cn"] = old_cn
            rec["message"] = f"CN updated to {norm_cn} via dashboard"
            rec["updated_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
            rec["updated_ts"] = time.time()
            st.items[norm_sn] = rec
            st.save()

            coord = self._connect_redis()
            if coord is not None:
                try:
                    coord.push_devices([DeviceEntry(sn=norm_sn, model=rec.get("model") or norm_model, cn=norm_cn)])
                    coord.publish_device_outcome(norm_sn, rec)
                finally:
                    coord.close()
            return {"ok": True, "sn": norm_sn, "cn": norm_cn, "status": "retry_later"}

    def update_sn(self, old_sn: str, new_sn: str, model: str, cn: str) -> dict:
        src_sn = normalize_sn(old_sn)
        dst_sn = normalize_sn(new_sn)
        norm_model = extract_clean_model_code(model)
        norm_cn = (cn or "").strip().upper()
        if not src_sn or not dst_sn or len(dst_sn) < 8:
            return {"ok": False, "error": "SN moi khong hop le"}
        if src_sn == dst_sn:
            return {"ok": False, "error": "SN moi trung SN cu"}
        with self._lock:
            if os.path.exists(self.devices_path):
                with open(self.devices_path, encoding="utf-8-sig") as f:
                    lines = f.readlines()
                has_dst = any(
                    "," in ln and normalize_sn(ln.strip().split(",")[0]) == dst_sn
                    for ln in lines
                )
                new_lines = []
                replaced = False
                for line in lines:
                    if "," in line:
                        parts = [p.strip() for p in line.strip().split(",")]
                        row_sn = normalize_sn(parts[0]) if parts else ""
                        if row_sn == src_sn:
                            if not has_dst:
                                eff_m = norm_model or (parts[1] if len(parts) > 1 else "")
                                eff_c = norm_cn or (parts[2] if len(parts) > 2 else "")
                                new_lines.append(f"{dst_sn},{eff_m},{eff_c}\n")
                                replaced = True
                            continue
                    new_lines.append(line)
                if not replaced and not has_dst:
                    new_lines.append(f"{dst_sn},{norm_model},{norm_cn}\n")
                with open(self.devices_path, "w", encoding="utf-8", newline="\n") as f:
                    f.writelines(new_lines)

            st = JsonDeviceStateStore(self.state_path)
            old_rec = dict(st.items.pop(src_sn, {}) or {})
            existing_dst = dict(st.items.get(dst_sn) or {})
            if (existing_dst.get("status") or "").lower() == "redeemed":
                new_rec = existing_dst
            else:
                new_rec = dict(existing_dst or old_rec)
                new_rec["model"] = norm_model or new_rec.get("model") or old_rec.get("model") or ""
                new_rec["cn"] = norm_cn or new_rec.get("cn") or old_rec.get("cn") or ""
                new_rec["status"] = "retry_later"
                new_rec["message"] = f"SN updated from {src_sn} to {dst_sn} via dashboard"
                new_rec["updated_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
                new_rec["updated_ts"] = time.time()
                st.items[dst_sn] = new_rec
            st.save()

            coord = self._connect_redis()
            if coord is not None:
                try:
                    coord.delete_device(src_sn)
                    if new_rec.get("cn"):
                        coord.push_devices([DeviceEntry(sn=dst_sn, model=new_rec.get("model") or norm_model, cn=new_rec["cn"])])
                    coord.publish_device_outcome(dst_sn, new_rec)
                finally:
                    coord.close()
            return {"ok": True, "old_sn": src_sn, "new_sn": dst_sn, "status": new_rec.get("status", "retry_later")}

    def delete_device(self, sn: str) -> dict:
        norm_sn = normalize_sn(sn)
        if not norm_sn:
            return {"ok": False, "error": "SN khong duoc rong"}
        with self._lock:
            if os.path.exists(self.devices_path):
                with open(self.devices_path, encoding="utf-8-sig") as f:
                    lines = f.readlines()
                kept = []
                for line in lines:
                    if norm_sn in line.upper() and "," in line:
                        parts = [p.strip() for p in line.strip().split(",")]
                        if parts and normalize_sn(parts[0]) == norm_sn:
                            continue
                    kept.append(line)
                with open(self.devices_path, "w", encoding="utf-8", newline="\n") as f:
                    f.writelines(kept)

            st = JsonDeviceStateStore(self.state_path)
            if norm_sn in st.items:
                del st.items[norm_sn]
                st.save()

            coord = self._connect_redis()
            if coord is not None:
                try:
                    coord.delete_device(norm_sn)
                finally:
                    coord.close()
            return {"ok": True, "sn": norm_sn}

    def invalidate_session(self, email_addr: str) -> dict:
        with self._lock:
            scache = JsonSessionCacheStore(self.session_cache_path)
            scache.invalidate(email_addr)
            return {"ok": True, "email": normalize_email(email_addr)}

    def start_job(self, body: dict) -> dict:
        mode = str(body.get("mode") or "batch").strip().lower()
        country = re.sub(r"[^A-Za-z,]", "", str(body.get("proxy_country") or "")).upper()
        pool = re.sub(r"[^A-Za-z0-9_-]", "", str(body.get("proxy_pool") or ""))
        acc_pool = max(1, min(50, int(body.get("account_pool_size") or 10)))

        if mode == "single":
            sn = normalize_sn(body.get("sn") or "")
            model = extract_clean_model_code(body.get("model") or "")
            cn = re.sub(r"[^A-Za-z0-9]", "", str(body.get("cn") or "")).upper()
            if not sn or not model or not cn:
                return {"ok": False, "error": "Can nhap du SN, Model, CN"}
            argv = ["test_single_redeem.py", "--sn", sn, "--model", model, "--cn", cn]
            if body.get("probe_only"):
                argv.append("--probe-only")
        else:
            delay = max(0.0, min(60.0, float(body.get("device_delay") or 5.0)))
            argv = ["redeem_api.py", "--device-delay", str(delay)]
            if body.get("redis_only", True):
                argv.append("--redis-only")
            if body.get("only_retry"):
                argv.append("--only-retry")
            if body.get("probe_only"):
                argv.append("--probe-only")

        if body.get("tw", True):
            argv.append("--tw")
        if body.get("headless"):
            argv.append("--headless")
        argv += ["--proxy-guard", "--account-pool-size", str(acc_pool)]
        if pool:
            argv += ["--proxy-pool", pool]
        if country:
            argv += ["--proxy-country", country]

        ok, msg = self.jobs.start(argv)
        return {"ok": ok, "error": "" if ok else msg}


def _make_handler(backend: DashboardBackend):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            return

        def _send_json(self, obj: dict, status: int = 200) -> None:
            raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _read_json(self) -> dict:
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(min(length, 2 * 1024 * 1024)) if length > 0 else b"{}"
            try:
                val = json.loads(raw.decode("utf-8"))
                return val if isinstance(val, dict) else {}
            except Exception:
                return {}

        def do_GET(self):
            path = (self.path or "/").split("?", 1)[0]
            if path == "/" or path == "/index.html":
                raw = DASHBOARD_HTML.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
                return
            if path == "/api/overview":
                self._send_json(backend.get_overview())
                return
            if path == "/api/offers/export.csv":
                csv_data = backend.export_offers_csv().encode("utf-8-sig")
                self.send_response(200)
                self.send_header("Content-Type", "text/csv; charset=utf-8")
                self.send_header("Content-Disposition", 'attachment; filename="myasus_offers.csv"')
                self.send_header("Content-Length", str(len(csv_data)))
                self.end_headers()
                self.wfile.write(csv_data)
                return
            if path == "/api/job/status":
                self._send_json(backend.jobs.status())
                return
            self._send_json({"ok": False, "error": "not_found"}, status=404)

        def do_POST(self):
            path = (self.path or "/").split("?", 1)[0]
            body = self._read_json()
            if path == "/api/devices/add":
                self._send_json(backend.add_devices(str(body.get("csv") or "")))
                return
            if path == "/api/devices/update-cn":
                self._send_json(backend.update_cn(str(body.get("sn") or ""), str(body.get("model") or ""), str(body.get("cn") or "")))
                return
            if path == "/api/devices/update-sn":
                self._send_json(backend.update_sn(
                    str(body.get("old_sn") or ""),
                    str(body.get("new_sn") or ""),
                    str(body.get("model") or ""),
                    str(body.get("cn") or ""),
                ))
                return
            if path == "/api/devices/delete":
                self._send_json(backend.delete_device(str(body.get("sn") or "")))
                return
            if path == "/api/offers/mark-used":
                self._send_json(backend.mark_offer_used(str(body.get("sn") or ""), bool(body.get("used", True))))
                return
            if path == "/api/sessions/invalidate":
                self._send_json(backend.invalidate_session(str(body.get("email") or "")))
                return
            if path == "/api/job/start":
                self._send_json(backend.start_job(body))
                return
            if path == "/api/job/stop":
                self._send_json({"ok": True, "message": backend.jobs.stop()})
                return
            self._send_json({"ok": False, "error": "not_found"}, status=404)

    return Handler


def _bind_server_with_fallback(host: str, preferred_port: int, handler_cls) -> Tuple[ThreadingHTTPServer, int]:
    candidates = [int(preferred_port)]
    for p in (18787, 18888, 28787, 0):
        if p not in candidates:
            candidates.append(p)
    last_exc: Optional[Exception] = None
    for idx, port in enumerate(candidates):
        try:
            srv = ThreadingHTTPServer((host, port), handler_cls)
            actual_port = int(srv.server_address[1])
            if idx > 0:
                print(
                    f"[DASHBOARD] Cong {preferred_port} bi Windows giu cho / dang ban -> tu chuyen sang cong {actual_port}.",
                    flush=True,
                )
            return srv, actual_port
        except OSError as exc:
            last_exc = exc
            continue
    assert last_exc is not None
    raise last_exc


def run_dashboard_cli(base_dir: str, argv=None) -> int:
    ap = argparse.ArgumentParser(description="Local web dashboard for MyASUS Google AI Helper")
    ap.add_argument("--host", default="127.0.0.1", help="Bind host (default: 127.0.0.1)")
    ap.add_argument("--port", type=int, default=18787, help="Bind port (default: 18787; auto-fallback neu bi chan)")
    ap.add_argument("--no-open", action="store_true", help="Khong tu dong mo trinh duyet")
    a = ap.parse_args(argv)

    backend = DashboardBackend(base_dir)
    server, actual_port = _bind_server_with_fallback(a.host, int(a.port), _make_handler(backend))
    url = f"http://{a.host}:{actual_port}"
    print(f"[DASHBOARD] Dang chay tai {url} (nhan Ctrl+C de dung)", flush=True)
    if not a.no_open:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n[DASHBOARD] Dang tat server...", flush=True)
    finally:
        backend.jobs.stop()
        server.server_close()
    return 0
