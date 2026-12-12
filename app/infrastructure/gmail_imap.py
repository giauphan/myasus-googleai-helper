# -*- coding: utf-8 -*-
"""Gmail IMAP OTP client, Windows clipboard adapter, and console prompter."""

import email
import email.utils
import imaplib
import socket
import subprocess
import sys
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
    """Interactive terminal prompt adapter with optional non-blocking login detection on Windows."""

    def prompt(self, text: str) -> str:
        return input(text)

    def prompt_until(self, text: str, stop_check=None, check_interval: float = 2.5) -> str:
        if stop_check is None or sys.platform != "win32" or not sys.stdin or not sys.stdin.isatty():
            return input(text)
        try:
            import msvcrt
        except Exception:
            return input(text)

        sys.stdout.write(text)
        sys.stdout.flush()
        buf = []
        last_chk = time.time()
        while True:
            while msvcrt.kbhit():
                ch = msvcrt.getwch()
                if ch == "\x03":
                    raise KeyboardInterrupt
                if ch in ("\r", "\n"):
                    sys.stdout.write("\n")
                    sys.stdout.flush()
                    return "".join(buf)
                if ch == "\x08":
                    if buf:
                        buf.pop()
                        sys.stdout.write("\b \b")
                        sys.stdout.flush()
                elif ch in ("\x00", "\xe0"):
                    if msvcrt.kbhit():
                        msvcrt.getwch()
                else:
                    buf.append(ch)
                    sys.stdout.write(ch)
                    sys.stdout.flush()
            if not buf and (time.time() - last_chk) >= max(1.0, float(check_interval)):
                last_chk = time.time()
                try:
                    if stop_check():
                        sys.stdout.write(" [auto]\n")
                        sys.stdout.flush()
                        return ""
                except Exception:
                    pass
            time.sleep(0.08)

    def print_line(self, text: str) -> None:
        print(text, flush=True)


class _IPv4FirstIMAP4_SSL(imaplib.IMAP4_SSL):
    """IMAP4_SSL that prefers IPv4 addresses before IPv6 so blackholed IPv6 does not hang 21s+."""

    def _create_socket(self, timeout):
        eff_timeout = 12.0 if timeout is None else timeout
        sock = None
        last_err = None
        for family in (socket.AF_INET, socket.AF_UNSPEC):
            try:
                infos = socket.getaddrinfo(self.host, self.port, family, socket.SOCK_STREAM)
            except OSError as exc:
                last_err = exc
                continue
            for af, socktype, proto, _, sa in infos:
                s = None
                try:
                    s = socket.socket(af, socktype, proto)
                    s.settimeout(eff_timeout)
                    s.connect(sa)
                    sock = s
                    break
                except OSError as exc:
                    last_err = exc
                    if s is not None:
                        try:
                            s.close()
                        except Exception:
                            pass
            if sock is not None:
                break
        if sock is None:
            if last_err is not None:
                raise last_err
            raise OSError("Cannot resolve IMAP host")
        return self.ssl_context.wrap_socket(sock, server_hostname=self.host)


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

    def _connect(self, timeout: float = 12.0, retries: int = 2):
        last_err = None
        for attempt in range(max(1, int(retries))):
            try:
                conn = _IPv4FirstIMAP4_SSL(self.imap_host, self.imap_port, timeout=timeout)
                conn.login(self.gmail_user, self.app_password)
                return conn
            except (OSError, TimeoutError, imaplib.IMAP4.abort) as exc:
                last_err = exc
                if attempt + 1 < retries:
                    time.sleep(1.0)
        assert last_err is not None
        raise last_err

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

    def _max_uid_in_folder(self, conn, folder: str) -> int:
        try:
            typ, _ = conn.select(folder, readonly=True)
            if typ != "OK":
                return 0
            typ2, data = conn.uid("SEARCH", None, "ALL")
            if typ2 != "OK" or not data or not data[0]:
                return 0
            uids = data[0].split()
            return int(uids[-1]) if uids else 0
        except Exception:
            return 0

    def snapshot_cursor(self) -> int:
        try:
            conn = self._connect()
        except Exception as exc:
            print("[IMAP] Warn: khong ket noi duoc IMAP de snapshot (%s) -> dung baseline=0" % exc, flush=True)
            return 0
        try:
            inbox_uid = self._max_uid_in_folder(conn, "INBOX")
            self._spam_cursor = self._max_uid_in_folder(conn, '"[Gmail]/Spam"')
            return inbox_uid
        finally:
            try:
                conn.logout()
            except Exception:
                pass

    def _scan_folder_for_otp(
        self,
        conn,
        folder: str,
        baseline_uid: int,
        seen_uids: set,
        target_to: str,
        *,
        max_age_sec: float = 240.0,
    ):
        try:
            typ, _ = conn.select(folder, readonly=True)
            if typ != "OK":
                return "", "", ""
            typ2, data = conn.uid("SEARCH", None, "ALL")
            if typ2 != "OK" or not data or not data[0]:
                return "", "", ""
            all_uids = [int(u) for u in data[0].split()]
            candidates = [u for u in all_uids if u > baseline_uid and (folder, u) not in seen_uids]
            for uid in reversed(candidates[-15:]):
                seen_uids.add((folder, uid))
                ftyp, fdata = conn.uid("FETCH", str(uid), "(RFC822)")
                if ftyp != "OK" or not fdata:
                    continue
                raw_bytes = b""
                for item in fdata:
                    if isinstance(item, tuple) and len(item) >= 2:
                        raw_bytes = item[1]
                        break
                if raw_bytes:
                    try:
                        hdr_msg = email.message_from_bytes(raw_bytes[:4096])
                        dt_hdr = hdr_msg.get("Date")
                        if dt_hdr:
                            dt = email.utils.parsedate_to_datetime(dt_hdr)
                            if dt is not None and (time.time() - dt.timestamp()) > max_age_sec:
                                continue
                    except Exception:
                        pass
                code, subj, to_hdr = extract_asus_otp_from_email(raw_bytes, target_to=target_to)
                if code:
                    return code, subj, to_hdr
        except Exception:
            return "", "", ""
        return "", "", ""

    def wait_for_otp(self, target_to: str = "", timeout_sec: float = 60.0, poll_interval: float = 3.0, min_uid=None):
        inbox_baseline = self.snapshot_cursor() if min_uid is None else int(min_uid)
        spam_baseline = getattr(self, "_spam_cursor", None)
        max_age_sec = 30.0 if inbox_baseline <= 0 else 240.0
        deadline = time.time() + max(10.0, float(timeout_sec))
        seen_uids = set()

        last_warn_ts = 0.0
        while time.time() < deadline:
            conn = None
            try:
                conn = self._connect()
                if spam_baseline is None:
                    spam_baseline = self._max_uid_in_folder(conn, '"[Gmail]/Spam"')
                code, subj, to_hdr = self._scan_folder_for_otp(
                    conn, "INBOX", inbox_baseline, seen_uids, target_to, max_age_sec=max_age_sec
                )
                if code:
                    return code, subj, to_hdr
                code, subj, to_hdr = self._scan_folder_for_otp(
                    conn, '"[Gmail]/Spam"', spam_baseline, seen_uids, target_to, max_age_sec=max_age_sec
                )
                if code:
                    return code, subj, to_hdr
            except Exception as exc:
                now = time.time()
                if now - last_warn_ts >= 15.0:
                    print("[IMAP] Tam thoi mat ket noi (%s) -> thu lai..." % exc, flush=True)
                    last_warn_ts = now
            finally:
                if conn is not None:
                    try:
                        conn.logout()
                    except Exception:
                        pass
            time.sleep(max(1.0, float(poll_interval)))

        return "", "", ""
