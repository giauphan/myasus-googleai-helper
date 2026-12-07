# -*- coding: utf-8 -*-
"""Subprocess memory patcher adapter invoking device_inject.py."""

import os
import subprocess
import sys
import threading
import time


class DeviceInjectSubprocessPatcher:
    """Runs device_inject.py patch mode and waits for confirmed memory write readback."""

    def __init__(self, engine_path: str, logger=None):
        self.engine_path = engine_path
        self.logger = logger

    def _log(self, msg: str) -> None:
        if self.logger:
            self.logger.log(msg)

    def patch_device(self, sn: str, model: str, model_override: str, discover_models=None, timeout: float = 120.0):
        if not os.path.exists(self.engine_path):
            self._log("找不到 device_inject.py，跳过注入守护")
            return None, False

        cmd = [sys.executable, "-u", self.engine_path, "patch", "--sn", sn, "--launch"]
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
