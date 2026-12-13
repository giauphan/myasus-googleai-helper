# -*- coding: utf-8 -*-
"""Extract KVBox table, AES secrets, and RSA public keys from local MyASUS AsusAPI.dll into config/kv_extract.json.

Usage:
    python .\\extract_kv.py
    python .\\extract_kv.py --dll "C:\\Program Files\\WindowsApps\\...\\ModuleDll\\Preload\\AsusAPI.dll"
"""

import argparse
import base64
import json
import os
import pathlib
import re
import subprocess
import sys
from typing import Dict, List, Optional, Tuple


_B64_RE = re.compile(r"^[A-Za-z0-9+/]{40,}={0,2}$")
_UTF16_ASCII_RE = re.compile(rb"(?:[\x20-\x7e]\x00){8,}")


def _extract_utf16_strings(data: bytes) -> List[Tuple[int, str]]:
    return [(m.start(), m.group(0).decode("utf-16le")) for m in _UTF16_ASCII_RE.finditer(data)]


def _try_kv_decrypt(kv_key: str, app_name: str, secret_b64: str) -> Optional[Tuple[str, str]]:
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

    h = sum(ord(c) for c in app_name) % 8
    s = kv_key[h]
    pos = h
    for i in range(14, 0, -1):
        pos += i
        s += kv_key[pos]
    s += kv_key[pos + 1]

    raw = s.encode("utf-8")
    if len(raw) < 16:
        return None
    iv = bytearray(raw[:16])
    key = bytes(iv[(31 - j) % 16] for j in range(32))
    try:
        ct = base64.b64decode(secret_b64, validate=True)
    except Exception:
        return None
    if not ct or len(ct) % 16 != 0:
        return None
    dec = Cipher(algorithms.AES(key), modes.CBC(bytes(iv))).decryptor()
    pt = dec.update(ct) + dec.finalize()
    pad = pt[-1]
    if pad < 1 or pad > 16 or pt[-pad:] != bytes([pad]) * pad:
        return None
    try:
        obj = json.loads(pt[:-pad].decode("utf-8"))
    except Exception:
        return None
    if isinstance(obj, dict) and obj.get("Id") and obj.get("Key"):
        return str(obj["Id"]), str(obj["Key"])
    return None


def find_asus_api_dll() -> str:
    """Locate ModuleDll\\Preload\\AsusAPI.dll from the installed Microsoft Store MyASUS package."""
    try:
        out = subprocess.check_output(
            [
                "powershell", "-NoProfile", "-Command",
                "$p = Get-AppxPackage -Name '*ASUSPCAssistant*' -ErrorAction SilentlyContinue | Select-Object -First 1; "
                "if ($p) { Write-Output $p.InstallLocation }",
            ],
            stderr=subprocess.DEVNULL,
            timeout=15,
        ).decode("utf-8", "ignore").strip()
        if out:
            cand = pathlib.Path(out) / "ModuleDll" / "Preload" / "AsusAPI.dll"
            if cand.is_file():
                return str(cand)
    except Exception:
        pass

    winapps = pathlib.Path(r"C:\Program Files\WindowsApps")
    if winapps.is_dir():
        for pkg in sorted(winapps.glob("B9ECED6F.ASUSPCAssistant_*"), reverse=True):
            cand = pkg / "ModuleDll" / "Preload" / "AsusAPI.dll"
            if cand.is_file():
                return str(cand)
    return ""


def _find_nearest_before(strs: List[Tuple[int, str]], anchor_off: int, pred, max_dist: int = 2048) -> str:
    best = ""
    best_dist = max_dist + 1
    for off, s in strs:
        if off < anchor_off and (anchor_off - off) < best_dist and pred(s):
            best = s
            best_dist = anchor_off - off
    return best


def _find_nearest_after(strs: List[Tuple[int, str]], anchor_off: int, pred, max_dist: int = 2048) -> str:
    best = ""
    best_dist = max_dist + 1
    for off, s in strs:
        if off > anchor_off and (off - anchor_off) < best_dist and pred(s):
            best = s
            best_dist = off - anchor_off
    return best


def extract_kv_from_dll(dll_path: str) -> Dict[str, str]:
    """Extract and validate kvbox_key, CommonValidate/CommonRedeem/MemberToken secrets and RSA keys."""
    data = pathlib.Path(dll_path).read_bytes()
    strs = _extract_utf16_strings(data)

    # Locate exact anchors in #US heap
    common_redeem_offs = [off for off, s in strs if s == "CommonRedeem"]
    common_validate_offs = [off for off, s in strs if s == "CommonValidate"]
    member_token_offs = [off for off, s in strs if s == "MemberToken"]

    # RSA keys sit directly after CommonRedeem (used for both CommonValidate & CommonRedeem)
    # and directly after MemberToken (use tight max_dist=96 so we never cross into GoProRedeem's key).
    def _pick_rsa(anchor_offs: List[int], max_dist: int = 96) -> str:
        for off in anchor_offs:
            rsa_xml = _find_nearest_after(strs, off, lambda s: s.startswith("<RSAKeyValue>") and len(s) >= 200, max_dist=max_dist)
            if rsa_xml:
                return rsa_xml
        return ""

    commonredeem_rsa = _pick_rsa(common_redeem_offs, max_dist=96)
    commonvalidate_rsa = commonredeem_rsa or _pick_rsa(common_validate_offs, max_dist=96)
    member_token_rsa = _pick_rsa(member_token_offs, max_dist=96)

    # AES secrets sit immediately before CommonRedeem / MemberToken in the endpoint block
    commonvalidate_secret = ""
    for off in common_redeem_offs + common_validate_offs:
        cand = _find_nearest_before(strs, off, lambda s: bool(_B64_RE.match(s)) and 64 <= len(s) <= 160, max_dist=1024)
        if cand:
            commonvalidate_secret = cand
            break

    member_token_secret = ""
    for off in member_token_offs:
        cand = _find_nearest_before(strs, off, lambda s: bool(_B64_RE.match(s)) and 64 <= len(s) <= 160, max_dist=1024)
        if cand:
            member_token_secret = cand
            break

    # Find the 128-char kvbox_key that decrypts BOTH commonvalidate_secret and member_token_secret
    kvbox_key = ""
    kv_cands = [s for _, s in strs if len(s) == 128 and "<RSAKeyValue>" not in s and "http" not in s]
    for cand_kv in kv_cands:
        ok_cv = bool(commonvalidate_secret and _try_kv_decrypt(cand_kv, "CommonValidate", commonvalidate_secret))
        ok_mt = bool(member_token_secret and _try_kv_decrypt(cand_kv, "MemberToken", member_token_secret))
        if ok_cv and ok_mt:
            kvbox_key = cand_kv
            break

    missing = [
        name for name, val in (
            ("kvbox_key", kvbox_key),
            ("commonvalidate_secret", commonvalidate_secret),
            ("commonvalidate_rsa", commonvalidate_rsa),
            ("member_token_secret", member_token_secret),
            ("member_token_rsa", member_token_rsa),
        )
        if not val
    ]
    if missing:
        raise RuntimeError(f"Failed to extract fields from {dll_path}: {', '.join(missing)}")

    # Also extract MyASUS SSO OAuth client credentials (for AOCCOauthGetUserDataV1 -> CusId UUID)
    sso_client_id = ""
    sso_client_secret = ""
    sso_redirect_uri = ""
    for i, (off, s) in enumerate(strs):
        if s.endswith(".myasus") and i + 2 < len(strs):
            cand_sec = strs[i + 1][1]
            cand_redir = strs[i + 2][1]
            if len(cand_sec) >= 16 and cand_redir.startswith("https://"):
                sso_client_id = s
                sso_client_secret = cand_sec
                sso_redirect_uri = cand_redir
                break

    out = {
        "kvbox_key": kvbox_key,
        "commonvalidate_secret": commonvalidate_secret,
        "commonvalidate_rsa": commonvalidate_rsa,
        "commonredeem_rsa": commonredeem_rsa,
        "member_token_secret": member_token_secret,
        "member_token_rsa": member_token_rsa,
    }
    if sso_client_id and sso_client_secret:
        out["sso_client_id"] = sso_client_id
        out["sso_client_secret"] = sso_client_secret
        out["sso_redirect_uri"] = sso_redirect_uri or "https://127.0.0.1/"
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Extract MyASUS KVBox & RSA keys into config/kv_extract.json")
    ap.add_argument("--dll", default="", help="Path to AsusAPI.dll (auto-detected from WindowsApps if omitted)")
    ap.add_argument(
        "--out",
        default=os.path.join(os.path.dirname(os.path.abspath(__file__)), "config", "kv_extract.json"),
        help="Output path (default: config/kv_extract.json, gitignored)",
    )
    a = ap.parse_args(argv)

    dll_path = (a.dll or "").strip() or find_asus_api_dll()
    if not dll_path or not os.path.isfile(dll_path):
        print("[ERR] Khong tim thay AsusAPI.dll trong WindowsApps (hay cai MyASUS tu Microsoft Store hoac truyen --dll).", flush=True)
        return 1

    kv = extract_kv_from_dll(dll_path)
    out_path = pathlib.Path(a.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(kv, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"[OK] Extracted KVBox + RSA keys from {dll_path} -> {out_path}", flush=True)
    print("     Fields: " + ", ".join(sorted(kv.keys())), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main() or 0)
