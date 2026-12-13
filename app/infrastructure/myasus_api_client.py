# -*- coding: utf-8 -*-
"""Direct MyASUS Redemption API adapter (X-AST-Crypto-Version: 2) using KVBox + RSA-OAEP + AES-GCM."""

import hashlib
import os
import re
from typing import Any, Dict, List, Optional

from app.domain.parsers import extract_google_offer_url
import myasus_protocol


_HEX32_RE = re.compile(r"^[0-9a-fA-F]{32}$")
_TICKET_COOKIE_RE = re.compile(r"^(?:aticket|asus_ticket|a_ticket|ticket)$", re.I)


def extract_aticket_from_cookies(cookies: List[Dict[str, Any]]) -> str:
    """Extract a 32-hex ASUS aticket from Camoufox/Playwright exported cookies."""
    for c in cookies or []:
        if not isinstance(c, dict):
            continue
        dom = str(c.get("domain") or "").lower()
        name = str(c.get("name") or "").strip()
        val = str(c.get("value") or "").strip()
        if "asus.com" not in dom:
            continue
        if _TICKET_COOKIE_RE.match(name) and _HEX32_RE.match(val):
            return val.lower()
    return ""


def find_offer_url_in_payload(obj: Any) -> str:
    """Recursively scan a decrypted ASUS API JSON payload for a Google One offer URL."""
    if isinstance(obj, str):
        return extract_google_offer_url(obj)
    if isinstance(obj, dict):
        for v in obj.values():
            hit = find_offer_url_in_payload(v)
            if hit:
                return hit
    elif isinstance(obj, (list, tuple)):
        for item in obj:
            hit = find_offer_url_in_payload(item)
            if hit:
                return hit
    return ""


def extract_token_from_member_response(obj: Any) -> str:
    """Extract short-lived bearer/member Token from POST /api/Member/Token JSON."""
    if not isinstance(obj, dict):
        return ""
    for key in ("Token", "token", "AccessToken", "access_token", "MemberToken"):
        val = obj.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    for nested_key in ("Data", "Result", "data", "result"):
        sub = obj.get(nested_key)
        if isinstance(sub, dict):
            tok = extract_token_from_member_response(sub)
            if tok:
                return tok
    return ""


class MyAsusRedeemApiClient:
    """Calls asc-appservice-01.asus.com:8020 redemption endpoints without launching AsusMyASUS.exe."""

    def __init__(
        self,
        *,
        kv_path: str = "",
        base_url: str = myasus_protocol.BASES[0],
        timeout: float = 30.0,
    ):
        self.kv_path = (kv_path or myasus_protocol.KV_FILE).strip()
        self.base_url = (base_url or myasus_protocol.BASES[0]).strip()
        self.timeout = float(timeout or 30.0)
        self._kv_cache: Optional[dict] = None

    def _get_kv(self) -> dict:
        if self._kv_cache is None:
            if not os.path.exists(self.kv_path):
                raise FileNotFoundError(
                    f"Missing {self.kv_path}. Run `python .\\extract_kv.py` on a Windows machine with MyASUS installed."
                )
            self._kv_cache = myasus_protocol.load_kv(self.kv_path)
        return self._kv_cache

    def probe_activity(self, *, sn: str, model: str, proxy_url: str = "") -> dict:
        kv = self._get_kv()
        payload = {"SN": sn, "Model": model, "Project": "MyASUS"}
        rsa_xml = kv.get("commonredeem_rsa") or kv["commonvalidate_rsa"]
        return myasus_protocol.seal(
            kv["commonvalidate_secret"],
            rsa_xml,
            "CommonValidate",
            kv,
            payload,
            base=self.base_url,
            path=myasus_protocol.PATH_ACTIVITY,
            proxy=proxy_url or None,
            timeout=self.timeout,
        )

    def exchange_member_token(self, *, ticket: str, proxy_url: str = "") -> dict:
        kv = self._get_kv()
        payload = {"ticket": ticket, "project": "MyASUS"}
        return myasus_protocol.seal(
            kv["member_token_secret"],
            kv["member_token_rsa"],
            "MemberToken",
            kv,
            payload,
            base=self.base_url,
            path=myasus_protocol.PATH_TOKEN,
            proxy=proxy_url or None,
            timeout=self.timeout,
        )

    def redeem_event(
        self,
        *,
        sn: str,
        model: str,
        cn: str,
        event_key: str,
        token: str,
        cusid: str = "",
        email: str = "",
        lang: str = "en",
        tpm: str = "",
        proxy_url: str = "",
    ) -> dict:
        kv = self._get_kv()
        tpm_hex = (tpm or "").strip() or hashlib.sha256((sn or "MyASUS").encode("utf-8")).hexdigest()[:40].upper()
        payload = {
            "SN": sn,
            "TPM": tpm_hex,
            "EventKey": event_key,
            "Model": model,
            "Project": "MyASUS",
            "Cusid": cusid,
            "Email": email,
            "Lang": lang or "en",
            "Reserved": "",
            "CheckNumber": cn,
        }
        rsa_xml = kv.get("commonredeem_rsa") or kv["commonvalidate_rsa"]
        return myasus_protocol.seal(
            kv["commonvalidate_secret"],
            rsa_xml,
            "CommonRedeem",
            kv,
            payload,
            base=self.base_url,
            path=myasus_protocol.PATH_REDEEM,
            token=token,
            proxy=proxy_url or None,
            timeout=self.timeout,
        )
