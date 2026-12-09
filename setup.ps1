<#
.SYNOPSIS
    Portable environment setup & verification script for redeem-console + myasus-googleai-helper.
.DESCRIPTION
    Run when moving the project to a new Windows laptop:
      powershell -ExecutionPolicy Bypass -File .\setup.ps1
      .\setup.bat
    Optional switches:
      -CreateVenv     Create/use local .venv instead of system Python
      -CleanCache     Remove stale PID/memory-cache files copied from old machine
      -CheckOnly      Verify environment without installing/modifying anything
      -InstallPython  Auto-install Python 3.11 via winget if Python is missing
#>
param(
    [switch]$CreateVenv,
    [switch]$CleanCache,
    [switch]$CheckOnly,
    [switch]$InstallPython
)

$ErrorActionPreference = 'Stop'
try { [Console]::OutputEncoding = [System.Text.Encoding]::UTF8 } catch {}

$HelperDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$ParentDir = Split-Path -Parent $HelperDir
$ReqFile = @(
    (Join-Path $HelperDir 'requirements.txt'),
    (Join-Path $ParentDir 'requirements.txt')
) | Where-Object { Test-Path $_ } | Select-Object -First 1
$VenvDir = Join-Path $HelperDir '.venv'

function Step([string]$msg) { Write-Host "`n[STEP] $msg" -ForegroundColor Cyan }
function Ok([string]$msg)   { Write-Host "  [OK]   $msg" -ForegroundColor Green }
function Warn([string]$msg) { Write-Host "  [WARN] $msg" -ForegroundColor Yellow }
function Fail([string]$msg) { Write-Host "  [FAIL] $msg" -ForegroundColor Red }
function Invoke-Native([scriptblock]$Cmd) {
    # PowerShell 5.1 turns native stderr warnings (e.g. pip upgrade notices) into terminating errors under Stop.
    # Pipe stdout to Out-Host so the function returns ONLY the integer exit code.
    $prev = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
        & $Cmd | Out-Host
        return [int]$LASTEXITCODE
    } finally {
        $ErrorActionPreference = $prev
    }
}

Write-Host "=== MyASUS Helper / Redeem Console Setup ===" -ForegroundColor White
Write-Host "Helper dir: $HelperDir"

# 1. Admin & OS check
Step "1/6 Checking Windows privileges & architecture"
if ([Environment]::Is64BitOperatingSystem) {
    Ok "64-bit Windows detected"
} else {
    Warn "32-bit OS detected; device_inject.py expects x64 MyASUS"
}
$principal = New-Object Security.Principal.WindowsPrincipal([Security.Principal.WindowsIdentity]::GetCurrent())
$isAdmin = $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
if ($isAdmin) {
    Ok "Running as Administrator (required for device_inject.py)"
} else {
    Warn "Not running as Administrator. Setup can run, but run PowerShell as Admin when using device_inject.py / redeem_worker.py."
}

# 2. Find or install Python
Step "2/6 Checking Python (3.10+ 64-bit recommended)"
function Test-RealPython([string]$exe) {
    if (-not $exe -or -not (Test-Path -LiteralPath $exe)) { return $null }
    try {
        $prev = $ErrorActionPreference
        $ErrorActionPreference = 'Continue'
        $out = & $exe -c "import sys; print(sys.executable)" 2>$null
        $rc = $LASTEXITCODE
        $ErrorActionPreference = $prev
        if ($rc -eq 0 -and $out) {
            $resolved = ($out | Select-Object -Last 1).ToString().Trim()
            if ($resolved -and (Test-Path -LiteralPath $resolved)) { return $resolved }
            return $exe
        }
    } catch {}
    return $null
}

function Find-PythonExe {
    foreach ($name in @('python', 'python3')) {
        $cmd = Get-Command $name -ErrorAction SilentlyContinue
        if ($cmd) {
            $ok = Test-RealPython $cmd.Source
            if ($ok) { return $ok }
        }
    }
    $pyLauncher = Get-Command py -ErrorAction SilentlyContinue
    if ($pyLauncher) {
        try {
            $prev = $ErrorActionPreference
            $ErrorActionPreference = 'Continue'
            $exe = & py -3 -c "import sys; print(sys.executable)" 2>$null
            $rc = $LASTEXITCODE
            $ErrorActionPreference = $prev
            if ($rc -eq 0 -and $exe) {
                $ok = Test-RealPython ($exe | Select-Object -Last 1).ToString().Trim()
                if ($ok) { return $ok }
            }
        } catch {}
    }

    $candidates = @()
    foreach ($ver in @('314', '313', '312', '311', '310')) {
        $candidates += @(
            "$env:LOCALAPPDATA\Programs\Python\Python$ver\python.exe",
            "$env:ProgramFiles\Python$ver\python.exe",
            "C:\Python$ver\python.exe"
        )
    }
    # Also scan other local user profiles (common when running PowerShell as a separate Administrator account)
    try {
        $userPy = Get-ChildItem "C:\Users\*\AppData\Local\Programs\Python\Python3*\python.exe" -ErrorAction SilentlyContinue |
            Sort-Object FullName -Descending |
            Select-Object -ExpandProperty FullName
        if ($userPy) { $candidates += $userPy }
    } catch {}
    # Also check Windows Registry PythonCore InstallPath
    foreach ($regRoot in @('HKCU:\Software\Python\PythonCore', 'HKLM:\Software\Python\PythonCore')) {
        if (Test-Path $regRoot) {
            foreach ($sub in (Get-ChildItem $regRoot -ErrorAction SilentlyContinue | Sort-Object PSChildName -Descending)) {
                $ip = Join-Path $sub.PSPath 'InstallPath'
                if (Test-Path $ip) {
                    $pDir = (Get-ItemProperty $ip -ErrorAction SilentlyContinue).'(default)'
                    if ($pDir) { $candidates += (Join-Path $pDir 'python.exe') }
                }
            }
        }
    }

    foreach ($c in ($candidates | Select-Object -Unique)) {
        $ok = Test-RealPython $c
        if ($ok) { return $ok }
    }
    return $null
}

$pyExe = Find-PythonExe
if (-not $pyExe -and -not $CheckOnly) {
    $winget = Get-Command winget -ErrorAction SilentlyContinue
    if ($winget) {
        Write-Host "  Python not found -> installing Python 3.11 via winget..."
        $wExit = Invoke-Native { & winget install -e --id Python.Python.3.11 --accept-package-agreements --accept-source-agreements }
        if ($wExit -eq 0) {
            $env:Path = [Environment]::GetEnvironmentVariable("Path", "Machine") + ";" + [Environment]::GetEnvironmentVariable("Path", "User")
            $pyExe = Find-PythonExe
        } else {
            Warn "winget Python install exited with $wExit; falling back to official python.org installer..."
        }
    }
    if (-not $pyExe) {
        $installerUrl = "https://www.python.org/ftp/python/3.11.9/python-3.11.9-amd64.exe"
        $installerPath = Join-Path $env:TEMP "python-3.11.9-amd64.exe"
        Write-Host "  Downloading Python 3.11.9 (x64) from python.org..."
        try {
            [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
            Invoke-WebRequest -Uri $installerUrl -OutFile $installerPath -UseBasicParsing
            $allUsers = if ($isAdmin) { "1" } else { "0" }
            Write-Host "  Running silent Python 3.11.9 installer..."
            $p = Start-Process -FilePath $installerPath -ArgumentList "/quiet InstallAllUsers=$allUsers PrependPath=1 Include_test=0" -Wait -PassThru
            if ($p.ExitCode -ne 0) {
                Warn "Python installer exited with $($p.ExitCode)"
            }
        } catch {
            Warn "Direct Python download/install failed: $($_.Exception.Message)"
        }
        $env:Path = [Environment]::GetEnvironmentVariable("Path", "Machine") + ";" + [Environment]::GetEnvironmentVariable("Path", "User")
        $pyExe = Find-PythonExe
    }
}

if (-not $pyExe) {
    Fail "Python 3.10+ not found and auto-install failed. Install Python 3.11 x64 from https://www.python.org/downloads/ and check 'Add python.exe to PATH'."
    exit 1
}

$pyInfo = & $pyExe -c "import platform, sys; print(f'{sys.version.split()[0]}|{platform.architecture()[0]}')"
$pyVer, $pyArch = $pyInfo.Split('|')
Ok "Python $pyVer ($pyArch) -> $pyExe"
if ($pyArch -ne '64bit') {
    Warn "Python is $pyArch; 64-bit Python is required to read/write x64 AsusMyASUS.exe pointers."
}

# 3. Virtualenv + pip dependencies
Step "3/6 Checking Python packages (requirements.txt: requests, cryptography, camoufox)"
$targetPy = $pyExe
if ($CreateVenv) {
    if (-not (Test-Path (Join-Path $VenvDir 'Scripts\python.exe'))) {
        if ($CheckOnly) {
            Warn ".venv not created yet ($VenvDir)"
        } else {
            Write-Host "  Creating .venv at $VenvDir ..."
            $venvExit = Invoke-Native { & $pyExe -m venv $VenvDir }
            if ($venvExit -ne 0) {
                Fail "Failed to create virtualenv (exit code $venvExit)"
                exit 1
            }
        }
    }
    if (Test-Path (Join-Path $VenvDir 'Scripts\python.exe')) {
        $targetPy = Join-Path $VenvDir 'Scripts\python.exe'
        Ok "Using virtualenv: $targetPy"
    }
}

$pkgOk = (Invoke-Native { & $targetPy -c "import requests, cryptography, camoufox" 2>$null }) -eq 0

if ($pkgOk) {
    $vers = (& $targetPy -c "import requests, cryptography, camoufox; print(f'requests={requests.__version__}, cryptography={cryptography.__version__}, camoufox=OK')").Trim()
    Ok "All packages already installed ($vers)"
} elseif ($CheckOnly) {
    $baseOk = (Invoke-Native { & $targetPy -c "import requests, cryptography" 2>$null }) -eq 0
    if ($baseOk) {
        Warn "Base packages installed, but 'camoufox' is missing. Run setup without -CheckOnly to install from requirements.txt."
    } else {
        Fail "Missing Python packages from requirements.txt. Run setup without -CheckOnly to install."
        exit 1
    }
} else {
    Write-Host "  Installing Python packages from requirements.txt..."
    $pipUp = Invoke-Native { & $targetPy -m pip install --upgrade pip }
    if ($pipUp -ne 0) {
        Warn "pip self-upgrade exited with $pipUp; continuing with requirement install..."
    }
    if ($ReqFile) {
        $pipExit = Invoke-Native { & $targetPy -m pip install -r $ReqFile }
    } else {
        $pipExit = Invoke-Native { & $targetPy -m pip install "requests>=2.31" "cryptography>=41" "camoufox" }
    }
    if ($pipExit -ne 0) {
        Fail "pip install failed with exit code $pipExit"
        exit 1
    }
    $vers = (& $targetPy -c "import requests, cryptography, camoufox; print(f'requests={requests.__version__}, cryptography={cryptography.__version__}, camoufox=OK')").Trim()
    Ok "Installed ($vers)"
}

if (-not $CheckOnly) {
    $camPresent = (Invoke-Native { & $targetPy -c "import camoufox" 2>$null }) -eq 0
    if ($camPresent) {
        Write-Host "  Ensuring Camoufox browser binary is downloaded (python -m camoufox fetch)..."
        $fetchExit = Invoke-Native { & $targetPy -m camoufox fetch }
        if ($fetchExit -eq 0) {
            Ok "Camoufox browser binary ready"
        } else {
            Warn "camoufox fetch exited with $fetchExit (you can re-run: $targetPy -m camoufox fetch)"
        }
    }
}

# 4. PowerShell UIAutomation assemblies
Step "4/6 Checking Windows PowerShell UIAutomation assemblies"
try {
    Add-Type -AssemblyName UIAutomationClient -ErrorAction Stop
    Add-Type -AssemblyName UIAutomationTypes -ErrorAction Stop
    Ok "UIAutomationClient & UIAutomationTypes loaded"
} catch {
    Fail "Failed to load UIAutomation assemblies: $($_.Exception.Message)"
    exit 1
}

# 5. MyASUS Store App + Local Config Files
Step "5/6 Checking Microsoft Store MyASUS & project config files"
$pkg = Get-AppxPackage -Name 'B9ECED6F.ASUSPCAssistant' -ErrorAction SilentlyContinue | Select-Object -First 1
if ($pkg) {
    Ok "MyASUS installed: v$($pkg.Version) ($($pkg.InstallLocation))"
    $crmCfg = @(
        (Join-Path $env:LOCALAPPDATA "Packages\$($pkg.PackageFamilyName)\LocalState\crm_config.json"),
        (Join-Path $env:LOCALAPPDATA "Packages\$($pkg.PackageFamilyName)\LocalState\Config\crm_config.json")
    ) | Where-Object { Test-Path $_ } | Select-Object -First 1
    if ($crmCfg) {
        try {
            $cfgObj = Get-Content $crmCfg -Raw | ConvertFrom-Json
            if ($cfgObj.region -eq 'HK') {
                Ok "MyASUS crm_config.json region is HK"
            } else {
                Warn "MyASUS crm_config.json region is '$($cfgObj.region)' (needs HK + Traditional Chinese HK in Settings; run asus_googleai_oneclick.py --no-inject if needed)"
            }
        } catch {
            Warn "Could not parse $crmCfg"
        }
    } else {
        Warn "MyASUS LocalState not initialized yet - launch MyASUS once and sign into your ASUS account."
    }
} else {
    Warn "Microsoft Store MyASUS (B9ECED6F.ASUSPCAssistant) is NOT installed. Install it from Microsoft Store and sign in once."
}

$devicesLocal = Join-Path $HelperDir 'devices.txt'
$devicesParent = Join-Path $ParentDir 'devices.txt'
$devicesExample = Join-Path $ParentDir 'devices.example.txt'
if (Test-Path $devicesLocal) {
    Ok "devices.txt found ($devicesLocal)"
} elseif (Test-Path $devicesParent) {
    Ok "devices.txt found in parent repo ($devicesParent)"
} elseif (-not $CheckOnly -and (Test-Path $devicesExample)) {
    Copy-Item $devicesExample $devicesLocal
    Warn "Created devices.txt in $HelperDir from devices.example.txt - fill in your SN,MODEL,CN lines"
} else {
    Warn "devices.txt missing (create $devicesLocal with SN,MODEL,CN lines)"
}

$kvLocal = Join-Path $HelperDir 'kv_extract.json'
$kvParent = Join-Path $ParentDir 'kv_extract.json'
if ((Test-Path $kvLocal) -or (Test-Path $kvParent)) {
    $foundKv = if (Test-Path $kvLocal) { $kvLocal } else { $kvParent }
    Ok "Found optional probe config: $foundKv"
} else {
    Warn "Optional probe config kv_extract.json missing (UI worker still works without it; see kv_extract.example.json if needed)"
}

$eligConfig = Join-Path $HelperDir 'config\eligible_models.json'
$eligLocal = Join-Path $HelperDir 'eligible_models.json'
$eligParent = Join-Path $ParentDir 'eligible_models.json'
if (Test-Path $eligConfig) {
    Ok "eligible_models.json present ($eligConfig)"
} elseif (Test-Path $eligLocal) {
    Ok "eligible_models.json present ($eligLocal)"
} elseif (Test-Path $eligParent) {
    Ok "eligible_models.json present ($eligParent)"
} elseif (-not $CheckOnly) {
    Write-Host "  Fetching eligible_models.json from ASUS CDN..."
    $eligTarget = if (Test-Path (Join-Path $HelperDir 'config')) { $eligConfig } else { $eligLocal }
    $eligExit = Invoke-Native { & $targetPy -c "import urllib.request; raw=urllib.request.urlopen('https://dlcdnwebimgs.asus.com/files/media/202607/19800b40-fe82-4c4d-b0c7-96b2e9af5ff9/model.json', timeout=10).read(); open(r'$eligTarget','wb').write(raw)" }
    if ($eligExit -eq 0 -and (Test-Path $eligTarget)) { Ok "Downloaded eligible_models.json -> $eligTarget" } else { Warn "Could not download eligible_models.json (check network)" }
} else {
    Warn "eligible_models.json missing"
}

$accCfg = Join-Path $HelperDir 'config\accounts_config.json'
$accCfgExample = Join-Path $HelperDir 'config\accounts_config.example.json'
if (Test-Path $accCfg) {
    Ok "accounts_config.json present ($accCfg)"
} elseif (-not $CheckOnly -and (Test-Path $accCfgExample)) {
    Copy-Item $accCfgExample $accCfg
    Warn "Created $accCfg from example - fill in Gmail IMAP & proxy settings"
} else {
    Warn "config\accounts_config.json missing"
}

$camOk = (Invoke-Native { & $targetPy -c "import camoufox" 2>$null }) -eq 0
if ($camOk) {
    Ok "camoufox installed (ready for --create-account --camoufox and --add-products)"
} else {
    Warn "camoufox not installed yet (optional for redeem_worker.py; required for --camoufox / --add-products: pip install -U camoufox && python -m camoufox fetch)"
}

# 6. Stale runtime cleanup & syntax check
Step "6/6 Checking stale machine-specific runtime files & script compilation"
$staleFiles = @(
    (Join-Path $HelperDir 'inject_cache.json'),
    (Join-Path $HelperDir 'redeem.stop'),
    (Join-Path $ParentDir 'daemon.pid'),
    (Join-Path $ParentDir 'daemon.stop')
)
if ($CleanCache -and -not $CheckOnly) {
    foreach ($sf in $staleFiles) {
        if (Test-Path $sf) {
            Remove-Item -LiteralPath $sf -Force -ErrorAction SilentlyContinue
            Ok "Removed stale runtime file: $sf"
        }
    }
} else {
    foreach ($sf in $staleFiles) {
        if (Test-Path $sf) {
            Warn "Found machine-specific runtime file ($sf). Run setup with -CleanCache when moving to a new laptop."
        }
    }
}

$appPyTargets = @()
if (Test-Path (Join-Path $HelperDir 'app')) {
    $appPyTargets = @(Get-ChildItem (Join-Path $HelperDir 'app') -Filter '*.py' -Recurse | Select-Object -ExpandProperty FullName)
}
$pyTargets = @(
    (Join-Path $HelperDir 'device_inject.py'),
    (Join-Path $HelperDir 'state_cache.py'),
    (Join-Path $HelperDir 'account_manager.py'),
    (Join-Path $HelperDir 'redeem_worker.py'),
    (Join-Path $HelperDir 'myasus_protocol.py'),
    (Join-Path $HelperDir 'asus_googleai_oneclick.py'),
    (Join-Path $ParentDir 'daily_device_scan.py'),
    (Join-Path $ParentDir 'quick_redeem.py'),
    (Join-Path $ParentDir 'myasus_daemon.py'),
    (Join-Path $ParentDir 'myasus_dashboard.py')
) + $appPyTargets | Where-Object { Test-Path $_ }

$compExit = Invoke-Native { & $targetPy -m py_compile @pyTargets }
if ($compExit -eq 0) {
    Ok "Core scripts ($($pyTargets.Count) files) compiled cleanly"
} else {
    Fail "py_compile failed (exit code $compExit)"
    exit 1
}

Write-Host "`n=== Setup complete ===" -ForegroundColor Green
Write-Host "Next commands (run in Administrator PowerShell inside '$HelperDir'):" -ForegroundColor White
$pyCmd = "& `"$targetPy`""
Write-Host "  cd `"$HelperDir`""
Write-Host "  $pyCmd .\account_manager.py --create-account --count 30 --camoufox --tw"
Write-Host "  $pyCmd .\account_manager.py --add-products --tw"
Write-Host "  $pyCmd .\redeem_worker.py --proxy-guard --device-delay 3 --post-reg-wait 5 --transient-retries 2 --transient-delay 8"
exit 0
