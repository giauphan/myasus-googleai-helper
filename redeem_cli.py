# -*- coding: utf-8 -*-
"""Redis-driven redeem CLI: takes the device list from Upstash Redis (myasus:devices) and claims offers.

Usage (Administrator PowerShell, MyASUS open):
    python .\\redeem_cli.py --proxy-guard --device-delay 3 --post-reg-wait 5 --transient-retries 2 --transient-delay 8

It accepts every redeem_worker.py option. Differences:
  * default is --redis-only: devices come from Redis, devices.txt is ignored;
  * pass --redis-pull-devices to MERGE Redis devices into your local devices.txt instead of ignoring it;
  * single-device (--cn/--sn), --status, --push-devices, --check-redis, --check-proxy and --ps1-only keep their
    normal redeem_worker.py behaviour.
"""

import os
import sys

from app.presentation.redeem_cli import run_redeem_cli

HERE = os.path.dirname(os.path.abspath(sys.executable if getattr(sys, "frozen", False) else __file__))

_PASSTHROUGH_FLAGS = {
    "--cn", "--status", "--push-devices", "--check-redis", "--check-proxy", "--ps1-only",
    "--redis-only", "--redis-pull-devices", "--no-redis", "-h", "--help",
}


def build_argv(argv):
    """Return argv with --redis-only added when this run is a normal batch that should read devices from Redis."""
    args = list(argv)
    if any(a.split("=", 1)[0] in _PASSTHROUGH_FLAGS for a in args):
        return args
    return args + ["--redis-only"]


def main(argv=None):
    return run_redeem_cli(HERE, build_argv(sys.argv[1:] if argv is None else argv))


if __name__ == "__main__":
    sys.exit(main() or 0)
 