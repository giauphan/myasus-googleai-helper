# -*- coding: utf-8 -*-
"""
MyASUS 设备身份注入引擎 v2  device_inject.py
============================================

原理（一句话）
--------------
不动任何字符串内容，只改 UserCenterPluginModel 里两个引用字段的 8 字节指针：
    写内存前： CurrentDeviceSN  -> "本机真实 SN 字符串对象"
    写内存后： CurrentDeviceSN  -> "构造出来的目标 SN 字符串对象"
字符串对象本身是合法 .NET String（有 MethodTable、有长度头、长度与实际字符数一致），
所以 GC 遍历对象链不会算错地址，也不用管目标 SN 有多长。

为什么不用别的做法
------------------
* 改字符内容 + 空格补齐：只能等长；服务端按整串比对，短了就是无效值（Result 11）。
* 改字符内容 + 改长度头：对象逻辑尺寸变小，GC 按长度头算下一个对象地址 → clr.dll
  0xc0000005 / 进程退出码 80131506。
* 等长覆盖现成字符串：目标字符串必须已经在堆里出现过（要先在客户端显示一次）。

v2 用 VirtualAllocEx 在目标进程里分配一块内存，手工写一个合法 String 对象头，
把字段指过去 —— 任意长度、任意机型、不依赖堆里已有该字符串。

字段定位（.NET x64 布局）
------------------------
    String 对象：[MethodTable 8][length int32 4][chars UTF-16 ...]
    obj+0x00 MethodTable（必须指向 MEM_IMAGE 区里的真实 .NET 类型表）
    obj+0x08 length
    obj+0x0C chars

UserCenterPluginModel 里三个属性相邻声明，形成六元组：
    [SN][CN][Model][?][?][?]   每个槽都是 String 引用
用"当前机型字符串"当锚点：
  1. 全内存找 content == 机型 的合法 String 对象；
  2. 全内存搜"值等于该对象基址"的 8 字节对齐槽 → 候选 model 槽；
  3. 校验 model 槽前后：-16 是 SN 槽、-8 是 CN 槽（CN 必须是空串）、
     +8/+16/+24 也都是同 MethodTable 的 String；
  4. 通过校验的 -16 就是 CurrentDeviceSN 字段地址。

用法
----
    python device_inject.py probe                 # 只定位，不写
    python device_inject.py patch --sn TARGET_SN  # 写一次 + 读回验证
    python device_inject.py watch --sn TARGET_SN  # 持续守护（默认每 20ms 校准一次）
    python device_inject.py watch --sn TARGET_SN --model-override FA608PM --duration 1800
    python device_inject.py models                # 列出进程里所有像机型的字符串

常用参数
    --model 机型字符串（用于定位），默认取 WMI Win32_BaseBoard.Product
    --model-override 同时把 CurrentDeviceModel 改成这个值
    --discover-models "FA608PM,GM5HG0A,FX608JMR" 额外用于定位的机型名
    --interval 0.02 校准间隔（秒）
    --duration 0 运行时长，0 = 一直跑
    --pid 指定进程号
    --launch 没找到进程时尝试启动 MyASUS

前提：MyASUS 已登录，进入过一次「会员中心 / 我的產品」，让 UserCenterPluginModel 实例存在。
权限：需要管理员（跨完整性级别读写在 AsusMyASUS.exe 里）。

作者注：所有改动只存在于 MyASUS 进程内存，重启客户端即完全恢复，磁盘无痕。
"""
import argparse
import ctypes
import ctypes.wintypes as wt
import json
import logging
import os
import re
import struct
import subprocess
import sys
import time
from collections import Counter

kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

PROCESS_QUERY_INFORMATION = 0x0400
PROCESS_VM_READ = 0x0010
PROCESS_VM_WRITE = 0x0020
PROCESS_VM_OPERATION = 0x0008
MEM_COMMIT = 0x1000
MEM_RESERVE = 0x2000
MEM_PRIVATE = 0x20000
MEM_IMAGE = 0x1000000
PAGE_NOACCESS = 0x01
PAGE_GUARD = 0x100
PAGE_READWRITE = 0x04
TH32CS_SNAPPROCESS = 0x00000002

STR_DATA_OFF = 0x0C          # chars = obj + 0x0C
STR_LEN_OFF = 0x08           # length = obj + 0x08
SLOT_BYTES = 8


class MBI(ctypes.Structure):
    _fields_ = [
        ("BaseAddress", ctypes.c_void_p),
        ("AllocationBase", ctypes.c_void_p),
        ("AllocationProtect", wt.DWORD),
        ("PartitionId", wt.WORD),
        ("RegionSize", ctypes.c_size_t),
        ("State", wt.DWORD),
        ("Protect", wt.DWORD),
        ("Type", wt.DWORD),
    ]


class PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [
        ("dwSize", wt.DWORD),
        ("cntUsage", wt.DWORD),
        ("th32ProcessID", wt.DWORD),
        ("th32DefaultHeapID", ctypes.c_size_t),
        ("th32ModuleID", wt.DWORD),
        ("cntThreads", wt.DWORD),
        ("th32ParentProcessID", wt.DWORD),
        ("pcPriClassBase", wt.LONG),
        ("dwFlags", wt.DWORD),
        ("szExeFile", wt.WCHAR * 260),
    ]


kernel32.OpenProcess.restype = wt.HANDLE
kernel32.OpenProcess.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
kernel32.VirtualQueryEx.restype = ctypes.c_size_t
kernel32.VirtualQueryEx.argtypes = [wt.HANDLE, ctypes.c_void_p,
                                    ctypes.POINTER(MBI), ctypes.c_size_t]
kernel32.ReadProcessMemory.restype = wt.BOOL
kernel32.ReadProcessMemory.argtypes = [wt.HANDLE, ctypes.c_void_p, ctypes.c_void_p,
                                       ctypes.c_size_t, ctypes.POINTER(ctypes.c_size_t)]
kernel32.WriteProcessMemory.restype = wt.BOOL
kernel32.WriteProcessMemory.argtypes = [wt.HANDLE, ctypes.c_void_p, ctypes.c_void_p,
                                        ctypes.c_size_t, ctypes.POINTER(ctypes.c_size_t)]
kernel32.VirtualAllocEx.restype = ctypes.c_void_p
kernel32.VirtualAllocEx.argtypes = [wt.HANDLE, ctypes.c_void_p, ctypes.c_size_t,
                                    wt.DWORD, wt.DWORD]
kernel32.CreateToolhelp32Snapshot.restype = wt.HANDLE
kernel32.CreateToolhelp32Snapshot.argtypes = [wt.DWORD, wt.DWORD]
kernel32.Process32FirstW.argtypes = [wt.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
kernel32.Process32NextW.argtypes = [wt.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
kernel32.CloseHandle.argtypes = [wt.HANDLE]

EXE = "AsusMyASUS.exe"
APP_ID = r"shell:AppsFolder\B9ECED6F.ASUSPCAssistant_qmba6cd70vzyy!App"
HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_LOG = os.path.join(HERE, "logs", "inject.log")
CACHE_FILE = os.path.join(HERE, "inject_cache.json")

log = logging.getLogger("inject")


def setup_logging(path=None, quiet=False):
    log.setLevel(logging.DEBUG)
    log.handlers[:] = []
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s", "%H:%M:%S")
    if not quiet:
        sh = logging.StreamHandler(sys.stdout)
        sh.setFormatter(fmt)
        log.addHandler(sh)
    if path:
        try:
            os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
            fh = logging.FileHandler(path, encoding="utf-8")
            fh.setFormatter(fmt)
            log.addHandler(fh)
        except Exception:
            pass


# ---------------------------------------------------------------- process io
def find_pids(exe=EXE):
    snap = kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    if not snap or snap == wt.HANDLE(-1).value:
        return []
    pe = PROCESSENTRY32W()
    pe.dwSize = ctypes.sizeof(pe)
    pids = []
    ok = kernel32.Process32FirstW(snap, ctypes.byref(pe))
    while ok:
        if pe.szExeFile.lower() == exe.lower():
            pids.append(int(pe.th32ProcessID))
        ok = kernel32.Process32NextW(snap, ctypes.byref(pe))
    kernel32.CloseHandle(snap)
    return pids


def detect_model():
    """本机机型（主板 Product 字段，MyASUS 展示的就是这个）"""
    try:
        out = subprocess.check_output(
            ["powershell", "-NoProfile", "-Command",
             "(Get-CimInstance Win32_BaseBoard -ErrorAction SilentlyContinue).Product"],
            stderr=subprocess.DEVNULL, timeout=20)
        for line in out.decode("utf-8", "ignore").splitlines():
            line = line.strip().lstrip("\ufeff")
            if line:
                return line
    except Exception:
        pass
    return ""


class MemProc:
    """一个 MyASUS 进程的内存视图"""

    def __init__(self, pid):
        self.pid = pid
        self.h = kernel32.OpenProcess(
            PROCESS_QUERY_INFORMATION | PROCESS_VM_READ | PROCESS_VM_WRITE | PROCESS_VM_OPERATION,
            False, pid)
        if not self.h:
            raise OSError("OpenProcess 失败，Win32 错误 %d（多半是没用管理员运行）"
                          % ctypes.get_last_error())
        self.regions = []           # (base, size, protect, type)
        addr = 0
        while addr < 0x7FFFFFFFFFFF:
            m = MBI()
            if kernel32.VirtualQueryEx(self.h, ctypes.c_void_p(addr),
                                       ctypes.byref(m), ctypes.sizeof(m)) == 0:
                break
            base = m.BaseAddress or 0
            size = m.RegionSize or 0
            if size == 0:
                break
            if m.State == MEM_COMMIT and (m.Protect & (PAGE_NOACCESS | PAGE_GUARD)) == 0:
                self.regions.append((base, size, m.Protect, m.Type))
            addr = base + size
        self._alloc_cursor = None

    # --- raw io
    def read(self, addr, size):
        buf = ctypes.create_string_buffer(size)
        got = ctypes.c_size_t(0)
        if not kernel32.ReadProcessMemory(self.h, ctypes.c_void_p(addr), buf, size,
                                          ctypes.byref(got)):
            return None
        return buf.raw[:got.value]

    def write(self, addr, data):
        buf = ctypes.create_string_buffer(data, len(data))
        got = ctypes.c_size_t(0)
        ok = kernel32.WriteProcessMemory(self.h, ctypes.c_void_p(addr), buf, len(data),
                                         ctypes.byref(got))
        return bool(ok) and got.value == len(data)

    def alloc(self, size):
        p = kernel32.VirtualAllocEx(self.h, None, size, MEM_COMMIT | MEM_RESERVE,
                                    PAGE_READWRITE)
        if not p:
            raise OSError("VirtualAllocEx 失败，Win32 错误 %d" % ctypes.get_last_error())
        return p

    # --- typed reads
    def q(self, addr):
        if not addr:
            return None
        d = self.read(addr, 8)
        return struct.unpack("<Q", d)[0] if d and len(d) == 8 else None

    def i32(self, addr):
        d = self.read(addr, 4)
        return struct.unpack("<i", d)[0] if d and len(d) == 4 else None

    def region_of(self, addr):
        for base, size, prot, typ in self.regions:
            if base <= addr < base + size:
                return (base, size, prot, typ)
            if base > addr:
                break
        return None

    def plausible_mt(self, ptr):
        """MethodTable 必须落在映像区（DLL/EXE）里，且 8 字节对齐"""
        if not ptr or ptr % 8:
            return False
        r = self.region_of(ptr)
        return bool(r and r[3] == MEM_IMAGE)

    def str_at(self, obj, mt=None):
        """按 .NET String 布局读对象内容；给出 mt 时强校验"""
        if not obj:
            return None
        m = self.q(obj)
        if m is None:
            return None
        if mt is not None and m != mt:
            return None
        ln = self.i32(obj + STR_LEN_OFF)
        if ln is None or ln < 0 or ln > 4096:
            return None
        if ln == 0:
            return ""
        d = self.read(obj + STR_DATA_OFF, ln * 2)
        if d is None or len(d) != ln * 2:
            return None
        try:
            return d.decode("utf-16le")
        except Exception:
            return None

    # --- scans
    def scan(self, needle, chunk=4 * 1024 * 1024):
        hits = []
        for base, size, prot, typ in self.regions:
            off = 0
            while off < size:
                n = min(chunk, size - off)
                d = self.read(base + off, n)
                if d:
                    pos = 0
                    while True:
                        i = d.find(needle, pos)
                        if i < 0:
                            break
                        hits.append(base + off + i)
                        pos = i + 1
                off += n
        return hits

    def scan_many(self, needles, chunk=4 * 1024 * 1024, rw_private_only=True):
        """一次遍历内存区，用编译后的正则同时匹配多个字节串"""
        hits = {k: [] for k in needles}
        by_bytes = {}
        for k, v in needles.items():
            if v:
                by_bytes.setdefault(v, []).append(k)
        if not by_bytes:
            return hits
        pat = re.compile(b"|".join(re.escape(b) for b in by_bytes))
        regions = (
            [(b, s, p, t) for b, s, p, t in self.regions if t == MEM_PRIVATE and (p & PAGE_READWRITE)]
            if rw_private_only else self.regions
        )
        for base, size, prot, typ in regions:
            off = 0
            while off < size:
                n = min(chunk, size - off)
                d = self.read(base + off, n)
                if d:
                    for m in pat.finditer(d):
                        addr = base + off + m.start()
                        for k in by_bytes[m.group(0)]:
                            hits[k].append(addr)
                off += n
        return hits

    def scan_qword(self, value, chunk=4 * 1024 * 1024):
        pat = struct.pack("<Q", value)
        return [a for a in self.scan(pat, chunk) if a % 8 == 0]

    def scan_qwords(self, values, chunk=4 * 1024 * 1024, rw_private_only=True):
        needles = [struct.pack("<Q", v) for v in sorted(set(values)) if v]
        if not needles:
            return []
        regions = (
            [(b, s, p, t) for b, s, p, t in self.regions if t == MEM_PRIVATE and (p & PAGE_READWRITE)]
            if rw_private_only else self.regions
        )
        refs = []
        for base, size, prot, typ in regions:
            off = 0
            while off < size:
                n = min(chunk, size - off)
                d = self.read(base + off, n)
                if d:
                    for nd in needles:
                        pos = d.find(nd)
                        while pos >= 0:
                            addr = base + off + pos
                            if addr % 8 == 0:
                                refs.append(addr)
                            pos = d.find(nd, pos + 1)
                off += n
        return sorted(set(refs))

    def find_string_objects(self, text):
        """找 content == text 的合法 String 对象，返回 (对象基址列表, MethodTable)"""
        if not text:
            return [], None
        hits = self.scan(text.encode("utf-16le"))
        cand = []
        for p in hits:
            obj = p - STR_DATA_OFF
            mt = self.q(obj)
            ln = self.i32(obj + STR_LEN_OFF)
            if mt and ln == len(text) and self.plausible_mt(mt):
                if self.str_at(obj, mt) == text:
                    cand.append((obj, mt))
        if not cand:
            return [], None
        best_mt = Counter(mt for _, mt in cand).most_common(1)[0][0]
        return sorted({o for o, mt in cand if mt == best_mt}), best_mt

    def create_remote_string(self, text, mt):
        """在目标进程里造一个合法 String 对象（GC 堆之外，不会被移动/回收）"""
        total = 0x20 + len(text.encode("utf-16le")) + 8
        alloc = self.alloc(max(0x100, total))
        obj = alloc + 0x10
        buf = bytearray(max(0x100, total))
        struct.pack_into("<Q", buf, 0x10, mt)
        struct.pack_into("<i", buf, 0x18, len(text))
        raw = text.encode("utf-16le")
        buf[0x1C:0x1C + len(raw)] = raw
        buf[0x1C + len(raw):0x1C + len(raw) + 2] = b"\0\0"
        if not self.write(alloc, bytes(buf)):
            raise OSError("写入远程字符串失败 @ %#x" % alloc)
        return obj

    def close(self):
        if self.h:
            kernel32.CloseHandle(self.h)
            self.h = None


# ------------------------------------------------------- field discovery
def _is_product_list_item(mp, vals, mt):
    """区分 My product 列表项 (ProductInfoItemExtended) 与 UserCenterPluginModel"""
    s3 = mp.str_at(vals[3], mt)
    s5 = mp.str_at(vals[5], mt)
    if s3 == "NoteBook (System)" or s5 in ("Laptops", "Desktops", "All-in-One PCs"):
        return True
    return False


def _extract_fields_from_refs(mp, refs, obj_set, mt, sn_expect=None):
    uc_fields = []
    list_fields = []
    for ref in sorted(set(refs)):
        vals = [mp.q(ref - 16), mp.q(ref - 8), mp.q(ref),
                mp.q(ref + 8), mp.q(ref + 16), mp.q(ref + 24)]
        if any(not v for v in vals):
            continue
        if vals[2] not in obj_set:
            continue
        if mp.q(vals[0]) != mt or mp.q(vals[1]) != mt:
            continue
        if mp.str_at(vals[1], mt) != "":
            continue
        sn = mp.str_at(vals[0], mt)
        if sn is None or (sn_expect is not None and sn not in ("", sn_expect)):
            continue
        good = True
        for v in vals[3:]:
            if mp.q(v) != mt or mp.str_at(v, mt) is None:
                good = False
                break
        if good:
            if _is_product_list_item(mp, vals, mt):
                list_fields.append(ref - 16)
            else:
                uc_fields.append(ref - 16)
    return sorted(set(uc_fields)) if uc_fields else sorted(set(list_fields))


def find_model_fields(mp, model, mt_hint=None, sn_expect=None):
    """
    定位 UserCenterPluginModel 的字符串字段块，返回 (SN 字段地址列表, MethodTable)。
    六元组布局：[SN][CN][Model][+8][+16][+24]
    """
    objs, mt = mp.find_string_objects(model)
    if mt_hint and not mt:
        mt = mt_hint
    if not objs or not mt:
        return [], mt

    refs = mp.scan_qwords(objs)
    return _extract_fields_from_refs(mp, refs, set(objs), mt, sn_expect), mt


def describe(mp, fields, mt):
    out = []
    for f in fields:
        out.append({
            "field": f,
            "sn": mp.str_at(mp.q(f) or 0, mt),
            "cn": mp.str_at(mp.q(f + 8) or 0, mt),
            "model": mp.str_at(mp.q(f + 16) or 0, mt),
        })
    return out


def find_model_fields_multi(mp, models, mt_hint=None, sn_expect=None):
    """一次内存扫描同时定位多个候选机型对应的 UserCenterPluginModel 字段块"""
    uniq_models = [m for m in models if m]
    if not uniq_models:
        return [], mt_hint
    raw_hits = mp.scan_many({m: m.encode("utf-16le") for m in uniq_models})
    cand = []
    for m in uniq_models:
        mlen = len(m)
        for p in raw_hits.get(m, ()):
            obj = p - STR_DATA_OFF
            mt = mp.q(obj)
            ln = mp.i32(obj + STR_LEN_OFF)
            if mt and ln == mlen and mp.plausible_mt(mt):
                if mp.str_at(obj, mt) == m:
                    cand.append((m, obj, mt))
    if not cand:
        return [], mt_hint
    mt = mt_hint or Counter(t for _, _, t in cand).most_common(1)[0][0]
    by_model = {}
    for m, o, t in cand:
        if t == mt:
            by_model.setdefault(m, set()).add(o)
    if not by_model:
        mt = Counter(t for _, _, t in cand).most_common(1)[0][0]
        for m, o, t in cand:
            if t == mt:
                by_model.setdefault(m, set()).add(o)

    # 优先扫描对象数很少的机型（UserCenterPluginModel 通常只有 1~4 个串，而 My product 列表会有 15~40 个）
    small_objs = set()
    large_objs = set()
    for m, oset in sorted(by_model.items(), key=lambda kv: len(kv[1])):
        if len(oset) <= 4:
            small_objs.update(oset)
        else:
            large_objs.update(oset)

    if small_objs:
        refs = mp.scan_qwords(sorted(small_objs))
        fields = _extract_fields_from_refs(mp, refs, small_objs, mt, sn_expect)
        if fields:
            return fields, mt

    if large_objs:
        refs = mp.scan_qwords(sorted(large_objs))
        fields = _extract_fields_from_refs(mp, refs, large_objs, mt, sn_expect)
        if fields:
            return fields, mt
    return [], mt


def load_cached_fields(mp):
    if not os.path.exists(CACHE_FILE):
        return [], None
    try:
        with open(CACHE_FILE, encoding="utf-8") as f:
            data = json.load(f)
        if data.get("pid") != mp.pid:
            return [], None
        mt = int(data.get("mt", 0))
        if not mt or not mp.plausible_mt(mt):
            return [], None
        valid = []
        for f_addr in data.get("fields", []):
            f_addr = int(f_addr)
            vals = [mp.q(f_addr), mp.q(f_addr + 8), mp.q(f_addr + 16),
                    mp.q(f_addr + 24), mp.q(f_addr + 32), mp.q(f_addr + 40)]
            if any(not v for v in vals):
                continue
            if mp.q(vals[0]) != mt or mp.q(vals[1]) != mt or mp.q(vals[2]) != mt:
                continue
            if mp.str_at(vals[1], mt) != "":
                continue
            if mp.str_at(vals[0], mt) is None or mp.str_at(vals[2], mt) is None:
                continue
            if _is_product_list_item(mp, vals, mt):
                continue
            valid.append(f_addr)
        if valid:
            log.info("命中 PID %d 字段缓存（%d 个，跳过全内存扫描）" % (mp.pid, len(valid)))
            return sorted(set(valid)), mt
    except Exception:
        pass
    return [], None


def save_cached_fields(pid, fields, mt):
    if not fields or not mt:
        return
    try:
        with open(CACHE_FILE, "w", encoding="utf-8") as f:
            json.dump({"pid": pid, "mt": mt, "fields": sorted(set(fields))}, f)
    except Exception:
        pass


def wait_fields(mp, models, deadline, tries=120, every=2.0, mt=None):
    cached, cmt = load_cached_fields(mp)
    if cached:
        return cached, cmt
    for _ in range(tries):
        if deadline and time.time() > deadline:
            break
        fields, mt2 = find_model_fields_multi(mp, models, mt)
        if fields:
            final_mt = mt2 or mt
            save_cached_fields(mp.pid, fields, final_mt)
            return fields, final_mt
        if mt2:
            mt = mt2
        time.sleep(every)
    return [], mt


# --------------------------------------------------------------- actions
def do_probe(args):
    models = collect_models(args)
    pids = [args.pid] if args.pid else find_pids(args.exe)
    if not pids:
        log.error("%s 不在运行" % args.exe)
        return 3
    rc = 0
    for pid in pids:
        try:
            mp = MemProc(pid)
        except Exception as e:
            log.error("PID %d: %s" % (pid, e))
            rc = 3
            continue
        try:
            log.info("PID %d 已连接，%d 个内存区" % (pid, len(mp.regions)))
            fields, mt = wait_fields(mp, models, None, tries=args.wait, every=1.0)
            log.info("试过的机型锚点：%r" % (models,))
            if not fields:
                log.warning("没找到字段块 —— 先在 MyASUS 里打开「会员中心 / 我的產品」")
                rc = 4
                continue
            log.info("MethodTable = %#x，字段块 %d 个" % (mt, len(fields)))
            for d in describe(mp, fields, mt):
                log.info("  SN字段=%#x  SN=%r  CN=%r  Model=%r"
                         % (d["field"], d["sn"], d["cn"], d["model"]))
        finally:
            mp.close()
    return rc


def do_models(args):
    pids = [args.pid] if args.pid else find_pids(args.exe)
    if not pids:
        log.error("%s 不在运行" % args.exe)
        return 3
    last_err = None
    for pid in pids:
        try:
            mp = MemProc(pid)
        except Exception as e:
            log.warning("PID %d: %s（跳过，尝试下一个 PID）" % (pid, e))
            last_err = e
            continue
        try:
            seen = {}
            # 只统计候选锚点在堆里出现了几个合法 String 对象
            for m in collect_models(args):
                objs, mt = mp.find_string_objects(m)
                if objs:
                    seen[m] = (len(objs), mt)
            for m, (n, mt) in sorted(seen.items()):
                print("%-14s 对象 %d 个  MT %s" % (m, n, ("%#x" % mt) if mt else "-"))
            if not seen:
                print("一个都没匹配到；用 --discover-models 多列几个机型名")
            return 0
        finally:
            mp.close()
    if last_err:
        log.error("%s" % last_err)
    return 3


def _is_admin():
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def do_patch(args, loop=False):
    models = collect_models(args)
    log.info("用来定位的机型锚点：%r" % (models,))
    deadline = time.time() + args.duration if args.duration > 0 else None
    last_pid = None
    launched = False
    bad_pids = set()
    while True:
        if deadline and time.time() > deadline:
            log.info("到时退出")
            return 0
        pids = [args.pid] if args.pid else find_pids(args.exe)
        usable_pids = [p for p in pids if p not in bad_pids]
        if not usable_pids:
            if args.launch and not launched and (not pids or _is_admin()):
                log.info("未找到可访问的 %s 交互进程（现有 PID=%r），尝试启动 MyASUS..." % (args.exe, pids))
                subprocess.Popen(["explorer.exe", APP_ID])
                launched = True
                wait_end = time.time() + 18.0
                while time.time() < wait_end:
                    time.sleep(1.5)
                    new_pids = [p for p in find_pids(args.exe) if p not in bad_pids]
                    if new_pids:
                        usable_pids = new_pids
                        time.sleep(2.5)
                        break
            if not usable_pids:
                if not loop:
                    if not pids:
                        log.error("%s 不在运行" % args.exe)
                    elif not _is_admin():
                        log.error("PID %r 均无法打开且当前 PowerShell 非管理员权限，请以管理员身份运行 PowerShell" % (pids,))
                    else:
                        log.error("所有 %s PID=%r 均无法打开（可能残留受保护僵尸进程，请重启 MyASUS）" % (args.exe, pids))
                    return 3
                time.sleep(2)
                continue
        last_rc = 3
        for idx, pid in enumerate(usable_pids):
            has_more = (idx + 1) < len(usable_pids)
            will_relaunch = bool(args.launch and not launched and _is_admin())
            if pid != last_pid or loop:
                rc = run_for_pid(pid, args, models, deadline, loop, warn_on_open_fail=(has_more or will_relaunch))
                last_rc = rc
                if rc == 0:
                    last_pid = pid
                    if not loop:
                        return 0
                    break
                if rc == 3:
                    bad_pids.add(pid)
                if deadline and time.time() > deadline:
                    return 0
        if not loop:
            if last_rc == 3 and args.launch and not launched and _is_admin():
                continue
            return last_rc
        time.sleep(1)


def run_for_pid(pid, args, models, deadline, loop, should_stop=None, warn_on_open_fail=False):
    try:
        mp = MemProc(pid)
    except Exception as e:
        suffix = "（检测到当前 PowerShell 非管理员权限）" if not _is_admin() else ""
        if warn_on_open_fail:
            log.warning("PID %d: %s%s（跳过，尝试下一个 PID）" % (pid, e, suffix))
        else:
            log.error("PID %d: %s%s" % (pid, e, suffix))
        return 3
    try:
        fields, mt = wait_fields(mp, models, deadline, tries=(120 if loop else 8))
        if not fields:
            log.warning("PID %d 没找到 UserCenterPluginModel 字段块（先打开会员中心）" % pid)
            return 4

        cur = describe(mp, fields, mt)
        log.info("PID %d 字段块 %d 个，MT=%#x" % (pid, len(fields), mt))
        for d in cur:
            log.info("  现用 SN=%r CN=%r Model=%r" % (d["sn"], d["cn"], d["model"]))

        sn_objs, _ = mp.find_string_objects(args.sn)
        if sn_objs:
            sn_obj = sn_objs[0]
            log.info("堆里已有目标 SN 对象 %#x，直接复用" % sn_obj)
        else:
            sn_obj = mp.create_remote_string(args.sn, mt)
            log.info("已构造目标 SN 对象 %#x (%r)" % (sn_obj, args.sn))

        model_obj = None
        if args.model_override:
            model_obj = mp.create_remote_string(args.model_override, mt)
            log.info("已构造机型对象 %#x (%r)" % (model_obj, args.model_override))

        for f in fields:
            ok = mp.write(f, struct.pack("<Q", sn_obj))
            if model_obj:
                mp.write(f + 16, struct.pack("<Q", model_obj))
            log.info("写入 SN 字段 %#x ok=%s 读回=%r 机型读回=%r"
                     % (f, ok,
                        mp.str_at(mp.q(f) or 0, mt),
                        mp.str_at(mp.q(f + 16) or 0, mt)))

        if not loop:
            log.info("单次注入完成；重启 MyASUS 即恢复")
            return 0

        # 守护：App 会重置字段或重建 model 实例，需要持续校准
        interval = max(0.002, args.interval)
        last_sn = sn_obj
        log.info("进入守护模式，间隔 %.3fs" % interval)
        while True:
            if deadline and time.time() > deadline:
                log.info("守护结束")
                return 0
            if should_stop and should_stop():
                log.info("收到停止信号，守护结束")
                return 0
            for f in list(fields):
                cur_ptr = mp.q(f)
                if cur_ptr is None:
                    log.warning("字段 %#x 读不到（进程退出？）" % f)
                    fields.remove(f)
                    continue
                cur_val = mp.str_at(cur_ptr, mt) if cur_ptr else None
                if cur_ptr and cur_val is None:
                    log.warning("字段 %#x 已被 GC 移动/复用，移除监听" % f)
                    fields.remove(f)
                    continue
                if cur_val == args.sn:
                    last_sn = cur_ptr
                else:
                    if mp.str_at(last_sn, mt) != args.sn:
                        try:
                            last_sn = mp.create_remote_string(args.sn, mt)
                            log.info("重建目标 SN 对象 %#x" % last_sn)
                        except Exception as e:
                            log.warning("重建失败 %s" % e)
                            fields.remove(f)
                            continue
                    ok = mp.write(f, struct.pack("<Q", last_sn))
                    log.info("校准 SN 字段 %#x（原值 %r）ok=%s"
                             % (f, cur_val, ok))
                if model_obj:
                    curm = mp.q(f + 16)
                    curm_val = mp.str_at(curm, mt) if curm else None
                    if curm and curm_val is not None and curm_val != args.model_override:
                        mp.write(f + 16, struct.pack("<Q", model_obj))
                        log.info("校准 Model 字段 %#x（原值 %r）"
                                 % (f + 16, curm_val))
            if not fields:
                log.info("没有可用字段了，退出等重连")
                return 0
            time.sleep(interval)
    finally:
        mp.close()


def _validate_cached_fields(mp, fields, mt):
    """Check whether previously discovered UserCenterPluginModel field pointers are still live."""
    if not mp or not mp.h or not fields or not mt:
        return []
    alive = []
    for f in fields:
        sn_ptr = mp.q(f)
        cn_ptr = mp.q(f + 8)
        m_ptr = mp.q(f + 16)
        if not sn_ptr or not cn_ptr or not m_ptr:
            continue
        if mp.str_at(cn_ptr, mt) != "":
            continue
        if mp.str_at(sn_ptr, mt) is None or mp.str_at(m_ptr, mt) is None:
            continue
        alive.append(f)
    return alive


def _apply_patch_on_fields(mp, fields, mt, sn, model_override=""):
    sn_objs, _ = mp.find_string_objects(sn)
    if sn_objs:
        sn_obj = sn_objs[0]
        log.info("堆里已有目标 SN 对象 %#x，直接复用" % sn_obj)
    else:
        sn_obj = mp.create_remote_string(sn, mt)
        log.info("已构造目标 SN 对象 %#x (%r)" % (sn_obj, sn))

    model_obj = None
    if model_override:
        model_obj = mp.create_remote_string(model_override, mt)
        log.info("已构造机型对象 %#x (%r)" % (model_obj, model_override))

    ok_any = False
    for f in fields:
        ok = mp.write(f, struct.pack("<Q", sn_obj))
        if model_obj:
            mp.write(f + 16, struct.pack("<Q", model_obj))
        rb_sn = mp.str_at(mp.q(f) or 0, mt)
        rb_model = mp.str_at(mp.q(f + 16) or 0, mt)
        log.info("写入 SN 字段 %#x ok=%s 读回=%r 机型读回=%r" % (f, ok, rb_sn, rb_model))
        if ok and rb_sn == sn:
            ok_any = True
    return ok_any


def do_daemon(args):
    """Persistent stdin/stdout JSON-line daemon that caches MemProc + UserCenterPluginModel pointers."""
    cached_mp = None
    cached_pid = 0
    cached_mt = None
    cached_fields = []
    bad_pids = set()
    launched_once = False

    def _drop_cache():
        nonlocal cached_mp, cached_pid, cached_mt, cached_fields
        if cached_mp is not None:
            try:
                cached_mp.close()
            except Exception:
                pass
        cached_mp = None
        cached_pid = 0
        cached_mt = None
        cached_fields = []

    def _emit(obj):
        sys.stdout.write("DAEMON_RESP:" + json.dumps(obj, ensure_ascii=False) + "\n")
        sys.stdout.flush()

    try:
        while True:
            raw = sys.stdin.readline()
            if not raw:
                break
            line = raw.strip()
            if not line:
                continue
            try:
                req = json.loads(line)
            except Exception as exc:
                _emit({"ok": False, "error": f"invalid json: {exc}"})
                continue

            if req.get("cmd") == "quit":
                _emit({"ok": True})
                break

            sn = (req.get("sn") or "").strip().upper()
            model = (req.get("model") or "").strip()
            model_override = (req.get("model_override") or "").strip()
            discover = req.get("discover_models") or []
            if isinstance(discover, str):
                discover = [x.strip() for x in discover.split(",") if x.strip()]
            want_launch = bool(req.get("launch", True))

            if not sn or not sn.isalnum():
                _emit({"ok": False, "error": f"invalid sn: {sn!r}"})
                continue

            # Fast path: reuse live handle + cached UserCenterPluginModel fields (no full-memory scan)
            if cached_mp is not None and cached_fields and cached_mt:
                alive = _validate_cached_fields(cached_mp, cached_fields, cached_mt)
                if alive:
                    try:
                        if _apply_patch_on_fields(cached_mp, alive, cached_mt, sn, model_override):
                            cached_fields = alive
                            _emit({"ok": True, "pid": cached_pid, "cached": True})
                            continue
                    except Exception as exc:
                        log.warning("缓存指针写入异常，重新扫描：%s" % exc)
                _drop_cache()

            # Cold attach / re-discover path
            models = []
            for m in ([model_override, model, detect_model()] + list(discover)):
                m = (m or "").strip()
                if m and m not in models:
                    models.append(m)

            pids = [args.pid] if args.pid else find_pids(args.exe)
            usable = [p for p in pids if p not in bad_pids]
            if not usable and want_launch and not launched_once and (not pids or _is_admin()):
                log.info("未找到可访问的 %s 交互进程（现有 PID=%r），尝试启动 MyASUS..." % (args.exe, pids))
                subprocess.Popen(["explorer.exe", APP_ID])
                launched_once = True
                wait_end = time.time() + 18.0
                while time.time() < wait_end:
                    time.sleep(1.5)
                    new_pids = [p for p in find_pids(args.exe) if p not in bad_pids]
                    if new_pids:
                        usable = new_pids
                        time.sleep(2.5)
                        break

            if not usable:
                err_msg = (
                    f"{args.exe} 不在运行" if not pids else (
                        "非管理员权限" if not _is_admin() else f"所有 PID={pids!r} 均无法打开"
                    )
                )
                log.error(err_msg)
                _emit({"ok": False, "error": err_msg})
                continue

            patched_ok = False
            last_err = "no usable fields"
            for pid in usable:
                try:
                    mp = MemProc(pid)
                except Exception as e:
                    bad_pids.add(pid)
                    last_err = str(e)
                    log.warning("PID %d: %s" % (pid, e))
                    continue
                fields, mt = wait_fields(mp, models, deadline=None, tries=8)
                if not fields:
                    mp.close()
                    last_err = f"PID {pid} 未找到 UserCenterPluginModel"
                    log.warning(last_err)
                    continue
                if _apply_patch_on_fields(mp, fields, mt, sn, model_override):
                    cached_mp = mp
                    cached_pid = pid
                    cached_mt = mt
                    cached_fields = fields
                    patched_ok = True
                    break
                mp.close()
                last_err = f"PID {pid} 写入读回校验失败"

            if patched_ok:
                _emit({"ok": True, "pid": cached_pid, "cached": False})
            else:
                _emit({"ok": False, "error": last_err})
    finally:
        _drop_cache()
    return 0


def collect_models(args):
    out = []
    if args.model_override:
        out.append(args.model_override)
    if args.model:
        out.append(args.model)
    auto = detect_model()
    if auto:
        out.append(auto)
    for x in (args.discover_models or "").split(","):
        x = x.strip()
        if x:
            out.append(x)
    seen, uniq = set(), []
    for m in out:
        if m and m not in seen:
            seen.add(m)
            uniq.append(m)
    return uniq


def main():
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

    ap = argparse.ArgumentParser(description="MyASUS 设备身份注入引擎 v2")
    ap.add_argument("cmd", nargs="?", default="probe",
                    choices=["probe", "patch", "watch", "models", "daemon"])
    ap.add_argument("--sn", default="", help="目标 SN")
    ap.add_argument("--model", default="", help="用于定位的机型（默认 WMI 自动检测）")
    ap.add_argument("--model-override", default="", help="同时改 CurrentDeviceModel")
    ap.add_argument("--discover-models", default="", help="额外机型名，逗号分隔")
    ap.add_argument("--interval", type=float, default=0.02)
    ap.add_argument("--duration", type=float, default=0.0, help="秒，0=一直")
    ap.add_argument("--pid", type=int, default=0)
    ap.add_argument("--wait", type=int, default=20, help="probe 时等字段块出现的最多轮数")
    ap.add_argument("--exe", default=EXE)
    ap.add_argument("--launch", action="store_true")
    ap.add_argument("--log", default=DEFAULT_LOG)
    ap.add_argument("--quiet", action="store_true")
    args = ap.parse_args()

    setup_logging(args.log, args.quiet)
    args.exe = args.exe

    if args.cmd in ("patch", "watch") and not args.sn:
        log.error("--sn 必填")
        return 2
    if args.sn and not args.sn.isalnum():
        log.error("SN 只能是大写字母和数字")
        return 2

    if args.cmd == "daemon":
        return do_daemon(args)
    if args.cmd == "probe":
        return do_probe(args)
    if args.cmd == "models":
        return do_models(args)
    if args.cmd == "patch":
        return do_patch(args, loop=False)
    return do_patch(args, loop=True)


if __name__ == "__main__":
    try:
        sys.exit(main() or 0)
    except KeyboardInterrupt:
        log.info("中断")
        sys.exit(0)
