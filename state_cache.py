# -*- coding: utf-8 -*-
"""Persistent per-device state cache for redeem_worker.py."""

import json
import os
import tempfile
import time

DEFAULT_WAIT_HOURS = 24.0


class DeviceStateCache:
    """Stores per-SN registration, 24h cooldown, and redemption status in JSON."""

    def __init__(self, path):
        self.path = path
        self.items = {}
        self.load()

    def load(self):
        self.items = {}
        if not os.path.exists(self.path):
            return
        try:
            with open(self.path, encoding="utf-8") as f:
                raw = json.load(f)
            if isinstance(raw, dict):
                self.items = raw.get("devices", raw) if "devices" in raw else raw
        except Exception:
            self.items = {}

    def save(self):
        parent = os.path.dirname(os.path.abspath(self.path))
        os.makedirs(parent, exist_ok=True)
        fd, tmp = tempfile.mkstemp(suffix=".json", dir=parent)
        os.close(fd)
        try:
            payload = {
                "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                "devices": self.items,
            }
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=False, indent=2)
            os.replace(tmp, self.path)
        except Exception:
            if os.path.exists(tmp):
                try:
                    os.remove(tmp)
                except Exception:
                    pass
            raise

    def get(self, sn):
        if not sn:
            return {}
        return dict(self.items.get(sn.strip().upper(), {}))

    def is_registered(self, sn):
        rec = self.get(sn)
        return bool(rec.get("registered"))

    def record_outcome(self, sn, model, cn, sub, events, link="", wait_hours=DEFAULT_WAIT_HOURS):
        if not sn:
            return
        key = sn.strip().upper()
        now = time.time()
        now_str = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now))
        rec = dict(self.items.get(key, {}))
        if model:
            rec["model"] = model
        if cn:
            rec["cn"] = cn
        if sub:
            rec["sub"] = sub
        rec["updated_at"] = now_str

        ev_set = set(events or [])
        if "REGISTERED_NEW" in ev_set:
            rec["registered"] = True
            rec.setdefault("registered_at_ts", now)
            rec.setdefault("registered_at", now_str)
        elif "REGISTERED_OK" in ev_set:
            rec["registered"] = True

        if link or ("REDEEMED" in ev_set):
            rec["registered"] = True
            rec["status"] = "redeemed"
            if link:
                rec["link"] = link
            rec.setdefault("redeemed_at", now_str)
            rec.pop("wait_until_ts", None)
            rec.pop("wait_until", None)
        elif "WAIT_24H" in ev_set:
            rec["registered"] = True
            rec["status"] = "wait_24h"
            # Keep existing deadline if already waiting and still in the future
            prev_until = float(rec.get("wait_until_ts") or 0)
            if prev_until <= now:
                until_ts = now + float(wait_hours) * 3600.0
                rec["wait_until_ts"] = until_ts
                rec["wait_until"] = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(until_ts))
        elif "INVALID_CN" in ev_set:
            rec["registered"] = True
            rec["status"] = "invalid_cn"
            rec["failed_cn"] = cn
        elif "OTHER_ACCOUNT" in ev_set:
            rec["registered"] = False
            rec["status"] = "other_account"
        elif "NO_OFFER" in ev_set:
            rec["status"] = "no_offer"
        elif "TRANSIENT_ERR" in ev_set:
            if rec.get("status") not in ("redeemed", "wait_24h"):
                rec["status"] = "retry_later"

        self.items[key] = rec
        self.save()
        return rec


def should_process_device(cache, sn, cn, only_wait24=False, only_retry=False, force_retry=False, now=None):
    """Return (should_run: bool, reason: str) for batch scheduling."""
    now = time.time() if now is None else float(now)
    rec = cache.get(sn)
    status = rec.get("status", "")

    if status == "redeemed" and not force_retry:
        return False, "already redeemed (%s)" % (rec.get("link") or "saved")

    if only_wait24:
        if status != "wait_24h":
            return False, "not in wait_24h queue (status=%s)" % (status or "new")
        until_ts = float(rec.get("wait_until_ts") or 0)
        if not force_retry and until_ts > now:
            rem_h = (until_ts - now) / 3600.0
            return False, "waiting 24h cooldown (%.1fh left, ready at %s)" % (
                rem_h, rec.get("wait_until", "-"))
        return True, "wait_24h ready"

    if only_retry:
        if status == "retry_later":
            return True, "retry_later"
        if status == "wait_24h":
            until_ts = float(rec.get("wait_until_ts") or 0)
            if until_ts <= now or force_retry:
                return True, "wait_24h ready"
        if status == "invalid_cn" and cn and cn != rec.get("failed_cn"):
            return True, "CN updated; retrying"
        return False, "not in retry queue (status=%s)" % (status or "new")

    if force_retry:
        return True, "forced retry"

    if status == "wait_24h":
        until_ts = float(rec.get("wait_until_ts") or 0)
        if until_ts > now:
            rem_h = (until_ts - now) / 3600.0
            return False, "waiting 24h cooldown (%.1fh left, ready at %s)" % (
                rem_h, rec.get("wait_until", "-"))
        return True, "24h cooldown finished; ready to claim"

    if status == "other_account":
        return False, "registered to another account"

    if status == "invalid_cn":
        if cn and cn == rec.get("failed_cn"):
            return False, "CN %s previously marked invalid" % cn
        return True, "CN updated; retrying"

    if status == "no_offer":
        return False, "no Google AI offer for this unit"

    return True, status or "new"


def format_state_summary(cache):
    now = time.time()
    lines = ["=== Device State Cache (%s) ===" % cache.path]
    if not cache.items:
        lines.append("  (empty)")
        return "\n".join(lines)

    counts = {}
    for sn, rec in sorted(cache.items.items()):
        st = rec.get("status") or ("registered" if rec.get("registered") else "unknown")
        counts[st] = counts.get(st, 0) + 1
        reg_tag = "reg=Y" if rec.get("registered") else "reg=N"
        extra = ""
        if st == "wait_24h":
            until_ts = float(rec.get("wait_until_ts") or 0)
            if until_ts > now:
                extra = " | %.1fh left (until %s)" % ((until_ts - now) / 3600.0, rec.get("wait_until", "-"))
            else:
                extra = " | READY NOW (since %s)" % rec.get("wait_until", "-")
        elif st == "redeemed":
            extra = " | %s" % (rec.get("link") or "(claimed)")
        elif st == "invalid_cn":
            extra = " | bad_cn=%s" % rec.get("failed_cn", "")
        lines.append("  %-16s %-10s %-5s %-13s %s%s" % (
            sn,
            rec.get("model", "-"),
            rec.get("sub", "-"),
            st,
            reg_tag,
            extra,
        ))
    summary = ", ".join("%s=%d" % (k, v) for k, v in sorted(counts.items()))
    lines.insert(1, "Totals: %s (all=%d)" % (summary, len(cache.items)))
    return "\n".join(lines)
