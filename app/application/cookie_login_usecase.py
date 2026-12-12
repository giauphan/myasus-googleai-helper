# -*- coding: utf-8 -*-
"""Cookie-transfer login use case: authenticate via external browser and inject cookies into MyASUS."""

from typing import Callable, Optional, Tuple

from app.application.ports import (
    MyAsusUiPort,
    OtpProviderPort,
    ProductRegistrationBrowserPort,
    ProxySessionPort,
)


def execute_cookie_login(
    *,
    email_addr: str,
    password: str,
    login_url: str,
    otp_client: Optional[OtpProviderPort],
    otp_timeout_sec: float,
    otp_poll_interval_sec: float,
    browser_factory: Callable[[str, str], ProductRegistrationBrowserPort],
    ui: MyAsusUiPort,
    proxy_controller: Optional[ProxySessionPort] = None,
) -> Tuple[bool, str, int]:
    """Log into ASUS SSO in an external browser, export *.asus.com cookies, and load them into MyASUS."""
    relay_url = ""
    geo_country = ""
    if proxy_controller is not None and proxy_controller.active:
        relay_url = proxy_controller.local_proxy_url
        geo_country = proxy_controller.current_country

    browser = browser_factory(relay_url, geo_country)
    cookies = []
    try:
        ok_b, det_b = browser.login_account(
            email_addr,
            password,
            login_url=login_url,
            otp_client=otp_client,
            otp_timeout_sec=otp_timeout_sec,
            otp_poll_interval=otp_poll_interval_sec,
        )
        if not ok_b:
            return False, det_b or "browser_login_failed", 0
        cookies = browser.export_cookies()
    finally:
        browser.close()

    ok_ui, det_ui = ui.login_via_cookies(email_addr, password, cookies)
    return ok_ui, det_ui, len(cookies or [])


def make_cookie_login_callback(
    *,
    login_url: str,
    otp_client: Optional[OtpProviderPort],
    otp_timeout_sec: float,
    otp_poll_interval_sec: float,
    browser_factory: Callable[[str, str], ProductRegistrationBrowserPort],
    ui: MyAsusUiPort,
    proxy_controller: Optional[ProxySessionPort] = None,
) -> Callable[[str, str], Tuple[bool, str]]:
    """Build a (email, password) -> (ok, detail) callback compatible with AccountSwitcher."""
    def _cookie_login(email_addr: str, password: str) -> Tuple[bool, str]:
        ok, det, _cookie_count = execute_cookie_login(
            email_addr=email_addr,
            password=password,
            login_url=login_url,
            otp_client=otp_client,
            otp_timeout_sec=otp_timeout_sec,
            otp_poll_interval_sec=otp_poll_interval_sec,
            browser_factory=browser_factory,
            ui=ui,
            proxy_controller=proxy_controller,
        )
        return ok, det

    return _cookie_login
