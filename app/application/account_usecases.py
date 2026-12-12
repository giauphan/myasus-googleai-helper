# -*- coding: utf-8 -*-
"""Backward-compatible facade re-exporting account and product use cases."""

from app.application.account_creation_usecase import create_account_interactive
from app.application.account_switch_usecase import AccountSwitcher, is_rate_limit_detail
from app.application.cookie_login_usecase import execute_cookie_login, make_cookie_login_callback
from app.application.product_management_usecase import manage_registered_products
from app.application.product_registration_usecase import add_products_batch

__all__ = [
    "AccountSwitcher",
    "add_products_batch",
    "create_account_interactive",
    "execute_cookie_login",
    "is_rate_limit_detail",
    "make_cookie_login_callback",
    "manage_registered_products",
]
