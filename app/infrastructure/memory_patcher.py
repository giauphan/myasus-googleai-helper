# -*- coding: utf-8 -*-
"""Subprocess memory patcher adapter invoking device_inject.py (with persistent daemon fast-path)."""

import atexit
import json
import os
import queue
import subprocess
import sys
import threading
import time


class DeviceInjectSubprocessPatcher:
    """Runs device_inject.py in persistent daemon mode (with one-shot patch fallback)."""

    def __init__(self, engine_path: str, logger=None, use_daemon: bool = True):
        self.engine_path = engine_path
        self.logger = logger
        self.use_daemon = bool(use_daemon)
        self._lock = threading.Lock()
        self._proc = None
        self._resp_q = None
        self._last_err = ""
        atexit.register(self.close)

    def _log(self, msg: str) -> None:
        if self.logger:
            self.logger.log(msg)

    def _ensure_daemon(self) -> bool:
        if self._proc is not None and self._proc.poll() is None:
            return True
        self.close()
        cmd = [sys.executable, "-u", self.engine_path, "daemon", "--launch"]
        try:
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                bufsize=1,
            )
        except Exception as exc:
            self._log("无法启动持久化注入守护：%s" % exc)
            return False

        resp_q: queue.Queue = queue.Queue()

        def _reader():
            try:
                for raw in iter(proc.stdout.readline, b""):
                    line = raw.decode("utf-8", "replace").rstrip()
                    if not line:
                        continue
                    if line.startswith("DAEMON_RESP:"):
                        try:
                            resp_q.put(json.loads(line[len("DAEMON_RESP:"):]))
                        except Exception as exc:
                            resp_q.put({"ok": False, "error": str(exc)})
                        continue
                    print("  [inject] %s" % line, flush=True)
                    if self.logger:
                        self.logger.append_raw("[%s] [inject] %s" % (time.strftime("%H:%M:%S"), line))
                    if "ERROR" in line or "Exception" in line or "Traceback" in line:
                        self._last_err = line
            finally:
                resp_q.put(None)

        t = threading.Thread(target=_reader, name="inject-daemon-reader", daemon=True)
        t.start()
        self._proc = proc
        self._resp_q = resp_q
        return True

    def close(self) -> None:
        proc = self._proc
        self._proc = None
        self._resp_q = None
        if proc is None:
            return
        try:
            if proc.poll() is None and proc.stdin is not None:
                proc.stdin.write(b'{"cmd":"quit"}\n')
                proc.stdin.flush()
                proc.wait(timeout=2)
        except Exception:
            pass
        if proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=2)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass

    def _patch_via_daemon(self, sn: str, model: str, model_override: str, discover_models, timeout: float):
        with self._lock:
            if not self._ensure_daemon():
                return None
            payload = {
                "sn": sn,
                "model": model or "",
                "model_override": model_override or "",
                "discover_models": list(discover_models or []),
                "launch": True,
            }
            try:
                self._last_err = ""
                self._proc.stdin.write((json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8"))
                self._proc.stdin.flush()
            except Exception as exc:
                self._log("注入守护写入失败，回退单次模式：%s" % exc)
                self.close()
                return None

            try:
                resp = self._resp_q.get(timeout=max(5.0, float(timeout)))
            except queue.Empty:
                self._log("注入守护超时 (%.0fs)，重启守护并回退单次模式" % timeout)
                self.close()
                return False

            if resp is None:
                self.close()
                return None
            if resp.get("ok"):
                return True
            err = resp.get("error") or self._last_err
            if err:
                self._log("注入错误摘要：%s" % err)
            return False

    def patch_device(self, sn: str, model: str, model_override: str, discover_models=None, timeout: float = 120.0):
        if not os.path.exists(self.engine_path):
            self._log("找不到 device_inject.py，跳过注入守护")
            return None, False

        uniq_models = []
        if discover_models:
            seen = set()
            for m in discover_models:
                m = (m or "").strip()
                if m and m not in seen:
                    seen.add(m)
                    uniq_models.append(m)

        if self.use_daemon:
            res = self._patch_via_daemon(sn, model, model_override, uniq_models, timeout)
            if res is True:
                return None, True
            if res is False:
                return None, False

        cmd = [sys.executable, "-u", self.engine_path, "patch", "--sn", sn, "--launch"]
        if model:
            cmd += ["--model", model]
        if model_override:
            cmd += ["--model-override", model_override]
        if uniq_models:
            cmd += ["--discover-models", ",".join(uniq_models)]

        self._log("启动注入守护：%s" % " ".join(cmd))
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            bufsize=1,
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
                    print("  [inject] %s" % line, flush=True)
                    if self.logger:
                        self.logger.append_raw("[%s] [inject] %s" % (time.strftime("%H:%M:%S"), line))
                    if "ok=True" in line or "进入守护模式" in line or "写入已完成" in line or "单次注入完成" in line:
                        ready.set()
                    elif "ERROR" in line or "Exception" in line or "Traceback" in line:
                        err_lines.append(line)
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

        self._log("注入守护未在 %.0fs 内确认写入 SN=%s Model=%s（请确认以管理员身份运行 PowerShell，且 MyASUS 已打开过会员中心）"
                  % (timeout, sn, model_override or model or "-"))
        if err_lines:
            self._log("注入错误摘要：%s" % err_lines[-1])
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except Exception:
            proc.kill()
        return None, False
