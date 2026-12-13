# -*- coding: utf-8 -*-
"""Pure domain business rules: device scheduling, account limits, email/password generation."""

import re
import secrets
import time

from app.domain.models import (
    DEFAULT_MAX_DEVICES,
    DEFAULT_WAIT_HOURS,
    PLACEHOLDER_ACCOUNT_PASSWORD,
    DeviceStatus,
)


def normalize_email(addr: str) -> str:
    return (addr or "").strip().lower()


def normalize_sn(sn: str) -> str:
    return (sn or "").strip().upper()


def resolve_model_sub(model: str, eligible_subs: dict = None, cached_sub: str = "") -> str:
    """Resolve model subscription tier ('pro' / 'plus' / '') with hyphen-SKU fallback."""
    subs = eligible_subs or {}
    key = (model or "").strip().upper()
    if key:
        if key in subs:
            return subs[key]
        base_key = key.split("-", 1)[0]
        if base_key and base_key in subs:
            return subs[base_key]
    return (cached_sub or "").strip().lower()


def apply_outcome_to_record(
    rec: dict,
    *,
    sn: str,
    model: str,
    cn: str,
    sub: str,
    events,
    link: str = "",
    wait_hours: float = DEFAULT_WAIT_HOURS,
    message: str = "",
    account: str = "",
    now: float = None,
) -> dict:
    """Pure state transition returning the updated device state dict."""
    ts = time.time() if now is None else float(now)
    now_str = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts))
    out = dict(rec or {})
    if model:
        out["model"] = model
    if cn:
        out["cn"] = cn
    if sub:
        out["sub"] = sub
    ev_set = set(events or [])
    clean_acc = normalize_email(account)
    if clean_acc and "@" in clean_acc and "OTHER_ACCOUNT" not in ev_set:
        out["account"] = clean_acc
    out["updated_at"] = now_str
    clean_msg = " ".join((message or "").split())[:220]

    if "REGISTERED_NEW" in ev_set:
        out["registered"] = True
        out.setdefault("registered_at_ts", ts)
        out.setdefault("registered_at", now_str)
    elif "REGISTERED_OK" in ev_set:
        out["registered"] = True

    if link or ("REDEEMED" in ev_set):
        out["registered"] = True
        out["status"] = DeviceStatus.REDEEMED
        if link:
            out["link"] = link
        out["message"] = clean_msg or ("redeemed: %s" % link if link else "already redeemed")
        out.setdefault("redeemed_at", now_str)
        out.pop("wait_until_ts", None)
        out.pop("wait_until", None)
    elif "WAIT_24H" in ev_set:
        out["registered"] = True
        out["status"] = DeviceStatus.WAIT_24H
        prev_until = float(out.get("wait_until_ts") or 0)
        if prev_until <= ts:
            until_ts = ts + float(wait_hours) * 3600.0
            out["wait_until_ts"] = until_ts
            out["wait_until"] = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(until_ts))
        out["message"] = clean_msg or ("wait 24h until %s" % out.get("wait_until", "-"))
    elif "INVALID_CN" in ev_set:
        out["registered"] = True
        out["status"] = DeviceStatus.INVALID_CN
        out["failed_cn"] = cn
        out["message"] = clean_msg or ("invalid CN: %s" % cn)
    elif "OTHER_ACCOUNT" in ev_set:
        out["registered"] = False
        out["status"] = DeviceStatus.OTHER_ACCOUNT
        if clean_acc and normalize_email(out.get("account") or "") == clean_acc:
            out.pop("account", None)
        out["message"] = clean_msg or "registered to another account"
    elif "NO_OFFER" in ev_set:
        out["status"] = DeviceStatus.NO_OFFER
        out["message"] = clean_msg or "no Google AI offer"
    elif "TRANSIENT_ERR" in ev_set:
        if out.get("status") not in (DeviceStatus.REDEEMED, DeviceStatus.WAIT_24H):
            out["status"] = DeviceStatus.RETRY_LATER
        if clean_msg:
            out["message"] = clean_msg
    elif out.get("registered") and not out.get("status"):
        out["status"] = DeviceStatus.REGISTERED

    return out


def evaluate_device_eligibility(
    rec: dict,
    cn: str,
    *,
    only_wait24: bool = False,
    only_retry: bool = False,
    force_retry: bool = False,
    now: float = None,
):
    """Pure eligibility rule returning (should_run: bool, reason: str)."""
    ts = time.time() if now is None else float(now)
    rec = rec or {}
    status = rec.get("status", "")

    if status == DeviceStatus.REDEEMED and (rec.get("link") or not force_retry):
        return False, "already redeemed (%s)" % (rec.get("link") or "saved")

    if only_wait24:
        if status != DeviceStatus.WAIT_24H:
            return False, "not in wait_24h queue (status=%s)" % (status or "new")
        until_ts = float(rec.get("wait_until_ts") or 0)
        if not force_retry and until_ts > ts:
            rem_h = (until_ts - ts) / 3600.0
            return False, "waiting 24h cooldown (%.1fh left, ready at %s)" % (
                rem_h, rec.get("wait_until", "-"))
        return True, ("wait_24h forced retry" if (force_retry and until_ts > ts) else "wait_24h ready")

    if only_retry:
        if status == DeviceStatus.RETRY_LATER:
            return True, DeviceStatus.RETRY_LATER
        if status == DeviceStatus.WAIT_24H:
            until_ts = float(rec.get("wait_until_ts") or 0)
            if until_ts <= ts:
                return True, "wait_24h ready"
            if force_retry:
                return True, "wait_24h forced retry"
            rem_h = (until_ts - ts) / 3600.0
            return False, "waiting 24h cooldown (%.1fh left, ready at %s)" % (
                rem_h, rec.get("wait_until", "-"))
        if status == DeviceStatus.REGISTERED or (rec.get("registered") and not status):
            return True, "registered; retrying claim"
        if status == DeviceStatus.INVALID_CN and cn and cn != rec.get("failed_cn"):
            return True, "CN updated; retrying"
        return False, "not in retry queue (status=%s)" % (status or "new")

    if force_retry:
        return True, "forced retry"

    if status == DeviceStatus.WAIT_24H:
        until_ts = float(rec.get("wait_until_ts") or 0)
        if until_ts > ts:
            rem_h = (until_ts - ts) / 3600.0
            return False, "waiting 24h cooldown (%.1fh left, ready at %s)" % (
                rem_h, rec.get("wait_until", "-"))
        return True, "24h cooldown finished; ready to claim"

    if status == DeviceStatus.OTHER_ACCOUNT:
        return False, "registered to another account"

    if status == DeviceStatus.INVALID_CN:
        if cn and cn == rec.get("failed_cn"):
            return False, "CN %s previously marked invalid" % cn
        return True, "CN updated; retrying"

    if status == DeviceStatus.NO_OFFER:
        return False, "no Google AI offer for this unit"

    return True, status or DeviceStatus.NEW


def short_status_message(rec: dict) -> str:
    """Build a concise one-line explanation for CSV export."""
    if not rec:
        return "not processed yet"
    st = rec.get("status") or (DeviceStatus.REGISTERED if rec.get("registered") else DeviceStatus.NEW)
    msg = " ".join(str(rec.get("message") or "").split())
    acc = normalize_email(rec.get("account") or "")
    acc_note = (" (acc: %s)" % acc) if acc else ""
    if st == DeviceStatus.REDEEMED:
        return rec.get("link") or msg or ("already redeemed" + acc_note)
    if st == DeviceStatus.WAIT_24H:
        until = rec.get("wait_until") or "-"
        return "wait 24h until %s%s" % (until, acc_note)
    if st == DeviceStatus.OTHER_ACCOUNT:
        return msg or "registered to another account"
    if st == DeviceStatus.NO_OFFER:
        return msg or "no Google AI offer"
    if st == DeviceStatus.INVALID_CN:
        return msg or ("invalid CN (%s)" % (rec.get("failed_cn") or "-"))
    if st == DeviceStatus.RETRY_LATER:
        return (msg or "transient/server error; retry later") + acc_note
    if st == DeviceStatus.REGISTERED:
        return (msg or "registered; ready to claim") + acc_note
    return msg or "not processed yet"


def build_status_report_rows(items_map: dict, devices=None, eligible_subs=None):
    """Build (SN, MODEL, type, status, short_message) rows ordered by devices list then remaining items."""
    rows = []
    seen = set()
    subs_map = eligible_subs or {}
    items_map = items_map or {}

    for dev in (devices or []):
        if isinstance(dev, (tuple, list)):
            sn, dev_model = dev[0], dev[1]
        else:
            sn, dev_model = dev.sn, dev.model
        key = normalize_sn(sn)
        if not key or key in seen:
            continue
        seen.add(key)
        rec = items_map.get(key, {})
        model = (dev_model or rec.get("model") or "").strip()
        sub_type = resolve_model_sub(model, subs_map, cached_sub=rec.get("sub") or "") or "unknown"
        status = rec.get("status") or (DeviceStatus.REGISTERED if rec.get("registered") else DeviceStatus.NEW)
        rows.append((key, model, sub_type, status, short_status_message(rec)))

    for key, rec in sorted(items_map.items()):
        if key in seen:
            continue
        seen.add(key)
        model = (rec.get("model") or "").strip()
        sub_type = resolve_model_sub(model, subs_map, cached_sub=rec.get("sub") or "") or "unknown"
        status = rec.get("status") or (DeviceStatus.REGISTERED if rec.get("registered") else DeviceStatus.NEW)
        rows.append((key, model, sub_type, status, short_status_message(rec)))

    return rows


def build_account_email(base_email: str = "", email_domain: str = "", prefix: str = "asus", index: int = 1) -> str:
    """Build next registration email on custom catch-all domain or Gmail +alias fallback."""
    clean_prefix = re.sub(r"[^a-z0-9._-]", "", (prefix or "asus").strip().lower()) or "asus"
    tag = "%s%02d" % (clean_prefix, int(index))
    dom = (email_domain or "").strip().lstrip("@").lower()
    if dom:
        return "%s@%s" % (tag, dom)
    local, _, domain = (base_email or "").strip().partition("@")
    if not local or not domain:
        raise ValueError("Invalid base Gmail address or email_domain: %r / %r" % (base_email, email_domain))
    local_root = local.split("+", 1)[0]
    return "%s+%s@%s" % (local_root, tag, domain.lower())


def build_timestamped_account_email(
    accounts_map: dict = None,
    *,
    base_email: str = "",
    email_domain: str = "",
    prefix: str = "asus",
    now: float = None,
) -> str:
    """Build a unique timestamped email (e.g. asus261206004653@domain.example) to avoid duplicates across machines."""
    clean_prefix = re.sub(r"[^a-z0-9]", "", (prefix or "asus").strip().lower()) or "asus"
    ts = time.time() if now is None else float(now)
    stamp = time.strftime("%y%m%d%H%M%S", time.localtime(ts))
    existing = {normalize_email(k) for k in (accounts_map or {})}
    dom = (email_domain or "").strip().lstrip("@").lower()
    if dom:
        cand = "%s%s@%s" % (clean_prefix, stamp, dom)
        suffix = 1
        while cand in existing:
            cand = "%s%s%02d@%s" % (clean_prefix, stamp, suffix, dom)
            suffix += 1
        return cand
    local, _, domain = (base_email or "").strip().partition("@")
    if not local or not domain:
        raise ValueError("Invalid base Gmail address or email_domain: %r / %r" % (base_email, email_domain))
    local_root = local.split("+", 1)[0].lower()
    dom_low = domain.lower()
    cand = "%s+%s%s@%s" % (local_root, clean_prefix, stamp, dom_low)
    suffix = 1
    while cand in existing:
        cand = "%s+%s%s%02d@%s" % (local_root, clean_prefix, stamp, suffix, dom_low)
        suffix += 1
    return cand


def next_email_index(accounts_map: dict, base_email: str = "", email_domain: str = "", prefix: str = "asus") -> int:
    clean_prefix = re.sub(r"[^a-z0-9._-]", "", (prefix or "asus").strip().lower()) or "asus"
    dom = (email_domain or "").strip().lstrip("@").lower()
    if dom:
        pat = re.compile(r"^%s(\d+)@%s$" % (re.escape(clean_prefix), re.escape(dom)))
    else:
        local, _, domain = (base_email or "").strip().partition("@")
        root = local.split("+", 1)[0].lower()
        pat = re.compile(r"^%s\+%s(\d+)@%s$" % (re.escape(root), re.escape(clean_prefix), re.escape(domain.lower())))
    used = [0]
    for norm in (accounts_map or {}):
        m = pat.match(normalize_email(norm))
        if m:
            used.append(int(m.group(1)))
    return max(used) + 1


def generate_password(length: int = 14) -> str:
    """Generate password meeting ASUS 8-25 char upper/lower/digit/symbol rule (only ASUS-safe symbols)."""
    upper = "ABCDEFGHJKLMNPQRSTUVWXYZ"
    lower = "abcdefghijkmnopqrstuvwxyz"
    digits = "23456789"
    syms = "!@#$%^?"
    chars = [
        secrets.choice(upper),
        secrets.choice(lower),
        secrets.choice(digits),
        secrets.choice(syms),
    ]
    pool = upper + lower + digits + syms
    while len(chars) < max(10, int(length)):
        chars.append(secrets.choice(pool))
    secrets.SystemRandom().shuffle(chars)
    return "".join(chars)


def count_account_devices(accounts_map: dict, email_addr: str, state_items: dict = None) -> int:
    norm = normalize_email(email_addr)
    if not norm:
        return 0
    devs = set((accounts_map or {}).get(norm, {}).get("devices") or [])
    if state_items:
        for sn, rec in state_items.items():
            if normalize_email(rec.get("account") or "") == norm:
                if rec.get("registered") or rec.get("status") in (
                    DeviceStatus.REDEEMED, DeviceStatus.WAIT_24H, DeviceStatus.REGISTERED, DeviceStatus.RETRY_LATER
                ):
                    devs.add(normalize_sn(sn))
    return len(devs)


def account_owns_device(accounts_map: dict, email_addr: str, sn: str, state_items: dict = None) -> bool:
    norm = normalize_email(email_addr)
    key = normalize_sn(sn)
    if not norm or not key:
        return False
    if key in ((accounts_map or {}).get(norm, {}).get("devices") or []):
        return True
    if state_items:
        srec = state_items.get(key, {})
        if srec.get("status") != DeviceStatus.OTHER_ACCOUNT:
            return normalize_email(srec.get("account") or "") == norm
    return False


def can_account_accept_device(
    accounts_map: dict,
    email_addr: str,
    sn: str,
    state_items: dict = None,
    max_devices: int = None,
    default_max_devices: int = DEFAULT_MAX_DEVICES,
) -> bool:
    norm = normalize_email(email_addr)
    if not norm:
        return True
    if account_owns_device(accounts_map, norm, sn, state_items=state_items):
        return True
    rec = (accounts_map or {}).get(norm, {})
    limit = int(max_devices if max_devices is not None else rec.get("max_devices") or default_max_devices)
    if limit <= 0:
        return True
    return count_account_devices(accounts_map, norm, state_items=state_items) < limit


def is_placeholder_password(password: str) -> bool:
    """Return True if password is empty or still set to the sample placeholder."""
    val = (password or "").strip()
    return (not val) or (val == PLACEHOLDER_ACCOUNT_PASSWORD)


def extract_email_from_login_info(info: dict) -> str:
    """Extract normalized account email from an ASUS LoginInfo response payload."""
    res_obj = info.get("Result") if isinstance(info, dict) else None
    if isinstance(res_obj, dict):
        login_info = res_obj.get("LoginInfo") or res_obj
        if isinstance(login_info, dict):
            for key in ("Email", "ASUSID", "Account"):
                val = normalize_email(str(login_info.get(key) or ""))
                if "@" in val:
                    return val
    return ""


def extract_cusid_from_login_info(info: dict) -> str:
    """Extract ASUS CusID/MemberId string from an odinapi LoginInfo response payload (case-insensitive, recursive)."""
    target_keys = ("cusid", "cus_id", "memberid", "member_id", "userid", "uid")

    def _walk(obj):
        if isinstance(obj, dict):
            lower_map = {str(k).lower(): v for k, v in obj.items()}
            for tk in target_keys:
                val = lower_map.get(tk)
                if val is not None and not isinstance(val, (dict, list)):
                    s = str(val).strip()
                    if s and s.lower() not in ("none", "null", "0"):
                        return s
            for v in obj.values():
                hit = _walk(v)
                if hit:
                    return hit
        elif isinstance(obj, list):
            for item in obj:
                hit = _walk(item)
                if hit:
                    return hit
        return ""

    return _walk(info)


def extract_cusid_from_jwt(token: str) -> str:
    """Best-effort extraction of CusID/MemberId from a JWT token payload if /Member/Token returns a JWT."""
    import base64
    import json

    raw = (token or "").strip()
    parts = raw.split(".")
    if len(parts) < 2:
        return ""
    seg = parts[1] + "=" * (-len(parts[1]) % 4)
    try:
        payload = json.loads(base64.urlsafe_b64decode(seg).decode("utf-8", errors="replace"))
    except Exception:
        return ""
    if not isinstance(payload, dict):
        return ""
    hit = extract_cusid_from_login_info(payload)
    if hit:
        return hit
    sub = str(payload.get("sub") or "").strip()
    if sub and "@" not in sub:
        return sub
    return ""


def extract_cusid_from_cookies(cookies) -> str:
    """Best-effort extraction of ASUS CusID (non-email, non-masked) from exported browser cookies."""
    import urllib.parse

    uuid_re = re.compile(r"\b([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})\b")
    priority_names = ("cusid", "cus_id", "asus_cusid", "memberid", "member_id")
    found = {}
    for c in cookies or []:
        if not isinstance(c, dict):
            continue
        dom = str(c.get("domain") or "").lower()
        if "asus.com" not in dom:
            continue
        name = str(c.get("name") or "").strip().lower()
        val = urllib.parse.unquote(str(c.get("value") or "").strip()).strip()
        if not val:
            continue
        if name in priority_names and name not in found and "@" not in val and "*" not in val:
            found[name] = val
        elif "cusid=" in val.lower() and "cusid" not in found:
            parsed = urllib.parse.parse_qs(val, keep_blank_values=False)
            for k, vs in parsed.items():
                if k.lower() in ("cusid", "cus_id") and vs and vs[0].strip():
                    cand = vs[0].strip()
                    if "@" not in cand and "*" not in cand:
                        found["cusid"] = cand
                        break
        elif "uuid_fallback" not in found and name not in ("aticket", "aticket2", "asp.net_sessionid"):
            m = uuid_re.search(val)
            if m:
                found["uuid_fallback"] = m.group(1).upper()
    for pname in priority_names:
        if found.get(pname):
            return found[pname]
    return found.get("uuid_fallback", "")
