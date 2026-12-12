# -*- coding: utf-8 -*-
"""Pure parsers for Google AI offer URLs and ASUS verification OTP emails."""

import email
from email.header import decode_header
import html as _html
import re
import urllib.parse

_OFFER_URL_RE = re.compile(
    r"https?://one\.google\.com/(?:u/\d+/)?offer/[^\s\"'<>&#]+",
    re.I,
)
_STYLE_SCRIPT_RE = re.compile(r"<(style|script|head)\b[^>]*>.*?</\1>", re.I | re.S)
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_OTP_CTX_RE = re.compile(
    r"(?:verification\s*code|verify\s*code|security\s*code|one[-\s]*time\s*password|"
    r"mã\s*xác\s*minh|mã\s*xác\s*thực|mã\s*bảo\s*mật|"
    r"otp|認證碼|驗證碼|验证码|安全碼|安全码)[^\d\r\n]{0,45}(\d{6}|\d{4,8})\b",
    re.I,
)
_STANDALONE_6_RE = re.compile(r"(?<![#\w/.-])\b(\d{6})\b(?![\w%])")
_STANDALONE_CODE_RE = re.compile(r"(?<![#\w/.-])\b(\d{6}|\d{5}|\d{4}|\d{8})\b(?![\w%])")


def extract_google_offer_url(raw_url: str) -> str:
    """Extract canonical https://one.google.com/(u/N/)?offer/... URL from direct or login-redirect URLs."""
    raw = (raw_url or "").strip()
    if not raw:
        return ""
    m = _OFFER_URL_RE.search(raw)
    if m:
        low = raw.lower()
        if low.startswith("https://one.google.com/") or low.startswith("http://one.google.com/"):
            return raw.split()[0]
        return m.group(0)
    try:
        parsed = urllib.parse.urlparse(raw)
        qs = urllib.parse.parse_qs(parsed.query)
        for key in ("continue", "url", "next", "redirect", "target"):
            for val in qs.get(key, []):
                nested = extract_google_offer_url(urllib.parse.unquote(val))
                if nested:
                    return nested
        unquoted = urllib.parse.unquote(raw)
        m2 = _OFFER_URL_RE.search(unquoted)
        if m2:
            return m2.group(0)
    except Exception:
        pass
    return ""


def _decode_mime_header(val: str) -> str:
    if not val:
        return ""
    parts = []
    for chunk, charset in decode_header(val):
        if isinstance(chunk, bytes):
            parts.append(chunk.decode(charset or "utf-8", errors="replace"))
        else:
            parts.append(chunk)
    return "".join(parts)


def _extract_email_bodies(msg) -> str:
    plain_parts = []
    html_parts = []
    if msg.is_multipart():
        for part in msg.walk():
            ctype = (part.get_content_type() or "").lower()
            disp = (part.get("Content-Disposition") or "").lower()
            if "attachment" in disp:
                continue
            payload = part.get_payload(decode=True)
            if payload is None:
                continue
            charset = part.get_content_charset() or "utf-8"
            txt = payload.decode(charset, errors="replace")
            if ctype == "text/plain":
                plain_parts.append(txt)
            elif ctype == "text/html":
                html_parts.append(txt)
    else:
        payload = msg.get_payload(decode=True)
        if payload is not None:
            charset = msg.get_content_charset() or "utf-8"
            txt = payload.decode(charset, errors="replace")
            if (msg.get_content_type() or "").lower() == "text/html":
                html_parts.append(txt)
            else:
                plain_parts.append(txt)

    text = "\n".join(plain_parts).strip()
    if not text and html_parts:
        raw_html = "\n".join(html_parts)
        cleaned_html = _STYLE_SCRIPT_RE.sub(" ", raw_html)
        text = _html.unescape(_HTML_TAG_RE.sub(" ", cleaned_html))
        text = re.sub(r"\s+", " ", text).strip()
    return text


def extract_asus_otp_from_email(raw_bytes: bytes, target_to: str = ""):
    """Extract (otp_code, subject, to_header) if RFC822 message is an ASUS OTP email."""
    if not raw_bytes:
        return "", "", ""
    msg = email.message_from_bytes(raw_bytes)
    frm = _decode_mime_header(msg.get("From", ""))
    to_hdr = _decode_mime_header(msg.get("To", ""))
    subj = _decode_mime_header(msg.get("Subject", ""))
    body = _extract_email_bodies(msg)

    target_clean = (target_to or "").strip().lower()
    if target_clean and target_clean not in to_hdr.lower():
        alt_headers = [
            _decode_mime_header(msg.get("Delivered-To", "")),
            _decode_mime_header(msg.get("X-Original-To", "")),
            _decode_mime_header(msg.get("X-Forwarded-To", "")),
            _decode_mime_header(msg.get("X-Forwarded-For", "")),
            _decode_mime_header(msg.get("Envelope-To", "")),
            _decode_mime_header(msg.get("Resent-To", "")),
        ]
        alt_headers.extend(_decode_mime_header(v) for v in (msg.get_all("Received") or []))
        if target_clean not in " ".join(alt_headers).lower():
            return "", subj, to_hdr

    haystack = "%s\n%s\n%s" % (frm, subj, body)
    if "asus" not in haystack.lower():
        return "", subj, to_hdr

    for m in _OTP_CTX_RE.finditer("%s\n%s" % (subj, body)):
        cand = m.group(1)
        if len(cand) == 4 and (cand.startswith("19") or cand.startswith("20")):
            continue
        return cand, subj, to_hdr

    for cand in _STANDALONE_6_RE.findall(body):
        return cand, subj, to_hdr

    for cand in _STANDALONE_CODE_RE.findall(body):
        if len(cand) == 4 and (cand.startswith("19") or cand.startswith("20")):
            continue
        return cand, subj, to_hdr
    return "", subj, to_hdr
