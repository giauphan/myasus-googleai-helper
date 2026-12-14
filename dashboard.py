# -*- coding: utf-8 -*-
"""Thin entry point for the local MyASUS Google AI Helper management dashboard."""

import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

from app.presentation.dashboard_server import run_dashboard_cli


def main(argv=None) -> int:
    return run_dashboard_cli(HERE, sys.argv[1:] if argv is None else argv)


if __name__ == "__main__":
    sys.exit(main() or 0)
