# -*- coding: utf-8 -*-
"""
MyASUS 兑换 worker  redeem_worker.py
====================================

把「点 Redeem → 填 Check Number → 提交 → 等结果 → 抓激活链接」这条链路跑成循环。

为什么是 PowerShell 而不是纯 Python
------------------------------------
MyASUS 是 WinUI/UWP，控件树要走 UI Automation。PowerShell 自带
UIAutomationClient / UIAutomationTypes 两套 .NET 程序集，不用装 pywin32/comtypes；
Python 只负责参数、进程、注入守护和结果落盘。

控件（MyASUS 4.0.82.0 实测）
---------------------------
    RedeemItemButton          AutomationId  券上的 Redeem 按钮
    CnTF                      AutomationId  Check Number 输入框
    SubmitBtn                 AutomationId  提交
    OKBtn                     AutomationId  结果弹窗确定
    「使用者中心 / User Center」            Name  侧栏
    「會員專屬優惠券 / Member exclusive coupons」 Name  券页

成功文案：successful | Success! | Redeem code | redeem code | Congratulations |
          Open Google | Redemption complete
失败文案：Redemption failed | backend | Error message | Please try again | 發生錯誤

成功之后客户端会把 Google 兑换链接放进剪贴板，worker 读出来存成
activation_link_<SN>.txt，并打印 ACTIVATION_LINK=...

用法
----
    python redeem_worker.py --cn FLD7 --sn T9NRCX05C44038B --model FA608PM
    python redeem_worker.py --cn FLD7 --sn XXX --attempts 20 --interval 0.3
    python redeem_worker.py --cn FLD7 --sn XXX --dry-run      # 只确认控件在，不点
    python redeem_worker.py --cn FLD7 --sn XXX --ps1-only     # 只生成 ps1

    --no-engine   不自动起 device_inject 守护（已经在别处跑着时用）
    Ctrl+C        停：写 stop 文件，当前一轮结束后退出

前置
----
* MyASUS 已登录，并且停在「使用者中心 → 會員專屬優惠券」页
* 已用 device_inject.py 把目标 SN / 机型注入好（本脚本默认会帮你起引擎）
* Check Number 是 4 字符（例：FLD7 / GM5HG0A 里取前 4 位那种，按机型不同）
"""
import argparse
import csv
import glob
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import xml.etree.ElementTree as ET
import zipfile

from state_cache import DeviceStateCache, format_state_summary, should_process_device

HERE = os.path.dirname(os.path.abspath(sys.executable if getattr(sys, "frozen", False) else __file__))
STOP_FILE = os.path.join(HERE, "redeem.stop")
LOG_FILE = os.path.join(HERE, "redeem_worker.log")
ENGINE = os.path.join(HERE, "device_inject.py")
DEFAULT_DEVICES_FILE = os.path.join(HERE, "devices.txt")
DEFAULT_OUTPUT_CSV = os.path.join(HERE, "asus-gemini", "asus subscriptuon gemini.csv")
DEFAULT_STATE_FILE = os.path.join(HERE, "device_state.json")
ELIGIBLE_MODELS_FILE = os.path.join(os.path.dirname(HERE), "eligible_models.json")

PS_TEMPLATE = r'''
param(
  [Parameter(Mandatory=$true)][string]$cn,
  [string]$sn = '',
  [int]$maxAttempts = 0,
  [double]$interval = 0.3,
  [double]$submitDelay = 0.8,
  [string]$stopFile = '',
  [string]$outDir = '',
  [string]$expectedSub = '',
  [int]$reloadWaitSec = 12,
  [double]$postRegWaitSec = 8.0,
  [int]$transientRetries = 2,
  [double]$transientDelay = 8.0,
  [switch]$skipRegistration,
  [switch]$forceReload,
  [switch]$dryRun
)
$ErrorActionPreference = 'SilentlyContinue'
try { [Console]::OutputEncoding = [System.Text.Encoding]::UTF8 } catch {}
Add-Type -AssemblyName UIAutomationClient
Add-Type -AssemblyName UIAutomationTypes
Add-Type -TypeDefinition @"
using System;
using System.Runtime.InteropServices;
public static class WinClick {
    [DllImport("user32.dll")] public static extern bool SetForegroundWindow(IntPtr hWnd);
    [DllImport("user32.dll")] public static extern bool SetCursorPos(int X, int Y);
    [DllImport("user32.dll")] public static extern void mouse_event(uint dwFlags, int dx, int dy, uint dwData, UIntPtr dwExtraInfo);
    public static void ClickAt(IntPtr hwnd, int x, int y) {
        if (hwnd != IntPtr.Zero) { SetForegroundWindow(hwnd); System.Threading.Thread.Sleep(120); }
        SetCursorPos(x, y);
        System.Threading.Thread.Sleep(60);
        mouse_event(0x0002, 0, 0, 0, UIntPtr.Zero);
        System.Threading.Thread.Sleep(40);
        mouse_event(0x0004, 0, 0, 0, UIntPtr.Zero);
    }
}
"@

$AE = [System.Windows.Automation.AutomationElement]
$TW = [System.Windows.Automation.TreeWalker]::ControlViewWalker
$SUCCESS_PAT = 'successful|Success!|Success |Redeem code|redeem code|Congratulations|Open Google|Redemption complete|兌換成功|兑换成功'
$FAIL_PAT    = 'Redemption failed|backend|Error message|Please try again|cannot find this registered product|not registered|伺服器發生問題|伺服器发生问题|無法兌換|无法兑换|錯誤訊息|错误讯息|稍後重試|稍后重试|已兌換|已兑换|已領取|已领取|發生錯誤|发生错误'

function Log([string]$m) {
  [Console]::Out.WriteLine(('[{0}] {1}' -f (Get-Date -Format 'HH:mm:ss'), $m))
  [Console]::Out.Flush()
}

function Get-Win {
  $p = Get-Process AsusMyASUS -ErrorAction SilentlyContinue |
       Where-Object { $_.MainWindowHandle -ne 0 } | Select-Object -First 1
  if (-not $p) { return $null }
  return $AE::FromHandle($p.MainWindowHandle)
}

function By-Id($w, [string]$id) {
  if (-not $w) { return $null }
  $c = New-Object System.Windows.Automation.PropertyCondition($AE::AutomationIdProperty, $id)
  return $w.FindFirst([System.Windows.Automation.TreeScope]::Descendants, $c)
}

function Is-Visible($el) {
  if (-not $el) { return $false }
  try {
    if ($el.Current.IsOffscreen) { return $false }
    if ($el.Current.BoundingRectangle.Width -le 0 -or $el.Current.BoundingRectangle.Height -le 0) { return $false }
    return $true
  } catch { return $false }
}

function By-VisibleId($w, [string]$id) {
  $c = New-Object System.Windows.Automation.PropertyCondition($AE::AutomationIdProperty, $id)
  if ($w) {
    $all = $w.FindAll([System.Windows.Automation.TreeScope]::Descendants, $c)
    for ($i = 0; $i -lt $all.Count; $i++) {
      if (Is-Visible $all.Item($i)) { return $all.Item($i) }
    }
  }
  $p = Get-Process AsusMyASUS -ErrorAction SilentlyContinue |
       Where-Object { $_.MainWindowHandle -ne 0 } | Select-Object -First 1
  if ($p) {
    $pc = New-Object System.Windows.Automation.PropertyCondition($AE::ProcessIdProperty, [int]$p.Id)
    $wins = $AE::RootElement.FindAll([System.Windows.Automation.TreeScope]::Children, $pc)
    for ($wi = 0; $wi -lt $wins.Count; $wi++) {
      $all2 = $wins.Item($wi).FindAll([System.Windows.Automation.TreeScope]::Descendants, $c)
      for ($j = 0; $j -lt $all2.Count; $j++) {
        if (Is-Visible $all2.Item($j)) { return $all2.Item($j) }
      }
    }
  }
  return $null
}

function Set-FieldText($fieldEl, [string]$val) {
  if (-not $fieldEl) { return $null }
  $targets = @($fieldEl)
  $ec = New-Object System.Windows.Automation.PropertyCondition($AE::ControlTypeProperty, [System.Windows.Automation.ControlType]::Edit)
  $inner = $fieldEl.FindFirst([System.Windows.Automation.TreeScope]::Descendants, $ec)
  if ($inner) { $targets += $inner }
  foreach ($t in $targets) {
    try {
      $vp = $t.GetCurrentPattern([System.Windows.Automation.ValuePattern]::Pattern)
      $vp.SetValue($val)
      Start-Sleep -Milliseconds ([int]($submitDelay * 1000))
      return $vp.Current.Value
    } catch {}
  }
  return $null
}

function Complete-SnRegistrationDialog([string]$targetSn, [string]$targetCn = '') {
  if (-not $targetSn) {
    Log 'reg dialog: no SN provided, skipping SnTF input'
    return 'no-sn'
  }
  $snBox = $null
  for ($k = 0; $k -lt 25; $k++) {
    Start-Sleep -Milliseconds 300
    $w = Get-Win
    $snBox = By-VisibleId $w 'SnTF'
    if ($snBox) { break }
    $okImmediate = By-VisibleId $w 'RegisterSuccessOkButton'
    if (-not $okImmediate) { $okImmediate = By-VisibleId $w 'RegisterSuccessOkButton2' }
    if ($okImmediate) {
      Log 'reg dialog: instant registration succeeded without SnTF'
      Hit $okImmediate
      Start-Sleep -Milliseconds 600
      return 'success'
    }
    $okDlg0 = By-VisibleId $w 'OKBtn'
    if ($okDlg0) {
      Log 'reg dialog: dismissed immediate OKBtn dialog'
      Hit $okDlg0
      Start-Sleep -Milliseconds 500
      return 'ok-dialog'
    }
  }

  if (-not $snBox) {
    Log 'reg dialog: SnTF input not found'
    return 'no-sntf'
  }

  $rbSn = Set-FieldText $snBox $targetSn
  Log ('reg dialog: filled SnTF={0} (readback={1})' -f $targetSn, $rbSn)

  $w = Get-Win
  $cnBoxOnReg = By-VisibleId $w 'CnTF'
  if ($cnBoxOnReg -and $targetCn) {
    $rbCn = Set-FieldText $cnBoxOnReg $targetCn
    Log ('reg dialog: filled CnTF={0} (readback={1})' -f $targetCn, $rbCn)
  }

  $regSubmit = $null
  for ($k = 0; $k -lt 10; $k++) {
    $w = Get-Win
    $regSubmit = By-VisibleId $w 'SubmitBtn'
    if ($regSubmit -and $regSubmit.Current.IsEnabled) { break }
    Start-Sleep -Milliseconds 200
  }
  if (-not $regSubmit) {
    Log 'reg dialog: SubmitBtn not found; closing dialog'
    $cancel0 = By-VisibleId (Get-Win) 'CancelBtn'
    if ($cancel0) { Hit $cancel0; Start-Sleep -Milliseconds 300 }
    return 'no-submit'
  }

  Log ('reg dialog: clicking SubmitBtn (enabled={0})' -f $regSubmit.Current.IsEnabled)
  Hit $regSubmit

  $goneTicks = 0
  for ($k = 0; $k -lt 30; $k++) {
    Start-Sleep -Milliseconds 400
    $w = Get-Win
    $succOk = By-VisibleId $w 'RegisterSuccessOkButton'
    if (-not $succOk) { $succOk = By-VisibleId $w 'RegisterSuccessOkButton2' }
    if ($succOk) {
      Log 'reg dialog: registration succeeded; clicking RegisterSuccessOkButton'
      Hit $succOk
      Start-Sleep -Milliseconds 600
      return 'success'
    }

    $tryCancel = By-VisibleId $w 'RegisterTryAgainCancelButton'
    $tryOk = By-VisibleId $w 'RegisterTryAgainOkButton'
    if ($tryCancel -or $tryOk) {
      $errTitle = By-Id $w 'RegisterTryAgainTitleTextBlock'
      $errMsg = By-Id $w 'RegisterTryAgainTextBlock'
      $msgTxt = @()
      if ($errTitle -and $errTitle.Current.Name) { $msgTxt += $errTitle.Current.Name }
      if ($errMsg -and $errMsg.Current.Name) { $msgTxt += $errMsg.Current.Name }
      Log ('reg dialog: registration failed ({0})' -f (($msgTxt -join ' | ')))
      if ($tryCancel) {
        Hit $tryCancel
      } else {
        Hit $tryOk
        Start-Sleep -Milliseconds 300
        $cancelBtn = By-VisibleId (Get-Win) 'CancelBtn'
        if ($cancelBtn) { Hit $cancelBtn }
      }
      Start-Sleep -Milliseconds 500
      return 'failed'
    }

    $okPopup = By-VisibleId $w 'OKBtn'
    if ($okPopup) {
      Log 'reg dialog: dismissing OKBtn popup'
      Hit $okPopup
      Start-Sleep -Milliseconds 500
      return 'ok-dialog'
    }

    if ((-not (By-VisibleId $w 'SnTF')) -and (-not (By-VisibleId $w 'SubmitBtn'))) {
      $goneTicks++
      if ($goneTicks -ge 2) {
        Log 'reg dialog: closed after submit'
        return 'closed'
      }
    } else {
      $goneTicks = 0
    }
  }

  $cancelEnd = By-VisibleId (Get-Win) 'CancelBtn'
  if ($cancelEnd) { Hit $cancelEnd; Start-Sleep -Milliseconds 300 }
  Log 'reg dialog: result wait timeout'
  return 'timeout'
}

function All-By-Id($w, [string]$id) {
  if (-not $w) { return @() }
  $c = New-Object System.Windows.Automation.PropertyCondition($AE::AutomationIdProperty, $id)
  $res = $w.FindAll([System.Windows.Automation.TreeScope]::Descendants, $c)
  $out = @()
  for ($i = 0; $i -lt $res.Count; $i++) { $out += $res.Item($i) }
  return $out
}

function By-Name($w, [string]$pat) {
  if (-not $w) { return $null }
  $all = $w.FindAll([System.Windows.Automation.TreeScope]::Descendants,
                    [System.Windows.Automation.Condition]::TrueCondition)
  for ($i = 0; $i -lt $all.Count; $i++) {
    if ($all.Item($i).Current.Name -match $pat) { return $all.Item($i) }
  }
  return $null
}

function All-Wins {
  $wins = @()
  $p = Get-Process AsusMyASUS -ErrorAction SilentlyContinue |
       Where-Object { $_.MainWindowHandle -ne 0 } | Select-Object -First 1
  if (-not $p) { return $wins }
  $pc = New-Object System.Windows.Automation.PropertyCondition($AE::ProcessIdProperty, [int]$p.Id)
  $top = $AE::RootElement.FindAll([System.Windows.Automation.TreeScope]::Children, $pc)
  for ($i = 0; $i -lt $top.Count; $i++) { $wins += $top.Item($i) }
  if ($wins.Count -eq 0) { $wins += $AE::FromHandle($p.MainWindowHandle) }
  return $wins
}

function All-VisibleNames {
  $out = @()
  foreach ($win in (All-Wins)) {
    $all = $win.FindAll([System.Windows.Automation.TreeScope]::Descendants,
                        [System.Windows.Automation.Condition]::TrueCondition)
    for ($i = 0; $i -lt $all.Count; $i++) {
      $el = $all.Item($i)
      $n = $el.Current.Name
      if ($n -and (Is-Visible $el)) { $out += $n }
    }
  }
  return $out
}

function Hit($e) {
  if (-not $e) { return }
  try { $e.GetCurrentPattern([System.Windows.Automation.ScrollItemPattern]::Pattern).ScrollIntoView() } catch {}
  try { $e.GetCurrentPattern([System.Windows.Automation.InvokePattern]::Pattern).Invoke() } catch {}
}

function Names($w) {
  $out = @()
  if (-not $w) { return $out }
  $all = $w.FindAll([System.Windows.Automation.TreeScope]::Descendants,
                    [System.Windows.Automation.Condition]::TrueCondition)
  for ($i = 0; $i -lt $all.Count; $i++) {
    $n = $all.Item($i).Current.Name
    if ($n) { $out += $n }
  }
  return $out
}

function Card-Text($w, $btn) {
  if (-not $btn) { return '' }
  $winW = 1200
  try { if ($w -and $w.Current.BoundingRectangle.Width -gt 0) { $winW = $w.Current.BoundingRectangle.Width } } catch {}
  $cur = $btn
  $best = ''
  for ($depth = 0; $depth -lt 6; $depth++) {
    try { $parent = $TW.GetParent($cur) } catch { $parent = $null }
    if (-not $parent) { break }
    try {
      $pw = $parent.Current.BoundingRectangle.Width
      # Stop before climbing into the split-view holding both Left list and Right detail pane
      if ($pw -gt ($winW * 0.62)) { break }
    } catch {}
    $cur = $parent
    $txt = ((Names $cur) -join ' | ')
    if ($txt.Length -ge 8) { $best = $txt }
  }
  return $best
}

function Dialog-Text($w, $btnEl) {
  $dtxt = Card-Text $w $btnEl
  if ($dtxt) { return $dtxt }
  return ''
}

function Matches-ExpectedSub([string]$txt, [string]$sub) {
  if (-not $txt) { return $false }
  if ($txt -notmatch 'Google|Gemini') { return $false }
  if (-not $sub) { return $true }
  $clean = $txt -replace 'GoPro', ''
  if ($sub -eq 'pro')  { return ($clean -match 'Google\s*AI\s*Pro|Gemini[^\r\n|]*Pro|\bPro\b') }
  if ($sub -eq 'plus') { return ($clean -match 'Google\s*AI\s*Plus|Gemini[^\r\n|]*Plus|\bPlus\b') }
  return $true
}

function Select-LeftCouponItem($w, [string]$sub) {
  if (-not $w) { return $false }
  $winRect = $w.Current.BoundingRectangle
  $maxLeftX = $winRect.Left + ($winRect.Width * 0.56)

  # 1. Try ListItem controls on the left coupon list first
  $lc = New-Object System.Windows.Automation.PropertyCondition($AE::ControlTypeProperty, [System.Windows.Automation.ControlType]::ListItem)
  $items = $w.FindAll([System.Windows.Automation.TreeScope]::Descendants, $lc)
  for ($i = 0; $i -lt $items.Count; $i++) {
    $li = $items.Item($i)
    if (-not (Is-Visible $li)) { continue }
    $r = $li.Current.BoundingRectangle
    if ($r.Left -gt $maxLeftX) { continue }
    $txt = (@($li.Current.Name) + @(Names $li)) -join ' | '
    if (Matches-ExpectedSub $txt $sub) {
      Log ('selecting left coupon ListItem: {0}' -f ($txt.Substring(0, [Math]::Min(80, $txt.Length))))
      try { $li.GetCurrentPattern([System.Windows.Automation.ScrollItemPattern]::Pattern).ScrollIntoView() } catch {}
      $didSelect = $false
      try { $li.GetCurrentPattern([System.Windows.Automation.SelectionItemPattern]::Pattern).Select(); $didSelect = $true } catch {}
      if (-not $didSelect) {
        try { $li.GetCurrentPattern([System.Windows.Automation.InvokePattern]::Pattern).Invoke(); $didSelect = $true } catch {}
      }
      if (-not $didSelect) {
        $p = Get-Process AsusMyASUS -ErrorAction SilentlyContinue | Where-Object { $_.MainWindowHandle -ne 0 } | Select-Object -First 1
        $hwnd = if ($p) { $p.MainWindowHandle } else { [IntPtr]::Zero }
        $r2 = $li.Current.BoundingRectangle
        [WinClick]::ClickAt($hwnd, [int]($r2.Left + $r2.Width / 2), [int]($r2.Top + $r2.Height / 2))
      }
      return $true
    }
  }

  # 2. Fallback: find visible element on the left list matching Google AI / Gemini (e.g. custom Border/Button card)
  $all = $w.FindAll([System.Windows.Automation.TreeScope]::Descendants, [System.Windows.Automation.Condition]::TrueCondition)
  for ($i = 0; $i -lt $all.Count; $i++) {
    $el = $all.Item($i)
    if (-not (Is-Visible $el)) { continue }
    $r = $el.Current.BoundingRectangle
    if ($r.Left -gt $maxLeftX -or $r.Left -lt ($winRect.Left + 140)) { continue }
    $nm = $el.Current.Name
    if (-not (Matches-ExpectedSub $nm $sub)) { continue }

    Log ('clicking left coupon card: {0}' -f ($nm.Substring(0, [Math]::Min(80, $nm.Length))))
    $invoked = $false
    $anc = $el
    for ($d = 0; $d -lt 4; $d++) {
      if (-not $anc) { break }
      try { $anc.GetCurrentPattern([System.Windows.Automation.SelectionItemPattern]::Pattern).Select(); $invoked = $true; break } catch {}
      try { $anc.GetCurrentPattern([System.Windows.Automation.InvokePattern]::Pattern).Invoke(); $invoked = $true; break } catch {}
      try { $anc = $TW.GetParent($anc) } catch { $anc = $null }
    }
    if (-not $invoked) {
      $p = Get-Process AsusMyASUS -ErrorAction SilentlyContinue | Where-Object { $_.MainWindowHandle -ne 0 } | Select-Object -First 1
      $hwnd = if ($p) { $p.MainWindowHandle } else { [IntPtr]::Zero }
      [WinClick]::ClickAt($hwnd, [int]($r.Left + $r.Width / 2), [int]($r.Top + $r.Height / 2))
    }
    return $true
  }
  return $false
}

function Find-RightPaneGoogleButton($w, [string]$sub) {
  $btns = @(All-By-Id $w 'RedeemItemButton' | Where-Object { Is-Visible $_ })
  if ($btns.Count -eq 0) { return @{ btn = $null; reason = 'no-button'; card = '' } }
  $seenCards = @()
  foreach ($b in $btns) {
    $card = Card-Text $w $b
    if ($card) { $seenCards += $card }
    if (Matches-ExpectedSub $card $sub) {
      return @{ btn = $b; reason = 'matched-right-pane'; card = $card }
    }
  }
  return @{ btn = $null; reason = ('right-pane-not-google:' + (($seenCards -join ' ;; ').Substring(0, [Math]::Min(90, ($seenCards -join ' ;; ').Length)))); card = ($seenCards -join ' ;; ') }
}

function Find-TargetRedeemButton($w, [string]$sub) {
  $chk = Find-RightPaneGoogleButton $w $sub
  if ($chk.btn) { return $chk }

  # Right pane is showing another coupon (e.g. APC 折扣碼 / ASUS premium care / GoPro) — select Google AI on left list!
  if (Select-LeftCouponItem $w $sub) {
    Start-Sleep -Milliseconds 900
    $w2 = Get-Win
    $chk2 = Find-RightPaneGoogleButton $w2 $sub
    if ($chk2.btn) {
      $chk2.reason = 'matched-after-left-select'
      return $chk2
    }
    # Second click via coordinates if UIA Select didn't switch the right detail pane
    $all = $w2.FindAll([System.Windows.Automation.TreeScope]::Descendants, [System.Windows.Automation.Condition]::TrueCondition)
    $winRect = $w2.Current.BoundingRectangle
    $maxLeftX = $winRect.Left + ($winRect.Width * 0.56)
    for ($i = 0; $i -lt $all.Count; $i++) {
      $el = $all.Item($i)
      if (-not (Is-Visible $el)) { continue }
      $r = $el.Current.BoundingRectangle
      if ($r.Left -gt $maxLeftX -or $r.Left -lt ($winRect.Left + 140)) { continue }
      if (Matches-ExpectedSub $el.Current.Name $sub) {
        $p = Get-Process AsusMyASUS -ErrorAction SilentlyContinue | Where-Object { $_.MainWindowHandle -ne 0 } | Select-Object -First 1
        $hwnd = if ($p) { $p.MainWindowHandle } else { [IntPtr]::Zero }
        Log 'clicking left Google AI card via screen coordinates'
        [WinClick]::ClickAt($hwnd, [int]($r.Left + $r.Width / 2), [int]($r.Top + $r.Height / 2))
        Start-Sleep -Milliseconds 900
        break
      }
    }
    $w3 = Get-Win
    $chk3 = Find-RightPaneGoogleButton $w3 $sub
    if ($chk3.btn) {
      $chk3.reason = 'matched-after-coord-click'
      return $chk3
    }
    return $chk3
  }
  return $chk
}

function Reload-CouponsPage([string]$sub, [int]$waitSec) {
  $w = Get-Win
  if (-not $w) { return $null }
  $ok = By-VisibleId $w 'OKBtn'
  if ($ok) { Hit $ok; Start-Sleep -Milliseconds 300; $w = Get-Win }

  $back = By-Name $w '^Back$|^返回$'
  if (Is-Visible $back) {
    Log 'reloading coupons: clicking Back'
    Hit $back
    Start-Sleep -Milliseconds 1500
    $w = Get-Win
  } else {
    $uc = By-Name $w '使用者中心|User Center'
    if ($uc) {
      Log 'reloading coupons: clicking User Center'
      Hit $uc
      Start-Sleep -Milliseconds 1500
      $w = Get-Win
    }
  }

  $alreadyInAccount = [bool]$skipRegistration
  if ((-not $alreadyInAccount) -and $sn) {
    $ucNames = All-VisibleNames
    foreach ($nm in $ucNames) {
      if ($nm -match [Regex]::Escape($sn)) { $alreadyInAccount = $true; break }
    }
  }

  if ($alreadyInAccount) {
    Log ('reloading coupons: SN {0} already registered; skipping Instant product registration' -f $sn)
    Log 'STATE_EVENT=REGISTERED_OK'
  } else {
    $installProduct = $null
    for ($k = 0; $k -lt 6; $k++) {
      $w = Get-Win
      $cand = By-Name $w 'Instant product registration|快速.*註冊|一鍵.*註冊|立即.*註冊'
      if (Is-Visible $cand) { $installProduct = $cand; break }
      Start-Sleep -Milliseconds 400
    }
    if ($installProduct -and $sn) {
      Log 'reloading coupons: clicking Instant product registration'
      Hit $installProduct
      $regStatus = Complete-SnRegistrationDialog $sn $cn
      Log ('reloading coupons: SN registration status={0}' -f $regStatus)
      $w = Get-Win
      if ($regStatus -eq 'success' -or $regStatus -eq 'closed') {
        Log 'STATE_EVENT=REGISTERED_NEW'
        $refreshBtn = By-Name $w '^Refresh$|^重新整理$|^刷新$'
        if (Is-Visible $refreshBtn) {
          Log 'reloading coupons: clicking Refresh on My product to sync newly added SN'
          Hit $refreshBtn
        }
        $syncMs = [Math]::Max(3500, [int]($postRegWaitSec * 1000))
        Log ('reloading coupons: waiting {0:0.1f}s for backend sync after registration' -f ($syncMs / 1000.0))
        Start-Sleep -Milliseconds $syncMs
        $w = Get-Win
      } elseif ($regStatus -eq 'failed') {
        $ucAfter = All-VisibleNames
        $nowListed = $false
        foreach ($nm in $ucAfter) {
          if ($nm -match [Regex]::Escape($sn)) { $nowListed = $true; break }
        }
        if ($nowListed) {
          Log 'STATE_EVENT=REGISTERED_OK'
        } else {
          Log 'STATE_EVENT=OTHER_ACCOUNT'
          Log ('reloading coupons: SN {0} rejected during registration and not in My product; skipping coupon step' -f $sn)
          return @{ btn = $null; reason = 'sn-not-in-account'; card = '' }
        }
      }
    }
  }

  $cp = By-Name $w '會員專屬優惠券|Member exclusive coupons|優惠券|Coupon'
  if ($cp) {
    Log 'reloading coupons: entering Member exclusive coupons'
    Hit $cp
  } else {
    $uc2 = By-Name $w '使用者中心|User Center'
    if ($uc2) { Hit $uc2; Start-Sleep -Milliseconds 1200; $w = Get-Win }
    $cp2 = By-Name $w '會員專屬優惠券|Member exclusive coupons|優惠券|Coupon'
    if ($cp2) { Log 'reloading coupons: entering Member exclusive coupons'; Hit $cp2 }
  }

  $deadline = (Get-Date).AddSeconds([Math]::Max(3, $waitSec))
  $lastReason = 'loading'
  Start-Sleep -Milliseconds 2500
  while ((Get-Date) -lt $deadline) {
    if ($stopFile -and (Test-Path $stopFile)) { return $null }
    $w = Get-Win
    if (-not $w) { return $null }
    $found = Find-TargetRedeemButton $w $sub
    if ($found.btn) {
      Log ('coupons reloaded: {0}' -f $found.reason)
      return $found
    }
    $lastReason = $found.reason
    $pg = ((Names $w) -join ' | ')
    if ($pg -match '目前無.*優惠券|No events|no coupon|目前沒有') {
      Log 'coupons reloaded: page reports no coupons'
      return @{ btn = $null; reason = 'no-coupons-on-page'; card = '' }
    }
    Start-Sleep -Milliseconds 700
  }
  Log ('coupons reload finished without matching offer ({0})' -f $lastReason)
  return @{ btn = $null; reason = $lastReason; card = '' }
}

function Extract-OfferUrlFromText([string]$txt) {
  if (-not $txt) { return $null }
  if ($txt -match 'https?://one\.google\.com/(?:u/\d+/)?offer/[^\s"<>]+') {
    return $Matches[0]
  }
  try {
    $dec = [System.Uri]::UnescapeDataString($txt)
    if ($dec -match 'https?://one\.google\.com/(?:u/\d+/)?offer/[^\s"<>&#]+') {
      return $Matches[0]
    }
  } catch {}
  return $null
}

function Extract-Link($w, [string]$prevClip = '', [int]$polls = 10) {
  # Try Copy button on success dialog if present
  $copyBtn = By-Name $w 'Copy|複製|复制'
  if ($copyBtn) { Hit $copyBtn; Start-Sleep -Milliseconds 300 }

  for ($k = 0; $k -lt $polls; $k++) {
    $wNow = Get-Win
    if ($wNow) {
      foreach ($n in (Names $wNow)) {
        $u = Extract-OfferUrlFromText $n
        if ($u) { return $u }
      }
    }
    try {
      $clip = Get-Clipboard -Raw
      if ($clip -and ((-not $prevClip) -or ($clip -ne $prevClip))) {
        $u2 = Extract-OfferUrlFromText $clip
        if ($u2) { return $u2 }
      }
    } catch {}
    if ($k -lt ($polls - 1)) { Start-Sleep -Milliseconds 250 }
  }
  return $null
}

Log ('=== worker start cn={0} sn={1} expectedSub={2} forceReload={3} interval={4} submit={5} max={6} dryRun={7} ===' -f $cn, $sn, $expectedSub, $forceReload, $interval, $submitDelay, $maxAttempts, $dryRun)

$infinite = ($maxAttempts -le 0)
$attempt = 0
$success = $false
$reloadedOnce = $false
$registeredOnCard = $false
$transientLeft = [Math]::Max(0, $transientRetries)

while ($infinite -or $attempt -lt $maxAttempts) {
  $attempt++
  if ($stopFile -and (Test-Path $stopFile)) { Log 'stop flag detected'; break }

  $w = Get-Win
  if (-not $w) { Log 'MyASUS window gone; stop'; break }

  $ok = By-VisibleId $w 'OKBtn'
  if ($ok) {
    Hit $ok
    Log 'dismissed leftover dialog'
    Start-Sleep -Milliseconds 250
    $w = Get-Win
  }

  $found = $null
  if ($forceReload -and (-not $reloadedOnce)) {
    $reloadedOnce = $true
    $found = Reload-CouponsPage $expectedSub $reloadWaitSec
  } else {
    $found = Find-TargetRedeemButton $w $expectedSub
    if (-not $found.btn) {
      $subLabel = if ($expectedSub) { $expectedSub } else { 'any' }
      Log ('no matching Google AI ({0}) RedeemItemButton ({1}); reloading coupons' -f $subLabel, $found.reason)
      $found = Reload-CouponsPage $expectedSub $reloadWaitSec
    }
  }

  $btn = if ($found) { $found.btn } else { $null }
  if (-not $btn) {
    $reason = if ($found) { $found.reason } else { 'no-window' }
    Log ('attempt {0}: target offer not available ({1})' -f $attempt, $reason)
    if ($reason -eq 'sn-not-in-account') { break }
    if ($reason -match '^no-coupons-on-page$|^right-pane-not-google:|^no-google-coupon$') {
      Log 'STATE_EVENT=NO_OFFER'
      break
    }
    Start-Sleep -Milliseconds ([int]($interval * 1000))
    continue
  }
  if ($dryRun) { Log ('dry-run: matched RedeemItemButton ({0}), stop' -f $found.reason); break }

  $btnName = ''
  try { $btnName = $btn.Current.Name } catch { $btnName = '' }
  if (($btnName -match 'Instant product registration|快速.*註冊|一鍵.*註冊|立即.*註冊') -and (-not $registeredOnCard)) {
    $registeredOnCard = $true
    Log ('attempt {0}: button is "{1}"; registering SN={2} via SnTF + SubmitBtn first' -f $attempt, $btnName, $sn)
    Hit $btn
    $cardRegStatus = Complete-SnRegistrationDialog $sn $cn
    Log ('attempt {0}: card SN registration status={1}' -f $attempt, $cardRegStatus)
    if ($cardRegStatus -eq 'failed') {
      Log 'SN registration rejected by server; skipping further attempts for this device'
      break
    }
    $reloadedOnce = $false
    $forceReload = $true
    $attempt--
    Start-Sleep -Milliseconds 500
    continue
  }

  if ($btnName -match '^複製$|^复制$|^Copy$') {
    Log ('attempt {0}: Google AI right pane already redeemed (button="{1}"); copying activation link' -f $attempt, $btnName)
    Log 'STATE_EVENT=REDEEMED'
    Hit $btn
    Start-Sleep -Milliseconds 400
    $copiedLink = $null
    try {
      $cRaw = Get-Clipboard -Raw
      $copiedLink = Extract-OfferUrlFromText $cRaw
    } catch {}
    if (-not $copiedLink) { $copiedLink = Extract-Link (Get-Win) '' 8 }
    if ($copiedLink) {
      $success = $true
      Log ('ACTIVATION_LINK=' + $copiedLink)
      $safeName = ($sn -replace '[^A-Za-z0-9_-]', '_')
      if (-not $safeName) { $safeName = 'unknown' }
      $f = Join-Path $outDir ('activation_link_' + $safeName + '.txt')
      try { [IO.File]::WriteAllText($f, $copiedLink); Log ('saved ' + $f) } catch { Log 'save failed' }
      Log 'RESULT=SUCCESS'
      break
    } else {
      Log ('attempt {0}: Copy button did not yield a one.google.com link; marking redeemed and stopping' -f $attempt)
      break
    }
  }

  if ($btnName -match '已兌換|已兑换|已領取|已领取|Redeemed|Claimed') {
    Log ('attempt {0}: offer already claimed on card (button="{1}"); caching redeemed and skipping' -f $attempt, $btnName)
    Log 'STATE_EVENT=REDEEMED'
    break
  }

  Log ('attempt {0}: clicking Redeem ({1}, name="{2}")' -f $attempt, $found.reason, $btnName)
  Hit $btn

  $edit = $null
  $preErr = $null
  for ($i = 0; $i -lt 60; $i++) {
    $w = Get-Win
    if (-not $w) { break }
    $edit = By-VisibleId $w 'CnTF'
    if ($edit) { break }
    $snUnexpected = By-VisibleId $w 'SnTF'
    if ($snUnexpected -and (-not $registeredOnCard)) {
      $registeredOnCard = $true
      Log ('attempt {0}: SnTF opened after clicking button; filling SN={1} + SubmitBtn' -f $attempt, $sn)
      $unexpStatus = Complete-SnRegistrationDialog $sn $cn
      if ($unexpStatus -eq 'failed') { $preErr = 'SN registration failed'; break }
      $reloadedOnce = $false
      $forceReload = $true
      $attempt--
      $preErr = '__RETRY_AFTER_REG__'
      break
    }
    $okPre = By-VisibleId $w 'OKBtn'
    if ($okPre) {
      $preNames = Names $w
      $preBad = @($preNames | Where-Object { $_ -match $FAIL_PAT })
      if ($preBad.Count -eq 0) { $preBad = @($preNames | Where-Object { $_.Length -ge 8 } | Select-Object -First 4) }
      $preErr = ($preBad | Select-Object -First 4) -join ' | '
      Hit $okPre
      Start-Sleep -Milliseconds 200
      break
    }
    Start-Sleep -Milliseconds 100
  }
  if ($preErr -eq '__RETRY_AFTER_REG__') {
    Start-Sleep -Milliseconds 500
    continue
  }
  if ($preErr) {
    Log ('attempt {0}: pre-CN dialog error: {1}' -f $attempt, $preErr)
    if ($preErr -match 'cannot find this registered product|not registered|找不到.*產品|找不到.*产品') {
      Log 'STATE_EVENT=OTHER_ACCOUNT'
      Log 'SN is not registered in this ASUS account; skipping further attempts for this device'
      break
    }
    if ($preErr -match '已兌換|已兑换|已領取|已领取|already\s*redeemed|already\s*claimed') {
      Log 'STATE_EVENT=REDEEMED'
      Log 'Offer already redeemed/claimed; caching redeemed and skipping this device'
      break
    }
    Start-Sleep -Milliseconds ([int]($interval * 1000))
    continue
  }
  if (-not $edit) {
    Log ('attempt {0}: CN dialog not found' -f $attempt)
    Start-Sleep -Milliseconds ([int]($interval * 1000))
    continue
  }

  $rb = Set-FieldText $edit $cn
  if ($null -ne $rb) {
    Log ('attempt {0}: CN readback={1}' -f $attempt, $rb)
  } else {
    Log ('attempt {0}: set CN failed' -f $attempt)
  }

  Start-Sleep -Milliseconds 150
  $w = Get-Win
  $send = By-VisibleId $w 'SubmitBtn'
  if (-not $send) {
    Log ('attempt {0}: SubmitBtn not found' -f $attempt)
    Start-Sleep -Milliseconds ([int]($interval * 1000))
    continue
  }
  $preClip = ''
  try { $preClip = Get-Clipboard -Raw } catch { $preClip = '' }
  Log ('attempt {0}: SubmitBtn enabled={1}' -f $attempt, $send.Current.IsEnabled)
  Hit $send

  $result = 'timeout'
  $resDeadline = (Get-Date).AddSeconds(20)
  Start-Sleep -Milliseconds 400
  while ((Get-Date) -lt $resDeadline) {
    if ($stopFile -and (Test-Path $stopFile)) { $result = 'stopped'; break }
    $w = Get-Win
    if (-not $w) { $result = 'process-gone'; break }
    $names = All-VisibleNames
    $hit = @($names | Where-Object { $_ -match $SUCCESS_PAT })
    if ($hit.Count -gt 0) {
      $success = $true
      $result = 'SUCCESS: ' + ($hit -join ' | ')
      break
    }
    $succBtn = By-VisibleId $w 'RegisterSuccessOkButton'
    if (-not $succBtn) { $succBtn = By-VisibleId $w 'RegisterSuccessOkButton2' }
    if ($succBtn) {
      $success = $true
      $result = 'SUCCESS: RegisterSuccessOkButton visible'
      break
    }

    $tryCancel2 = By-VisibleId $w 'RegisterTryAgainCancelButton'
    $tryOk2 = By-VisibleId $w 'RegisterTryAgainOkButton'
    if ($tryCancel2 -or $tryOk2) {
      $t1 = By-Id $w 'RegisterTryAgainTitleTextBlock'
      $t2 = By-Id $w 'RegisterTryAgainTextBlock'
      $errParts = @()
      if ($t1 -and $t1.Current.Name) { $errParts += $t1.Current.Name }
      if ($t2 -and $t2.Current.Name) { $errParts += $t2.Current.Name }
      if ($errParts.Count -eq 0) { $errParts = @($names | Where-Object { $_ -match $FAIL_PAT }) }
      $result = 'failed: ' + ($errParts -join ' | ')
      if ($tryCancel2) { Hit $tryCancel2 } else {
        Hit $tryOk2
        Start-Sleep -Milliseconds 300
        $c2 = By-VisibleId (Get-Win) 'CancelBtn'
        if ($c2) { Hit $c2 }
      }
      Start-Sleep -Milliseconds 200
      break
    }

    $ok2 = By-VisibleId $w 'OKBtn'
    if ($ok2) {
      $dlgMsg = Dialog-Text $w $ok2
      $bad = @($names | Where-Object { $_ -match $FAIL_PAT })
      if ($dlgMsg -match $SUCCESS_PAT) {
        $success = $true
        $result = 'SUCCESS: ' + $dlgMsg
        break
      }
      if (($bad.Count -eq 0) -and (($names -join ' | ') -match $SUCCESS_PAT)) {
        $hit2 = @($names | Where-Object { $_ -match $SUCCESS_PAT })
        $success = $true
        $result = 'SUCCESS: ' + ($hit2 -join ' | ')
        break
      }
      if ($dlgMsg) {
        $result = 'failed: ' + $dlgMsg
      } elseif ($bad.Count -gt 0) {
        $result = 'failed: ' + (($bad | Select-Object -First 6) -join ' | ')
      } else {
        $result = 'failed: OKBtn dialog dismissed'
      }
      Hit $ok2
      Start-Sleep -Milliseconds 200
      break
    }
    Start-Sleep -Milliseconds 250
  }
  Log ('attempt {0}: {1}' -f $attempt, $result)

  if (-not $success) {
    if ($result -match '24\s*小時|24\s*小时|24\s*hours|活動資格確認中|活动资格确认中') {
      Log 'STATE_EVENT=WAIT_24H'
      Log '24h eligibility cooldown detected; caching for tomorrow and stopping attempts for this device'
      break
    }
    if ($result -match '驗證碼錯誤|验证码错误|Invalid check number|verification code') {
      Log 'STATE_EVENT=INVALID_CN'
      Log 'Invalid CN detected; stopping attempts for this device'
      break
    }
    if ($result -match '已兌換|已兑换|已領取|已领取|already\s*redeemed|already\s*claimed') {
      Log 'STATE_EVENT=REDEEMED'
      Log 'Offer already redeemed/claimed; caching redeemed and skipping this device'
      break
    }
    if ($result -match '^failed:') {
      Log 'STATE_EVENT=TRANSIENT_ERR'
      if (($result -match '伺服器發生問題|伺服器发生问题|experiencing an issue on the backend|Please try again|稍後重試|稍后重试') -and ($transientLeft -gt 0)) {
        $transientLeft--
        $waitMs = [Math]::Max(1000, [int]($transientDelay * 1000))
        Log ('transient server error; cooling down {0:0.0}s and retrying ({1} retry left)' -f ($waitMs / 1000.0), $transientLeft)
        $attempt--
        Start-Sleep -Milliseconds $waitMs
        continue
      }
    }
  }

  if ($success) {
    Log 'STATE_EVENT=REDEEMED'
    $link = Extract-Link (Get-Win) $preClip 2
    $wEnd = Get-Win
    foreach ($closeId in @('RegisterSuccessOkButton', 'RegisterSuccessOkButton2', 'OKBtn')) {
      $okEnd = By-VisibleId $wEnd $closeId
      if ($okEnd) { Hit $okEnd; Start-Sleep -Milliseconds 350; break }
    }
    if (-not $link) {
      # After closing success dialog, card button often refreshes to Copy / 複製
      for ($cpTry = 0; $cpTry -lt 5; $cpTry++) {
        $copyCard = By-VisibleId (Get-Win) 'RedeemItemButton'
        if ($copyCard) {
          $cName = ''
          try { $cName = $copyCard.Current.Name } catch { $cName = '' }
          if ($cName -match '^複製$|^复制$|^Copy$') {
            Hit $copyCard
            Start-Sleep -Milliseconds 350
            $link = Extract-Link (Get-Win) '' 10
            break
          }
        }
        Start-Sleep -Milliseconds 300
      }
    }
    if ($link) {
      Log ('ACTIVATION_LINK=' + $link)
      $safeName = ($sn -replace '[^A-Za-z0-9_-]', '_')
      if (-not $safeName) { $safeName = 'unknown' }
      $f = Join-Path $outDir ('activation_link_' + $safeName + '.txt')
      try { [IO.File]::WriteAllText($f, $link); Log ('saved ' + $f) } catch { Log 'save failed' }
    } else {
      Log 'ACTIVATION_LINK not found in clipboard or UI'
    }
    Log 'RESULT=SUCCESS'
    break
  }
  if ($result -eq 'stopped' -or $result -eq 'process-gone') { break }
  Start-Sleep -Milliseconds ([int]($interval * 1000))
}

Log ('=== worker end attempt={0} success={1} ===' -f $attempt, $success)
if ($success) { exit 0 } else { exit 1 }
'''


def log(msg):
    line = "[%s] %s" % (time.strftime("%H:%M:%S"), msg)
    print(line, flush=True)
    try:
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass


def build_ps1(cn, sn, attempts, interval, submit_delay, dry_run):
    body = PS_TEMPLATE
    return body


def myasus_running():
    try:
        out = subprocess.check_output(["tasklist", "/FI", "IMAGENAME eq AsusMyASUS.exe"],
                                      stderr=subprocess.DEVNULL, timeout=15)
        return b"AsusMyASUS.exe" in out
    except Exception:
        return False


def check_competing_injector():
    try:
        out = subprocess.check_output(
            ["powershell", "-NoProfile", "-Command",
             "Get-CimInstance Win32_Process -Filter \"Name='python.exe'\" | Select-Object -ExpandProperty CommandLine"],
            stderr=subprocess.DEVNULL, timeout=10,
        ).decode("utf-8", "ignore")
        for line in out.splitlines():
            if "auto_inject.py" in line:
                log("⚠ 检测到后台正在运行 auto_inject.py，它会把 SN/机型覆盖回旧值！请先停止 auto_inject.py 再跑批量模式。")
                return True
    except Exception:
        pass
    return False


def start_engine(sn, model, model_override, discover_models=None, timeout=120.0):
    if not os.path.exists(ENGINE):
        log("找不到 device_inject.py，跳过注入守护")
        return None, False
    cmd = [sys.executable, "-u", ENGINE, "patch", "--sn", sn]
    if model:
        cmd += ["--model", model]
    if model_override:
        cmd += ["--model-override", model_override]
    if discover_models:
        uniq = []
        seen = set()
        for m in discover_models:
            m = (m or "").strip()
            if m and m not in seen:
                seen.add(m)
                uniq.append(m)
        if uniq:
            cmd += ["--discover-models", ",".join(uniq)]
    log("启动注入守护：%s" % " ".join(cmd[2:]))
    proc = subprocess.Popen(
        cmd,
        cwd=HERE,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )
    ready = threading.Event()
    failed = threading.Event()
    err_lines = []

    def _reader():
        try:
            for raw in iter(proc.stdout.readline, b""):
                line = raw.decode("utf-8", "replace").rstrip()
                if not line:
                    continue
                if ("写入 SN 字段" in line and "ok=True" in line) or ("进入守护模式" in line):
                    log("[inject] " + line)
                    ready.set()
                elif ("ERROR" in line) or ("没找到 UserCenterPluginModel" in line) or ("OpenProcess" in line):
                    err_lines.append(line)
                    log("[inject] " + line)
                    if "OpenProcess" in line or "权限" in line:
                        failed.set()
        except Exception:
            pass
        finally:
            if not ready.is_set():
                failed.set()

    t = threading.Thread(target=_reader, daemon=True)
    t.start()

    deadline = time.time() + max(5.0, float(timeout))
    while time.time() < deadline:
        if ready.is_set():
            try:
                proc.wait(timeout=5)
            except Exception:
                pass
            return None, True
        if failed.is_set() or (proc.poll() is not None and not ready.is_set()):
            break
        time.sleep(0.15)
    if ready.is_set():
        return None, True

    log("注入守护未在 %.0fs 内确认写入 SN=%s Model=%s（请确认以管理员身份运行 PowerShell，且 MyASUS 已打开过会员中心）"
        % (timeout, sn, model_override or model or "-"))
    if err_lines:
        log("注入错误摘要：%s" % err_lines[-1])
    proc.terminate()
    try:
        proc.wait(timeout=5)
    except Exception:
        proc.kill()
    return None, False


_OFFER_URL_RE = re.compile(r"https?://one\.google\.com/(?:u/\d+/)?offer/[^\s\"'<>&#]+", re.I)


def extract_google_offer_url(raw_url):
    """Extract canonical https://one.google.com/(u/N/)?offer/... URL from direct or login-redirect URLs."""
    raw = (raw_url or "").strip()
    if not raw:
        return ""
    m = _OFFER_URL_RE.search(raw)
    if m:
        # Preserve full offer URL with query string when it's already direct one.google.com/offer/...
        if raw.lower().startswith("https://one.google.com/") or raw.lower().startswith("http://one.google.com/"):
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


def _sqlite_mtime(db_path):
    mt = 0.0
    for suffix in ("", "-wal", "-shm"):
        p = db_path + suffix
        try:
            if os.path.exists(p):
                mt = max(mt, os.path.getmtime(p))
        except OSError:
            pass
    return mt


def _copy_sqlite_with_wal(src_db, tmp_dir):
    dst = os.path.join(tmp_dir, os.path.basename(src_db))
    shutil.copy2(src_db, dst)
    for suffix in ("-wal", "-shm", "-journal"):
        if os.path.exists(src_db + suffix):
            try:
                shutil.copy2(src_db + suffix, dst + suffix)
            except OSError:
                pass
    return dst


def find_recent_browser_offer_link(since_ts):
    """Fallback when MyASUS opens one.google.com/offer/... directly in the default browser."""
    chromium_patterns = [
        os.path.expandvars(r"%LOCALAPPDATA%\Google\Chrome\User Data\*\History"),
        os.path.expandvars(r"%LOCALAPPDATA%\Microsoft\Edge\User Data\*\History"),
        os.path.expandvars(r"%LOCALAPPDATA%\BraveSoftware\Brave-Browser\User Data\*\History"),
        os.path.expandvars(r"%LOCALAPPDATA%\CocCoc\Browser\User Data\*\History"),
        os.path.expandvars(r"%LOCALAPPDATA%\Vivaldi\User Data\*\History"),
        os.path.expandvars(r"%APPDATA%\Opera Software\Opera Stable\History"),
        os.path.expandvars(r"%APPDATA%\Opera Software\Opera GX Stable\History"),
    ]
    firefox_patterns = [
        os.path.expandvars(r"%APPDATA%\Mozilla\Firefox\Profiles\*\places.sqlite"),
    ]
    cutoff_chrome = int((since_ts - 15.0 + 11644473600.0) * 1000000.0)
    cutoff_unix_us = int((since_ts - 15.0) * 1000000.0)
    best = (0, "")

    for pat in chromium_patterns:
        for hist in glob.glob(pat):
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

    for pat in firefox_patterns:
        for places in glob.glob(pat):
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


def run_worker(cn, sn, attempts, interval, submit_delay, dry_run,
               force_reload=False, expected_sub="", reload_wait=12, skip_registration=False,
               post_reg_wait=8.0, transient_retries=2, transient_delay=8.0):
    fd, path = tempfile.mkstemp(suffix=".ps1", prefix="myasus_redeem_")
    os.close(fd)
    with open(path, "w", encoding="utf-8-sig") as f:   # BOM：PowerShell 5.1 解析中文必需
        f.write(PS_TEMPLATE)

    cmd = ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", path,
           "-cn", cn, "-sn", sn,
           "-maxAttempts", str(attempts),
           "-interval", str(interval),
           "-submitDelay", str(submit_delay),
           "-stopFile", STOP_FILE,
           "-outDir", HERE,
           "-reloadWaitSec", str(reload_wait),
           "-postRegWaitSec", str(post_reg_wait),
           "-transientRetries", str(transient_retries),
           "-transientDelay", str(transient_delay)]
    if expected_sub:
        cmd += ["-expectedSub", expected_sub]
    if skip_registration:
        cmd.append("-skipRegistration")
    if force_reload:
        cmd.append("-forceReload")
    if dry_run:
        cmd.append("-dryRun")

    if os.path.exists(STOP_FILE):
        try:
            os.remove(STOP_FILE)
        except Exception:
            pass

    log("worker 启动：cn=%s sn=%s attempts=%s interval=%s" % (cn, sn or "-", attempts, interval))
    t_start = time.time()
    p = subprocess.Popen(cmd, cwd=HERE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    rc = 1
    found_link = ""
    events = []
    try:
        for raw in iter(p.stdout.readline, b""):
            line = raw.decode("utf-8", "replace").rstrip()
            if line:
                m_ev = re.search(r"STATE_EVENT=([A-Z0-9_]+)", line)
                if m_ev:
                    events.append(m_ev.group(1))
                    continue
                if re.search(r"Google\s*AI\s*Pro", line, re.I):
                    events.append("SUB_PRO")
                elif re.search(r"Google\s*AI\s*Plus", line, re.I):
                    events.append("SUB_PLUS")
                print(line, flush=True)
                m_link = re.search(r"ACTIVATION_LINK=(https?://\S+)", line)
                if m_link:
                    found_link = m_link.group(1)
                try:
                    with open(LOG_FILE, "a", encoding="utf-8") as f:
                        f.write(line + "\n")
                except Exception:
                    pass
        rc = p.wait()
    except KeyboardInterrupt:
        log("收到 Ctrl+C，写停止标记")
        try:
            with open(STOP_FILE, "w", encoding="utf-8") as f:
                f.write("stop")
        except Exception:
            pass
        try:
            p.wait(timeout=40)
        except Exception:
            p.kill()
        rc = 130
    finally:
        try:
            os.remove(path)
        except Exception:
            pass
        if os.path.exists(STOP_FILE):
            try:
                os.remove(STOP_FILE)
            except Exception:
                pass
    if rc == 0 and not found_link:
        for _wait_hist in (1.2, 1.5, 2.0):
            time.sleep(_wait_hist)
            found_link = find_recent_browser_offer_link(t_start)
            if found_link:
                break
        if found_link:
            log("从浏览器历史捕获激活链接：%s" % found_link)
            safe_sn = re.sub(r"[^A-Za-z0-9_-]", "_", sn or "unknown") or "unknown"
            try:
                with open(os.path.join(HERE, "activation_link_%s.txt" % safe_sn), "w", encoding="utf-8") as lf:
                    lf.write(found_link)
            except Exception:
                pass
        else:
            log("⚠ 兑换成功但未能从剪贴板或浏览器历史捕获链接，请在浏览器历史 (Ctrl+H) 搜索 one.google.com/offer/")
    return rc, found_link, events


def load_eligible_subs(path=ELIGIBLE_MODELS_FILE):
    subs = {}
    if not os.path.exists(path):
        alt = os.path.join(HERE, "eligible_models.json")
        if os.path.exists(alt):
            path = alt
        else:
            return subs
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        for item in data.get("models", []):
            model = str(item.get("model", "")).strip().upper()
            sub = str(item.get("subscription", "")).strip().lower()
            if model and sub:
                subs[model] = sub
    except Exception as e:
        log("读取 eligible_models.json 失败：%s" % e)
    return subs


def load_devices(path):
    devices = []
    with open(path, encoding="utf-8-sig") as f:
        for lineno, raw in enumerate(f, 1):
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            parts = [p.strip() for p in line.split(",")]
            if len(parts) < 3:
                log("跳过 devices.txt 第 %d 行（需要 SN,MODEL,CN）：%s" % (lineno, line))
                continue
            sn, model, cn = parts[0], parts[1], parts[2]
            if not re.fullmatch(r"[A-Za-z0-9]{2,8}", cn) or not sn.isalnum():
                log("跳过 devices.txt 第 %d 行（SN 或 CN 格式无效）：%s" % (lineno, line))
                continue
            devices.append((sn, model, cn))
    return devices


def _xml_escape(text):
    return (text.replace("&", "&amp;")
                .replace("<", "&lt;")
                .replace(">", "&gt;")
                .replace('"', "&quot;"))


def _read_xlsx_links_and_max_row(xlsx_path):
    ns_uri = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
    ns = {"s": ns_uri}
    existing_links = set()
    max_row = 0
    with zipfile.ZipFile(xlsx_path, "r") as z:
        shared = []
        if "xl/sharedStrings.xml" in z.namelist():
            sroot = ET.fromstring(z.read("xl/sharedStrings.xml"))
            for si in sroot.findall("s:si", ns):
                shared.append("".join(t.text or "" for t in si.findall(".//s:t", ns)))
        sheet_xml = z.read("xl/worksheets/sheet1.xml").decode("utf-8")
        root = ET.fromstring(sheet_xml.encode("utf-8"))
        for row in root.findall(".//s:sheetData/s:row", ns):
            r_attr = row.attrib.get("r", "")
            if r_attr.isdigit():
                max_row = max(max_row, int(r_attr))
            for c in row.findall("s:c", ns):
                t = c.attrib.get("t", "")
                val = ""
                if t == "s":
                    v = c.find("s:v", ns)
                    if v is not None and (v.text or "").isdigit():
                        idx = int(v.text)
                        if 0 <= idx < len(shared):
                            val = shared[idx]
                elif t == "inlineStr":
                    val = "".join(el.text or "" for el in c.findall(".//s:t", ns))
                else:
                    v = c.find("s:v", ns)
                    if v is not None and v.text:
                        val = v.text
                val = val.strip()
                if val.startswith("http://") or val.startswith("https://"):
                    existing_links.add(val)
    return existing_links, max_row, sheet_xml


def _create_empty_xlsx(xlsx_path):
    os.makedirs(os.path.dirname(os.path.abspath(xlsx_path)), exist_ok=True)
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


def append_link_to_xlsx(xlsx_path, sub, link):
    link = (link or "").strip()
    if not link:
        return False
    if not os.path.exists(xlsx_path):
        _create_empty_xlsx(xlsx_path)

    existing_links, max_row, sheet_xml = _read_xlsx_links_and_max_row(xlsx_path)
    if link in existing_links:
        log("Excel 已存在该链接，跳过写入：%s" % link)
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
        log("已写入 Excel（第 %d 行, sub=%s）：%s" % (new_row, sub_val or "-", xlsx_path))
        return True
    except Exception:
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except Exception:
                pass
        raise


def append_link_to_csv(csv_path, sub, link):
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
            reader = csv.reader(f)
            for row in reader:
                if not row:
                    continue
                rows.append(row)
                for cell in row:
                    val = (cell or "").strip()
                    if val.startswith("http://") or val.startswith("https://"):
                        existing_links.add(val)

    if link in existing_links:
        log("CSV 已存在该链接，跳过写入：%s" % link)
        return False

    sub_val = (sub or "").strip()
    need_header = (len(rows) == 0)
    with open(csv_path, "a", encoding="utf-8-sig", newline="") as f:
        writer = csv.writer(f)
        if need_header:
            writer.writerow(["sub", "link"])
        writer.writerow([sub_val, link])
    row_num = (1 if need_header else len(rows)) + 1
    log("已写入 CSV（第 %d 行, sub=%s）：%s" % (row_num, sub_val or "-", csv_path))
    return True


def append_link_to_output(output_path, sub, link):
    if output_path.lower().endswith(".xlsx"):
        return append_link_to_xlsx(output_path, sub, link)
    return append_link_to_csv(output_path, sub, link)


def run_one_device(cn, sn, model, model_override, attempts, interval, submit_delay,
                   dry_run, no_engine, output_path, eligible_subs,
                   discover_models=None, force_reload=False, inject_timeout=25.0, reload_wait=12,
                   state_cache=None, wait_hours=24.0,
                   post_reg_wait=8.0, transient_retries=2, transient_delay=8.0):
    sub_key = (model_override or model or "").strip().upper()
    expected_sub = eligible_subs.get(sub_key, "")
    skip_reg = bool(state_cache and sn and state_cache.is_registered(sn))

    engine = None
    if sn and not no_engine and not dry_run:
        engine, ok = start_engine(
            sn, model, model_override,
            discover_models=discover_models,
            timeout=inject_timeout,
        )
        if not ok:
            log("跳过 SN=%s MODEL=%s：注入未确认成功，不提交错误的 SN/CN" % (sn, model_override or model or "-"))
            return 4, ""

    rc, link, events = run_worker(
        cn, sn, attempts, interval, submit_delay, dry_run,
        force_reload=force_reload,
        expected_sub=expected_sub,
        reload_wait=reload_wait,
        skip_registration=skip_reg,
        post_reg_wait=post_reg_wait,
        transient_retries=transient_retries,
        transient_delay=transient_delay,
    )

    if engine:
        engine.terminate()
        try:
            engine.wait(timeout=10)
        except Exception:
            engine.kill()

    log("worker 退出码 %d%s" % (rc, "（成功）" if rc == 0 else ""))
    link_file = os.path.join(HERE, "activation_link_%s.txt" % ((sn or "unknown").replace("/", "_")))
    if not link and os.path.exists(link_file):
        try:
            with open(link_file, encoding="utf-8") as f:
                link = f.read().strip()
        except Exception:
            pass
    effective_sub = expected_sub
    if not effective_sub:
        if "SUB_PRO" in events:
            effective_sub = "pro"
        elif "SUB_PLUS" in events:
            effective_sub = "plus"

    if link:
        log("激活链接：%s" % link)
        try:
            append_link_to_output(output_path, effective_sub, link)
        except PermissionError:
            log("写入输出文件失败（文件被占用，请先关闭相关程序）：%s" % output_path)
        except Exception as e:
            log("写入输出文件失败：%s" % e)
    if state_cache and sn and not dry_run:
        state_cache.record_outcome(
            sn=sn,
            model=sub_key,
            cn=cn,
            sub=effective_sub,
            events=events,
            link=link,
            wait_hours=wait_hours,
        )
    return rc, link


def main():
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    ap = argparse.ArgumentParser(description="MyASUS 兑换 worker（UIA 自动化）")
    ap.add_argument("--cn", default="", help="Check Number，4 字符（省略时默认从 --input 批量读取）")
    ap.add_argument("--sn", default="", help="注入的目标 SN（用于命名激活链接）")
    ap.add_argument("--model", default="", help="用于定位字段的机型（默认 WMI 自动）")
    ap.add_argument("--model-override", default="", help="同时改机型")
    ap.add_argument("--input", default=DEFAULT_DEVICES_FILE, help="批量设备列表文件（SN,MODEL,CN）")
    ap.add_argument("--output", default=DEFAULT_OUTPUT_CSV, help="存在激活链接时写入的 CSV/XLSX 路径（默认 CSV）")
    ap.add_argument("--state-file", default=DEFAULT_STATE_FILE, help="设备状态缓存文件路径（device_state.json）")
    ap.add_argument("--status", action="store_true", help="查看当前缓存状态（已注册 / 等 24h / 已领链接）并退出")
    ap.add_argument("--only-wait24", action="store_true", help="只跑处于 24h 等待队列中且已到时间的设备")
    ap.add_argument("--only-retry", action="store_true", help="只跑上次出现临时服务器错误的设备（retry_later）")
    ap.add_argument("--force-retry", action="store_true", help="忽略冷却时间和历史失败缓存，强制重试")
    ap.add_argument("--wait-hours", type=float, default=24.0, help="遇到 24h 提示时记录的等待小时数（默认 24）")
    ap.add_argument("--post-reg-wait", type=float, default=8.0, help="新注册 SN 后等待服务端同步的秒数（默认 8）")
    ap.add_argument("--transient-retries", type=int, default=2, help="遇到「伺服器發生問題」时单机额外自动重试次数（默认 2）")
    ap.add_argument("--transient-delay", type=float, default=8.0, help="遇到「伺服器發生問題」后的冷却秒数（默认 8）")
    ap.add_argument("--device-delay", type=float, default=4.0, help="批量模式下相邻两台实际执行设备之间的间隔秒数（默认 4）")
    ap.add_argument("--sub", choices=["all", "pro", "plus"], default="all", help="批量模式下按订阅档位过滤（all/pro/plus）")
    ap.add_argument("--attempts", type=int, default=0, help="0 = 单机无限 / 批量默认每台 1 次")
    ap.add_argument("--interval", type=float, default=0.3)
    ap.add_argument("--submit-delay", type=float, default=0.8)
    ap.add_argument("--inject-timeout", type=float, default=120.0, help="等待注入引擎确认写入的超时秒数")
    ap.add_argument("--reload-wait", type=int, default=12, help="切换机型后刷新优惠券页的最长等待秒数")
    ap.add_argument("--no-reload", action="store_true", help="跳过切换设备后的强制刷新优惠券页")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--no-engine", action="store_true", help="不自动起注入守护")
    ap.add_argument("--ps1-only", action="store_true", help="只生成 ps1 到当前目录")
    a = ap.parse_args()

    if a.ps1_only:
        out = os.path.join(HERE, "redeem_loop_generated.ps1")
        with open(out, "w", encoding="utf-8-sig") as f:
            f.write(PS_TEMPLATE)
        log("已生成 %s" % out)
        return 0

    state_cache = DeviceStateCache(a.state_file)
    if a.status:
        print(format_state_summary(state_cache), flush=True)
        return 0

    if not myasus_running():
        log("MyASUS 没在运行 —— 先打开并登录，停在會員專屬優惠券页")
        return 3

    if not a.no_engine and not a.dry_run:
        check_competing_injector()

    eligible_subs = load_eligible_subs()

    if a.cn:
        if not re.fullmatch(r"[A-Za-z0-9]{2,8}", a.cn):
            log("--cn 看起来不对：Check Number 一般是 4 位字母数字")
            return 2
        if a.sn and not a.sn.isalnum():
            log("--sn 只能是大写字母和数字")
            return 2
        force_reload = (not a.no_reload) and (not a.no_engine) and (not a.dry_run) and bool(a.sn)
        rc, _ = run_one_device(
            a.cn, a.sn, a.model, a.model_override, a.attempts, a.interval,
            a.submit_delay, a.dry_run, a.no_engine, a.output, eligible_subs,
            force_reload=force_reload,
            inject_timeout=a.inject_timeout,
            reload_wait=a.reload_wait,
            state_cache=state_cache,
            wait_hours=a.wait_hours,
            post_reg_wait=a.post_reg_wait,
            transient_retries=a.transient_retries,
            transient_delay=a.transient_delay,
        )
        return rc

    if not os.path.exists(a.input):
        log("找不到设备列表文件：%s（请传入 --cn 或提供 devices.txt）" % a.input)
        return 2

    all_devices = load_devices(a.input)
    if not all_devices:
        log("设备列表为空：%s" % a.input)
        return 2

    all_models = [m for _, m, _ in all_devices if m]
    if a.sub != "all":
        devices = [d for d in all_devices if eligible_subs.get(d[1].upper(), "") == a.sub]
    else:
        devices = all_devices
    if not devices:
        log("过滤 --sub %s 后没有待处理设备" % a.sub)
        return 2

    per_device_attempts = a.attempts if a.attempts > 0 else 1
    log("批量模式：%d 台设备（sub=%s），input=%s，output=%s，每台 attempts=%d" % (
        len(devices), a.sub, a.input, a.output, per_device_attempts))

    ok_count = 0
    skip_count = 0
    ran_live = 0
    prev_model = ""
    try:
        for idx, (sn, dev_model, cn) in enumerate(devices, 1):
            sub_label = eligible_subs.get(dev_model.upper(), "unknown")
            saved_link_file = os.path.join(HERE, "activation_link_%s.txt" % ((sn or "unknown").replace("/", "_")))
            if os.path.exists(saved_link_file):
                try:
                    with open(saved_link_file, encoding="utf-8", errors="ignore") as lf:
                        saved_link = extract_google_offer_url(lf.read())
                except Exception:
                    saved_link = ""
                if saved_link:
                    file_sub = eligible_subs.get(dev_model.upper(), "")
                    try:
                        append_link_to_output(a.output, file_sub, saved_link)
                    except Exception:
                        pass
                    if state_cache.get(sn).get("status") != "redeemed":
                        state_cache.record_outcome(
                            sn=sn,
                            model=dev_model,
                            cn=cn,
                            sub=file_sub,
                            events=["REDEEMED"],
                            link=saved_link,
                            wait_hours=a.wait_hours,
                        )
            should_run, skip_why = should_process_device(
                state_cache, sn, cn,
                only_wait24=a.only_wait24,
                only_retry=a.only_retry,
                force_retry=a.force_retry,
            )
            if not should_run:
                skip_count += 1
                log("--- [%d/%d] SKIP SN=%s MODEL=%s (%s): %s ---" % (
                    idx, len(devices), sn, dev_model, sub_label, skip_why))
                continue
            if ran_live > 0 and a.device_delay > 0 and not a.dry_run:
                time.sleep(a.device_delay)
            ran_live += 1
            log("=== [%d/%d] SN=%s MODEL=%s (%s) CN=%s [%s] ===" % (
                idx, len(devices), sn, dev_model, sub_label, cn, skip_why))
            model_override = a.model_override or dev_model
            discover = ([prev_model] if prev_model else []) + all_models
            force_reload = (not a.no_reload) and (not a.dry_run)
            rc, link = run_one_device(
                cn, sn, a.model, model_override, per_device_attempts, a.interval,
                a.submit_delay, a.dry_run, a.no_engine, a.output, eligible_subs,
                discover_models=discover,
                force_reload=force_reload,
                inject_timeout=a.inject_timeout,
                reload_wait=a.reload_wait,
                state_cache=state_cache,
                wait_hours=a.wait_hours,
                post_reg_wait=a.post_reg_wait,
                transient_retries=a.transient_retries,
                transient_delay=a.transient_delay,
            )
            prev_model = model_override
            if rc == 130:
                log("用户中断批量任务")
                return 130
            if link:
                ok_count += 1
    except KeyboardInterrupt:
        log("用户中断批量任务")
        return 130
    log("批量完成：成功获取链接 %d 台，跳过缓存 %d 台（总计 %d 台）" % (
        ok_count, skip_count, len(devices)))
    return 0 if ok_count > 0 else 1


if __name__ == "__main__":
    sys.exit(main() or 0)
