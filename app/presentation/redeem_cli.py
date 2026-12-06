# -*- coding: utf-8 -*-
"""CLI controller and DI composition root for redeem_worker."""

import argparse
import os
import re
import sys
import time

from app.application.account_usecases import AccountSwitcher, create_account_interactive
from app.application.redeem_usecases import RedeemBatchService
from app.domain.models import BatchOptions, DEFAULT_MAX_DEVICES, DeviceStatus, MIN_CLAIM_OFFER_RETRIES
from app.domain.policies import resolve_model_sub
from app.infrastructure.browser_history import BrowserHistoryOfferFinder
from app.infrastructure.gmail_imap import ConsolePrompter, GmailImapOtpProvider, WindowsClipboard
from app.infrastructure.memory_patcher import DeviceInjectSubprocessPatcher
from app.infrastructure.myasus_uia import PS_TEMPLATE, PowerShellMyAsusUiDriver
from app.infrastructure.storage import (
    CsvAndXlsxOfferStore,
    CsvStatusReportStore,
    FileLogger,
    JsonAccountStore,
    JsonDeviceStateStore,
    load_devices,
    load_eligible_subs,
    load_otp_config,
    read_saved_activation_link,
)
from app.presentation.account_cli import format_account_summary


def format_state_summary(state_items: dict, state_path: str) -> str:
    now = time.time()
    lines = ["=== Device State Cache (%s) ===" % state_path]
    if not state_items:
        lines.append("  (empty)")
        return "\n".join(lines)

    counts = {}
    for sn, rec in sorted(state_items.items()):
        st = rec.get("status") or (DeviceStatus.REGISTERED if rec.get("registered") else "unknown")
        counts[st] = counts.get(st, 0) + 1
        reg_tag = "reg=Y" if rec.get("registered") else "reg=N"
        extra = ""
        if st == DeviceStatus.WAIT_24H:
            until_ts = float(rec.get("wait_until_ts") or 0)
            if until_ts > now:
                extra = " | %.1fh left (until %s)" % ((until_ts - now) / 3600.0, rec.get("wait_until", "-"))
            else:
                extra = " | READY NOW (since %s)" % rec.get("wait_until", "-")
        elif st == DeviceStatus.REDEEMED:
            extra = " | %s" % (rec.get("link") or "(claimed)")
        elif st == DeviceStatus.INVALID_CN:
            extra = " | bad_cn=%s" % rec.get("failed_cn", "")
        acc_tag = (" acc=%s" % rec["account"]) if rec.get("account") else ""
        lines.append("  %-16s %-10s %-5s %-13s %s%s%s" % (
            sn,
            rec.get("model", "-"),
            rec.get("sub", "-"),
            st,
            reg_tag,
            acc_tag,
            extra,
        ))
    summary = ", ".join("%s=%d" % (k, v) for k, v in sorted(counts.items()))
    lines.insert(1, "Totals: %s (all=%d)" % (summary, len(state_items)))
    return "\n".join(lines)


def build_redeem_service(
    *,
    base_dir: str,
    state_file: str,
    accounts_file: str,
    gmail_config: str,
    max_per_account: int,
    logger: FileLogger,
):
    state_store = JsonDeviceStateStore(state_file)
    account_store = JsonAccountStore(accounts_file, default_max_devices=max(1, max_per_account))
    account_store.sync_from_state_items(state_store.items)

    clipboard = WindowsClipboard()
    prompter = ConsolePrompter()
    browser_history = BrowserHistoryOfferFinder()
    ui = PowerShellMyAsusUiDriver(
        base_dir=base_dir,
        stop_file=os.path.join(base_dir, "redeem.stop"),
        logger=logger,
        browser_history=browser_history,
    )
    patcher = DeviceInjectSubprocessPatcher(os.path.join(base_dir, "device_inject.py"), logger=logger)
    offer_output = CsvAndXlsxOfferStore(logger=logger)
    report_output = CsvStatusReportStore()

    otp_cfg = load_otp_config(gmail_config) if os.path.exists(gmail_config) else None
    login_otp_client = None
    if otp_cfg is not None:
        try:
            login_otp_client = GmailImapOtpProvider.from_config(otp_cfg)
        except Exception:
            login_otp_client = None

    def _create_account_cb():
        if not os.path.exists(gmail_config):
            return 1
        cfg = load_otp_config(gmail_config)
        otp_client = GmailImapOtpProvider.from_config(cfg)
        return create_account_interactive(
            cfg=cfg,
            otp_client=otp_client,
            account_store=account_store,
            clipboard=clipboard,
            prompter=prompter,
            ui=ui,
            max_devices=max_per_account,
            auto_confirm=True,
        )

    switcher = AccountSwitcher(
        state_store=state_store,
        account_store=account_store,
        ui=ui,
        clipboard=clipboard,
        logger=logger,
        prompter=prompter,
        create_account_cb=_create_account_cb if os.path.exists(gmail_config) else None,
        otp_client=login_otp_client,
        otp_timeout_sec=(otp_cfg.otp_timeout_sec if otp_cfg else 120.0),
        otp_poll_interval_sec=(otp_cfg.otp_poll_interval_sec if otp_cfg else 3.0),
        default_password=(otp_cfg.default_account_password if otp_cfg else ""),
        managed_domain=(otp_cfg.email_domain if otp_cfg else ""),
    )
    service = RedeemBatchService(
        state_store=state_store,
        account_store=account_store,
        offer_output=offer_output,
        report_output=report_output,
        patcher=patcher,
        ui=ui,
        logger=logger,
        account_switcher=switcher,
        saved_link_reader=lambda sn: read_saved_activation_link(base_dir, sn),
        sleep_fn=time.sleep,
    )
    return service, state_store, account_store, ui, switcher


def run_redeem_cli(base_dir: str, argv=None) -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

    default_devices = os.path.join(base_dir, "devices.txt")
    default_output = os.path.join(base_dir, "asus-gemini", "asus subscriptuon gemini.csv")
    default_report = os.path.join(base_dir, "asus-gemini", "device_status_report.csv")
    default_state = os.path.join(base_dir, "device_state.json")
    default_accounts = os.path.join(base_dir, "accounts.json")
    default_gmail = os.path.join(base_dir, "accounts_config.json")
    log_path = os.path.join(base_dir, "logs", "redeem_worker.log")

    ap = argparse.ArgumentParser(description="MyASUS 兑换 worker（UIA 自动化）")
    ap.add_argument("--cn", default="", help="Check Number，4 字符（省略时默认从 --input 批量读取）")
    ap.add_argument("--sn", default="", help="注入的目标 SN（用于命名激活链接）")
    ap.add_argument("--model", default="", help="用于定位字段的机型（默认 WMI 自动）")
    ap.add_argument("--model-override", default="", help="同时改机型")
    ap.add_argument("--input", default=default_devices, help="批量设备列表文件（SN,MODEL,CN）")
    ap.add_argument("--output", default=default_output, help="存在激活链接时写入的 CSV/XLSX 路径（默认 CSV）")
    ap.add_argument("--report-csv", default=default_report, help="全部设备状态汇总 CSV（SN,MODEL,type,status,short message）")
    ap.add_argument("--state-file", default=default_state, help="设备状态缓存文件路径（device_state.json）")
    ap.add_argument("--accounts-file", default=default_accounts, help="ASUS 账号池文件路径（accounts.json）")
    ap.add_argument("--gmail-config", default=default_gmail, help="Gmail IMAP OTP 配置文件（accounts_config.json）")
    ap.add_argument("--max-per-account", type=int, default=DEFAULT_MAX_DEVICES, help="每个 ASUS 账号最多绑定设备数（默认 2，0=不限制）")
    ap.add_argument("--no-account-switch", action="store_true", help="禁用自动检测账号上限/提示切换旧账号")
    ap.add_argument("--status", action="store_true", help="查看当前缓存状态（已注册 / 等 24h / 已领链接）并退出")
    ap.add_argument("--only-wait24", action="store_true", help="只跑处于 24h 等待队列中且已到时间的设备")
    ap.add_argument("--only-retry", action="store_true", help="只跑上次出现临时服务器错误的设备（retry_later）")
    ap.add_argument("--force-retry", "--force", dest="force_retry", action="store_true", help="忽略冷却时间和历史失败缓存，强制重试")
    ap.add_argument("--wait-hours", type=float, default=24.0, help="遇到 24h 提示时记录的等待小时数（默认 24）")
    ap.add_argument("--post-reg-wait", type=float, default=8.0, help="新注册 SN 后等待服务端同步的秒数（默认 8）")
    ap.add_argument("--transient-retries", type=int, default=MIN_CLAIM_OFFER_RETRIES, help="领券失败（如 -99 / 伺服器發生問題 / 超时）时重按 Redeem 次数（最少 2 次，默认 2）")
    ap.add_argument("--transient-delay", type=float, default=8.0, help="遇到「伺服器發生問題」后的冷却秒数（默认 8）")
    ap.add_argument("--device-delay", type=float, default=4.0, help="批量模式下相邻两台实际执行设备之间的间隔秒数（默认 4）")
    ap.add_argument("--sub", choices=["all", "pro", "plus"], default="all", help="批量模式下按订阅档位过滤（all/pro/plus）")
    ap.add_argument("--attempts", type=int, default=0, help="0 = 单机无限 / 批量默认每台 1 次")
    ap.add_argument("--interval", type=float, default=0.3)
    ap.add_argument("--submit-delay", type=float, default=0.8)
    ap.add_argument("--inject-timeout", type=float, default=120.0, help="等待注入引擎确认写入的超时秒数")
    ap.add_argument("--reload-wait", type=int, default=12, help="切换机型后刷新优惠券页的最长等待秒数")
    ap.add_argument("--no-reload", action="store_true", help="跳过切换设备后的强制刷新优惠券页")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--no-engine", action="store_true", help="不自动起注入守护")
    ap.add_argument("--ps1-only", action="store_true", help="只生成 ps1 到当前目录")
    a = ap.parse_args(argv)

    logger = FileLogger(log_path)
    if a.ps1_only:
        out = os.path.join(base_dir, "redeem_loop_generated.ps1")
        with open(out, "w", encoding="utf-8-sig") as f:
            f.write(PS_TEMPLATE)
        logger.log("已生成 %s" % out)
        return 0

    service, state_store, account_store, ui, switcher = build_redeem_service(
        base_dir=base_dir,
        state_file=a.state_file,
        accounts_file=a.accounts_file,
        gmail_config=a.gmail_config,
        max_per_account=a.max_per_account,
        logger=logger,
    )
    eligible_subs = load_eligible_subs(
        os.path.join(base_dir, "eligible_models.json"),
        fallback_path=os.path.join(os.path.dirname(base_dir), "eligible_models.json"),
    )

    if a.status:
        print(format_state_summary(state_store.items, state_store.path), flush=True)
        print("", flush=True)
        print(format_account_summary(account_store, state_items=state_store.items), flush=True)
        status_devices = load_devices(a.input, logger=logger) if os.path.exists(a.input) else []
        n_rows = service.refresh_report(a.report_csv, devices=status_devices, eligible_subs=eligible_subs)
        if n_rows:
            print("Report CSV (%d rows): %s" % (n_rows, a.report_csv), flush=True)
        return 0

    if not ui.is_running():
        logger.log("MyASUS 没在运行 —— 先打开并登录，停在會員專屬優惠券页")
        return 3

    if not a.no_engine and not a.dry_run:
        ui.has_competing_injector()

    if a.cn:
        if not re.fullmatch(r"[A-Za-z0-9]{2,8}", a.cn):
            logger.log("--cn 看起来不对：Check Number 一般是 4 位字母数字")
            return 2
        if a.sn and not a.sn.isalnum():
            logger.log("--sn 只能是大写字母和数字")
            return 2
        active_acc = ""
        if a.sn and not a.no_account_switch:
            active_acc, ok_acc = switcher.ensure_for_device(
                a.sn, max_per_account=a.max_per_account, dry_run=a.dry_run
            )
            if not ok_acc:
                return 2
        single_opts = BatchOptions(
            cn=a.cn,
            sn=a.sn,
            model=a.model,
            model_override=a.model_override,
            attempts=a.attempts,
            interval=a.interval,
            submit_delay=a.submit_delay,
            dry_run=a.dry_run,
            no_engine=a.no_engine,
            force_reload=(not a.no_reload) and (not a.no_engine) and (not a.dry_run) and bool(a.sn),
            no_reload=a.no_reload,
            inject_timeout=a.inject_timeout,
            reload_wait=a.reload_wait,
            post_reg_wait=a.post_reg_wait,
            transient_retries=max(MIN_CLAIM_OFFER_RETRIES, a.transient_retries),
            transient_delay=a.transient_delay,
            wait_hours=a.wait_hours,
            max_per_account=a.max_per_account,
            no_account_switch=a.no_account_switch,
        )
        rc, _, _ = service.run_single(
            cn=a.cn,
            sn=a.sn,
            model=a.model,
            model_override=a.model_override,
            opts=single_opts,
            output_path=a.output,
            eligible_subs=eligible_subs,
            active_account=active_acc,
        )
        rep_devs = load_devices(a.input, logger=logger) if os.path.exists(a.input) else None
        service.refresh_report(a.report_csv, devices=rep_devs, eligible_subs=eligible_subs)
        return rc

    if not os.path.exists(a.input):
        logger.log("找不到设备列表文件：%s（请传入 --cn 或提供 devices.txt）" % a.input)
        return 2

    all_devices = load_devices(a.input, logger=logger)
    if not all_devices:
        logger.log("设备列表为空：%s" % a.input)
        return 2

    if a.sub != "all":
        devices = [
            d for d in all_devices
            if resolve_model_sub(d.model, eligible_subs, cached_sub=state_store.get(d.sn).get("sub") or "") == a.sub
        ]
    else:
        devices = all_devices
    if not devices:
        logger.log("过滤 --sub %s 后没有待处理设备" % a.sub)
        return 2

    batch_opts = BatchOptions(
        model=a.model,
        model_override=a.model_override,
        attempts=a.attempts,
        interval=a.interval,
        submit_delay=a.submit_delay,
        dry_run=a.dry_run,
        no_engine=a.no_engine,
        force_reload=(not a.no_reload) and (not a.dry_run),
        no_reload=a.no_reload,
        inject_timeout=a.inject_timeout,
        reload_wait=a.reload_wait,
        post_reg_wait=a.post_reg_wait,
        transient_retries=max(MIN_CLAIM_OFFER_RETRIES, a.transient_retries),
        transient_delay=a.transient_delay,
        device_delay=a.device_delay,
        wait_hours=a.wait_hours,
        sub_filter=a.sub,
        only_wait24=a.only_wait24,
        only_retry=a.only_retry,
        force_retry=a.force_retry,
        max_per_account=a.max_per_account,
        no_account_switch=a.no_account_switch,
    )
    return service.run_batch(
        devices=devices,
        all_devices=all_devices,
        opts=batch_opts,
        input_path=a.input,
        output_path=a.output,
        report_path=a.report_csv,
        eligible_subs=eligible_subs,
    )
