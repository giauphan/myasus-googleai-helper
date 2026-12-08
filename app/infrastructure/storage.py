# -*- coding: utf-8 -*-
"""Filesystem and persistence adapters (JSON, CSV, XLSX, text logs)."""

import csv
import json
import os
import re
import tempfile
import time
import xml.etree.ElementTree as ET
import zipfile

from app.domain.models import DEFAULT_MAX_DEVICES, DEFAULT_WAIT_HOURS, DeviceEntry, OtpConfig, ProxyConfig, RedisConfig
from app.domain.parsers import extract_google_offer_url
from app.domain.policies import (
    apply_outcome_to_record,
    build_status_report_rows,
    can_account_accept_device,
    count_account_devices,
    normalize_email,
    normalize_sn,
)


class FileLogger:
    """Console + UTF-8 log file adapter."""

    def __init__(self, log_path: str):
        self.log_path = log_path

    def log(self, msg: str) -> None:
        line = "[%s] %s" % (time.strftime("%H:%M:%S"), msg)
        print(line, flush=True)
        self.append_raw(line)

    def append_raw(self, line: str) -> None:
        if not self.log_path:
            return
        try:
            parent = os.path.dirname(self.log_path)
            if parent:
                os.makedirs(parent, exist_ok=True)
            with open(self.log_path, "a", encoding="utf-8") as f:
                f.write(line + "\n")
        except Exception:
            pass


class JsonDeviceStateStore:
    """Atomic JSON persistence for per-SN device redemption state."""

    def __init__(self, path: str):
        self.path = path
        self.items = {}
        self.load()

    def load(self) -> None:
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

    def save(self) -> None:
        parent = os.path.dirname(os.path.abspath(self.path))
        if parent:
            os.makedirs(parent, exist_ok=True)
        fd, tmp = tempfile.mkstemp(suffix=".json", dir=parent or ".")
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

    def get(self, sn: str) -> dict:
        if not sn:
            return {}
        return dict(self.items.get(normalize_sn(sn), {}))

    def is_registered(self, sn: str) -> bool:
        return bool(self.get(sn).get("registered"))

    def record_outcome(
        self,
        sn: str,
        model: str,
        cn: str,
        sub: str,
        events,
        link: str = "",
        wait_hours: float = DEFAULT_WAIT_HOURS,
        message: str = "",
        account: str = "",
    ):
        if not sn:
            return None
        key = normalize_sn(sn)
        updated = apply_outcome_to_record(
            self.items.get(key, {}),
            sn=key,
            model=model,
            cn=cn,
            sub=sub,
            events=events,
            link=link,
            wait_hours=wait_hours,
            message=message,
            account=account,
        )
        self.items[key] = updated
        self.save()
        return updated


class JsonAccountStore:
    """Atomic JSON persistence for ASUS account pool and device bindings."""

    def __init__(self, path: str, default_max_devices: int = DEFAULT_MAX_DEVICES):
        self.path = path
        self.default_max_devices = max(1, int(default_max_devices or DEFAULT_MAX_DEVICES))
        self.accounts = {}
        self.load()

    def load(self) -> None:
        self.accounts = {}
        if not os.path.exists(self.path):
            return
        try:
            with open(self.path, encoding="utf-8") as f:
                raw = json.load(f)
            accs = raw.get("accounts", raw) if isinstance(raw, dict) else {}
            if isinstance(accs, dict):
                for email_key, info in accs.items():
                    if not isinstance(info, dict):
                        continue
                    norm = normalize_email(email_key)
                    devs = []
                    seen = set()
                    for sn in info.get("devices") or []:
                        s = normalize_sn(str(sn))
                        if s and s not in seen:
                            seen.add(s)
                            devs.append(s)
                    item = dict(info)
                    item["email"] = norm
                    item["devices"] = devs
                    item.setdefault("max_devices", self.default_max_devices)
                    item.setdefault("status", "active")
                    self.accounts[norm] = item
        except Exception:
            self.accounts = {}

    def save(self) -> None:
        parent = os.path.dirname(os.path.abspath(self.path))
        if parent:
            os.makedirs(parent, exist_ok=True)
        fd, tmp = tempfile.mkstemp(suffix=".json", dir=parent or ".")
        os.close(fd)
        try:
            payload = {
                "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                "accounts": self.accounts,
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

    def add_or_update(self, email_addr: str, password: str = "", max_devices=None, status: str = "active", note: str = "") -> dict:
        norm = normalize_email(email_addr)
        if not norm or "@" not in norm:
            raise ValueError("Invalid email: %r" % email_addr)
        rec = dict(self.accounts.get(norm, {}))
        rec["email"] = norm
        if password:
            rec["password"] = password
        rec["max_devices"] = max(1, int(max_devices or rec.get("max_devices") or self.default_max_devices))
        rec["status"] = status or rec.get("status") or "active"
        if note:
            rec["note"] = note
        rec.setdefault("devices", [])
        rec.setdefault("created_at", time.strftime("%Y-%m-%d %H:%M:%S"))
        self.accounts[norm] = rec
        self.save()
        return rec

    def sync_from_state_items(self, state_items: dict) -> None:
        if not state_items:
            return
        changed = False
        for sn, rec in state_items.items():
            owner = normalize_email(rec.get("account") or "")
            if not owner or "@" not in owner:
                continue
            if not (rec.get("registered") or rec.get("status") in ("redeemed", "wait_24h", "registered", "retry_later")):
                continue
            acc = self.accounts.setdefault(owner, {
                "email": owner,
                "max_devices": self.default_max_devices,
                "status": "active",
                "devices": [],
                "created_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            })
            nsn = normalize_sn(sn)
            if nsn not in acc["devices"]:
                acc["devices"].append(nsn)
                changed = True
        if changed:
            self.save()

    def bind_device(self, email_addr: str, sn: str) -> None:
        norm = normalize_email(email_addr)
        key = normalize_sn(sn)
        if not norm or "@" not in norm or not key:
            return
        rec = self.accounts.setdefault(norm, {
            "email": norm,
            "max_devices": self.default_max_devices,
            "status": "active",
            "devices": [],
            "created_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        })
        if key not in rec["devices"]:
            rec["devices"].append(key)
            self.save()

    def next_available_account(self, sn: str = "", state_items=None, max_devices=None, exclude=()):
        excl = {normalize_email(e) for e in exclude if e}
        for norm, rec in self.accounts.items():
            if norm in excl:
                continue
            if rec.get("status", "active") != "active":
                continue
            if can_account_accept_device(
                self.accounts,
                norm,
                sn,
                state_items=state_items,
                max_devices=max_devices,
                default_max_devices=self.default_max_devices,
            ):
                return rec
        return None


def _xml_escape(s: str) -> str:
    return (
        (s or "")
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
        .replace("'", "&apos;")
    )


def _create_empty_xlsx(xlsx_path: str) -> None:
    parent = os.path.dirname(os.path.abspath(xlsx_path))
    if parent:
        os.makedirs(parent, exist_ok=True)
    content_types = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
        '<Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
        '</Types>'
    )
    rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>'
        '</Relationships>'
    )
    wb_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        '<sheets><sheet name="Trang_tính1" sheetId="1" r:id="rId1"/></sheets>'
        '</workbook>'
    )
    wb_rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/>'
        '</Relationships>'
    )
    sheet1 = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        '<dimension ref="A1:B1"/>'
        '<sheetData>'
        '<row r="1"><c r="A1" t="inlineStr"><is><t>sub</t></is></c></row>'
        '</sheetData>'
        '</worksheet>'
    )
    with zipfile.ZipFile(xlsx_path, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("[Content_Types].xml", content_types)
        z.writestr("_rels/.rels", rels)
        z.writestr("xl/workbook.xml", wb_xml)
        z.writestr("xl/_rels/workbook.xml.rels", wb_rels)
        z.writestr("xl/worksheets/sheet1.xml", sheet1)


def _read_xlsx_links_and_max_row(xlsx_path: str):
    ns = {"s": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
    with zipfile.ZipFile(xlsx_path, "r") as z:
        sheet_xml = z.read("xl/worksheets/sheet1.xml").decode("utf-8")
        shared = []
        if "xl/sharedStrings.xml" in z.namelist():
            sroot = ET.fromstring(z.read("xl/sharedStrings.xml"))
            for si in sroot.findall("s:si", ns):
                shared.append("".join(t.text or "" for t in si.iterfind(".//s:t", ns)))
    root = ET.fromstring(sheet_xml)
    links = set()
    max_row = 0
    for row in root.findall(".//s:sheetData/s:row", ns):
        try:
            r_idx = int(row.attrib.get("r", "0"))
            max_row = max(max_row, r_idx)
        except ValueError:
            pass
        for cell in row.findall("s:c", ns):
            t_attr = cell.attrib.get("t", "")
            val = ""
            if t_attr == "inlineStr":
                val = "".join(t.text or "" for t in cell.iterfind(".//s:t", ns)).strip()
            elif t_attr == "s":
                v_el = cell.find("s:v", ns)
                if v_el is not None and v_el.text and v_el.text.isdigit():
                    idx = int(v_el.text)
                    if 0 <= idx < len(shared):
                        val = shared[idx].strip()
            else:
                v_el = cell.find("s:v", ns)
                if v_el is not None and v_el.text:
                    val = v_el.text.strip()
            if val.startswith("http://") or val.startswith("https://"):
                links.add(val)
    return links, max_row, sheet_xml


class CsvAndXlsxOfferStore:
    """Deduplicating writer for redeemed activation links (CSV default or XLSX)."""

    def __init__(self, logger=None):
        self.logger = logger

    def _log(self, msg: str) -> None:
        if self.logger:
            self.logger.log(msg)

    def append_link(self, output_path: str, sub: str, link: str) -> bool:
        if output_path.lower().endswith(".xlsx"):
            return self._append_xlsx(output_path, sub, link)
        return self._append_csv(output_path, sub, link)

    def _append_xlsx(self, xlsx_path: str, sub: str, link: str) -> bool:
        link = (link or "").strip()
        if not link:
            return False
        if not os.path.exists(xlsx_path):
            _create_empty_xlsx(xlsx_path)

        existing_links, max_row, sheet_xml = _read_xlsx_links_and_max_row(xlsx_path)
        if link in existing_links:
            self._log("Excel 已存在该链接，跳过写入：%s" % link)
            return False

        new_row = max(max_row, 1) + 1
        sub_val = (sub or "").strip()
        row_xml = (
            '<row r="{r}" spans="1:2">'
            '<c r="A{r}" t="inlineStr"><is><t>{sub}</t></is></c>'
            '<c r="B{r}" t="inlineStr"><is><t>{link}</t></is></c>'
            '</row>'
        ).format(r=new_row, sub=_xml_escape(sub_val), link=_xml_escape(link))

        if "</sheetData>" in sheet_xml:
            updated_sheet = sheet_xml.replace("</sheetData>", row_xml + "</sheetData>", 1)
        elif "<sheetData/>" in sheet_xml:
            updated_sheet = sheet_xml.replace("<sheetData/>", "<sheetData>" + row_xml + "</sheetData>", 1)
        else:
            raise ValueError("sheet1.xml missing sheetData element")

        updated_sheet = re.sub(
            r'(<dimension\s+ref="A1:[A-Z]+)\d+("\s*/>)',
            r"\g<1>%d\2" % new_row,
            updated_sheet,
            count=1,
        )

        tmp_fd, tmp_path = tempfile.mkstemp(suffix=".xlsx", dir=os.path.dirname(os.path.abspath(xlsx_path)))
        os.close(tmp_fd)
        try:
            with zipfile.ZipFile(xlsx_path, "r") as zin, zipfile.ZipFile(tmp_path, "w", zipfile.ZIP_DEFLATED) as zout:
                for item in zin.infolist():
                    if item.filename == "xl/worksheets/sheet1.xml":
                        zout.writestr(item, updated_sheet.encode("utf-8"))
                    else:
                        zout.writestr(item, zin.read(item.filename))
            os.replace(tmp_path, xlsx_path)
            self._log("已写入 Excel（第 %d 行, sub=%s）：%s" % (new_row, sub_val or "-", xlsx_path))
            return True
        except Exception:
            if os.path.exists(tmp_path):
                try:
                    os.remove(tmp_path)
                except Exception:
                    pass
            raise

    def _append_csv(self, csv_path: str, sub: str, link: str) -> bool:
        link = (link or "").strip()
        if not link:
            return False
        parent = os.path.dirname(os.path.abspath(csv_path))
        if parent:
            os.makedirs(parent, exist_ok=True)

        existing_links = set()
        rows = []
        if os.path.exists(csv_path):
            with open(csv_path, "r", encoding="utf-8-sig", newline="") as f:
                for row in csv.reader(f):
                    if not row:
                        continue
                    rows.append(row)
                    for cell in row:
                        val = (cell or "").strip()
                        if val.startswith("http://") or val.startswith("https://"):
                            existing_links.add(val)

        if link in existing_links:
            self._log("CSV 已存在该链接，跳过写入：%s" % link)
            return False

        sub_val = (sub or "").strip()
        need_header = (len(rows) == 0)
        with open(csv_path, "a", encoding="utf-8-sig", newline="") as f:
            writer = csv.writer(f)
            if need_header:
                writer.writerow(["sub", "link"])
            writer.writerow([sub_val, link])
        row_num = (1 if need_header else len(rows)) + 1
        self._log("已写入 CSV（第 %d 行, sub=%s）：%s" % (row_num, sub_val or "-", csv_path))
        return True


class CsvStatusReportStore:
    """Atomic 5-column CSV status exporter (SN, MODEL, type, status, short message)."""

    def write_report(self, report_path: str, state_items: dict, devices=None, eligible_subs=None) -> int:
        rows = build_status_report_rows(state_items, devices=devices, eligible_subs=eligible_subs)
        parent = os.path.dirname(os.path.abspath(report_path))
        if parent:
            os.makedirs(parent, exist_ok=True)
        fd, tmp_path = tempfile.mkstemp(suffix=".csv", dir=parent or ".")
        os.close(fd)
        try:
            with open(tmp_path, "w", encoding="utf-8-sig", newline="") as f:
                writer = csv.writer(f)
                writer.writerow(["SN", "MODEL", "type", "status", "short message"])
                for r in rows:
                    writer.writerow(r)
            os.replace(tmp_path, report_path)
            return len(rows)
        except Exception:
            if os.path.exists(tmp_path):
                try:
                    os.remove(tmp_path)
                except Exception:
                    pass
            raise


def load_devices(path: str, logger=None):
    """Parse SN,MODEL,CN lines from devices.txt into List[DeviceEntry]."""
    devices = []
    with open(path, encoding="utf-8-sig") as f:
        for lineno, raw in enumerate(f, 1):
            line = raw.split("#", 1)[0].strip()
            if not line:
                continue
            parts = [p.strip() for p in re.split(r"[,\t\s]+", line) if p.strip()]
            if len(parts) < 3:
                if logger:
                    logger.log("跳过 devices.txt 第 %d 行（需要 SN,MODEL,CN）：%s" % (lineno, line))
                continue
            sn, model, cn = parts[0].upper(), parts[1], parts[2].upper()
            if not sn.isalnum() or not re.fullmatch(r"[A-Za-z0-9]{2,8}", cn):
                if logger:
                    logger.log("跳过 devices.txt 第 %d 行（SN 或 CN 格式无效）：%s" % (lineno, line))
                continue
            devices.append(DeviceEntry(sn=sn, model=model, cn=cn))
    return devices


ASUS_ELIGIBLE_MODELS_URL = "https://dlcdnwebimgs.asus.com/files/media/202607/19800b40-fe82-4c4d-b0c7-96b2e9af5ff9/model.json"


def load_eligible_subs(primary_path: str, fallback_path: str = ""):
    path = ""
    for cand in (primary_path, fallback_path):
        if cand and os.path.exists(cand):
            path = cand
            break
    if not path and primary_path:
        try:
            import urllib.request
            with urllib.request.urlopen(ASUS_ELIGIBLE_MODELS_URL, timeout=8.0) as resp:
                raw_bytes = resp.read()
            json.loads(raw_bytes.decode("utf-8"))
            with open(primary_path, "wb") as wf:
                wf.write(raw_bytes)
            path = primary_path
        except Exception:
            return {}
    if not path:
        return {}
    subs = {}
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        for item in data.get("models", []):
            if isinstance(item, dict):
                m = str(item.get("model") or "").strip().upper()
                s = str(item.get("subscription") or "").strip().lower()
                if m and s in ("pro", "plus"):
                    subs[m] = s
        for m in data.get("pro", []):
            subs[str(m).strip().upper()] = "pro"
        for m in data.get("plus", []):
            subs[str(m).strip().upper()] = "plus"
    except Exception:
        pass
    return subs


def read_saved_activation_link(base_dir: str, sn: str) -> str:
    safe_sn = re.sub(r"[^A-Za-z0-9_-]", "_", (sn or "unknown").replace("/", "_")) or "unknown"
    path = os.path.join(base_dir, "activation_link_%s.txt" % safe_sn)
    if not os.path.exists(path):
        return ""
    try:
        with open(path, encoding="utf-8", errors="ignore") as f:
            raw = f.read().strip()
        return extract_google_offer_url(raw) or raw
    except Exception:
        return ""


def write_saved_activation_link(base_dir: str, sn: str, link: str) -> None:
    safe_sn = re.sub(r"[^A-Za-z0-9_-]", "_", sn or "unknown") or "unknown"
    try:
        with open(os.path.join(base_dir, "activation_link_%s.txt" % safe_sn), "w", encoding="utf-8") as lf:
            lf.write(link)
    except Exception:
        pass


def resolve_config_path(base_dir: str, filename: str) -> str:
    """Prefer <base_dir>/config/<filename>, falling back to legacy <base_dir>/<filename>."""
    cfg_path = os.path.join(base_dir, "config", filename)
    if os.path.exists(cfg_path):
        return cfg_path
    legacy_path = os.path.join(base_dir, filename)
    if os.path.exists(legacy_path):
        return legacy_path
    return cfg_path


def infer_project_root(path_or_dir: str) -> str:
    """Resolve project root even when a config file resides under <root>/config/."""
    p = os.path.abspath(path_or_dir)
    d = p if os.path.isdir(p) else (os.path.dirname(p) or os.getcwd())
    if os.path.basename(d).lower() == "config":
        return os.path.dirname(d) or d
    return d


def load_dotenv(path: str) -> int:
    """Load simple KEY=VALUE lines from a .env file into os.environ without overwriting existing vars."""
    if not path or not os.path.isfile(path):
        return 0
    loaded = 0
    try:
        with open(path, "r", encoding="utf-8-sig") as f:
            for raw in f:
                line = raw.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                if line.startswith("export "):
                    line = line[len("export "):].strip()
                key, val = line.split("=", 1)
                key = key.strip()
                val = val.strip()
                if len(val) >= 2 and ((val[0] == val[-1] == '"') or (val[0] == val[-1] == "'")):
                    val = val[1:-1]
                if key and key not in os.environ:
                    os.environ[key] = val
                    loaded += 1
    except Exception:
        return loaded
    return loaded


def _parse_yaml_scalar(val: str):
    s = val.strip()
    if not s:
        return ""
    if (s[0] == s[-1] == '"') or (s[0] == s[-1] == "'"):
        return s[1:-1]
    low = s.lower()
    if low == "true":
        return True
    if low == "false":
        return False
    if low in ("null", "none", "~"):
        return None
    if re.fullmatch(r"-?\d+", s):
        return int(s)
    if re.fullmatch(r"-?\d+\.\d+", s):
        return float(s)
    return s


def load_simple_yaml(path: str) -> dict:
    """Parse a 2-level settings.yml using Python stdlib only (no PyYAML required)."""
    if not path or not os.path.isfile(path):
        return {}
    root: dict = {}
    cur_section = None
    with open(path, "r", encoding="utf-8-sig") as f:
        for raw in f:
            stripped = raw.strip()
            if not stripped or stripped.startswith("#"):
                continue
            indent = len(raw) - len(raw.lstrip(" "))
            # Strip inline comments only outside quotes
            if "#" in stripped and not (stripped[0] in ('"', "'")):
                in_q = None
                cut = None
                for idx, ch in enumerate(stripped):
                    if ch in ('"', "'") and (idx == 0 or stripped[idx - 1] != "\\"):
                        in_q = None if in_q == ch else (ch if in_q is None else in_q)
                    elif ch == "#" and in_q is None and idx > 0 and stripped[idx - 1].isspace():
                        cut = idx
                        break
                if cut is not None:
                    stripped = stripped[:cut].rstrip()
            if ":" not in stripped:
                continue
            k, v = stripped.split(":", 1)
            key = k.strip()
            val_s = v.strip()
            if indent == 0:
                if val_s == "":
                    cur_section = {}
                    root[key] = cur_section
                else:
                    cur_section = None
                    root[key] = _parse_yaml_scalar(val_s)
            elif cur_section is not None:
                cur_section[key] = _parse_yaml_scalar(val_s)
    return root


def load_otp_config(path: str) -> OtpConfig:
    raw: dict = {}
    if path and os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            raw = json.load(f)
    cfg_dir = os.path.dirname(os.path.abspath(path)) if path else os.getcwd()
    proj_root = infer_project_root(cfg_dir)
    yml_candidates = []
    for cand in (
        os.path.join(proj_root, "config", "settings.yml"),
        os.path.join(cfg_dir, "settings.yml"),
        os.path.join(proj_root, "settings.yml"),
    ):
        if cand not in yml_candidates:
            yml_candidates.append(cand)
    yml_path = next((c for c in yml_candidates if os.path.isfile(c)), "")
    if yml_path:
        y = load_simple_yaml(yml_path)
        imap_y = y.get("imap") if isinstance(y.get("imap"), dict) else {}
        for k_src, k_dst in (
            ("host", "imap_host"),
            ("port", "imap_port"),
            ("gmail_user", "gmail_user"),
            ("gmail_app_password", "gmail_app_password"),
            ("email_domain", "email_domain"),
            ("email_prefix", "email_prefix"),
            ("default_account_password", "default_account_password"),
            ("max_devices_per_account", "max_devices_per_account"),
            ("otp_timeout_sec", "otp_timeout_sec"),
            ("otp_poll_interval_sec", "otp_poll_interval_sec"),
        ):
            if k_src in imap_y and imap_y[k_src] not in ("", None):
                raw[k_dst] = imap_y[k_src]
        for top_k in ("imap_host", "imap_port", "gmail_user", "gmail_app_password", "email_domain", "email_prefix", "default_account_password", "max_devices_per_account", "otp_timeout_sec", "otp_poll_interval_sec"):
            if top_k in y and y[top_k] not in ("", None):
                raw[top_k] = y[top_k]
        for sec in ("proxy", "redis"):
            if isinstance(y.get(sec), dict):
                merged_sec = dict(raw.get(sec) or {})
                merged_sec.update(y[sec])
                raw[sec] = merged_sec
    p_raw = raw.get("proxy") if isinstance(raw.get("proxy"), dict) else {}
    proxy_cfg = ProxyConfig(
        enabled=bool(p_raw.get("enabled", False)),
        use_proxy_guard=bool(p_raw.get("use_proxy_guard", True)),
        proxy_guard_url=str(p_raw.get("proxy_guard_url") or "https://gateway.genrostore.com/custom/proxy-guard").strip(),
        country=str(p_raw.get("country") or "").strip().upper(),
        strategy=str(p_raw.get("strategy") or "dynamic_clean").strip(),
        tag=str(p_raw.get("tag") or "").strip(),
        session_id=str(p_raw.get("session_id") or "").strip(),
        dynamic_clean=bool(p_raw.get("dynamic_clean", False)),
        mode=str(p_raw.get("mode") or "upstream").strip().lower(),
        fallback_proxy=str(p_raw.get("fallback_proxy") or "").strip(),
        fallback_file=str(p_raw.get("fallback_file") or "").strip(),
        rotate_per_device=bool(p_raw.get("rotate_per_device", False)),
        apply_system_proxy=bool(p_raw.get("apply_system_proxy", True)),
    )
    r_raw = raw.get("redis") if isinstance(raw.get("redis"), dict) else {}
    redis_cfg = RedisConfig(
        enabled=bool(r_raw.get("enabled", False)),
        url=str(r_raw.get("url") or "").strip(),
        tls=bool(r_raw.get("tls", True)),
        prefix=str(r_raw.get("prefix") or "myasus").strip() or "myasus",
        lock_ttl_sec=max(30, int(r_raw.get("lock_ttl_sec", 300) or 300)),
        worker_id=str(r_raw.get("worker_id") or "").strip(),
    )
    return OtpConfig(
        imap_host=raw.get("imap_host", "imap.gmail.com"),
        imap_port=int(raw.get("imap_port", 993) or 993),
        gmail_user=raw.get("gmail_user", ""),
        gmail_app_password=raw.get("gmail_app_password", ""),
        email_domain=raw.get("email_domain", ""),
        email_prefix=raw.get("email_prefix") or raw.get("alias_prefix") or "asus",
        default_account_password=raw.get("default_account_password", ""),
        max_devices_per_account=int(raw.get("max_devices_per_account", DEFAULT_MAX_DEVICES) or DEFAULT_MAX_DEVICES),
        otp_timeout_sec=float(raw.get("otp_timeout_sec", 120.0) or 120.0),
        otp_poll_interval_sec=float(raw.get("otp_poll_interval_sec", 3.0) or 3.0),
        proxy=proxy_cfg,
        redis=redis_cfg,
    )
