# -*- coding: utf-8 -*-
"""Headless MyASUS API redeem CLI: Camoufox aticket -> Member/Token -> Redemption/Event/Redeem.

No AsusMyASUS.exe, no WebView2, no UIA, no memory injection required.
Prerequisites:
  1. Run once on a Windows host with Microsoft Store MyASUS installed:
       python .\\extract_kv.py
  2. Run API redeem (reads devices from Redis by default, or pass --input devices.txt --no-redis):
       python .\\redeem_api.py --tw --proxy-guard --proxy-pool residential
"""

import os
import sys

from app.presentation.api_redeem_cli import run_api_redeem_cli

HERE = os.path.dirname(os.path.abspath(sys.executable if getattr(sys, "frozen", False) else __file__))


def main(argv=None):
    return run_api_redeem_cli(HERE, sys.argv[1:] if argv is None else argv)


if __name__ == "__main__":
    sys.exit(main() or 0)
