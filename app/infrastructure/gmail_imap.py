# -*- coding: utf-8 -*-
"""Gmail IMAP OTP client, Windows clipboard adapter, and console prompter."""

import imaplib
import subprocess
import time

from app.domain.models import OtpConfig
from app.domain.parsers import extract_asus_otp_from_email


class WindowsClipboard:
    """Writes text to Windows clipboard via clip.exe."""

    def copy(self, text: str) -> bool:
        try:
            p = subprocess.Popen(["clip"], stdin=subprocess.PIPE)
            p.communicate((text or "").encode("utf-16le"))
            return p.returncode == 0
        except Exception:
            return False


class ConsolePrompter:
    """Interactive terminal prompt adapter."""

    def prompt(self, text: str) -> str:
        return input(text)

    def print_line(self, text: str) -> None:
        print(text, flush=True)


class GmailImapOtpProvider:
    """Polls Gmail via IMAP over SSL (imap.gmail.com:993) to retrieve ASUS verification OTPs."""

    def __init__(self, gmail_user: str, app_password: str, imap_host: str = "imap.gmail.com", imap_port: int = 993):
        self.gmail_user = (gmail_user or "").strip()
        self.app_password = (app_password or "").replace(" ", "").strip()
        self.imap_host = imap_host or "imap.gmail.com"
        self.imap_port = int(imap_port or 993)

    @classmethod
    def from_config(cls, cfg: OtpConfig):
        user = (cfg.gmail_user or "").strip()
        pw = (cfg.gmail_app_password or "").strip()
        if not user or not pw or "xxxx" in pw.lower() or "your_main_gmail" in user:
            raise ValueError(
                "Chua cau hinh gmail_user / gmail_app_password trong accounts_config.json "
                "(tao App Password 16 ky tu trong Google Account -> Security -> App passwords)."
            )
        return cls(
            gmail_user=user,
            app_password=pw,
            imap_host=cfg.imap_host,
            imap_port=cfg.imap_port,
        )

    def _connect(self):
        conn = imaplib.IMAP4_SSL(self.imap_host, self.imap_port)
        conn.login(self.gmail_user, self.app_password)
        return conn

    def test_connection(self) -> int:
        conn = self._connect()
        try:
            typ, data = conn.select("INBOX", readonly=True)
            if typ != "OK":
                raise RuntimeError("Cannot select INBOX: %r" % (typ,))
            return int(data[0].decode()) if data and data[0] else 0
        finally:
            try:
                conn.logout()
            except Exception:
                pass

    def snapshot_cursor(self) -> int:
        conn = self._connect()
        try:
            conn.select("INBOX", readonly=True)
            typ, data = conn.uid("SEARCH", None, "ALL")
            if typ != "OK" or not data or not data[0]:
                return 0
            uids = data[0].split()
            return int(uids[-1]) if uids else 0
        finally:
            try:
                conn.logout()
            except Exception:
                pass

    def wait_for_otp(self, target_to: str = "", timeout_sec: float = 120.0, poll_interval: float = 3.0, min_uid=None):
        baseline_uid = self.snapshot_cursor() if min_uid is None else int(min_uid)
        deadline = time.time() + max(10.0, float(timeout_sec))
        seen_uids = set()

        while time.time() < deadline:
            conn = None
            try:
                conn = self._connect()
                conn.select("INBOX", readonly=True)
                typ, data = conn.uid("SEARCH", None, "ALL")
                if typ == "OK" and data and data[0]:
                    all_uids = [int(u) for u in data[0].split()]
                    candidates = [u for u in all_uids if u > baseline_uid and u not in seen_uids]
                    for uid in reversed(candidates[-15:]):
                        seen_uids.add(uid)
                        ftyp, fdata = conn.uid("FETCH", str(uid), "(RFC822)")
                        if ftyp != "OK" or not fdata:
                            continue
                        raw_bytes = b""
                        for item in fdata:
                            if isinstance(item, tuple) and len(item) >= 2:
                                raw_bytes = item[1]
                                break
                        code, subj, to_hdr = extract_asus_otp_from_email(raw_bytes, target_to=target_to)
                        if code:
                            return code, subj, to_hdr
            finally:
                if conn is not None:
                    try:
                        conn.logout()
                    except Exception:
                        pass
            time.sleep(max(1.0, float(poll_interval)))

        return "", "", ""
