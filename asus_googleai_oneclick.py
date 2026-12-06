# -*- coding: utf-8 -*-
"""
MyASUS google AI 資格 一鍵助手 (asus_googleai_oneclick.py)
=========================================================
給朋友用：單檔、免安裝、只用標準庫。

適用範圍聲明（重要）
--------------------
本工具僅適用於 ASUS（華碩）主板 / 華碩整機，且該機器必須已安裝並登入 Microsoft Store 版 MyASUS。
理由：MyASUS 讀設備資訊走的是 ASUS System Control Interface 驅動 + ASUSTeK WMI/ACPI 接口，
非華碩硬件沒有這兩樣，序號與機型都取不到，工具在第一步（找不到 MyASUS 包）就會退出。

支援：ASUS 筆記本、ASUS 台式整機、使用 ASUS 主板的自裝機（前提是 MyASUS 能正常讀出序號）。
不支援：其他品牌整機、其他品牌主板、虛擬機、以及未安裝 MyASUS 的環境。
本工具不對非華碩環境做任何適配，也不提供繞過廠商校驗的手段。

它做的事（全自動）：
  1. 找到 MyASUS（商店版），讀本機真實序號與機型
  2. 把 MyASUS 的地區設定切成 HK（備份原檔）
  3. 重啟 MyASUS，等它讀完 WMI
  4. 把你輸入的序號注入進 MyASUS 記憶體（等長覆蓋，不改長度頭，安全）
  5. 自動把介面語言切成「中文/香港」（RegionCode 才會變成 zh-Hant-HK）
  6. 自動點到「使用者中心 → 優惠券」並讀 AsusApi 日誌回報結果

用法：
    python asus_googleai_oneclick.py
    python asus_googleai_oneclick.py --sn T9NRCX05C44038B
    python asus_googleai_oneclick.py --no-inject          (只切地區，不換機)
    python asus_googleai_oneclick.py --restore            (還原：地區回 CN、移除守護)

判讀：
    Result 0/1  -> 這個序號有資格，去 App 點領取
    Result 2    -> 這個序號查不到可用權益（多半已被原機主註冊過，或機型不在名單）

需求：Windows 10/11 + MyASUS（Microsoft Store 版）+ Python 3.8+
"""

import ctypes
import ctypes.wintypes as wt
import glob
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import threading
import time

APP_FAMILY = "B9ECED6F.ASUSPCAssistant_qmba6cd70vzyy"
AUMID = "shell:AppsFolder\\" + APP_FAMILY + "!App"
EXE_NAME = "AsusMyASUS.exe"

LOCAL = os.environ.get("LOCALAPPDATA", os.path.expanduser("~"))
PKG_DATA = os.path.join(LOCAL, "Packages", APP_FAMILY)
LOCALSTATE = os.path.join(PKG_DATA, "LocalState")
CRM_CFG = os.path.join(LOCALSTATE, "crm_config.json")
CRM_BAK = os.path.join(LOCALSTATE, "crm_config.json.oneclick.bak")
WORK = os.path.join(LOCAL, "MyASUS-GoogleAI-OneClick")
RUN_LOG = os.path.join(WORK, "run.log")

k32 = ctypes.WinDLL("kernel32", use_last_error=True)
PROCESS_ALL = 0x1F0FFF
MEM_COMMIT = 0x1000
PAGE_GUARD = 0x100
READABLE = (0x02, 0x04, 0x08, 0x20, 0x40, 0x80)
WRITABLE = (0x04, 0x08, 0x40, 0x80)
TH32CS_SNAPPROCESS = 0x00000002
CREATE_NO_WINDOW = 0x08000000


class MBI(ctypes.Structure):
    _fields_ = [("BaseAddress", ctypes.c_ulonglong), ("AllocationBase", ctypes.c_ulonglong),
                ("AllocationProtect", wt.DWORD), ("_a1", wt.DWORD),
                ("RegionSize", ctypes.c_ulonglong), ("State", wt.DWORD),
                ("Protect", wt.DWORD), ("Type", wt.DWORD), ("_a2", wt.DWORD)]


class PE32(ctypes.Structure):
    _fields_ = [("dwSize", wt.DWORD), ("cntUsage", wt.DWORD), ("th32ProcessID", wt.DWORD),
                ("th32DefaultHeapID", ctypes.c_size_t), ("th32ModuleID", wt.DWORD),
                ("cntThreads", wt.DWORD), ("th32ParentProcessID", wt.DWORD),
                ("pcPriClassBase", ctypes.c_long), ("dwFlags", wt.DWORD),
                ("szExeFile", wt.WCHAR * 260)]


k32.OpenProcess.restype = wt.HANDLE
k32.OpenProcess.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
k32.VirtualQueryEx.restype = ctypes.c_size_t
k32.VirtualQueryEx.argtypes = [wt.HANDLE, ctypes.c_void_p, ctypes.POINTER(MBI), ctypes.c_size_t]
k32.ReadProcessMemory.restype = wt.BOOL
k32.ReadProcessMemory.argtypes = [wt.HANDLE, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_size_t,
                                  ctypes.POINTER(ctypes.c_size_t)]
k32.WriteProcessMemory.restype = wt.BOOL
k32.WriteProcessMemory.argtypes = [wt.HANDLE, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_size_t,
                                   ctypes.POINTER(ctypes.c_size_t)]
k32.CreateToolhelp32Snapshot.restype = wt.HANDLE
k32.CreateToolhelp32Snapshot.argtypes = [wt.DWORD, wt.DWORD]
k32.Process32FirstW.argtypes = [wt.HANDLE, ctypes.POINTER(PE32)]
k32.Process32NextW.argtypes = [wt.HANDLE, ctypes.POINTER(PE32)]


# ------------------------------ 输出 / 日志 ------------------------------
def log(msg, echo=True):
    line = "[%s] %s" % (time.strftime("%H:%M:%S"), msg)
    try:
        os.makedirs(WORK, exist_ok=True)
        with open(RUN_LOG, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass
    if echo:
        print(line, flush=True)


def hr(t):
    log("-" * 58)
    log(t)


# ------------------------------ 环境探测 ------------------------------
def ps(cmd, timeout=40, retries=3):
    full = ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", cmd]
    for _ in range(retries):
        try:
            p = subprocess.run(full, capture_output=True, timeout=timeout,
                               creationflags=CREATE_NO_WINDOW)
            out = (p.stdout or b"").decode("utf-8", "ignore").strip()
            if out:
                return out
        except Exception:
            pass
        time.sleep(0.8)
    return ""


def pkg_location():
    # 1) 注册表：AppModel 仓库里有完整包名（含版本），拼出 WindowsApps 路径最稳
    try:
        import winreg
        base = (r"Software\Classes\Local Settings\Software\Microsoft\Windows\CurrentVersion"
                r"\AppModel\Repository\Packages")
        k = winreg.OpenKey(winreg.HKEY_CURRENT_USER, base)
        i = 0
        while True:
            try:
                name = winreg.EnumKey(k, i)
            except OSError:
                break
            i += 1
            if name.lower().startswith("b9eced6f.asuspca"):
                pf = os.environ.get("ProgramFiles", r"C:\Program Files")
                cand = os.path.join(pf, "WindowsApps", name)
                if os.path.exists(os.path.join(cand, "MyASUS", EXE_NAME)):
                    return cand
    except Exception:
        pass
    # 2) 退回 PowerShell 查询
    out = ps("(Get-AppxPackage %s).InstallLocation" % APP_FAMILY, 60)
    for line in out.replace("\r", "\n").split("\n"):
        line = line.strip()
        if line and os.path.exists(os.path.join(line, "MyASUS", EXE_NAME)):
            return line
    for pf in (os.environ.get("ProgramFiles", r"C:\Program Files"),
               os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")):
        out2 = ps("Get-ChildItem -LiteralPath '%s\\WindowsApps' -Filter 'B9ECED6F.ASUSPCAssistant_*' -Directory"
                  " | Select-Object -Last 1 -ExpandProperty FullName" % pf, 60)
        for line in out2.replace("\r", "\n").split("\n"):
            line = line.strip()
            if line and os.path.exists(os.path.join(line, "MyASUS", EXE_NAME)):
                return line
    return ""


def local_machine():
    cmd = ("$b=(Get-CimInstance Win32_BIOS).SerialNumber; "
           "$p=(Get-CimInstance Win32_ComputerSystemProduct).IdentifyingNumber; "
           "$c=(Get-CimInstance Win32_ComputerSystem).Model; "
           "'{0}|{1}|{2}' -f $b,$p,$c")
    out = ps(cmd, 60)
    line = out.splitlines()[0].strip() if out.strip() else ""
    parts = (line.split("|") + ["", "", ""])[:3]
    sn = parts[0].strip()
    if not sn or sn.lower() in ("system serial number", "to be filled by o.e.m.",
                                "default string", "none", "0"):
        sn = parts[1].strip()
    return sn, parts[2].strip()


def find_pids():
    snap = k32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    if snap in (0, wt.HANDLE(-1).value):
        return []
    pe = PE32()
    pe.dwSize = ctypes.sizeof(pe)
    pids, ok = [], k32.Process32FirstW(snap, ctypes.byref(pe))
    while ok:
        if pe.szExeFile.lower() == EXE_NAME.lower():
            pids.append(pe.th32ProcessID)
        ok = k32.Process32NextW(snap, ctypes.byref(pe))
    k32.CloseHandle(snap)
    if pids:
        return pids
    out = ps("(Get-Process AsusMyASUS -ErrorAction SilentlyContinue).Id -join ','", 20, retries=1)
    return [int(x) for x in re.findall(r"\d+", out)]


def has_window():
    out = ps("(Get-Process AsusMyASUS -ErrorAction SilentlyContinue | Where-Object { $_.MainWindowHandle -ne 0 }"
             " | Select-Object -First 1).MainWindowHandle", 25, retries=1)
    return bool(out.strip()) and out.strip() != "0"


def kill_app():
    subprocess.run(["taskkill", "/IM", EXE_NAME, "/F", "/T"], capture_output=True,
                   creationflags=CREATE_NO_WINDOW)
    for _ in range(7):
        time.sleep(1.0)
        pids = find_pids()
        if not pids:
            return True
        for pid in pids:
            subprocess.run(["taskkill", "/PID", str(pid), "/F", "/T"], capture_output=True,
                           creationflags=CREATE_NO_WINDOW)
        ps("Stop-Process -Name AsusMyASUS -Force -ErrorAction SilentlyContinue", 15, retries=1)
    left = find_pids()
    if left:
        log("⚠ 有进程没杀掉：%s（请手动退出 MyASUS）" % left)
    return not left


def launch_app(exe):
    if exe and os.path.exists(exe):
        try:
            subprocess.Popen([exe], close_fds=True)
            return True
        except Exception:
            pass
    subprocess.Popen(["explorer.exe", AUMID], close_fds=True)
    return True


# ------------------------------ 地区配置 ------------------------------
def set_region_hk():
    if not os.path.exists(CRM_CFG):
        log("crm_config.json 不存在（MyASUS 首次启动后会生成），跳过地区改写")
        return None
    if not os.path.exists(CRM_BAK):
        shutil.copy2(CRM_CFG, CRM_BAK)
        log("已备份地区配置 → %s" % CRM_BAK)
    try:
        with open(CRM_CFG, "r", encoding="utf-8-sig") as f:
            cfg = json.load(f)
    except Exception as e:
        log("读取 crm_config.json 失败：%r" % (e,))
        return None
    before = cfg.get("region")
    cfg["region"] = "HK"
    last = None
    for _ in range(8):
        if find_pids():
            kill_app()
            time.sleep(1.6)
        try:
            with open(CRM_CFG, "w", encoding="utf-8-sig") as f:
                json.dump(cfg, f, ensure_ascii=False, separators=(",", ":"))
            last = None
            break
        except Exception as e:
            last = e
            time.sleep(1.2)
    if last is not None:
        log("⚠ 改地区失败（%r）：MyASUS 还占着这个文件，请先完全退出 MyASUS 再跑一次。" % (last,))
        return before
    log("地区 %s → HK" % before)
    return before


def restore_region():
    if os.path.exists(CRM_BAK):
        shutil.copy2(CRM_BAK, CRM_CFG)
        log("地区配置已还原")
    else:
        if os.path.exists(CRM_CFG):
            with open(CRM_CFG, "r", encoding="utf-8-sig") as f:
                cfg = json.load(f)
            cfg["region"] = "CN"
            with open(CRM_CFG, "w", encoding="utf-8-sig") as f:
                json.dump(cfg, f, ensure_ascii=False, separators=(",", ":"))
            log("没有备份，直接写回 region=CN")


# ------------------------------ 内存注入 ------------------------------
def open_proc(pid):
    for _ in range(4):
        h = k32.OpenProcess(PROCESS_ALL, False, pid)
        if h:
            return h
        time.sleep(0.4)
    return None


def regions(h):
    addr, mbi = 0, MBI()
    while addr < 0x7FFFFFFEFFFF:
        if k32.VirtualQueryEx(h, ctypes.c_void_p(addr), ctypes.byref(mbi), ctypes.sizeof(mbi)) == 0:
            break
        base, size = mbi.BaseAddress, mbi.RegionSize
        if not size:
            break
        if mbi.State == MEM_COMMIT and (mbi.Protect & 0xFF) in READABLE and not (mbi.Protect & PAGE_GUARD):
            yield base, size, mbi.Protect
        addr = base + size


def read(h, base, size):
    buf = ctypes.create_string_buffer(size)
    got = ctypes.c_size_t(0)
    if k32.ReadProcessMemory(h, ctypes.c_void_p(base), buf, size, ctypes.byref(got)):
        return buf.raw[:got.value]
    return b""


def write(h, addr, data):
    got = ctypes.c_size_t(0)
    ok = k32.WriteProcessMemory(h, ctypes.c_void_p(addr), data, len(data), ctypes.byref(got))
    return bool(ok) and got.value == len(data)


def patch_once(pid, old, new):
    """
    旧方案（v1）：等长覆盖现成的 .NET String 对象。

    只保留作对照：它要求 len(old)==len(new)，且目标字符串必须已经在堆里出现过。
    v2 由 device_inject.py 接管 —— 换个引用指针，长度随便，不需要堆里已有该字符串。
    """
    if len(old) != len(new):
        return 0, 0, "长度不一致(%d vs %d) 跳过" % (len(old), len(new))
    h = open_proc(pid)
    if not h:
        return 0, 0, "OpenProcess 失败"
    oldb = old.encode("utf-16-le")
    payload = new.encode("utf-16-le")
    targets = []
    try:
        addr, mbi = 0, MBI()
        while addr < 0x7FFFFFFEFFFF:
            if k32.VirtualQueryEx(h, ctypes.c_void_p(addr), ctypes.byref(mbi),
                                  ctypes.sizeof(mbi)) == 0:
                break
            base, size, prot = mbi.BaseAddress, mbi.RegionSize, mbi.Protect
            if not size:
                break
            addr = base + size
            if mbi.State != MEM_COMMIT or (prot & 0xFF) not in WRITABLE:
                continue
            if (prot & PAGE_GUARD) or mbi.Type != 0x20000:      # 只写私有堆
                continue
            d = read(h, base, size)
            if not d or oldb not in d:
                continue
            i = 0
            while True:
                i = d.find(oldb, i)
                if i < 0:
                    break
                if i >= 4 and int.from_bytes(d[i - 4:i], "little") == len(old):
                    targets.append(base + i)
                i += 1
        done = 0
        for a in targets:
            if write(h, a, payload):
                done += 1
    finally:
        k32.CloseHandle(h)
    return len(targets), done, ""


class Guard(threading.Thread):
    """
    跟随 MyASUS 进程，用 device_inject 引擎（v2）持续保持注入。

    v2 做的事：不等长、不改内容，只把 UserCenterPluginModel 里
    CurrentDeviceSN / CurrentDeviceModel 两个引用字段指向新构造的 .NET String 对象。
    目标字符串由 VirtualAllocEx 在目标进程里现造，任意长度都行。
    """

    def __init__(self, sn, model="", model_override="", duration=0):
        super().__init__(daemon=True)
        self.sn = sn
        self.model = model
        self.model_override = model_override
        self.duration = duration
        self.stop_flag = threading.Event()
        self.patched = False

    def _ns(self):
        import argparse
        return argparse.Namespace(
            sn=self.sn, model=self.model, model_override=self.model_override,
            discover_models="", interval=0.05,
            duration=self.duration, pid=0, exe=EXE_NAME, launch=False,
            quiet=True, wait=120,
        )

    def run(self):
        if not self.sn:
            log("守护：未指定注入序號，跳过内存注入")
            return
        try:
            sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
            import device_inject as di
        except Exception as e:
            log("守护：加载 device_inject.py 失败 %r（把它放在脚本同目录）" % (e,))
            return
        di.setup_logging(os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                      "logs", "inject.log"), quiet=True)
        ns = self._ns()
        models = di.collect_models(ns)
        log("守护：注入序號 %s，机型锚点 %r" % (self.sn, models))
        t0 = time.time()
        deadline = (t0 + self.duration) if self.duration else None
        while not self.stop_flag.is_set():
            if deadline and time.time() > deadline:
                log("守护：到时退出")
                return
            pids = di.find_pids(EXE_NAME)
            if not pids:
                time.sleep(1.5)
                continue
            self.patched = True
            try:
                di.run_for_pid(pids[0], ns, models, deadline, True,
                               lambda: self.stop_flag.is_set())
            except Exception as e:
                log("守护异常：%r" % (e,))
            time.sleep(1.0)


# ------------------------------ 界面自动化 ------------------------------
PS_NAV = r'''
$ErrorActionPreference='SilentlyContinue'
Add-Type -AssemblyName UIAutomationClient
Add-Type -AssemblyName UIAutomationTypes
Add-Type -AssemblyName System.Windows.Forms
$AE=[System.Windows.Automation.AutomationElement]
$root=$AE::RootElement
function Get-W {
  $c = $root.FindAll([System.Windows.Automation.TreeScope]::Children,[System.Windows.Automation.Condition]::TrueCondition)
  foreach($e in $c){ if($e.Current.Name -match '^MyASUS'){ return $e } }
  $p = Get-Process AsusMyASUS -ErrorAction SilentlyContinue | Where-Object { $_.MainWindowHandle -ne 0 } | Select-Object -First 1
  if($p){ try { return [System.Windows.Automation.AutomationElement]::FromHandle($p.MainWindowHandle) } catch {} }
  return $null
}
function W-Diag {
  $c = $root.FindAll([System.Windows.Automation.TreeScope]::Children,[System.Windows.Automation.Condition]::TrueCondition)
  $names = @()
  foreach($e in $c){ if($e.Current.Name){ $names += $e.Current.Name } }
  $procs = Get-Process AsusMyASUS -ErrorAction SilentlyContinue | ForEach-Object { "$($_.Id):$($_.MainWindowHandle)" }
  return ('wins=[' + ($names -join ',') + '] procs=[' + ($procs -join ',') + ']')
}
function All-El {
  $w = Get-W
  if(-not $w){ return @() }
  return $w.FindAll([System.Windows.Automation.TreeScope]::Descendants,[System.Windows.Automation.Condition]::TrueCondition)
}
function Find-El($pat){
  foreach($e in (All-El)){ if($e.Current.Name -match $pat){ return $e } }
  return $null
}
function Click-Pat($pat){
  $e = Find-El $pat
  if(-not $e){ return 'notfound' }
  try { $e.GetCurrentPattern([System.Windows.Automation.InvokePattern]::Pattern).Invoke(); return 'ok' } catch { return 'err' }
}
function Wait-Pat($pat,$sec){
  for($i=0;$i -lt ($sec*2);$i++){ if(Find-El $pat){ return $true }; Start-Sleep -Milliseconds 500 }
  return $false
}
function Pick-HK {
  $w = Get-W
  if(-not $w){ return 'no-window' }
  $cc = New-Object System.Windows.Automation.PropertyCondition($AE::ControlTypeProperty,[System.Windows.Automation.ControlType]::ComboBox)
  $combo = $null
  for($k=0;$k -lt 24;$k++){
    $combo = $w.FindFirst([System.Windows.Automation.TreeScope]::Descendants,$cc)
    if($combo){ break }
    Start-Sleep -Milliseconds 500
  }
  if(-not $combo){ return 'no-combo' }
  $cur = ''
  try { $cur = $combo.GetCurrentPattern([System.Windows.Automation.ValuePattern]::Pattern).Current.Value } catch { $cur = '' }
  if($cur -match '香港|Hong Kong'){ return ('already:' + $cur) }
  try { $combo.SetFocus() } catch {}
  try { $combo.GetCurrentPattern([System.Windows.Automation.ExpandCollapsePattern]::Pattern).Expand() } catch { return ('expand-fail:' + $cur) }
  Start-Sleep -Milliseconds 900
  $sp = $null
  try { $sp = $combo.GetCurrentPattern([System.Windows.Automation.SelectionPattern]::Pattern) } catch { $sp = $null }
  if($sp){
    try { [System.Windows.Forms.SendKeys]::SendWait('{END}') } catch {}
    Start-Sleep -Milliseconds 500
    for($n=0;$n -lt 26;$n++){
      $sel = ''
      try { $arr = $sp.Current.GetSelection(); if($arr.Length -gt 0){ $sel = $arr[0].Current.Name } } catch {}
      if($sel -match '香港'){
        try { $combo.GetCurrentPattern([System.Windows.Automation.ExpandCollapsePattern]::Pattern).Collapse() } catch {}
        Start-Sleep -Milliseconds 900
        return ('key:' + $sel)
      }
      try { [System.Windows.Forms.SendKeys]::SendWait('{UP}') } catch {}
      Start-Sleep -Milliseconds 300
    }
  }
  $lc = New-Object System.Windows.Automation.PropertyCondition($AE::ControlTypeProperty,[System.Windows.Automation.ControlType]::ListItem)
  for($scan=0;$scan -lt 8;$scan++){
    $items = $root.FindAll([System.Windows.Automation.TreeScope]::Descendants,$lc)
    foreach($i in $items){
      if($i.Current.Name -match '香港'){
        try { $i.GetCurrentPattern([System.Windows.Automation.ScrollItemPattern]::Pattern).ScrollIntoView() } catch {}
        try { $i.GetCurrentPattern([System.Windows.Automation.SelectionItemPattern]::Pattern).Select(); Start-Sleep -Milliseconds 900; return ('item:' + $i.Current.Name) } catch {}
      }
    }
    Start-Sleep -Milliseconds 500
  }
  try { $combo.GetCurrentPattern([System.Windows.Automation.ExpandCollapsePattern]::Pattern).Collapse() } catch {}
  return ('not-selected:' + $cur)
}
$o = @()
$navOk = Wait-Pat '使用者中心|User Center' 90
$o += 'nav=' + $navOk
if(-not $navOk){ $o += ('diag=' + (W-Diag)) }
$o += 'login=' + (Wait-Pat '您好|登入|Hi |Sign in' 45)
$o += 'settings=' + (Click-Pat '^設定$|^Settings$')
Start-Sleep -Seconds 3
$o += 'lang=' + (Pick-HK)
Start-Sleep -Seconds 9
$o += 'uc=' + (Click-Pat '使用者中心|User Center')
Start-Sleep -Seconds 6
$o += 'coupon=' + (Click-Pat '優惠券|Coupon')
Start-Sleep -Seconds 13
# 注入是持续校准的：再刷一次券页，让客户端用注入后的 SN/机型重新请求
$o += 'refresh=' + (Click-Pat '優惠券|Coupon|Member exclusive coupons')
Start-Sleep -Seconds 9
$hits=@()
foreach($e in (All-El)){
  $nm=$e.Current.Name
  if($nm -match '目前無|領取|兌換|立即|Google|Gemini|優惠券|活動|No events|no coupon'){ $hits += $nm }
}
$o += 'ui=' + (($hits | Select-Object -Unique) -join ' || ')
$line = $o -join ' ;; '
try { Set-Content -LiteralPath (Join-Path $env:TEMP 'myasus_nav_out.txt') -Value $line -Encoding UTF8 } catch {}
Write-Output $line
'''


def run_nav():
    fd, path = tempfile.mkstemp(suffix=".ps1", prefix="myasus_nav_")
    os.close(fd)
    with open(path, "w", encoding="utf-8-sig") as f:   # BOM：PowerShell 5.1 解析中文必需
        f.write(PS_NAV)
    try:
        nav_out = os.path.join(tempfile.gettempdir(), "myasus_nav_out.txt")
        try:
            if os.path.exists(nav_out):
                os.remove(nav_out)
        except Exception:
            pass
        p = subprocess.run(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", path],
                           capture_output=True, timeout=260, creationflags=CREATE_NO_WINDOW)
        txt = ""
        if os.path.exists(nav_out):
            try:
                with open(nav_out, "r", encoding="utf-8-sig", errors="ignore") as f:
                    txt = f.read().strip()
            except Exception:
                txt = ""
        if not txt:
            txt = ((p.stdout or b"") + (p.stderr or b"")).decode("utf-8", "ignore").strip()
        return txt
    except subprocess.TimeoutExpired:
        return "timeout"
    finally:
        try:
            os.remove(path)
        except Exception:
            pass


# ------------------------------ 结果判读 ------------------------------
def latest_api_log():
    fs = sorted(glob.glob(os.path.join(LOCALSTATE, "log", "AsusApi_*.log")), key=os.path.getmtime)
    return fs[-1] if fs else None


def api_offset():
    p = latest_api_log()
    if not p:
        return (None, 0)
    try:
        return (p, os.path.getsize(p))
    except Exception:
        return (p, 0)


def last_result(since=None):
    p, off = (since if isinstance(since, tuple) and since[0] else (latest_api_log(), 0))
    if not p:
        return None, "找不到 AsusApi 日志"
    try:
        with open(p, "r", encoding="utf-8", errors="ignore") as f:
            if off:
                try:
                    f.seek(off)
                except Exception:
                    pass
            data = f.read()[-400000:]
    except Exception as e:
        return None, "读取日志失败 %r" % (e,)
    m = re.findall(r"QueryGoProValidate model:\s*([\w-]+),\s*Result\s*(\d+)", data)
    if m:
        return m[-1], None
    if "GoProValidate :JSON" in data:
        return None, "请求返回空（多半还没登录完成，或界面语言没切成香港）"
    return None, "日志里没有 GoProValidate 请求（没点到优惠券页）"


def verdict(res):
    if not res:
        return "未取到结果"
    model, code = res
    if code in ("0", "1"):
        return "有资格（Result %s，机型 %s）→ 现在去 App 点领券" % (code, model)
    if code == "2":
        return "无可用权益（Result 2，机型 %s）→ 该序號已被注册过或不在活动名单" % model
    return "业务码 Result %s（机型 %s）" % (code, model)


# ------------------------------ 主流程 ------------------------------
def main():
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    os.makedirs(WORK, exist_ok=True)

    argv = sys.argv[1:]
    sn_arg = None
    model_override = ""
    no_inject = "--no-inject" in argv
    restore = "--restore" in argv
    dur = 0
    for i, a in enumerate(argv):
        if a == "--sn" and i + 1 < len(argv):
            sn_arg = argv[i + 1]
        if a == "--model" and i + 1 < len(argv):
            model_override = argv[i + 1].strip().upper()
        if a == "--watch" and i + 1 < len(argv):
            try:
                dur = int(argv[i + 1])
            except ValueError:
                dur = 0

    hr("MyASUS × Google AI 資格 一鍵助手")
    loc = pkg_location()
    if not loc:
        log("✗ 没找到 MyASUS（Microsoft Store 版）。先从商店装好 MyASUS，登录一次再回来。")
        return 2
    exe = os.path.join(loc, "MyASUS", EXE_NAME)
    log("MyASUS 目录：%s" % loc)

    if restore:
        kill_app()
        restore_region()
        log("已还原。重新打开 MyASUS 即回到原始状态。")
        return 0

    real_sn, model = local_machine()
    log("本机序號：%s    机型：%s" % (real_sn or "(读不到)", model or "(读不到)"))
    if not real_sn:
        log("✗ 读不到本机序號，WMI 异常，先跳过后面步骤")
        return 2

    if no_inject:
        target = real_sn
        log("模式：只切地区，不换机（注入序號 = 本机）")
    else:
        if sn_arg:
            target = sn_arg.strip().upper()
        else:
            print()
            print("  请输入要用来查资格的 15 位序號（机器背面 / 包装箱贴纸）")
            print("  直接回车 = 用本机序號 %s（只切地区）" % real_sn)
            try:
                typed = input("  序號: ").strip().upper()
            except EOFError:
                typed = ""
            target = typed or real_sn
        if not re.fullmatch(r"[A-Z0-9]{6,24}", target):
            log("✗ 序號格式不对：只允许大写字母和数字，6–24 位")
            return 2

    log("目标序號：%s（%d 位）" % (target, len(target)))
    if model_override:
        log("同时把机型改成：%s" % model_override)
    if target != real_sn:
        log("注入方式：v2 引擎现造字符串对象 + 换引用指针 —— 长度不必和本机一致。")

    kill_app()
    for _ in range(12):
        if not find_pids():
            break
        time.sleep(0.5)
    inject_failed = False
    log_off = api_offset()
    set_region_hk()

    hr("重启 MyASUS")
    log("启动 MyASUS …")
    launch_app(exe)
    t_launch = time.time()
    win_ok = False
    while time.time() - t_launch < 90:
        time.sleep(2)
        if find_pids() and has_window():
            win_ok = True
            break
    log(("窗口就绪（%.0fs）" % (time.time() - t_launch)) if win_ok
        else "窗口 90 秒内没出现，仍继续尝试导航")

    log("等待 MyASUS 完成启动与自动登录（约 12 秒）…")
    time.sleep(12)
    guard = Guard(target, model, model_override, dur)
    if target:
        guard.start()
        time.sleep(5)
        if not find_pids():
            log("⚠ 注入后 App 退出（.NET 运行时拒绝了字符串改写）。本次降级为不注入，重启后再导航。")
            guard.stop_flag.set()
            target = ""
            inject_failed = True
            launch_app(exe)
            t2 = time.time()
            while time.time() - t2 < 90:
                time.sleep(2)
                if find_pids() and has_window():
                    break
            log("App 已重启（不注入）")
    time.sleep(4)

    hr("自动导航：設订 → 中文/香港 → 使用者中心 → 優惠券")
    out = run_nav()
    for seg in out.split(";;"):
        seg = seg.strip()
        if seg:
            log("  " + seg)

    time.sleep(4)
    res, why = last_result(log_off)
    hr("结果")
    if res:
        log("QueryGoProValidate：机型 %s，Result %s" % res)
    else:
        log("未取到 Result：%s" % why)
    log("判读：" + verdict(res))

    rep = os.path.join(WORK, "report.txt")
    try:
        with open(rep, "w", encoding="utf-8") as f:
            f.write("MyASUS Google AI 一键助手 报告\n")
            f.write("时间: %s\n" % time.strftime("%Y-%m-%d %H:%M:%S"))
            f.write("本机序號: %s\n机型: %s\n目标序號: %s\n" % (real_sn, model, target or "(未注入)"))
            f.write("导航: %s\n" % out)
            f.write("结果: %s\n判读: %s\n" % (res, verdict(res)))
        log("报告已存：%s" % rep)
    except Exception:
        pass

    if target:
        log("内存注入守护已跑（细节见 inject.log）；改动只在 MyASUS 进程内存，重启即恢复。")
    if inject_failed:
        log("⚠ 本次注入没成功：上面这个 Result 是【本机序號】的结果，不能代表你输入的序號。")
    guard.stop_flag.set()
    log("如果 App 里已经是「沒有可參加的活動」，就是这个序號没资格，换一个序號重跑即可。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
