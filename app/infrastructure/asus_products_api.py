# -*- coding: utf-8 -*-
"""ASUS Member Portal Product API client (list & delete registered products).

Endpoints verified against account.asus.com.har:
  - GET https://www.asus.com/support/Product/ContactUs/ProductApi/GetMyProducts
  - GET https://www.asus.com/support/Product/ContactUs/ProductApi/DeleteMyRegProduct
  - GET https://odinapi.asus.com/recent-data/apiv3/LoginInfo
"""

import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Dict, List, Optional, Tuple


GET_MY_PRODUCTS_URL = "https://www.asus.com/support/Product/ContactUs/ProductApi/GetMyProducts"
DELETE_MY_REG_PRODUCT_URL = "https://www.asus.com/support/Product/ContactUs/ProductApi/DeleteMyRegProduct"
LOGIN_INFO_URL = "https://odinapi.asus.com/recent-data/apiv3/LoginInfo"

_TICKET_32HEX_RE = re.compile(r"\b([0-9a-fA-F]{32})\b")
_TICKET_PARAM_RE = re.compile(r"(?:aticket|asus_ticket|a_ticket|memberID|ticket)\s*[=:]\s*([0-9a-fA-F]{32})", re.I)


def extract_ticket_from_input(raw: str) -> str:
    """Extract a 32-hex ASUS aticket from a raw ticket, URL, cookie string, or .har file path."""
    val = (raw or "").strip()
    if not val:
        return ""
    if os.path.isfile(val):
        try:
            with open(val, encoding="utf-8-sig", errors="replace") as f:
                text = f.read()
            m = _TICKET_PARAM_RE.search(text)
            if m:
                return m.group(1).lower()
        except Exception:
            return ""
    m = _TICKET_PARAM_RE.search(val)
    if m:
        return m.group(1).lower()
    if re.fullmatch(r"[0-9a-fA-F]{32}", val):
        return val.lower()
    m2 = _TICKET_32HEX_RE.search(val)
    return m2.group(1).lower() if m2 else ""


def _default_headers(extra: Optional[Dict[str, str]] = None) -> Dict[str, str]:
    headers = {
        "Accept": "application/json, text/plain, */*",
        "Origin": "https://account.asus.com",
        "Referer": "https://account.asus.com/",
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
        ),
    }
    if extra:
        headers.update(extra)
    return headers


class AsusProductsApiClient:
    """Calls official ASUS account.asus.com product management endpoints using an aticket."""

    def __init__(self, *, website: str = "vn", timeout: float = 20.0):
        self.website = (website or "vn").strip().lower()
        self.timeout = float(timeout or 20.0)

    def _get_json(self, url: str, extra_headers: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
        req = urllib.request.Request(url, headers=_default_headers(extra_headers), method="GET")
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                raw = resp.read().decode("utf-8", "replace").strip()
        except urllib.error.HTTPError as exc:
            body = ""
            try:
                body = exc.read().decode("utf-8", "replace")[:300]
            except Exception:
                pass
            raise RuntimeError(f"HTTP {exc.code} calling {url.split('?')[0]}: {body}") from exc
        except Exception as exc:
            raise RuntimeError(f"Request failed for {url.split('?')[0]}: {exc}") from exc
        if not raw:
            return {}
        try:
            data = json.loads(raw)
            return data if isinstance(data, dict) else {"Result": data}
        except Exception as exc:
            raise RuntimeError(f"Non-JSON response from {url.split('?')[0]}: {raw[:200]}") from exc

    def get_login_info(self, aticket: str) -> Dict[str, Any]:
        """Verify which ASUS account the aticket belongs to via odinapi LoginInfo."""
        ticket = extract_ticket_from_input(aticket)
        if not ticket:
            return {}
        qs = urllib.parse.urlencode(
            {
                "memberID": ticket,
                "SystemCode": "asus",
                "WebsiteCode": self.website,
                "siteID": "account",
                "sitelang": "",
            }
        )
        return self._get_json(f"{LOGIN_INFO_URL}?{qs}", extra_headers={"aticket": ticket})

    def list_products(
        self,
        aticket: str,
        *,
        brand_ids: Tuple[int, ...] = (0, 1),
        page_size: int = 50,
    ) -> List[Dict[str, Any]]:
        """List all registered products across ASUS (BrandId=0) and ROG (BrandId=1)."""
        ticket = extract_ticket_from_input(aticket)
        if not ticket:
            raise ValueError("Missing valid 32-hex ASUS aticket.")

        items: List[Dict[str, Any]] = []
        seen_sns = set()
        for brand_id in brand_ids:
            page_index = 1
            while page_index <= 20:
                qs = urllib.parse.urlencode(
                    {
                        "aticket": ticket,
                        "website": self.website,
                        "rowguid": "",
                        "isCNSite": "false",
                        "PageSize": str(page_size),
                        "PageIndex": str(page_index),
                        "BrandId": str(brand_id),
                        "sort": "desc",
                        "passSupportTab": "1",
                    }
                )
                data = self._get_json(f"{GET_MY_PRODUCTS_URL}?{qs}")
                status_code = data.get("StatusCode")
                if status_code not in (0, "0", None):
                    raise RuntimeError(
                        f"GetMyProducts failed (BrandId={brand_id}, StatusCode={status_code}): {data.get('Message')}"
                    )
                rows = data.get("Result") or []
                if not isinstance(rows, list) or not rows:
                    break
                for row in rows:
                    if not isinstance(row, dict):
                        continue
                    sn = str(
                        row.get("sn")
                        or row.get("SN")
                        or row.get("SerialNumber")
                        or row.get("product_sn")
                        or ""
                    ).strip().upper()
                    model = str(
                        row.get("model")
                        or row.get("Model")
                        or row.get("ModelName")
                        or row.get("product_name")
                        or row.get("ProductName")
                        or ""
                    ).strip()
                    key = sn or json.dumps(row, sort_keys=True)
                    if key in seen_sns:
                        continue
                    seen_sns.add(key)
                    items.append(
                        {
                            "sn": sn,
                            "model": model,
                            "brand_id": brand_id,
                            "raw": row,
                        }
                    )
                total = int(data.get("row_count") or 0)
                if len(rows) < page_size or (total > 0 and page_index * page_size >= total):
                    break
                page_index += 1
        return items

    def delete_product(self, aticket: str, sn: str, *, product_type: int = 0) -> Tuple[bool, Dict[str, Any]]:
        """Unregister/delete a product SN from the ASUS account via DeleteMyRegProduct."""
        ticket = extract_ticket_from_input(aticket)
        clean_sn = (sn or "").strip().upper()
        if not ticket:
            raise ValueError("Missing valid 32-hex ASUS aticket.")
        if not clean_sn:
            raise ValueError("Missing product SN.")

        qs = urllib.parse.urlencode(
            {
                "aticket": ticket,
                "sn": clean_sn,
                "Type": str(int(product_type)),
            }
        )
        data = self._get_json(f"{DELETE_MY_REG_PRODUCT_URL}?{qs}")
        ok = data.get("StatusCode") in (0, "0") and str(data.get("Message") or "").upper() == "SUCCESS"
        return ok, data
