# -*- coding: utf-8 -*-
"""Windows UIAutomation adapter driving AsusMyASUS.exe."""

import os
import re
import subprocess
import tempfile
import time

from app.domain.models import WorkerRunResult
from app.infrastructure.webview2_cdp import WebView2CdpClient

PS_TEMPLATE = r'''
param(
  [string]$cn = '',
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
  [switch]$dryRun,
  [switch]$probeAccountOnly,
  [switch]$logoutOnly,
  [switch]$switchCachedAccount,
  [switch]$prepareLoginOnly,
  [switch]$prepareRegisterOnly,
  [switch]$fillOtpOnly,
  [string]$targetEmail = $env:MYASUS_TARGET_EMAIL,
  [string]$targetPassword = $env:MYASUS_TARGET_PASSWORD,
  [string]$otpCode = $env:MYASUS_OTP_CODE
)
$ErrorActionPreference = 'SilentlyContinue'
try { [Console]::OutputEncoding = [System.Text.Encoding]::UTF8 } catch {}
Add-Type -AssemblyName UIAutomationClient
Add-Type -AssemblyName UIAutomationTypes
Add-Type -AssemblyName System.Windows.Forms
Add-Type -TypeDefinition @"
using System;
using System.Runtime.InteropServices;
public static class WinClick {
    public static bool Background = true;
    [DllImport("user32.dll")] public static extern bool SetForegroundWindow(IntPtr hWnd);
    [DllImport("user32.dll")] public static extern bool SetCursorPos(int X, int Y);
    [DllImport("user32.dll")] public static extern bool GetCursorPos(out POINT lpPoint);
    [DllImport("user32.dll")] public static extern void mouse_event(uint dwFlags, int dx, int dy, uint dwData, UIntPtr dwExtraInfo);
    [DllImport("user32.dll")] static extern bool PostMessage(IntPtr hWnd, uint msg, IntPtr wParam, IntPtr lParam);
    [DllImport("user32.dll")] static extern bool ShowWindowAsync(IntPtr hWnd, int nCmdShow);
    [DllImport("user32.dll")] static extern bool ScreenToClient(IntPtr hWnd, ref POINT pt);
    [DllImport("user32.dll")] static extern IntPtr ChildWindowFromPointEx(IntPtr hWnd, POINT pt, uint flags);
    [StructLayout(LayoutKind.Sequential)] public struct POINT { public int X; public int Y; }
    public static void Focus(IntPtr hwnd) {
        if (Background || hwnd == IntPtr.Zero) return;
        SetForegroundWindow(hwnd);
    }
    public static void RestoreNoActivate(IntPtr hwnd) {
        if (hwnd != IntPtr.Zero) ShowWindowAsync(hwnd, 4); // SW_SHOWNOACTIVATE
    }
    public static bool CloseHwnd(IntPtr hwnd) {
        if (hwnd != IntPtr.Zero) return PostMessage(hwnd, 0x0010, IntPtr.Zero, IntPtr.Zero); // WM_CLOSE
        return false;
    }
    public static bool PostEnter(IntPtr hwnd, int sx, int sy) {
        if (hwnd == IntPtr.Zero) return false;
        IntPtr target = DeepestChild(hwnd, sx, sy);
        PostMessage(target, 0x0100, (IntPtr)0x0D, IntPtr.Zero);
        System.Threading.Thread.Sleep(30);
        return PostMessage(target, 0x0101, (IntPtr)0x0D, IntPtr.Zero);
    }
    public static bool PostText(IntPtr hwnd, int sx, int sy, string text) {
        if (hwnd == IntPtr.Zero) return false;
        IntPtr target = DeepestChild(hwnd, sx, sy);
        if (!PostClick(hwnd, sx, sy)) return false;
        System.Threading.Thread.Sleep(80);
        for (int i = 0; i < 48; i++) {
            PostMessage(target, 0x0100, (IntPtr)0x08, IntPtr.Zero);
            PostMessage(target, 0x0101, (IntPtr)0x08, IntPtr.Zero);
        }
        System.Threading.Thread.Sleep(40);
        if (!string.IsNullOrEmpty(text)) {
            foreach (char ch in text) {
                PostMessage(target, 0x0102, (IntPtr)ch, IntPtr.Zero);
                System.Threading.Thread.Sleep(12);
            }
        }
        System.Threading.Thread.Sleep(60);
        return true;
    }
    static IntPtr DeepestChild(IntPtr root, int sx, int sy) {
        IntPtr cur = root;
        for (int i = 0; i < 16; i++) {
            POINT pt; pt.X = sx; pt.Y = sy;
            if (!ScreenToClient(cur, ref pt)) break;
            IntPtr child = ChildWindowFromPointEx(cur, pt, 0x0001 | 0x0002);
            if (child == IntPtr.Zero || child == cur) break;
            cur = child;
        }
        return cur;
    }
    public static bool PostClick(IntPtr hwnd, int sx, int sy) {
        if (hwnd == IntPtr.Zero) return false;
        IntPtr target = DeepestChild(hwnd, sx, sy);
        POINT pt; pt.X = sx; pt.Y = sy;
        if (!ScreenToClient(target, ref pt)) return false;
        IntPtr lp = (IntPtr)(((pt.Y & 0xFFFF) << 16) | (pt.X & 0xFFFF));
        PostMessage(target, 0x0200, IntPtr.Zero, lp);
        PostMessage(target, 0x0201, (IntPtr)1, lp);
        System.Threading.Thread.Sleep(40);
        return PostMessage(target, 0x0202, IntPtr.Zero, lp);
    }
    public static void ClickAt(IntPtr hwnd, int x, int y) {
        if (Background) { PostClick(hwnd, x, y); return; }
        RealClickAt(hwnd, x, y);
    }
    public static void RealClickAt(IntPtr hwnd, int x, int y) {
        POINT oldPt;
        bool hasOld = GetCursorPos(out oldPt);
        if (hwnd != IntPtr.Zero) {
            ShowWindowAsync(hwnd, 9); // SW_RESTORE
            SetForegroundWindow(hwnd);
            System.Threading.Thread.Sleep(160);
        }
        SetCursorPos(x, y);
        System.Threading.Thread.Sleep(70);
        mouse_event(0x0002, 0, 0, 0, UIntPtr.Zero);
        System.Threading.Thread.Sleep(50);
        mouse_event(0x0004, 0, 0, 0, UIntPtr.Zero);
        System.Threading.Thread.Sleep(60);
        if (hasOld) { SetCursorPos(oldPt.X, oldPt.Y); }
    }
}
"@

$AE = [System.Windows.Automation.AutomationElement]
$TW = [System.Windows.Automation.TreeWalker]::ControlViewWalker

[WinClick]::Background = ($env:MYASUS_FOREGROUND_INPUT -ne '1')
$BG = [WinClick]::Background

function Send-KeysSafe([string]$keys) {
  if ($BG) { return }
  [System.Windows.Forms.SendKeys]::SendWait($keys)
}

function Invoke-ByPattern($el, [int]$depth = 3) {
  $anc = $el
  for ($d = 0; $d -le $depth; $d++) {
    if (-not $anc) { break }
    try { $anc.GetCurrentPattern([System.Windows.Automation.InvokePattern]::Pattern).Invoke(); return $true } catch {}
    try { $anc.GetCurrentPattern([System.Windows.Automation.SelectionItemPattern]::Pattern).Select(); return $true } catch {}
    try { $anc.GetCurrentPattern([System.Windows.Automation.TogglePattern]::Pattern).Toggle(); return $true } catch {}
    try { $anc = $TW.GetParent($anc) } catch { $anc = $null }
  }
  return $false
}
$SUCCESS_PAT = 'successful|Success!|Success |Redeem code|redeem code|Congratulations|Open Google|Redemption complete|兌換成功|兑换成功'
$FAIL_PAT    = 'Redemption failed|backend|Error message|Error\s*code|Please try again|cannot find this registered product|not registered|does not have this registered product|並無此註冊產品|并无此注册产品|無此註冊產品|无此注册产品|(?<![A-Za-z0-9])-99(?![0-9])|錯誤代碼|错误代码|兌換失敗|兑换失败|伺服器發生問題|伺服器发生问题|無法兌換|无法兑换|錯誤訊息|错误讯息|稍後重試|稍后重试|已兌換|已兑换|已領取|已领取|發生錯誤|发生错误'
$POPUP_ERR_PAT = '(?<![A-Za-z0-9])-99(?![0-9])|錯誤代碼|错误代码|Error\s*code|錯誤訊息|错误讯息|Redemption failed|兌換失敗|兑换失败|伺服器發生問題|伺服器发生问题|experiencing an issue on the backend'

function Log([string]$m) {
  [Console]::Out.WriteLine(('[{0}] {1}' -f (Get-Date -Format 'HH:mm:ss'), $m))
  [Console]::Out.Flush()
}

function Restore-WinIfMinimized($w) {
  if (-not $w) { return }
  try {
    $wp = $w.GetCurrentPattern([System.Windows.Automation.WindowPattern]::Pattern)
    if ($wp.Current.WindowVisualState -eq [System.Windows.Automation.WindowVisualState]::Minimized) {
      if ($BG) {
        $h0 = Get-WindowHwnd $w
        if ($h0 -ne [IntPtr]::Zero) { [WinClick]::RestoreNoActivate($h0) }
      } else {
        $wp.SetWindowVisualState([System.Windows.Automation.WindowVisualState]::Normal)
      }
      Start-Sleep -Milliseconds 150
    }
  } catch {}
}

function Get-Win {
  $p = Get-Process AsusMyASUS -ErrorAction SilentlyContinue |
       Where-Object { $_.MainWindowHandle -ne 0 } | Select-Object -First 1
  if ($p) {
    try {
      $w0 = $AE::FromHandle($p.MainWindowHandle)
      Restore-WinIfMinimized $w0
      return $w0
    } catch {}
  }
  $top = $AE::RootElement.FindAll([System.Windows.Automation.TreeScope]::Children, [System.Windows.Automation.Condition]::TrueCondition)
  for ($i = 0; $i -lt $top.Count; $i++) {
    $w = $top.Item($i)
    $nm = ''; $cls = ''; $pid0 = 0
    try { $nm = $w.Current.Name; $cls = $w.Current.ClassName; $pid0 = [int]$w.Current.ProcessId } catch { continue }
    $pname = ''
    if ($pid0 -gt 0) {
      try { $pname = (Get-Process -Id $pid0 -ErrorAction SilentlyContinue).ProcessName } catch {}
    }
    if (($cls -eq 'ApplicationFrameWindow' -or $pname -eq 'AsusMyASUS') -and ($nm -and $nm.Trim() -match '^MyASUS\b')) {
      Restore-WinIfMinimized $w
      return $w
    }
  }
  return $null
}

function Get-WindowHwnd($w) {
  if ($w) {
    try {
      $h = [int64]$w.Current.NativeWindowHandle
      if ($h -ne 0) { return [IntPtr]$h }
    } catch {}
  }
  $p = Get-Process AsusMyASUS -ErrorAction SilentlyContinue |
       Where-Object { $_.MainWindowHandle -ne 0 } | Select-Object -First 1
  if ($p) { return $p.MainWindowHandle }
  return [IntPtr]::Zero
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
  $p = Get-Process AsusMyASUS -ErrorAction SilentlyContinue | Select-Object -First 1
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
  $p = Get-Process AsusMyASUS -ErrorAction SilentlyContinue | Select-Object -First 1
  if ($p) {
    $pc = New-Object System.Windows.Automation.PropertyCondition($AE::ProcessIdProperty, [int]$p.Id)
    $top = $AE::RootElement.FindAll([System.Windows.Automation.TreeScope]::Children, $pc)
    for ($i = 0; $i -lt $top.Count; $i++) { $wins += $top.Item($i) }
    if ($wins.Count -eq 0 -and $p.MainWindowHandle -ne 0) {
      try { $wins += $AE::FromHandle($p.MainWindowHandle) } catch {}
    }
  }
  $mainW = Get-Win
  if ($mainW -and ($wins.Count -eq 0)) { $wins += $mainW }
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

function Get-CurrentAccountEmail($w) {
  if (-not $w) { return '' }
  $acctEl = By-VisibleId $w 'CenterAccountText'
  if ($acctEl) {
    $txt = ''
    try { $txt = $acctEl.Current.Name } catch { $txt = '' }
    if ($txt -and ($txt -match '[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}')) {
      return $Matches[0].ToLowerInvariant()
    }
  }
  $hasLogout = [bool](By-VisibleId $w 'LogoutButton')
  if (-not $hasLogout) {
    $loName = By-Name $w '^登出$|^Logout$|^Sign out$'
    if ($loName -and (Is-Visible $loName)) { $hasLogout = $true }
  }
  if ($hasLogout -and (-not (By-VisibleId $w 'txtMail'))) {
    foreach ($nm in (All-VisibleNames)) {
      if ($nm -match '[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}') {
        $cand = $Matches[0].ToLowerInvariant()
        if ($cand -notmatch '@asus\.com$') { return $cand }
      }
    }
  }
  return ''
}

function Dismiss-RememberAsusIdPopup($w) {
  if (-not $w) { return $w }
  $allNames = (All-VisibleNames) -join ' | '
  if ($allNames -match '在此裝置記住我的\s*ASUS\s*ID|Remember my ASUS ID|記住我的\s*ASUS\s*ID') {
    $okBtn = By-VisibleId $w 'OKBtn'
    if (-not $okBtn) { $okBtn = By-Name $w '^確定$|^OK$|^Confirm$|^Yes$' }
    if ($okBtn) {
      Log 'dismiss_remember_id: clicking 確定 on Remember ASUS ID popup'
      Hit $okBtn
      Start-Sleep -Milliseconds 1400
      $w = Get-Win
    }
  }
  return $w
}

function Ensure-UserCenter($w) {
  if (-not $w) { return $null }
  $w = Dismiss-RememberAsusIdPopup $w
  if ((By-VisibleId $w 'CenterAccountText') -or (By-VisibleId $w 'OpenDropDownButton') -or (By-VisibleId $w 'SsoAddNewSsoButton') -or (By-VisibleId $w 'LogoutButton')) {
    return $w
  }
  if (By-VisibleId $w 'txtMail') { return $w }
  $back = By-Name $w '^Back$|^返回$'
  if (Is-Visible $back) {
    Hit $back
    Start-Sleep -Milliseconds 1200
    $w = Get-Win
  }
  if (-not ((By-VisibleId $w 'CenterAccountText') -or (By-VisibleId $w 'OpenDropDownButton') -or (By-VisibleId $w 'SsoAddNewSsoButton') -or (By-VisibleId $w 'txtMail'))) {
    $uc = By-Name $w '使用者中心|User Center'
    if ($uc) {
      $navDone = $false
      try { $uc.GetCurrentPattern([System.Windows.Automation.SelectionItemPattern]::Pattern).Select(); $navDone = $true } catch {}
      if (-not $navDone) {
        try { $uc.GetCurrentPattern([System.Windows.Automation.InvokePattern]::Pattern).Invoke(); $navDone = $true } catch {}
      }
      if (-not $navDone) { Click-WebElement $w $uc | Out-Null }
      Start-Sleep -Milliseconds 1500
      $w = Get-Win
    }
  }
  return $w
}

function Scroll-WebIntoView($el) {
  if (-not $el) { return }
  try { $el.GetCurrentPattern([System.Windows.Automation.ScrollItemPattern]::Pattern).ScrollIntoView() } catch {}
}

function Find-WebElement($w, [string]$id = '', [string]$namePat = '', $controlType = $null, [bool]$exactName = $false) {
  if (-not $w) { return $null }
  if ($id) {
    $cId = New-Object System.Windows.Automation.PropertyCondition($AE::AutomationIdProperty, $id)
    $allId = $w.FindAll([System.Windows.Automation.TreeScope]::Descendants, $cId)
    $fallbackId = $null
    for ($i = 0; $i -lt $allId.Count; $i++) {
      $el = $allId.Item($i)
      $nm = ''
      try { $nm = $el.Current.Name } catch { $nm = '' }
      if ($nm -match '尋找ASUS網頁|Search ASUS') { continue }
      try {
        $r = $el.Current.BoundingRectangle
        if ($r.Width -gt 0 -and $r.Height -gt 0) { return $el }
      } catch {}
      if (-not $fallbackId) { $fallbackId = $el }
    }
    if ($fallbackId) { return $fallbackId }
  }
  if ($namePat) {
    $cond = if ($controlType) {
      New-Object System.Windows.Automation.PropertyCondition($AE::ControlTypeProperty, $controlType)
    } else {
      [System.Windows.Automation.Condition]::TrueCondition
    }
    $all = $w.FindAll([System.Windows.Automation.TreeScope]::Descendants, $cond)
    $fallbackNm = $null
    for ($i = 0; $i -lt $all.Count; $i++) {
      $el = $all.Item($i)
      $nm = ''
      try { $nm = $el.Current.Name } catch { $nm = '' }
      if (-not $nm) { continue }
      $trimNm = $nm.Trim()
      if ($trimNm -match '尋找ASUS網頁|Search ASUS') { continue }
      $matched = if ($exactName) { $trimNm -eq $namePat } else { $trimNm -match $namePat }
      if (-not $matched) { continue }
      try {
        $r = $el.Current.BoundingRectangle
        if ($r.Width -gt 0 -and $r.Height -gt 0) { return $el }
      } catch {}
      if (-not $fallbackNm) { $fallbackNm = $el }
    }
    return $fallbackNm
  }
  return $null
}

function Click-WebElement($w, $el, [int]$xOffset = -1) {
  if (-not $w -or (-not $el)) { return $false }
  Scroll-WebIntoView $el
  Start-Sleep -Milliseconds 120
  if ($BG -and (Invoke-ByPattern $el 0)) { Start-Sleep -Milliseconds 90; return $true }
  $hwnd = Get-WindowHwnd $w
  try {
    $r = $el.Current.BoundingRectangle
    if ($r.Width -gt 2 -and $r.Height -gt 2 -and (-not [double]::IsInfinity($r.Left)) -and (-not [double]::IsNaN($r.Left))) {
      $cx = if ($xOffset -ge 0) { [int]($r.Left + [Math]::Min($xOffset, [int]$r.Width - 2)) } else { [int]($r.Left + $r.Width / 2) }
      $cy = [int]($r.Top + $r.Height / 2)
      [WinClick]::ClickAt($hwnd, $cx, $cy)
      Start-Sleep -Milliseconds 90
      return $true
    }
  } catch {}
  try { $el.GetCurrentPattern([System.Windows.Automation.InvokePattern]::Pattern).Invoke(); return $true } catch {}
  try { Hit $el; return $true } catch {}
  return $false
}

function Set-WebEditText($w, $el, [string]$val, [bool]$isSecret = $false) {
  if (-not $el) { return $false }
  if ($BG) {
    $vpOk = $false
    try {
      $vpBg = $el.GetCurrentPattern([System.Windows.Automation.ValuePattern]::Pattern)
      $vpBg.SetValue($val)
      Start-Sleep -Milliseconds 120
      $rbBg = ''
      try { $rbBg = [string]$vpBg.Current.Value } catch { $rbBg = '' }
      if (-not $isSecret) {
        if ($rbBg -eq $val) { return $true }
      } elseif ($rbBg.Length -gt 0 -or (-not $val)) {
        return $true
      }
    } catch {}
    # Chromium/WebView2 often blocks or hides ValuePattern on <input type="password">:
    # type directly into the WebView2 child HWND via WM_CHAR without stealing foreground focus.
    try {
      Scroll-WebIntoView $el
      Start-Sleep -Milliseconds 80
      $hwndBg = Get-WindowHwnd $w
      $rBg = $el.Current.BoundingRectangle
      if ($hwndBg -ne [IntPtr]::Zero -and $rBg.Width -gt 2 -and $rBg.Height -gt 2 -and (-not [double]::IsInfinity($rBg.Left)) -and (-not [double]::IsNaN($rBg.Left))) {
        $okPost = [WinClick]::PostText($hwndBg, [int]($rBg.Left + $rBg.Width / 2), [int]($rBg.Top + $rBg.Height / 2), $val)
        if ($okPost) {
          if ($isSecret) { return $true }
          $rbPost = ''
          try { $rbPost = [string]$el.GetCurrentPattern([System.Windows.Automation.ValuePattern]::Pattern).Current.Value } catch { $rbPost = '' }
          return ($rbPost -eq $val)
        }
      }
    } catch {}
    return $false
  }
  Scroll-WebIntoView $el
  Start-Sleep -Milliseconds 120
  $hwnd = Get-WindowHwnd $w
  $focused = $false
  try {
    $r = $el.Current.BoundingRectangle
    if ($r.Width -gt 2 -and $r.Height -gt 2 -and (-not [double]::IsInfinity($r.Left)) -and (-not [double]::IsNaN($r.Left))) {
      [WinClick]::ClickAt($hwnd, [int]($r.Left + $r.Width / 2), [int]($r.Top + $r.Height / 2))
      $focused = $true
    }
  } catch {}
  if (-not $focused) {
    try { $el.SetFocus(); $focused = $true } catch {}
  }
  Start-Sleep -Milliseconds 90

  if (-not $val) {
    try {
      Send-KeysSafe ('^a')
      Start-Sleep -Milliseconds 40
      Send-KeysSafe ('{BACKSPACE}')
    } catch {}
    return $true
  }

  $savedClip = $null
  $hadClip = $false
  try {
    if ([System.Windows.Forms.Clipboard]::ContainsText()) {
      $savedClip = [System.Windows.Forms.Clipboard]::GetText()
      $hadClip = $true
    }
  } catch {}

  $okPaste = $false
  try {
    if ($hwnd -ne [IntPtr]::Zero) { [WinClick]::Focus($hwnd); Start-Sleep -Milliseconds 60 }
    [System.Windows.Forms.Clipboard]::SetText($val)
    Start-Sleep -Milliseconds 40
    Send-KeysSafe ('^a')
    Start-Sleep -Milliseconds 40
    Send-KeysSafe ('{BACKSPACE}')
    Start-Sleep -Milliseconds 40
    Send-KeysSafe ('^v')
    Start-Sleep -Milliseconds 140
    $okPaste = $true
  } catch {}
  finally {
    if ($hadClip -and $null -ne $savedClip) {
      try { [System.Windows.Forms.Clipboard]::SetText($savedClip) } catch {}
    }
  }

  if (-not $isSecret) {
    $curVal = ''
    try { $curVal = $el.GetCurrentPattern([System.Windows.Automation.ValuePattern]::Pattern).Current.Value } catch { $curVal = '' }
    if ($curVal -eq $val) { return $true }
  } elseif ($okPaste) {
    $secLen = -1
    try { $secLen = $el.GetCurrentPattern([System.Windows.Automation.ValuePattern]::Pattern).Current.Value.Length } catch { $secLen = -1 }
    if ($secLen -eq $val.Length -or $secLen -gt 0) { return $true }
  }

  try {
    $el.SetFocus()
    Start-Sleep -Milliseconds 80
    Send-KeysSafe ('^a')
    Start-Sleep -Milliseconds 40
    $escaped = $val -replace '([+^%~(){}\[\]])', '{$1}'
    Send-KeysSafe ($escaped)
    Start-Sleep -Milliseconds 120
    if (-not $isSecret) {
      $curVal2 = ''
      try { $curVal2 = $el.GetCurrentPattern([System.Windows.Automation.ValuePattern]::Pattern).Current.Value } catch { $curVal2 = '' }
      if ($curVal2 -eq $val) { return $true }
    } else {
      return $true
    }
  } catch {}

  try {
    $vp = $el.GetCurrentPattern([System.Windows.Automation.ValuePattern]::Pattern)
    $vp.SetValue($val)
    return $true
  } catch {}
  return $false
}

function Get-CheckBoxOn($el) {
  if (-not $el) { return $false }
  try {
    $tp = $el.GetCurrentPattern([System.Windows.Automation.TogglePattern]::Pattern)
    return ($tp.Current.ToggleState -eq [System.Windows.Automation.ToggleState]::On)
  } catch { return $false }
}

function Ensure-CheckBoxChecked($w, $el, [string]$labelPat = '') {
  if (-not $el -and (-not $labelPat)) { return $false }
  if ($el -and (Get-CheckBoxOn $el)) { return $true }
  if ($el) {
    Scroll-WebIntoView $el
    Start-Sleep -Milliseconds 80
    try {
      $tp = $el.GetCurrentPattern([System.Windows.Automation.TogglePattern]::Pattern)
      if ($tp.Current.ToggleState -ne [System.Windows.Automation.ToggleState]::On) {
        $tp.Toggle()
        Start-Sleep -Milliseconds 120
      }
      if ($tp.Current.ToggleState -eq [System.Windows.Automation.ToggleState]::On) { return $true }
    } catch {}
    if (Click-WebElement $w $el -1) {
      Start-Sleep -Milliseconds 120
      if (Get-CheckBoxOn $el) { return $true }
    }
  }
  if ($labelPat -and $w) {
    $lbl = Find-WebElement $w '' $labelPat $null $false
    if ($lbl) {
      Click-WebElement $w $lbl 10 | Out-Null
      Start-Sleep -Milliseconds 120
      if ($el) { return (Get-CheckBoxOn $el) }
      return $true
    }
  }
  return $false
}

function Find-SsoField($w, [string]$id, [string]$namePat) {
  if (-not $w) { return $null }
  if ($id) {
    $byId = Find-WebElement $w $id '' $null $false
    if ($byId) { return $byId }
  }
  if ($namePat) {
    return (Find-WebElement $w '' $namePat ([System.Windows.Automation.ControlType]::Edit) $false)
  }
  return $null
}

function Find-SsoCandidateWindows {
  $top = $AE::RootElement.FindAll([System.Windows.Automation.TreeScope]::Children, [System.Windows.Automation.Condition]::TrueCondition)
  $ssoFirst = @()
  $myAsusNext = @()
  for ($i = 0; $i -lt $top.Count; $i++) {
    $w = $top.Item($i)
    $nm = ''
    $cls = ''
    try { $nm = $w.Current.Name; $cls = $w.Current.ClassName } catch { continue }
    if ($nm -match '加入華碩帳號|登入華碩帳號|ASUS Account|account\.asus\.com|Sign up.*ASUS|馬上加入') {
      $ssoFirst += $w
      continue
    }
    $pid0 = 0
    try { $pid0 = [int]$w.Current.ProcessId } catch {}
    $pname = ''
    if ($pid0 -gt 0) {
      try { $pname = (Get-Process -Id $pid0 -ErrorAction SilentlyContinue).ProcessName } catch {}
    }
    if ($pname -match 'AsusMyASUS|ApplicationFrameHost' -or $nm -match '^MyASUS$') {
      $myAsusNext += $w
    } elseif ($nm -match '華碩|ASUS' -and $pname -match 'msedge|chrome|firefox|brave|opera|webview') {
      $ssoFirst += $w
    }
  }
  return ($ssoFirst + $myAsusNext)
}

function Close-StaleSsoPopups([int]$maxKeep = 1) {
  # Never touch windows owned by MyASUS / its WebView2 (closing them freezes MyASUS with a dimmed modal).
  # Only close duplicate SSO tabs in real standalone browsers, and only when explicitly opted in.
  if ($env:MYASUS_NO_WEBVIEW_CLEANUP -eq '1' -or $env:MYASUS_CLOSE_DUP_SSO -ne '1') { return 0 }
  $top = $AE::RootElement.FindAll([System.Windows.Automation.TreeScope]::Children, [System.Windows.Automation.Condition]::TrueCondition)
  $popups = @()
  for ($i = 0; $i -lt $top.Count; $i++) {
    $w = $top.Item($i)
    $nm = ''
    try { $nm = [string]$w.Current.Name } catch { continue }
    $pid0 = 0
    try { $pid0 = [int]$w.Current.ProcessId } catch {}
    $pname = ''
    if ($pid0 -gt 0) {
      try { $pname = (Get-Process -Id $pid0 -ErrorAction SilentlyContinue).ProcessName } catch {}
    }
    if ($pname -match 'AsusMyASUS|ApplicationFrameHost|webview' -or $nm -match '^MyASUS\b') { continue }
    if ($pname -match '^(msedge|chrome|firefox|brave|opera)$' -and $nm -match '華碩|ASUS|account\.asus\.com') {
      $popups += $w
    }
  }
  $closed = 0
  for ($j = $maxKeep; $j -lt $popups.Count; $j++) {
    $pw = $popups[$j]
    $didClose = $false
    try {
      $wp = $pw.GetCurrentPattern([System.Windows.Automation.WindowPattern]::Pattern)
      if ($wp) { $wp.Close(); $didClose = $true }
    } catch {}
    if (-not $didClose) {
      try {
        $hw = [IntPtr]::Zero
        try { $hw = [IntPtr]$pw.Current.NativeWindowHandle } catch {}
        if ($hw -ne [IntPtr]::Zero) { [WinClick]::CloseHwnd($hw) | Out-Null; $didClose = $true }
      } catch {}
    }
    if ($didClose) { $closed++ }
  }
  if ($closed -gt 0) {
    Log ("webview_cleanup: closed $closed extra SSO WebView2 popup(s)")
    Start-Sleep -Milliseconds 300
  }
  return $closed
}

function Find-ActiveSsoWindow([string]$needId = 'txtMail') {
  foreach ($cand in (Find-SsoCandidateWindows)) {
    if (Find-WebElement $cand $needId '' $null $false) {
      return $cand
    }
  }
  return $null
}

function Open-SsoLoginScreen($w) {
  Close-StaleSsoPopups 1 | Out-Null
  $activeWin = Find-ActiveSsoWindow 'txtMail'
  if ($activeWin) { return $activeWin }

  # If an SSO popup window is already open (e.g. still loading/reloading), reuse it instead of spawning another
  foreach ($cand in (Find-SsoCandidateWindows)) {
    $cnm = ''; $cpid = 0; $cpname = ''
    try { $cnm = [string]$cand.Current.Name; $cpid = [int]$cand.Current.ProcessId } catch {}
    if ($cpid -gt 0) { try { $cpname = (Get-Process -Id $cpid -ErrorAction SilentlyContinue).ProcessName } catch {} }
    if ($cpname -notmatch 'AsusMyASUS|ApplicationFrameHost' -and $cnm -notmatch '^MyASUS$') {
      return $cand
    }
  }

  $w = Ensure-UserCenter $w
  if (-not $w) { return $null }
  if (Find-SsoField $w 'txtMail' '帳號|電子郵件|Email') { return $w }

  $addNew = By-VisibleId $w 'SsoAddNewSsoButton'
  if ($addNew) {
    Hit $addNew
    Start-Sleep -Milliseconds 1400
    $aw = Find-ActiveSsoWindow 'txtMail'
    if ($aw) { return $aw }
    return (Get-Win)
  }
  $dd = By-VisibleId $w 'OpenDropDownButton'
  if ($dd) {
    Hit $dd
    Start-Sleep -Milliseconds 600
    $w2 = Get-Win
    $addNew2 = By-VisibleId $w2 'SsoAddNewSsoButton'
    if ($addNew2) {
      Hit $addNew2
      Start-Sleep -Milliseconds 1400
      $aw = Find-ActiveSsoWindow 'txtMail'
      if ($aw) { return $aw }
      return (Get-Win)
    }
    $addTxt = By-Name $w2 '新增.*帳號|Add.*account|其他帳號|登入帳號'
    if ($addTxt) {
      Click-WebElement $w2 $addTxt | Out-Null
      Start-Sleep -Milliseconds 1400
      $aw = Find-ActiveSsoWindow 'txtMail'
      if ($aw) { return $aw }
      return (Get-Win)
    }
  }
  if (-not (Find-WebElement $w '' '忘記密碼|Forgot password' $null $false)) {
    $loginBtn = By-VisibleId $w 'LoginButton'
    if (-not $loginBtn) {
      $loginBtn = Find-WebElement $w '' '^登入$|^登入帳號$|^登入華碩帳號$|^會員登入$|^Login$|^Sign in$' $null $false
    }
    if ($loginBtn) {
      Click-WebElement $w $loginBtn | Out-Null
      Start-Sleep -Milliseconds 1400
      $aw = Find-ActiveSsoWindow 'txtMail'
      if ($aw) { return $aw }
      return (Get-Win)
    }
  }
  return $w
}

function Switch-CachedAccount([string]$emailAddr) {
  if (-not $emailAddr) { return $false }
  $target = $emailAddr.Trim().ToLowerInvariant()
  $w = Ensure-UserCenter (Get-Win)
  if (-not $w) { return $false }
  $cur = Get-CurrentAccountEmail $w
  if ($cur -eq $target) {
    Log ('CURRENT_ACCOUNT=' + $cur)
    return $true
  }
  $dd = By-VisibleId $w 'OpenDropDownButton'
  if (-not $dd) {
    Log ('CURRENT_ACCOUNT=' + $cur)
    Log 'switch_cached: OpenDropDownButton not found'
    return $false
  }
  $ddOpened = $false
  try { $dd.GetCurrentPattern([System.Windows.Automation.ExpandCollapsePattern]::Pattern).Expand(); $ddOpened = $true } catch {}
  if (-not $ddOpened) { Hit $dd }
  Start-Sleep -Milliseconds 700
  $emailRe = '(?i)(?<![A-Za-z0-9._%+\-])' + [Regex]::Escape($target) + '(?![A-Za-z0-9.\-])'
  $clicked = $false
  foreach ($winCand in (All-Wins)) {
    $all = $winCand.FindAll([System.Windows.Automation.TreeScope]::Descendants, [System.Windows.Automation.Condition]::TrueCondition)
    for ($i = 0; $i -lt $all.Count; $i++) {
      $el = $all.Item($i)
      if (-not (Is-Visible $el)) { continue }
      $nm = ''
      try { $nm = $el.Current.Name } catch { $nm = '' }
      if ($nm -and ($nm -match $emailRe)) {
        $curId = ''
        try { $curId = $el.Current.AutomationId } catch { $curId = '' }
        if ($curId -eq 'CenterAccountText') { continue }
        Log ('switch_cached: selecting cached SSO account ' + $target)
        $anc = $el
        for ($d = 0; $d -lt 4; $d++) {
          if (-not $anc) { break }
          try { $anc.GetCurrentPattern([System.Windows.Automation.SelectionItemPattern]::Pattern).Select(); $clicked = $true; break } catch {}
          try { $anc.GetCurrentPattern([System.Windows.Automation.InvokePattern]::Pattern).Invoke(); $clicked = $true; break } catch {}
          try { $anc = $TW.GetParent($anc) } catch { $anc = $null }
        }
        if (-not $clicked) {
          Click-WebElement $winCand $el | Out-Null
          $clicked = $true
        }
        break
      }
    }
    if ($clicked) { break }
  }
  if (-not $clicked) {
    $closeDd = By-VisibleId (Get-Win) 'SsoManagerDropDown_CloseButton'
    if ($closeDd) { Hit $closeDd }
    Log ('CURRENT_ACCOUNT=' + $cur)
    return $false
  }
  for ($t = 0; $t -lt 15; $t++) {
    Start-Sleep -Milliseconds 400
    if (Find-ActiveSsoWindow 'txtMail') {
      Log 'CURRENT_ACCOUNT='
      return $false
    }
    $wAfter = Ensure-UserCenter (Get-Win)
    $nowAcc = Get-CurrentAccountEmail $wAfter
    if ($nowAcc -eq $target) {
      Log ('CURRENT_ACCOUNT=' + $nowAcc)
      return $true
    }
  }
  $finalAcc = Get-CurrentAccountEmail (Get-Win)
  Log ('CURRENT_ACCOUNT=' + $finalAcc)
  return ($finalAcc -eq $target)
}

function Select-WebBirthday($w, [string]$yr = '1995', [string]$mo = '6', [string]$dy = '15') {
  if (-not $w) { return $false }
  $yOk = $false; $mOk = $false; $dOk = $false

  $yBox = Find-WebElement $w '' '^(年|Year)$' $null $false
  if ($yBox -and (Click-WebElement $w $yBox)) {
    Start-Sleep -Milliseconds 280
    $yOpt = Find-WebElement $w '' $yr $null $true
    if ($yOpt -and (Click-WebElement $w $yOpt)) { $yOk = $true }
    Start-Sleep -Milliseconds 180
  } elseif (Find-WebElement $w '' '^(19\d\d|20[012]\d)$' $null $false) {
    $yOk = $true
  }

  $mBox = Find-WebElement $w '' '^(月|Month)$' $null $false
  if ($mBox -and (Click-WebElement $w $mBox)) {
    Start-Sleep -Milliseconds 280
    $mOpt = Find-WebElement $w '' $mo $null $true
    if ($mOpt -and (Click-WebElement $w $mOpt)) { $mOk = $true }
    Start-Sleep -Milliseconds 180
  }

  $dBox = Find-WebElement $w '' '^(日|Day)$' $null $false
  if ($dBox -and (Click-WebElement $w $dBox)) {
    Start-Sleep -Milliseconds 280
    $dOpt = Find-WebElement $w '' $dy $null $true
    if ($dOpt -and (Click-WebElement $w $dOpt)) { $dOk = $true }
    Start-Sleep -Milliseconds 180
  }
  return ($yOk -and $mOk -and $dOk)
}

function Ensure-WebAgreements($w) {
  $allBox = Find-WebElement $w 'option' '' $null $false
  $okAll = Ensure-CheckBoxChecked $w $allBox '我同意全部選項|Agree.*all'
  Start-Sleep -Milliseconds 140
  $opt1 = Find-WebElement $w 'option1' '' $null $false
  $opt2 = Find-WebElement $w 'option2' '' $null $false
  if ($opt1 -and (-not (Get-CheckBoxOn $opt1))) {
    Ensure-CheckBoxChecked $w $opt1 '我已閱讀並同意.*華碩「隱私權政策」' | Out-Null
    Start-Sleep -Milliseconds 100
  }
  if ($opt2 -and (-not (Get-CheckBoxOn $opt2))) {
    Ensure-CheckBoxChecked $w $opt2 '我已閱讀並同意.*華碩雲端' | Out-Null
    Start-Sleep -Milliseconds 100
  }
  $ok1 = if ($opt1) { Get-CheckBoxOn $opt1 } else { $okAll }
  $ok2 = if ($opt2) { Get-CheckBoxOn $opt2 } else { $okAll }
  return ($okAll -or ($ok1 -and $ok2))
}

function Find-SsoSubmitButton($w, $anchorEl, [string]$exactPat, [string]$idPat = '', [string]$extraExcludePat = '') {
  if (-not $w) { return $null }
  $baseExclude = '尋找ASUS網頁|Search ASUS|Google|Facebook|Apple|Microsoft|LINE|WeChat|微博|一次性|忘記密碼|Forgot|立即註冊|馬上加入|Sign\s*up|Register|重新|重發|傳送|再寄|Resend|Send\s*again|返回|上一步|取消|Back|Cancel|變更|其他方式|another'
  $excludePat = if ($extraExcludePat) { "$baseExclude|$extraExcludePat" } else { $baseExclude }

  $hasAnchor = $false
  $aTop = 0.0; $aBottom = 0.0; $aLeft = 0.0; $aRight = 0.0
  if ($anchorEl) {
    try {
      $ar = $anchorEl.Current.BoundingRectangle
      if ($ar.Width -gt 2 -and $ar.Height -gt 2 -and (-not [double]::IsInfinity($ar.Left)) -and (-not [double]::IsNaN($ar.Left))) {
        $hasAnchor = $true
        $aTop = [double]$ar.Top
        $aBottom = [double]$ar.Bottom
        $aLeft = [double]$ar.Left
        $aRight = [double]$ar.Right
      }
    } catch {}
  }

  $all = $w.FindAll([System.Windows.Automation.TreeScope]::Descendants, [System.Windows.Automation.Condition]::TrueCondition)
  $bestEl = $null
  $bestScore = -999999.0
  for ($i = 0; $i -lt $all.Count; $i++) {
    $el = $all.Item($i)
    $aid = ''; $nm = ''; $ctId = 0; $enabled = $true
    try {
      $aid = [string]$el.Current.AutomationId
      $nm = [string]$el.Current.Name
      $ctId = [int]$el.Current.ControlType.Id
      $enabled = [bool]$el.Current.IsEnabled
    } catch { continue }
    if (-not $enabled) { continue }
    if ($ctId -eq [System.Windows.Automation.ControlType]::Edit.Id -or
        $ctId -eq [System.Windows.Automation.ControlType]::CheckBox.Id -or
        $ctId -eq [System.Windows.Automation.ControlType]::Document.Id -or
        $ctId -eq [System.Windows.Automation.ControlType]::Window.Id -or
        $ctId -eq [System.Windows.Automation.ControlType]::Pane.Id) { continue }

    $trimNm = if ($nm) { $nm.Trim() } else { '' }
    if ($trimNm -and ($trimNm -match $excludePat)) { continue }

    $idMatched = ($idPat -and $aid -and ($aid -match $idPat))
    $nmMatched = ($exactPat -and $trimNm -and ($trimNm -match $exactPat))
    if ((-not $idMatched) -and (-not $nmMatched)) { continue }

    $r = $null
    try { $r = $el.Current.BoundingRectangle } catch { $r = $null }
    if (-not $r -or $r.Width -le 12 -or $r.Height -le 12 -or [double]::IsInfinity($r.Left) -or [double]::IsNaN($r.Left)) {
      try {
        $pEl = $TW.GetParent($el)
        if ($pEl) { $r = $pEl.Current.BoundingRectangle }
      } catch { $r = $null }
    }
    if (-not $r -or $r.Width -le 12 -or $r.Height -le 12 -or [double]::IsInfinity($r.Left) -or [double]::IsNaN($r.Left)) { continue }

    if ($hasAnchor) {
      # Reject headers/titles/nav items located above the input field
      if ($r.Bottom -lt ($aTop - 8)) { continue }
      # Reject left navigation sidebar items when SSO pane is to the right
      if ($aLeft -gt 200 -and $r.Right -lt ($aLeft - 80)) { continue }
    }

    $score = 0.0
    if ($idMatched) { $score += 400.0 }
    if ($ctId -eq [System.Windows.Automation.ControlType]::Button.Id) {
      $score += 300.0
    } elseif ($ctId -eq [System.Windows.Automation.ControlType]::Hyperlink.Id) {
      $score += 260.0
    } elseif ($ctId -eq [System.Windows.Automation.ControlType]::Custom.Id -or $ctId -eq [System.Windows.Automation.ControlType]::Group.Id) {
      $score += 120.0
    } else {
      $score += 40.0
    }
    try {
      $null = $el.GetCurrentPattern([System.Windows.Automation.InvokePattern]::Pattern)
      $score += 80.0
    } catch {}

    if ($hasAnchor) {
      if ($r.Top -ge ($aBottom - 12)) { $score += 200.0 }
      $vDist = [Math]::Abs($r.Top - $aBottom)
      $score -= [Math]::Min(180.0, ($vDist * 0.35))
      if ($r.Right -gt ($aLeft - 60) -and $r.Left -lt ($aRight + 60)) { $score += 120.0 }
    }

    if ($score -gt $bestScore) {
      $bestScore = $score
      $bestEl = $el
    }
  }
  return $bestEl
}

function Invoke-SsoSubmitButton($w, $btn, $watchEditEl, [string]$stopTextPat = '') {
  $clicked = $false
  if ($w -and $btn) {
    Scroll-WebIntoView $btn
    Start-Sleep -Milliseconds 180
    $targetClickEl = $btn
    try {
      $br = $btn.Current.BoundingRectangle
      if ($br.Width -le 4 -or $br.Height -le 4) {
        $pBtn = $TW.GetParent($btn)
        if ($pBtn) { $targetClickEl = $pBtn }
      }
    } catch {}
    if (Click-WebElement $w $targetClickEl) {
      $clicked = $true
    } else {
      try {
        $btn.GetCurrentPattern([System.Windows.Automation.InvokePattern]::Pattern).Invoke()
        $clicked = $true
      } catch {}
    }
  }

  $stillOnInput = $false
  $blockedByPrompt = $false
  for ($wSub = 0; $wSub -lt 4; $wSub++) {
    Start-Sleep -Milliseconds 500
    $stillOnInput = ($watchEditEl -and (Is-Visible $watchEditEl))
    if ($stillOnInput) {
      try { if (-not $watchEditEl.Current.IsEnabled) { $stillOnInput = $false } } catch { $stillOnInput = $false }
    }
    if (-not $stillOnInput) { break }
    if ($stopTextPat -and $w) {
      $curTxt = (Names $w) -join ' | '
      if ($curTxt -match $stopTextPat) { $blockedByPrompt = $true; break }
    }
  }

  if ($stillOnInput -and (-not $blockedByPrompt) -and $w) {
    if (-not $clicked -and $btn) {
      try {
        $btn.GetCurrentPattern([System.Windows.Automation.InvokePattern]::Pattern).Invoke()
        $clicked = $true
        Start-Sleep -Milliseconds 900
      } catch {}
    } elseif ($BG -and $watchEditEl) {
      try {
        $hwnd = Get-WindowHwnd $w
        $er = $watchEditEl.Current.BoundingRectangle
        if ($hwnd -ne [IntPtr]::Zero -and $er.Width -gt 2 -and $er.Height -gt 2) {
          [WinClick]::PostEnter($hwnd, [int]($er.Left + $er.Width / 2), [int]($er.Top + $er.Height / 2)) | Out-Null
          $clicked = $true
          Start-Sleep -Milliseconds 900
        }
      } catch {}
    } elseif ((-not $BG) -and $btn) {
      try {
        Scroll-WebIntoView $btn
        Start-Sleep -Milliseconds 150
        $hwndReal = Get-WindowHwnd $w
        $rbReal = $btn.Current.BoundingRectangle
        if ($rbReal.Width -le 4 -or $rbReal.Height -le 4) {
          $pReal = $TW.GetParent($btn)
          if ($pReal) { $rbReal = $pReal.Current.BoundingRectangle }
        }
        if ($hwndReal -ne [IntPtr]::Zero -and $rbReal.Width -gt 2 -and $rbReal.Height -gt 2 -and (-not [double]::IsInfinity($rbReal.Left)) -and (-not [double]::IsNaN($rbReal.Left))) {
          [WinClick]::RealClickAt($hwndReal, [int]($rbReal.Left + $rbReal.Width / 2), [int]($rbReal.Top + $rbReal.Height / 2))
          $clicked = $true
          Start-Sleep -Milliseconds 900
        }
      } catch {}
    }
  }

  $wPost = Get-Win
  if ($wPost) { Dismiss-RememberAsusIdPopup $wPost | Out-Null }
  return $clicked
}

function Prepare-SsoLoginForm([string]$emailAddr, [string]$pw) {
  $w = Open-SsoLoginScreen (Get-Win)
  $lastLoginSwitch = [DateTime]::MinValue
  $deadline = (Get-Date).AddSeconds(22)
  for ($k = 0; $k -lt 15; $k++) {
    if ((Get-Date) -ge $deadline) { break }
    $aw = Find-ActiveSsoWindow 'txtMail'
    if ($aw) { $w = $aw }
    elseif (-not $w) { $w = Open-SsoLoginScreen (Get-Win) }
    if ($w) {
      $errTxt = (Names $w) -join ' | '
      if ($errTxt -match "ERR_CONNECTION_CLOSED|ERR_CONNECTION_RESET|ERR_PROXY_CONNECTION_FAILED|ERR_TUNNEL_CONNECTION_FAILED|ERR_TIMED_OUT|502 Bad Gateway|can't reach this page|closed the connection") {
        Log 'UI_DETAIL=PAGE_ERROR_CONNECTION_CLOSED'
        Log 'prepare_login: WebView2 error page detected -> fail fast'
        return $false
      }
    }

    $pw2Check = Find-SsoField $w 'txtPassword2' '確認密碼|Confirm'
    if ($pw2Check -and (Is-Visible $pw2Check) -and (((Get-Date) - $lastLoginSwitch).TotalSeconds -ge 2.5)) {
      $backLogin = Find-WebElement $w 'LogInLink' '已有帳號.*登入|返回登入|^Log in$' $null $false
      if ($backLogin) {
        Log 'prepare_login: on SignUp screen, clicking LogInLink to switch to Login'
        Click-WebElement $w $backLogin | Out-Null
        $lastLoginSwitch = Get-Date
        Start-Sleep -Milliseconds 1200
        continue
      }
    }

    $mailBox = Find-SsoField $w 'txtMail' '帳號|電子郵件|Email'
    $pwBox = Find-SsoField $w 'txtPassword1' '^密碼$|^Password$'
    if ($mailBox -and $pwBox) {
      Start-Sleep -Milliseconds 350
      $mOk = $false
      $pOk = $false
      $rOk = $false
      for ($vTry = 0; $vTry -lt 3; $vTry++) {
        $mailBox = Find-SsoField $w 'txtMail' '帳號|電子郵件|Email'
        $pwBox = Find-SsoField $w 'txtPassword1' '^密碼$|^Password$'
        if (-not $mailBox -or (-not $pwBox)) { Start-Sleep -Milliseconds 350; continue }
        $mOk = Set-WebEditText $w $mailBox $emailAddr $false
        $pOk = Set-WebEditText $w $pwBox ($pw + '') $true
        try { Send-KeysSafe ('{TAB}') } catch {}
        $remBox = Find-WebElement $w 'option' '' $null $false
        $rOk = Ensure-CheckBoxChecked $w $remBox '記住我|Remember me'
        Start-Sleep -Milliseconds 500
        $rbMail = ''
        try { $rbMail = $mailBox.GetCurrentPattern([System.Windows.Automation.ValuePattern]::Pattern).Current.Value } catch { $rbMail = '' }
        if ($rbMail -and ($rbMail.Trim().ToLowerInvariant() -eq $emailAddr.Trim().ToLowerInvariant())) {
          $mOk = $true
          break
        }
        $mOk = $false
      }

      $loginBtn = $null
      for ($bTry = 0; $bTry -lt 4; $bTry++) {
        $loginBtn = Find-SsoSubmitButton $w $pwBox '^(登入|登\s*入|登录|登\s*录|Login|Log\s*in|Sign\s*in|下一步|Next|Continue)$' '^(btnLogin|btnSignIn|btnSubmit|loginBtn|submitBtn)$'
        if ($loginBtn) { break }
        Start-Sleep -Milliseconds 220
      }

      $clicked = $false
      $hasPw = [bool]($pw -and $pw.Length -gt 0)
      if ($hasPw -and $mOk -and $pOk) {
        $rlPat = '目前系統無法完成驗證|請稍候.*分鐘|請稍後.*分鐘|unable to complete verification|try again in \d+ minute|too many attempts'
        $unverPat = 'chưa được xác minh|Gửi lại Email xác minh|not been verified|account is not verified|unverified|尚未驗證|未驗證|重新寄送驗證信'
        $clicked = Invoke-SsoSubmitButton $w $loginBtn $pwBox ('密碼錯誤|帳號或密碼|驗證碼|認證碼|' + $rlPat + '|' + $unverPat + '|incorrect|invalid|wrong\s*password|reCAPTCHA|機器人|captcha')
        for ($rlCheck = 0; $rlCheck -lt 6; $rlCheck++) {
          Start-Sleep -Milliseconds 450
          $postLoginTxt = (Names $w) -join ' | '
          if ($postLoginTxt -match $unverPat) {
            Log 'UI_DETAIL=ACCOUNT_UNVERIFIED'
            Log 'prepare_login: ASUS account unverified detected'
            return $false
          }
          if ($postLoginTxt -match $rlPat) {
            Log 'UI_DETAIL=RATE_LIMIT_WAIT_60S'
            Log 'prepare_login: ASUS 1-minute verification rate limit detected'
            return $false
          }
          $pwStill = Find-SsoField $w 'txtPassword1' '^密碼$|^Password$'
          if (-not $pwStill -or (-not (Is-Visible $pwStill))) { break }
        }
      } elseif ($loginBtn) {
        Scroll-WebIntoView $loginBtn
      }

      $winName = ''
      $btnName = ''
      try { $winName = $w.Current.Name } catch {}
      if ($loginBtn) { try { $btnName = ($loginBtn.Current.Name + '').Trim() } catch {} }
      $detail = ('win={0} mail={1} pw={2} remember={3} btn={4}({5}) clicked={6}' -f $winName, $mOk, $pOk, $rOk, [bool]$loginBtn, $btnName, $clicked)
      Log ('UI_DETAIL=' + $detail)
      Log ('prepare_login: ' + $detail)
      if ($hasPw) {
        return ($mOk -and $pOk -and $clicked)
      }
      return $mOk
    }
    Start-Sleep -Milliseconds 400
  }
  Log 'UI_DETAIL=txtMail/txtPassword1 not found in MyASUS or browser window'
  Log 'prepare_login: txtMail/txtPassword1 not found in UIA tree'
  return $false
}

function Prepare-SsoRegisterForm([string]$emailAddr, [string]$pw) {
  $w = Find-ActiveSsoWindow 'txtPassword2'
  if (-not $w) {
    $w = Open-SsoLoginScreen (Get-Win)
  }
  $lastSignUpClick = [DateTime]::MinValue
  $triedErrReload = $false
  $deadline = (Get-Date).AddSeconds(26)
  for ($k = 0; $k -lt 15; $k++) {
    if ((Get-Date) -ge $deadline) { break }
    $aw = Find-ActiveSsoWindow 'txtPassword2'
    if ($aw) { $w = $aw }
    else {
      $awLogin = Find-ActiveSsoWindow 'txtMail'
      if ($awLogin) { $w = $awLogin }
      elseif (-not $w) { $w = Get-Win }
    }
    if ($w) {
      $errTxt = (Names $w) -join ' | '
      if ($errTxt -match "ERR_CONNECTION_CLOSED|ERR_CONNECTION_RESET|ERR_PROXY_CONNECTION_FAILED|ERR_TUNNEL_CONNECTION_FAILED|ERR_TIMED_OUT|502 Bad Gateway|can't reach this page|closed the connection") {
        if (-not $triedErrReload) {
          $triedErrReload = $true
          Log 'prepare_register: WebView2 error page detected -> reloading User Center / SSO view...'
          $homeTab = By-Name $w '^首頁$|^Home$'
          $ucTab = By-Name $w '使用者中心|User Center'
          if ($homeTab -and $ucTab) {
            try { $homeTab.GetCurrentPattern([System.Windows.Automation.SelectionItemPattern]::Pattern).Select() } catch { Hit $homeTab }
            Start-Sleep -Milliseconds 700
            try { $ucTab.GetCurrentPattern([System.Windows.Automation.SelectionItemPattern]::Pattern).Select() } catch { Hit $ucTab }
            Start-Sleep -Milliseconds 1800
          } else {
            try { Focus-Win $w; Send-KeysSafe ('{F5}') } catch {}
            Start-Sleep -Milliseconds 1800
          }
          $w = Open-SsoLoginScreen (Get-Win)
          continue
        }
        if ($errTxt -match "ERR_PROXY_CONNECTION_FAILED|something wrong with the proxy server") {
          Log 'UI_DETAIL=PAGE_ERROR_PROXY_FAILED'
          Log 'prepare_register: WebView2 proxy error detected -> fail fast'
        } else {
          Log 'UI_DETAIL=PAGE_ERROR_CONNECTION_CLOSED'
          Log 'prepare_register: WebView2 error page detected -> fail fast'
        }
        return $false
      }
    }
    $mailBox = Find-SsoField $w 'txtMail' '帳號|電子郵件|Email'
    $pw1Box = Find-SsoField $w 'txtPassword1' '^密碼$|Password'
    $pw2Box = Find-SsoField $w 'txtPassword2' '確認密碼|Confirm'
    if ($mailBox -and $pw1Box -and $pw2Box) {
      $mOk = Set-WebEditText $w $mailBox $emailAddr $false
      $p1Ok = Set-WebEditText $w $pw1Box $pw $true
      Start-Sleep -Milliseconds 600
      $pageTxt1 = (Names $w) -join ' | '
      if ($pageTxt1 -match '此帳號已註冊|已經註冊|已被註冊|already registered|already exists|đã được đăng ký|tài khoản.*tồn tại') {
        Log 'UI_DETAIL=EMAIL_EXISTS'
        Log ('prepare_register: email already registered -> ' + $emailAddr)
        return $false
      }
      $p2Ok = Set-WebEditText $w $pw2Box $pw $true
      try { Send-KeysSafe ('{TAB}'); Start-Sleep -Milliseconds 350 } catch {}
      $pageTxt2 = (Names $w) -join ' | '
      if ($pageTxt2 -match '此帳號已註冊|已經註冊|已被註冊|already registered|already exists|đã được đăng ký|tài khoản.*tồn tại') {
        Log 'UI_DETAIL=EMAIL_EXISTS'
        Log ('prepare_register: email already registered -> ' + $emailAddr)
        return $false
      }
      $bdayOk = Select-WebBirthday $w '1995' '6' '15'
      $agOk = Ensure-WebAgreements $w
      $submitBtn = Find-WebElement $w '' '^加入帳號$' $null $false
      $clicked = $false
      if ($submitBtn) {
        Scroll-WebIntoView $submitBtn
        Start-Sleep -Milliseconds 200
        # Only click if required fields succeeded
        if ($mOk -and $p1Ok -and $p2Ok) {
          try {
            $invoke = $submitBtn.GetCurrentPattern([System.Windows.Automation.InvokePattern]::Pattern)
            $invoke.Invoke()
            $clicked = $true
          } catch {
            # Fallback if your script defines a custom Click-WebElement helper
            if (Get-Command Click-WebElement -ErrorAction SilentlyContinue) {
              $clicked = Click-WebElement $w $submitBtn
            }
          }
        }
      }
      $winName = ''
      try { $winName = $w.Current.Name } catch {}
      $detail = ('win={0} mail={1} pw1={2} pw2={3} bday={4} agree={5} btn={6} clicked={7}' -f $winName, $mOk, $p1Ok, $p2Ok, $bdayOk, $agOk, [bool]$submitBtn, $clicked)
      Log ('UI_DETAIL=' + $detail)
      Log ('prepare_register: ' + $detail)
      return ($mOk -and $p1Ok -and $p2Ok -and $clicked)
    }
    if ((-not $pw2Box) -and (((Get-Date) - $lastSignUpClick).TotalSeconds -ge 2.5)) {
      $signUp = Find-WebElement $w '' '^立即註冊$|^Sign up$|^Create.*account$|^Register$' $null $false
      if (-not $signUp) { $signUp = Find-WebElement $w '' '立即註冊' $null $false }
      if ($signUp) {
        Log 'prepare_register: clicking 立即註冊'
        Click-WebElement $w $signUp | Out-Null
        $lastSignUpClick = Get-Date
        Start-Sleep -Milliseconds 1200
        continue
      }
    }
    Start-Sleep -Milliseconds 400
  }
  Log 'UI_DETAIL=SignUp inputs (txtMail/txtPassword1/txtPassword2) not found in MyASUS or browser window'
  Log 'prepare_register: registration inputs not found in UIA tree'
  return $false
}

function Submit-OtpFormAfterFill($w, $anchorEdit) {
  if (-not $w) { return $false }
  try { Send-KeysSafe ('{TAB}') } catch {}
  Start-Sleep -Milliseconds 280
  if ($anchorEdit -and (-not (Is-Visible $anchorEdit))) {
    $wPost0 = Get-Win
    if ($wPost0) { Dismiss-RememberAsusIdPopup $wPost0 | Out-Null }
    return $true
  }
  $otpBtn = $null
  for ($bTry = 0; $bTry -lt 6; $bTry++) {
    if ($anchorEdit -and (-not (Is-Visible $anchorEdit))) { return $true }
    $otpBtn = Find-SsoSubmitButton $w $anchorEdit '^(送出|驗證|验证|確認|确认|確定|确定|提交|下一步|登入|登录|完成|繼續|继续|Submit|Verify|Confirm|Continue|Next|Login|Log\s*in|Sign\s*in|OK|Done)$' '^(btnSubmit|btnVerify|btnConfirm|btnNext|btnLogin|submitBtn|verifyBtn|SubmitBtn)$'
    if ($otpBtn) { break }
    Start-Sleep -Milliseconds 220
  }
  $subOk = Invoke-SsoSubmitButton $w $otpBtn $anchorEdit '驗證碼錯誤|認證碼錯誤|验证码错误|认证码错误|無效|過期|invalid|incorrect|expired|wrong|reCAPTCHA|機器人|captcha'
  Start-Sleep -Milliseconds 600
  $wPost = Get-Win
  if ($wPost) { Dismiss-RememberAsusIdPopup $wPost | Out-Null }
  return $subOk
}

function Fill-OtpCodeBox([string]$code) {
  if (-not $code) { return $false }
  $ec = New-Object System.Windows.Automation.PropertyCondition($AE::ControlTypeProperty, [System.Windows.Automation.ControlType]::Edit)
  for ($poll = 0; $poll -lt 6; $poll++) {
    foreach ($cand in (Find-SsoCandidateWindows)) {
      if ((By-VisibleId $cand 'txtMail') -or (By-VisibleId $cand 'txtPassword1')) { continue }
      $edits = $cand.FindAll([System.Windows.Automation.TreeScope]::Descendants, $ec)
      $validEdits = @()
      for ($i = 0; $i -lt $edits.Count; $i++) {
        $ed = $edits.Item($i)
        if (-not (Is-Visible $ed)) { continue }
        try { if (-not $ed.Current.IsEnabled) { continue } } catch {}
        $aid = ''; $nm = ''
        try { $aid = $ed.Current.AutomationId; $nm = $ed.Current.Name } catch {}
        if ($nm -match '尋找ASUS網頁|Search ASUS|Address and search|網址|搜尋或輸入') { continue }
        if ($aid -match 'txtMail|txtPassword|SnTF|CnTF|addressEditBox') { continue }
        try {
          $vp = $ed.GetCurrentPattern([System.Windows.Automation.ValuePattern]::Pattern)
          if ($vp.Current.IsReadOnly) { continue }
        } catch {}
        $validEdits += $ed
      }
      # Detect 6-box split OTP inputs FIRST (before single-box name match, which would only fill Box 1!)
      $narrowEdits = @()
      foreach ($ed in $validEdits) {
        try {
          $r = $ed.Current.BoundingRectangle
          if ($r.Width -gt 10 -and $r.Width -lt 150 -and $r.Height -gt 10) {
            $narrowEdits += $ed
          }
        } catch {}
      }
      $splitRow = @()
      if ($narrowEdits.Count -ge $code.Length) {
        foreach ($anchor in $narrowEdits) {
          $aTop = $anchor.Current.BoundingRectangle.Top
          $row = @($narrowEdits | Where-Object { [Math]::Abs($_.Current.BoundingRectangle.Top - $aTop) -le 40 } | Sort-Object { $_.Current.BoundingRectangle.Left })
          if ($row.Count -ge $code.Length) {
            $splitRow = $row
            break
          }
        }
      }
      if ($splitRow.Count -ge $code.Length) {
        $allFilled = $true
        for ($idx = 0; $idx -lt $code.Length; $idx++) {
          $ch = [string]$code[$idx]
          if (-not (Set-WebEditText $cand $splitRow[$idx] $ch $false)) { $allFilled = $false }
          Start-Sleep -Milliseconds 70
        }
        $lastEd = $splitRow[$code.Length - 1]
        $subSplit = if ($allFilled) { Submit-OtpFormAfterFill $cand $lastEd } else { $false }
        Log ('fill_otp_split: ok={0} submitted={1}' -f $allFilled, $subSplit)
        return $allFilled
      }
      $otpEd = Find-SsoField $cand '' '驗證碼|認證碼|验证码|认证码|OTP|verification|code'
      if ($otpEd -and (Is-Visible $otpEd)) {
        $okOtp = Set-WebEditText $cand $otpEd $code $false
        $subOtp = if ($okOtp) { Submit-OtpFormAfterFill $cand $otpEd } else { $false }
        Log ('fill_otp: ok={0} submitted={1}' -f $okOtp, $subOtp)
        return $okOtp
      }
      if ($validEdits.Count -gt 0) {
        $okOtp2 = Set-WebEditText $cand $validEdits[0] $code $false
        $subOtp2 = if ($okOtp2) { Submit-OtpFormAfterFill $cand $validEdits[0] } else { $false }
        Log ('fill_otp: ok={0} submitted={1}' -f $okOtp2, $subOtp2)
        return $okOtp2
      }
    }
    Start-Sleep -Milliseconds 400
  }
  Log 'fill_otp: OTP input box not found'
  return $false
}

function Logout-CurrentMyAsus($w) {
  $w = Ensure-UserCenter $w
  if (-not $w) { return $false }
  $cur = Get-CurrentAccountEmail $w
  if (-not $cur) {
    Log 'CURRENT_ACCOUNT='
    return $true
  }
  $btn = By-VisibleId $w 'LogoutButton'
  if (-not $btn) {
    $btn = By-Id $w 'LogoutButton'
    if ($btn) { Scroll-WebIntoView $btn; Start-Sleep -Milliseconds 120 }
  }
  if (-not $btn) { $btn = By-Name $w '^登出$|^Logout$|^Sign out$' }
  if (-not $btn) {
    Log 'logout: LogoutButton not visible on User Center'
    return $false
  }
  Log ('logout: clicking LogoutButton for ' + $cur)
  Hit $btn
  $confirmed = $false
  for ($k = 0; $k -lt 15; $k++) {
    Start-Sleep -Milliseconds 350
    foreach ($wNow in (All-Wins)) {
      $yesBtn = By-VisibleId $wNow 'OKBtn'
      if (-not $yesBtn) {
        $allNow = $wNow.FindAll([System.Windows.Automation.TreeScope]::Descendants, [System.Windows.Automation.Condition]::TrueCondition)
        for ($j = 0; $j -lt $allNow.Count; $j++) {
          $candBtn = $allNow.Item($j)
          if (-not (Is-Visible $candBtn)) { continue }
          $aid = ''; $nm = ''
          try { $aid = $candBtn.Current.AutomationId; $nm = $candBtn.Current.Name } catch {}
          if ($aid -eq 'LogoutButton') { continue }
          if ($nm -match '^確定$|^確認$|^Yes$|^OK$') { $yesBtn = $candBtn; break }
        }
      }
      if ($yesBtn -and (Is-Visible $yesBtn)) {
        Hit $yesBtn
        $confirmed = $true
        Start-Sleep -Milliseconds 1200
        break
      }
    }
    if ($confirmed) { break }
  }
  Start-Sleep -Milliseconds 1000
  $after = Get-CurrentAccountEmail (Ensure-UserCenter (Get-Win))
  Log ('CURRENT_ACCOUNT=' + $after)
  return (-not [bool]$after)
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

  $curEmail = Get-CurrentAccountEmail $w
  if ($curEmail) {
    Log ('CURRENT_ACCOUNT=' + $curEmail)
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
          Log 'STATE_MSG=SN registered to another account'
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

if ($probeAccountOnly) {
  $wRaw = Get-Win
  if ($wRaw) {
    $wRaw = Dismiss-RememberAsusIdPopup $wRaw
    $hasLoginInputs = [bool](Find-ActiveSsoWindow 'txtMail')
    if (-not $hasLoginInputs) {
      foreach ($candOtp in (Find-SsoCandidateWindows)) {
        if ((By-VisibleId $candOtp 'txtMail') -or (By-VisibleId $candOtp 'txtPassword1')) { continue }
        if (Find-WebElement $candOtp '' '驗證碼|認證碼|验证码|认证码|verification\s*code|Enter.*code' $null $false) {
          Log 'UI_DETAIL=sso:otp'
          Log 'CURRENT_ACCOUNT='
          exit 0
        }
      }
    }
    $rlProbePat = '目前系統無法完成驗證|請稍候.*分鐘|請稍後.*分鐘|unable to complete verification|try again in \d+ minute|too many attempts'
    $otpExpPat = '您的驗證碼已過期|驗證碼已過期|請重新申請新的驗證碼|verification code.*expired|code has expired|đã hết hạn'
    $probeRawTxt = (Names $wRaw) -join ' | '
    if ($probeRawTxt -match $rlProbePat) {
      Log 'UI_DETAIL=sso:rate_limit'
      Log 'CURRENT_ACCOUNT='
      exit 0
    }
    if ($probeRawTxt -match $otpExpPat) {
      Log 'UI_DETAIL=sso:otp_expired'
      Log 'CURRENT_ACCOUNT='
      exit 0
    }
    if ($hasLoginInputs -or (Find-WebElement $wRaw '' '登入帳號|忘記密碼|立即註冊|馬上加入' $null $false)) {
      foreach ($candRl in (Find-SsoCandidateWindows)) {
        $candTxt = (Names $candRl) -join ' | '
        if ($candTxt -match $rlProbePat) {
          Log 'UI_DETAIL=sso:rate_limit'
          Log 'CURRENT_ACCOUNT='
          exit 0
        }
      }
      Log 'UI_DETAIL=sso:login'
      Log 'CURRENT_ACCOUNT='
      exit 0
    }
  }
  $w0 = Ensure-UserCenter $wRaw
  $email0 = Get-CurrentAccountEmail $w0
  Log 'UI_DETAIL=sso:none'
  Log ('CURRENT_ACCOUNT=' + $email0)
  exit 0
}
if ($logoutOnly) {
  $okOut = Logout-CurrentMyAsus (Get-Win)
  if ($okOut) { exit 0 } else { exit 1 }
}
if ($switchCachedAccount) {
  $okSw = Switch-CachedAccount $targetEmail
  if ($okSw) { exit 0 } else { exit 1 }
}
if ($prepareLoginOnly) {
  $okPl = Prepare-SsoLoginForm $targetEmail $targetPassword
  if ($okPl) { exit 0 } else { exit 1 }
}
if ($prepareRegisterOnly) {
  $okPr = Prepare-SsoRegisterForm $targetEmail $targetPassword
  if ($okPr) { exit 0 } else { exit 1 }
}
if ($fillOtpOnly) {
  $okOtp = Fill-OtpCodeBox $otpCode
  if ($okOtp) { exit 0 } else { exit 1 }
}

Log ('=== worker start cn={0} sn={1} expectedSub={2} forceReload={3} interval={4} submit={5} max={6} dryRun={7} ===' -f $cn, $sn, $expectedSub, $forceReload, $interval, $submitDelay, $maxAttempts, $dryRun)

function Is-SafeDialogButton($w, $el) {
  if (-not $w -or (-not $el)) { return $false }
  $aid = ''; $nm = ''
  try { $aid = [string]$el.Current.AutomationId; $nm = ([string]$el.Current.Name).Trim() } catch {}
  if ($aid -match '^(Close|Minimize|Maximize|Restore|BackButton)$') { return $false }
  try {
    $wr = $w.Current.BoundingRectangle
    $er = $el.Current.BoundingRectangle
    if ($wr.Width -gt 200 -and $wr.Height -gt 200 -and $er.Width -gt 0 -and $er.Height -gt 0) {
      # Never click anything in the window titlebar top-right strip (Minimize/Maximize/Close X)
      if ($er.Top -lt ($wr.Top + 60) -and $er.Right -gt ($wr.Right - 200)) { return $false }
    }
  } catch {}
  $inDialog = $false
  $anc = $el
  for ($d = 0; $d -lt 8; $d++) {
    if (-not $anc) { break }
    $aCls = ''; $aId = ''; $aCt = 0
    try {
      $aCls = [string]$anc.Current.ClassName
      $aId = [string]$anc.Current.AutomationId
      $aCt = [int]$anc.Current.ControlType.Id
    } catch {}
    if ($aCt -eq [System.Windows.Automation.ControlType]::TitleBar.Id -or
        $aCls -match 'TitleBar|ApplicationFrameTitleBar' -or
        $aId -match 'TitleBar') {
      return $false
    }
    if ($aCls -match 'ContentDialog|Dialog|Popup' -or $aId -match 'Dialog|Popup|ConfirmDialog') {
      $inDialog = $true
    }
    try { $anc = $TW.GetParent($anc) } catch { $anc = $null }
  }
  if ($aid -eq 'CloseButton' -and (-not $inDialog)) { return $false }
  return $true
}

function Dismiss-ClaimDialogs {
  $wCur = Get-Win
  if (-not $wCur) { return }
  foreach ($cid in @('RegisterTryAgainCancelButton', 'OKBtn', 'PrimaryButton', 'CloseButton', 'CancelBtn')) {
    $b = By-VisibleId $wCur $cid
    if ($b -and (Is-SafeDialogButton $wCur $b)) {
      Hit $b
      Start-Sleep -Milliseconds 250
      $wCur = Get-Win
      if (-not $wCur) { break }
    }
  }
}

$infinite = ($maxAttempts -le 0)
$attempt = 0
$success = $false
$reloadedOnce = $false
$registeredOnCard = $false
$sawTargetOffer = $false
$claimRetriesTotal = [Math]::Max(2, $transientRetries)
$transientLeft = $claimRetriesTotal

while ($infinite -or $attempt -lt $maxAttempts) {
  $attempt++
  if ($stopFile -and (Test-Path $stopFile)) { Log 'stop flag detected'; break }

  $w = Get-Win
  if (-not $w) { Log 'MyASUS window gone; stop'; break }

  foreach ($leftoverId in @('RegisterTryAgainCancelButton', 'OKBtn', 'PrimaryButton', 'CloseButton', 'CancelBtn')) {
    $leftBtn = By-VisibleId $w $leftoverId
    if ($leftBtn -and (Is-SafeDialogButton $w $leftBtn)) {
      Hit $leftBtn
      Log ('dismissed leftover dialog ({0})' -f $leftoverId)
      Start-Sleep -Milliseconds 250
      $w = Get-Win
      if (-not $w) { break }
    }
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
    if ($sawTargetOffer) {
      Log 'STATE_EVENT=TRANSIENT_ERR'
      Log ('STATE_MSG=offer button missing during retry (' + ($reason -replace '[\r\n]+', ' ') + ')')
      if ($transientLeft -gt 0) {
        $retryIdx = ($claimRetriesTotal - $transientLeft) + 1
        $transientLeft--
        $waitMs = [Math]::Max(2000, [int]($transientDelay * 1000))
        Log ('offer card disappeared during retry; cooling down {0:0.0}s and retrying ({1}/{2}, {3} left)' -f ($waitMs / 1000.0), $retryIdx, $claimRetriesTotal, $transientLeft)
        $reloadedOnce = $false
        $forceReload = $true
        $attempt--
        Start-Sleep -Milliseconds $waitMs
        continue
      }
      break
    }
    if ($reason -match '^no-coupons-on-page$|^right-pane-not-google:|^no-google-coupon$') {
      Log 'STATE_EVENT=NO_OFFER'
      Log ('STATE_MSG=' + ($reason -replace '[\r\n]+', ' '))
      break
    }
    Start-Sleep -Milliseconds ([int]($interval * 1000))
    continue
  }
  $sawTargetOffer = $true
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
    Log ('STATE_MSG=already claimed ({0})' -f $btnName)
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
    if ($okPre -and (-not (Is-SafeDialogButton $w $okPre))) { $okPre = $null }
    if (-not $okPre) {
      $candPre = By-VisibleId $w 'PrimaryButton'
      if ($candPre -and (Is-SafeDialogButton $w $candPre)) { $okPre = $candPre }
    }
    if (-not $okPre) {
      $candClose = By-VisibleId $w 'CloseButton'
      if ($candClose -and (Is-SafeDialogButton $w $candClose)) { $okPre = $candClose }
    }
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
    if ($preErr -eq 'SN registration failed') { break }
    if ($preErr -match 'cannot find this registered product|not registered|does not have this registered product|找不到.*產品|找不到.*产品|並無此註冊產品|并无此注册产品|無此註冊產品|无此注册产品') {
      Log 'STATE_EVENT=OTHER_ACCOUNT'
      Log 'STATE_MSG=SN not registered in this account'
      Log 'SN is not registered in this ASUS account; skipping further attempts for this device'
      break
    }
    if ($preErr -match '24\s*小時|24\s*小时|24\s*hours|活動資格確認中|活动资格确认中') {
      Log 'STATE_EVENT=WAIT_24H'
      Log ('STATE_MSG=' + ($preErr -replace '[\r\n]+', ' '))
      Log '24h eligibility cooldown detected; caching for tomorrow and stopping attempts for this device'
      break
    }
    if ($preErr -match '已兌換|已兑换|已領取|已领取|already\s*redeemed|already\s*claimed') {
      Log 'STATE_EVENT=REDEEMED'
      Log ('STATE_MSG=' + ($preErr -replace '[\r\n]+', ' '))
      Log 'Offer already redeemed/claimed; caching redeemed and skipping this device'
      break
    }
    $cleanPre = ($preErr -replace '[\r\n]+', ' ').Trim()
    Log 'STATE_EVENT=TRANSIENT_ERR'
    Log ('STATE_MSG=' + $cleanPre)
    Dismiss-ClaimDialogs
    if ($transientLeft -gt 0) {
      $retryIdx = ($claimRetriesTotal - $transientLeft) + 1
      $transientLeft--
      $waitMs = [Math]::Max(2000, [int]($transientDelay * 1000))
      Log ('claim offer error before CN ({0}); cooling down {1:0.0}s and retrying Redeem click ({2}/{3}, {4} left)' -f $cleanPre, ($waitMs / 1000.0), $retryIdx, $claimRetriesTotal, $transientLeft)
      $attempt--
      Start-Sleep -Milliseconds $waitMs
      continue
    }
    break
  }
  if (-not $edit) {
    Log ('attempt {0}: CN dialog not found' -f $attempt)
    Log 'STATE_EVENT=TRANSIENT_ERR'
    Log 'STATE_MSG=CN dialog not found after Redeem click'
    Dismiss-ClaimDialogs
    if ($transientLeft -gt 0) {
      $retryIdx = ($claimRetriesTotal - $transientLeft) + 1
      $transientLeft--
      $waitMs = [Math]::Max(2000, [int]($transientDelay * 1000))
      Log ('CN dialog not found; cooling down {0:0.0}s and retrying Redeem click ({1}/{2}, {3} left)' -f ($waitMs / 1000.0), $retryIdx, $claimRetriesTotal, $transientLeft)
      $attempt--
      Start-Sleep -Milliseconds $waitMs
      continue
    }
    break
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
    Log 'STATE_EVENT=TRANSIENT_ERR'
    Log 'STATE_MSG=SubmitBtn not found on Redeem dialog'
    Dismiss-ClaimDialogs
    if ($transientLeft -gt 0) {
      $retryIdx = ($claimRetriesTotal - $transientLeft) + 1
      $transientLeft--
      $waitMs = [Math]::Max(2000, [int]($transientDelay * 1000))
      Log ('SubmitBtn not found; cooling down {0:0.0}s and retrying Redeem click ({1}/{2}, {3} left)' -f ($waitMs / 1000.0), $retryIdx, $claimRetriesTotal, $transientLeft)
      $attempt--
      Start-Sleep -Milliseconds $waitMs
      continue
    }
    break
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

    foreach ($cdId in @('PrimaryButton', 'CloseButton')) {
      $cdBtn = By-VisibleId $w $cdId
      if ($cdBtn -and (Is-SafeDialogButton $w $cdBtn)) {
        $cdMsg = Dialog-Text $w $cdBtn
        if ($cdMsg -match $SUCCESS_PAT) {
          $success = $true
          $result = 'SUCCESS: ' + $cdMsg
          break
        }
        if ($cdMsg -match $FAIL_PAT) {
          $result = 'failed: ' + $cdMsg
          Hit $cdBtn
          Start-Sleep -Milliseconds 200
          break
        }
      }
    }
    if ($success -or ($result -match '^failed:')) { break }

    $cancelModal = By-VisibleId $w 'CancelBtn'
    if ($cancelModal) {
      $modalTxt = Dialog-Text $w $cancelModal
      if ($modalTxt -match $POPUP_ERR_PAT) {
        $result = 'failed: ' + $modalTxt
        Hit $cancelModal
        Start-Sleep -Milliseconds 200
        break
      }
    }
    Start-Sleep -Milliseconds 250
  }
  Log ('attempt {0}: {1}' -f $attempt, $result)

  if (-not $success) {
    if ($result -eq 'stopped' -or $result -eq 'process-gone') { break }
    $shortResult = (($result -replace '^failed:\s*', '') -replace '無法兌換。請提供以下錯誤訊息並至 MyASUS 回饋中心 回報此問題。', '' -replace '錯誤訊息：', '' -replace '\|\s*確定\s*$', '' -replace '兌換失敗\s*\|\s*兌換失敗\s*\|?', '' -replace '[\r\n]+', ' ').Trim()
    if (-not $shortResult) { $shortResult = ($result -replace '[\r\n]+', ' ').Trim() }
    if ($shortResult -eq '-99') { $shortResult = 'Error -99 (Redeem Coupon API failed)' }
    if ($result -match 'cannot find this registered product|not registered|does not have this registered product|找不到.*產品|找不到.*产品|並無此註冊產品|并无此注册产品|無此註冊產品|无此注册产品') {
      Log 'STATE_EVENT=OTHER_ACCOUNT'
      Log 'STATE_MSG=SN not registered in this account'
      Log 'SN is not registered in this ASUS account; skipping further attempts for this device'
      break
    }
    if ($result -match '24\s*小時|24\s*小时|24\s*hours|活動資格確認中|活动资格确认中') {
      Log 'STATE_EVENT=WAIT_24H'
      Log ('STATE_MSG=' + $shortResult)
      Log '24h eligibility cooldown detected; caching for tomorrow and stopping attempts for this device'
      break
    }
    if ($result -match '驗證碼錯誤|验证码错误|Invalid check number|verification code') {
      Log 'STATE_EVENT=INVALID_CN'
      Log ('STATE_MSG=' + $shortResult)
      Log 'Invalid CN detected; stopping attempts for this device'
      break
    }
    if ($result -match '已兌換|已兑换|已領取|已领取|already\s*redeemed|already\s*claimed') {
      Log 'STATE_EVENT=REDEEMED'
      Log ('STATE_MSG=' + $shortResult)
      Log 'Offer already redeemed/claimed; caching redeemed and skipping this device'
      break
    }
    Log 'STATE_EVENT=TRANSIENT_ERR'
    Log ('STATE_MSG=' + $shortResult)
    Dismiss-ClaimDialogs
    if ($transientLeft -gt 0) {
      $retryIdx = ($claimRetriesTotal - $transientLeft) + 1
      $transientLeft--
      $waitMs = [Math]::Max(2000, [int]($transientDelay * 1000))
      Log ('claim offer failed ({0}); cooling down {1:0.0}s and retrying Redeem click ({2}/{3}, {4} left)' -f $shortResult, ($waitMs / 1000.0), $retryIdx, $claimRetriesTotal, $transientLeft)
      $attempt--
      Start-Sleep -Milliseconds $waitMs
      continue
    }
    Log ('claim offer failed after {0} retries ({1}); marking retry_later' -f $claimRetriesTotal, $shortResult)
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


class PowerShellMyAsusUiDriver:
    """Executes MyASUS UIAutomation flows via Windows PowerShell 5.1."""

    def __init__(self, *, base_dir: str, stop_file: str, logger=None, browser_history=None, cdp_port=None):
        self.base_dir = base_dir
        self.stop_file = stop_file
        self.logger = logger
        self.browser_history = browser_history
        self.cdp = WebView2CdpClient(port=cdp_port) if cdp_port else WebView2CdpClient()

    def _log(self, msg: str) -> None:
        if self.logger:
            self.logger.log(msg)

    def is_running(self) -> bool:
        try:
            out = subprocess.check_output(
                ["tasklist", "/FI", "IMAGENAME eq AsusMyASUS.exe"],
                stderr=subprocess.DEVNULL,
                timeout=15,
            )
            return b"AsusMyASUS.exe" in out
        except Exception:
            return False

    def cleanup_webview2_bloat(
        self,
        *,
        close_errors: bool = True,
        max_keep_sso: int = 1,
        kill_orphans: bool = True,
    ) -> int:
        """Prune orphaned ASUSPCAssistant msedgewebview2 processes (parent already dead). Never closes live MyASUS windows."""
        if os.environ.get("MYASUS_NO_WEBVIEW_CLEANUP", "").strip() == "1":
            return 0
        cleaned = 0
        try:
            cleaned += int(
                self.cdp.cleanup_extra_sso_targets(
                    close_errors=close_errors,
                    max_keep_sso=max_keep_sso,
                )
            )
        except Exception:
            pass
        if kill_orphans:
            try:
                ps_orphan = (
                    "$alive = @((Get-Process -ErrorAction SilentlyContinue).Id); "
                    "$killed = 0; "
                    "Get-CimInstance Win32_Process -Filter \"Name='msedgewebview2.exe'\" -ErrorAction SilentlyContinue | ForEach-Object { "
                    "  $cl = [string]$_.CommandLine; "
                    "  if (($cl -match 'ASUSPCAssistant|AsusMyASUS') -and ($alive -notcontains [int]$_.ParentProcessId)) { "
                    "    try { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue; $killed++ } catch {} "
                    "  } "
                    "}; "
                    "Write-Output $killed"
                )
                out = subprocess.check_output(
                    ["powershell", "-NoProfile", "-Command", ps_orphan],
                    stderr=subprocess.DEVNULL,
                    timeout=10,
                ).decode("utf-8", "ignore").strip()
                for tok in out.splitlines():
                    if tok.strip().isdigit():
                        cleaned += int(tok.strip())
            except Exception:
                pass
        return cleaned

    def restart_app(self, wait_sec: float = 12.0) -> bool:
        """Force-close AsusMyASUS.exe and its WebView2 tree and relaunch cleanly."""
        try:
            subprocess.run(
                ["taskkill", "/F", "/T", "/IM", "AsusMyASUS.exe"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=10,
            )
        except Exception:
            pass
        try:
            ps_kill_wv = (
                "Get-CimInstance Win32_Process -Filter \"Name='msedgewebview2.exe'\" -ErrorAction SilentlyContinue | "
                "Where-Object { $_.CommandLine -match 'ASUSPCAssistant|AsusMyASUS' } | "
                "ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }"
            )
            subprocess.run(
                ["powershell", "-NoProfile", "-Command", ps_kill_wv],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=10,
            )
        except Exception:
            pass
        time.sleep(1.5)
        try:
            env = os.environ.copy()
            env.setdefault("WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS", "--remote-debugging-port=9222")
            subprocess.Popen(
                ["explorer.exe", r"shell:AppsFolder\B9ECED6F.ASUSPCAssistant_qmba6cd70vzyy!App"],
                env=env,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except Exception:
            return False
        deadline = time.time() + max(5.0, float(wait_sec))
        while time.time() < deadline:
            if self.is_running():
                time.sleep(3.0)
                return True
            time.sleep(0.5)
        return False

    def has_competing_injector(self) -> bool:
        try:
            out = subprocess.check_output(
                [
                    "powershell", "-NoProfile", "-Command",
                    "Get-CimInstance Win32_Process -Filter \"Name='python.exe'\" | Select-Object -ExpandProperty CommandLine",
                ],
                stderr=subprocess.DEVNULL,
                timeout=10,
            ).decode("utf-8", "ignore")
            for line in out.splitlines():
                if "auto_inject.py" in line:
                    self._log("⚠ 检测到后台正在运行 auto_inject.py，它会把 SN/机型覆盖回旧值！请先停止 auto_inject.py 再跑批量模式。")
                    return True
        except Exception:
            pass
        return False

    def _run_helper_cmd(self, extra_args, timeout=40, extra_env=None):
        fd, path = tempfile.mkstemp(suffix=".ps1", prefix="myasus_acc_")
        os.close(fd)
        with open(path, "w", encoding="utf-8-sig") as f:
            f.write(PS_TEMPLATE)
        acct = ""
        detail = ""
        rc = 1
        env = os.environ.copy()
        if extra_env:
            for k, v in extra_env.items():
                env[k] = "" if v is None else str(v)
        try:
            p = subprocess.run(
                ["powershell", "-STA", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", path] + list(extra_args),
                cwd=self.base_dir,
                env=env,
                capture_output=True,
                timeout=timeout,
            )
            rc = p.returncode
            out = (p.stdout or b"").decode("utf-8", "replace")
            for line in out.splitlines():
                m = re.search(r"CURRENT_ACCOUNT=(.*)", line)
                if m:
                    acct = m.group(1).strip().lower()
                m_det = re.search(r"UI_DETAIL=(.*)", line)
                if m_det:
                    detail = m_det.group(1).strip()
        except Exception as exc:
            detail = str(exc)
        finally:
            try:
                os.remove(path)
            except Exception:
                pass
        return rc, acct, detail

    def _run_flag_helper(self, flag_name: str):
        rc, acct, _ = self._run_helper_cmd([flag_name])
        return rc, acct

    def probe_sso_state(self):
        # Always check the real MyASUS User Center account first so a stale/cached
        # account.asus.com WebView2 target can never mask an already-logged-in session.
        _, acct, detail = self._run_helper_cmd(["-probeAccountOnly"])
        if acct:
            return acct, "none"
        if detail == "sso:rate_limit":
            return "", "rate_limit"
        if detail == "sso:otp_expired":
            return "", "otp_expired"
        cdp_state = self.cdp.get_sso_view_state()
        if cdp_state == "rate_limit":
            return "", "rate_limit"
        if cdp_state == "otp_expired":
            return "", "otp_expired"
        if cdp_state in ("login", "signup", "otp"):
            return "", ("otp" if cdp_state == "otp" else "login")
        sso_state = "none"
        if detail.startswith("sso:"):
            sso_state = detail.split(":", 1)[1].strip() or "none"
        return "", sso_state

    def probe_current_account(self) -> str:
        acct, _ = self.probe_sso_state()
        return acct

    def logout_current_account(self):
        self.cleanup_webview2_bloat(close_errors=True, max_keep_sso=0, kill_orphans=True)
        rc, acct, _ = self._run_helper_cmd(["-logoutOnly"])
        try:
            self.cdp.clear_asus_sso_data()
        except Exception:
            pass
        self.cleanup_webview2_bloat(close_errors=True, max_keep_sso=0, kill_orphans=True)
        return rc == 0, acct

    def switch_cached_account(self, email_addr: str):
        rc, acct, _ = self._run_helper_cmd(
            ["-switchCachedAccount"],
            extra_env={"MYASUS_TARGET_EMAIL": email_addr or ""},
        )
        return rc == 0, acct

    def prepare_login_form(self, email_addr: str, password: str = ""):
        self.cleanup_webview2_bloat(close_errors=True, max_keep_sso=1, kill_orphans=False)
        cdp_res = self.cdp.prepare_login_form(email_addr, password)
        if cdp_res is not None and not cdp_res[0] and "RATE_LIMIT_WAIT_60S" in (cdp_res[1] or ""):
            return cdp_res
        if cdp_res is not None and cdp_res[0]:
            det = cdp_res[1] or ""
            # If CDP filled & clicked but the login form stayed open with no page error,
            # also try the Windows UIA submit path (InvokePattern / PostMessage click on WebView2 HWND).
            if password and "submitted=false" in det and " err=" not in det:
                rc_uia, acct_uia, det_uia = self._run_helper_cmd(
                    ["-prepareLoginOnly"],
                    timeout=50,
                    extra_env={
                        "MYASUS_TARGET_EMAIL": email_addr or "",
                        "MYASUS_TARGET_PASSWORD": password or "",
                        "MYASUS_FOREGROUND_INPUT": "1",
                    },
                )
                if rc_uia == 0:
                    return True, (acct_uia or f"{det}; uia_real={det_uia or 'ok'}")
                return True, f"{det}; uia_real_rc={rc_uia}({det_uia or '-'})"
            return cdp_res
        rc, acct, detail = self._run_helper_cmd(
            ["-prepareLoginOnly"],
            timeout=50,
            extra_env={
                "MYASUS_TARGET_EMAIL": email_addr or "",
                "MYASUS_TARGET_PASSWORD": password or "",
                "MYASUS_FOREGROUND_INPUT": "1",
            },
        )
        if rc == 0:
            return True, (acct or detail)
        # If UIA opened the WebView2 SSO login form (after logout) but failed to fill/click (e.g. password field),
        # retry via CDP now that the SSO WebView2 target is live on port 9222.
        cdp_retry = self.cdp.prepare_login_form(email_addr, password)
        if cdp_retry is not None and cdp_retry[0]:
            return cdp_retry
        return False, (acct or detail)

    def login_via_cookies(self, email_addr: str, password: str, cookies, wait_sec: float = 30.0):
        """Log MyASUS into `email_addr` by importing ASUS cookies captured from a Camoufox login.

        Flow: logout current account -> import cookies into the MyASUS WebView2 profile via CDP ->
        open the MyASUS SSO login view (falls back to the normal password/OTP flow if cookies are rejected)
        -> poll until MyASUS shows the target account.
        Returns (ok, detail).
        """
        target = (email_addr or "").strip().lower()
        if not cookies:
            return False, "NO_COOKIES"
        if not self.cdp.is_available():
            return False, "CDP_UNAVAILABLE (bat WebView2 remote-debugging-port 9222 va khoi dong lai MyASUS)"
        cur = (self.probe_current_account() or "").strip().lower()
        if cur and cur != target:
            self.logout_current_account()
        # Import AFTER logout: logout clears account.asus.com site data and would wipe imported cookies.
        sent = self.cdp.import_cookies(cookies)
        if sent <= 0:
            return False, "CDP_COOKIE_IMPORT_FAILED"
        self._log("[COOKIE-LOGIN] Da nap %d cookie *.asus.com vao WebView2 cua MyASUS." % sent)
        prepped, det = self.prepare_login_form(target, password or "")
        deadline = time.time() + max(5.0, float(wait_sec))
        while time.time() < deadline:
            acct = (self.probe_current_account() or "").strip().lower()
            if acct == target:
                return True, "cookie_login_ok"
            time.sleep(1.5)
        return False, "COOKIE_LOGIN_NOT_CONFIRMED (%s)" % (det or ("prepared" if prepped else "not_prepared"))

    def prepare_register_form(self, email_addr: str, password: str):
        self.cleanup_webview2_bloat(close_errors=True, max_keep_sso=1, kill_orphans=False)
        cdp_res = self.cdp.prepare_register_form(email_addr, password)
        if cdp_res is not None and (cdp_res[0] or cdp_res[1] == "EMAIL_EXISTS"):
            det = cdp_res[1] or ""
            if cdp_res[0] and "submitted=false" in det and " err=" not in det:
                rc_uia, acct_uia, det_uia = self._run_helper_cmd(
                    ["-prepareRegisterOnly"],
                    timeout=25,
                    extra_env={
                        "MYASUS_TARGET_EMAIL": email_addr or "",
                        "MYASUS_TARGET_PASSWORD": password or "",
                        "MYASUS_FOREGROUND_INPUT": "1",
                    },
                )
                if rc_uia == 0:
                    return True, (acct_uia or f"{det}; uia_real={det_uia or 'ok'}")
                return True, f"{det}; uia_real_rc={rc_uia}({det_uia or '-'})"
            return cdp_res
        rc, acct, detail = self._run_helper_cmd(
            ["-prepareRegisterOnly"],
            timeout=35,
            extra_env={
                "MYASUS_TARGET_EMAIL": email_addr or "",
                "MYASUS_TARGET_PASSWORD": password or "",
                "MYASUS_FOREGROUND_INPUT": "1",
            },
        )
        if rc == 0 or detail == "EMAIL_EXISTS":
            return rc == 0, (acct or detail)
        cdp_retry = self.cdp.prepare_register_form(email_addr, password)
        if cdp_retry is not None and (cdp_retry[0] or cdp_retry[1] == "EMAIL_EXISTS"):
            return cdp_retry
        return False, (acct or detail)

    def fill_otp_code(self, code: str) -> bool:
        cdp_ok = self.cdp.fill_otp_code(code)
        if cdp_ok:
            return True
        rc, _, _ = self._run_helper_cmd(
            ["-fillOtpOnly"],
            extra_env={"MYASUS_OTP_CODE": code or ""},
        )
        return rc == 0

    def run_redeem_attempt(
        self,
        *,
        cn: str,
        sn: str,
        attempts: int,
        interval: float,
        submit_delay: float,
        dry_run: bool,
        force_reload: bool,
        expected_sub: str,
        reload_wait: int,
        skip_registration: bool,
        post_reg_wait: float,
        transient_retries: int,
        transient_delay: float,
        on_line=None,
    ) -> WorkerRunResult:
        fd, path = tempfile.mkstemp(suffix=".ps1", prefix="myasus_redeem_")
        os.close(fd)
        with open(path, "w", encoding="utf-8-sig") as f:
            f.write(PS_TEMPLATE)

        effective_retries = max(2, int(transient_retries or 0))
        cmd = [
            "powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", path,
            "-cn", cn, "-sn", sn,
            "-maxAttempts", str(attempts),
            "-interval", str(interval),
            "-submitDelay", str(submit_delay),
            "-stopFile", self.stop_file,
            "-outDir", self.base_dir,
            "-reloadWaitSec", str(reload_wait),
            "-postRegWaitSec", str(post_reg_wait),
            "-transientRetries", str(effective_retries),
            "-transientDelay", str(transient_delay),
        ]
        if expected_sub:
            cmd += ["-expectedSub", expected_sub]
        if skip_registration:
            cmd.append("-skipRegistration")
        if force_reload:
            cmd.append("-forceReload")
        if dry_run:
            cmd.append("-dryRun")

        if os.path.exists(self.stop_file):
            try:
                os.remove(self.stop_file)
            except Exception:
                pass

        self._log("worker 启动：cn=%s sn=%s attempts=%s interval=%s" % (cn, sn or "-", attempts, interval))
        t_start = time.time()
        p = subprocess.Popen(cmd, cwd=self.base_dir, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        rc = 1
        found_link = ""
        events = []
        last_msg = ""
        current_account = ""
        try:
            for raw in iter(p.stdout.readline, b""):
                line = raw.decode("utf-8", "replace").rstrip()
                if not line:
                    continue
                m_ev = re.search(r"STATE_EVENT=([A-Z0-9_]+)", line)
                if m_ev:
                    events.append(m_ev.group(1))
                    continue
                m_msg = re.search(r"STATE_MSG=(.*)", line)
                if m_msg:
                    last_msg = m_msg.group(1).strip()
                    continue
                m_acc = re.search(r"CURRENT_ACCOUNT=(.*)", line)
                if m_acc:
                    current_account = m_acc.group(1).strip().lower()
                    continue
                if re.search(r"Google\s*AI\s*Pro", line, re.I):
                    events.append("SUB_PRO")
                elif re.search(r"Google\s*AI\s*Plus", line, re.I):
                    events.append("SUB_PLUS")
                print(line, flush=True)
                if on_line:
                    on_line(line)
                m_link = re.search(r"ACTIVATION_LINK=(https?://\S+)", line)
                if m_link:
                    found_link = m_link.group(1)
                if self.logger:
                    self.logger.append_raw(line)
            rc = p.wait()
        except KeyboardInterrupt:
            self._log("收到 Ctrl+C，写停止标记")
            try:
                with open(self.stop_file, "w", encoding="utf-8") as f:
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
            if os.path.exists(self.stop_file):
                try:
                    os.remove(self.stop_file)
                except Exception:
                    pass

        if rc == 0 and not found_link and self.browser_history:
            for wait_hist in (1.2, 1.5, 2.0):
                time.sleep(wait_hist)
                found_link = self.browser_history.find_recent_offer_link(t_start)
                if found_link:
                    break
            if found_link:
                self._log("从浏览器历史捕获激活链接：%s" % found_link)
                safe_sn = re.sub(r"[^A-Za-z0-9_-]", "_", sn or "unknown") or "unknown"
                try:
                    with open(os.path.join(self.base_dir, "activation_link_%s.txt" % safe_sn), "w", encoding="utf-8") as lf:
                        lf.write(found_link)
                except Exception:
                    pass
            else:
                self._log("⚠ 兑换成功但未能从剪贴板或浏览器历史捕获链接，请在浏览器历史 (Ctrl+H) 搜索 one.google.com/offer/")

        return WorkerRunResult(
            exit_code=rc,
            link=found_link,
            events=tuple(events),
            message=last_msg,
            current_account=current_account,
        )
