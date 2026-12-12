# -*- coding: utf-8 -*-
"""Windows UIAutomation adapter driving AsusMyASUS.exe."""

import os
import re
import subprocess
import tempfile
import time

from app.domain.models import WorkerRunResult
from app.infrastructure.myasus_ps_script import PS_TEMPLATE
from app.infrastructure.webview2_cdp import WebView2CdpClient



class PowerShellMyAsusUiDriver:
    """Executes MyASUS UIAutomation flows via Windows PowerShell 5.1."""

    def __init__(self, *, base_dir: str, stop_file: str, logger=None, browser_history=None, cdp_port=None):
        self.base_dir = base_dir
        self.stop_file = stop_file
        self.logger = logger
        self.browser_history = browser_history
        self.cdp = WebView2CdpClient(port=cdp_port) if cdp_port else WebView2CdpClient()
        self._last_uia_probe_ts = 0.0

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

    def is_responding(self) -> bool:
        """Return False if AsusMyASUS.exe is missing or frozen ('Not Responding')."""
        try:
            out = subprocess.check_output(
                [
                    "powershell", "-NoProfile", "-Command",
                    "$p = Get-Process -Name AsusMyASUS -ErrorAction SilentlyContinue | Select-Object -First 1; "
                    "if (-not $p) { Write-Output 'MISSING' } elseif ($p.Responding) { Write-Output 'OK' } else { Write-Output 'HUNG' }",
                ],
                stderr=subprocess.DEVNULL,
                timeout=8,
            ).decode("utf-8", "ignore").strip().upper()
            return out == "OK"
        except Exception:
            return self.is_running()

    def ensure_responsive(self) -> bool:
        """Auto-restart AsusMyASUS.exe if it is hung ('Not Responding') or closed."""
        if self.is_responding():
            return True
        self._log("[MyASUS] Phat hien MyASUS bi treo (Not Responding) hoac da dong -> tu khoi dong lai sach...")
        return self.restart_app(wait_sec=12.0)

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
        except subprocess.TimeoutExpired as exc:
            detail = str(exc)
            if not self.is_responding():
                self._log("[MyASUS] UIA helper timeout va MyASUS dang Not Responding -> tu khoi dong lai...")
                self.restart_app(wait_sec=12.0)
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

    def probe_sso_state(self, *, force_uia: bool = False):
        """Check login/SSO state using fast CDP first so tight polling never spams PowerShell UIA on MyASUS."""
        cdp_state = ""
        try:
            cdp_state = self.cdp.get_sso_view_state()
        except Exception:
            cdp_state = ""
        if not force_uia:
            if cdp_state in ("rate_limit", "otp_expired"):
                return "", cdp_state
            last_uia = float(getattr(self, "_last_uia_probe_ts", 0.0) or 0.0)
            if cdp_state in ("login", "signup", "otp") and (time.monotonic() - last_uia) < 12.0:
                return "", ("otp" if cdp_state == "otp" else "login")

        self._last_uia_probe_ts = time.monotonic()
        _, acct, detail = self._run_helper_cmd(["-probeAccountOnly"])
        if acct:
            return acct, "none"
        if detail == "sso:rate_limit":
            return "", "rate_limit"
        if detail == "sso:otp_expired":
            return "", "otp_expired"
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
        acct, _ = self.probe_sso_state(force_uia=True)
        return acct

    def clear_sso_data(self) -> bool:
        try:
            return bool(self.cdp.clear_asus_sso_data())
        except Exception:
            return False

    def recover_error_page(self) -> bool:
        try:
            if self.cdp.recover_error_page():
                return True
        except Exception:
            pass
        return self.refresh_user_center()

    def refresh_user_center(self) -> bool:
        """Switch MyASUS tab away and back to User Center so WebView2 reloads safely without location.reload()."""
        if not getattr(self, "base_dir", None):
            return False
        rc, _, _ = self._run_helper_cmd(["-refreshUserCenterOnly"], timeout=25)
        return rc == 0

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

        Flow: logout current account -> import cookies safely via Network.setCookies ->
        switch MyASUS tabs (Settings/Home -> User Center) instead of location.reload() so WebView2 never hangs ->
        poll briefly; if MyASUS still needs SSO transition, open login view and confirm target account.
        Returns (ok, detail).
        """
        target = (email_addr or "").strip().lower()
        if not cookies:
            return False, "NO_COOKIES"
        if not self.cdp.is_available():
            return False, "CDP_UNAVAILABLE (bat WebView2 remote-debugging-port 9222 va khoi dong lai MyASUS)"
        cur = (self.probe_current_account() or "").strip().lower()
        if cur == target and target:
            return True, "already_logged_in"
        if cur and cur != target:
            self.logout_current_account()
        # Import AFTER logout: logout clears account.asus.com / asc-appservice site data and would wipe imported cookies.
        sent = self.cdp.import_cookies(cookies)
        if sent <= 0:
            return False, "CDP_COOKIE_IMPORT_FAILED"
        self._log("[COOKIE-LOGIN] Da nap %d cookie *.asus.com vao WebView2 cua MyASUS." % sent)
        if self.refresh_user_center():
            # Give MyASUS native bridge a short window to pick up the reloaded User Center cookie session
            for _ in range(4):
                acct = (self.probe_current_account() or "").strip().lower()
                if acct == target:
                    return True, "cookie_login_ok"
                time.sleep(1.5)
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
