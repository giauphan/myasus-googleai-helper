# -*- coding: utf-8 -*-
"""WAL-safe Chromium & Firefox browser history scanner for Google AI offer links."""

import glob
import os
import shutil
import sqlite3
import tempfile

from app.domain.parsers import extract_google_offer_url


def _sqlite_mtime(db_path: str) -> float:
    mt = 0.0
    for suffix in ("", "-wal", "-shm"):
        p = db_path + suffix
        try:
            if os.path.exists(p):
                mt = max(mt, os.path.getmtime(p))
        except OSError:
            pass
    return mt


def _copy_sqlite_with_wal(src_db: str, tmp_dir: str) -> str:
    dst = os.path.join(tmp_dir, os.path.basename(src_db))
    shutil.copy2(src_db, dst)
    for suffix in ("-wal", "-shm", "-journal"):
        if os.path.exists(src_db + suffix):
            try:
                shutil.copy2(src_db + suffix, dst + suffix)
            except OSError:
                pass
    return dst


class BrowserHistoryOfferFinder:
    """Scans local browser history SQLite DBs (with WAL support) for recent Google AI offer URLs."""

    CHROMIUM_PATTERNS = (
        r"%LOCALAPPDATA%\Google\Chrome\User Data\*\History",
        r"%LOCALAPPDATA%\Microsoft\Edge\User Data\*\History",
        r"%LOCALAPPDATA%\BraveSoftware\Brave-Browser\User Data\*\History",
        r"%LOCALAPPDATA%\CocCoc\Browser\User Data\*\History",
        r"%LOCALAPPDATA%\Vivaldi\User Data\*\History",
        r"%APPDATA%\Opera Software\Opera Stable\History",
        r"%APPDATA%\Opera Software\Opera GX Stable\History",
    )
    FIREFOX_PATTERNS = (
        r"%APPDATA%\Mozilla\Firefox\Profiles\*\places.sqlite",
    )

    def find_recent_offer_link(self, since_ts: float) -> str:
        cutoff_chrome = int((since_ts - 15.0 + 11644473600.0) * 1000000.0)
        cutoff_unix_us = int((since_ts - 15.0) * 1000000.0)
        best = (0, "")

        for pat in self.CHROMIUM_PATTERNS:
            for hist in glob.glob(os.path.expandvars(pat)):
                if _sqlite_mtime(hist) < since_ts - 120:
                    continue
                tmp_dir = tempfile.mkdtemp(prefix="hist_")
                try:
                    db_copy = _copy_sqlite_with_wal(hist, tmp_dir)
                    con = sqlite3.connect(db_copy)
                    rows = con.execute(
                        "SELECT url, last_visit_time FROM urls "
                        "WHERE last_visit_time >= ? AND url LIKE '%one.google.com%offer%' "
                        "ORDER BY last_visit_time DESC LIMIT 10",
                        (cutoff_chrome,),
                    ).fetchall()
                    con.close()
                    for raw_u, ts in rows:
                        offer_u = extract_google_offer_url(raw_u)
                        if offer_u and ts > best[0]:
                            best = (ts, offer_u)
                            break
                except Exception:
                    pass
                finally:
                    shutil.rmtree(tmp_dir, ignore_errors=True)

        for pat in self.FIREFOX_PATTERNS:
            for places in glob.glob(os.path.expandvars(pat)):
                if _sqlite_mtime(places) < since_ts - 120:
                    continue
                tmp_dir = tempfile.mkdtemp(prefix="ffhist_")
                try:
                    db_copy = _copy_sqlite_with_wal(places, tmp_dir)
                    con = sqlite3.connect(db_copy)
                    rows = con.execute(
                        "SELECT url, last_visit_date FROM moz_places "
                        "WHERE last_visit_date >= ? AND url LIKE '%one.google.com%offer%' "
                        "ORDER BY last_visit_date DESC LIMIT 10",
                        (cutoff_unix_us,),
                    ).fetchall()
                    con.close()
                    for raw_u, ts_us in rows:
                        offer_u = extract_google_offer_url(raw_u)
                        if offer_u:
                            ts_chrome = int(ts_us) + 11644473600000000
                            if ts_chrome > best[0]:
                                best = (ts_chrome, offer_u)
                                break
                except Exception:
                    pass
                finally:
                    shutil.rmtree(tmp_dir, ignore_errors=True)

        return best[1]
