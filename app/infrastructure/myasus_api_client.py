# -*- coding: utf-8 -*-
"""Direct MyASUS Redemption API adapter (X-AST-Crypto-Version: 2) using KVBox + RSA-OAEP + AES-GCM."""

import base64
import hashlib
import os
import re
import time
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
        self._aocc_token: str = ""
        self._aocc_token_exp: float = 0.0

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
        tpm_hex = (tpm or "").strip() or hashlib.sha256((sn or "MyASUS").encode("utf-8")).hexdigest().upper()
        payload = {
            "SN": sn,
            "TPM": tpm_hex,
            "EventKey": event_key,
            "Model": model,
            "Project": "MyASUS",
            "Cusid": cusid,
            "Email": email,
            "Lang": lang or "en",
            "Reserved": None,
            "CheckNumber": (cn or "").strip().upper(),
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

    def _get_aocc_access_token(self, *, proxy_url: str = "") -> str:
        """Obtain an AOCC OAuth Bearer token for account.asus.com/api/v1/Member/GetUserData."""
        if self._aocc_token and time.time() < self._aocc_token_exp:
            return self._aocc_token
        kv = self._get_kv()
        cid = (kv.get("sso_client_id") or "").strip()
        csec = (kv.get("sso_client_secret") or "").strip()
        redir = (kv.get("sso_redirect_uri") or "https://127.0.0.1/").strip()
        if not cid or not csec:
            return ""
        import requests

        scope = "account.asus.com/api/v1/Member/GetUserData"
        verifier = "AsusSsoModule"
        challenge = hashlib.sha256(verifier.encode("utf-8")).hexdigest().upper()
        basic = "Basic " + base64.b64encode(f"{cid}:{csec}".encode("iso-8859-1")).decode("ascii")
        headers = {
            "Authorization": basic,
            "Content-Type": "application/json",
            "User-Agent": "MyASUS/4.0.82.0",
        }
        proxies = {"http": proxy_url, "https": proxy_url} if proxy_url else None
        r1 = requests.post(
            "https://asusid.asus.com/api/v1/authorize",
            json={
                "response_type": "code",
                "redirect_uri": redir,
                "scope": scope,
                "state": verifier,
                "code_challenge": challenge,
                "code_challenge_method": "S256",
            },
            headers=headers,
            proxies=proxies,
            timeout=self.timeout,
        )
        j1 = r1.json() if r1.content else {}
        code = str(j1.get("code") or (j1.get("Result") or {}).get("code") or "").strip() if isinstance(j1, dict) else ""
        if not code:
            raise RuntimeError(f"AOCC authorize failed (http={r1.status_code}): {str(j1)[:160]}")

        r2 = requests.post(
            "https://asusid.asus.com/api/v1/token",
            json={
                "grant_type": "client_code",
                "scope": scope,
                "code": code,
                "code_verifier": verifier,
            },
            headers=headers,
            proxies=proxies,
            timeout=self.timeout,
        )
        j2 = r2.json() if r2.content else {}
        tok = str(j2.get("access_token") or (j2.get("Result") or {}).get("access_token") or "").strip() if isinstance(j2, dict) else ""
        if not tok:
            raise RuntimeError(f"AOCC token failed (http={r2.status_code}): {str(j2)[:160]}")
        exp_in = int(j2.get("expires_in") or 300) if isinstance(j2, dict) else 300
        self._aocc_token = tok
        self._aocc_token_exp = time.time() + max(60, exp_in - 30)
        return tok

    def get_user_data_by_ticket(self, *, ticket: str, proxy_url: str = "") -> dict:
        """Call official AOCCOauthGetUserDataV1 (account.asus.com/api/v1/Member/GetUserData) to get exact 36-char CusId UUID."""
        import requests

        access_tok = self._get_aocc_access_token(proxy_url=proxy_url)
        if not access_tok:
            return {}
        proxies = {"http": proxy_url, "https": proxy_url} if proxy_url else None
        r = requests.post(
            "https://account.asus.com/api/v1/Member/GetUserData",
            json={"Ticket": ticket},
            headers={
                "Authorization": f"Bearer {access_tok}",
                "Content-Type": "application/json",
                "User-Agent": "MyASUS/4.0.82.0",
            },
            proxies=proxies,
            timeout=self.timeout,
        )
        try:
            data = r.json()
        except Exception:
            data = {"raw": r.text[:300]}
        return {"http": r.status_code, "json": data}
