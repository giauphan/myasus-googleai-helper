# -*- coding: utf-8 -*-
"""Redeem orchestration use cases (depends only on app.domain and app.application.ports)."""

from typing import Callable, Dict, List, Optional, Tuple

from app.application.account_switch_usecase import AccountSwitcher
from app.application.ports import (
    AccountStorePort,
    CoordinationPort,
    LoggerPort,
    MemoryPatcherPort,
    MyAsusUiPort,
    OfferOutputPort,
    ProxySessionPort,
    ReportOutputPort,
    StateStorePort,
)
from app.domain.models import BatchOptions, DeviceEntry, MIN_CLAIM_OFFER_RETRIES
from app.domain.policies import evaluate_device_eligibility, normalize_email, resolve_model_sub


class RedeemBatchService:
    """Coordinates injection, MyASUS UI redeem, offer link saving, state cache, and CSV reporting."""

    def __init__(
        self,
        *,
        state_store: StateStorePort,
        account_store: AccountStorePort,
        offer_output: OfferOutputPort,
        report_output: ReportOutputPort,
        patcher: MemoryPatcherPort,
        ui: MyAsusUiPort,
        logger: LoggerPort,
        account_switcher: AccountSwitcher,
        saved_link_reader: Optional[Callable[[str], str]] = None,
        sleep_fn: Optional[Callable[[float], None]] = None,
        proxy_controller: Optional[ProxySessionPort] = None,
        coordinator: Optional[CoordinationPort] = None,
    ):
        self.state_store = state_store
        self.account_store = account_store
        self.offer_output = offer_output
        self.report_output = report_output
        self.patcher = patcher
        self.ui = ui
        self.logger = logger
        self.account_switcher = account_switcher
        self.saved_link_reader = saved_link_reader
        self.sleep_fn = sleep_fn
        self.proxy_controller = proxy_controller
        self.coordinator = coordinator

    def refresh_report(self, report_path: str, devices=None, eligible_subs=None) -> int:
        if not report_path:
            return 0
        try:
            return self.report_output.write_report(
                report_path,
                self.state_store.items,
                devices=devices,
                eligible_subs=eligible_subs,
            )
        except PermissionError:
            self.logger.log("写入状态报告 CSV 失败（文件被占用，请先关闭 Excel）：%s" % report_path)
        except Exception as e:
            self.logger.log("写入状态报告 CSV 失败：%s" % e)
        return 0

    def run_single(
        self,
        *,
        cn: str,
        sn: str,
        model: str,
        model_override: str,
        opts: BatchOptions,
        output_path: str,
        eligible_subs: Dict[str, str],
        discover_models=None,
        active_account: str = "",
    ) -> Tuple[int, str, str]:
        sub_key = (model_override or model or "").strip().upper()
        cached_sub = (self.state_store.get(sn).get("sub") or "") if sn else ""
        expected_sub = resolve_model_sub(sub_key, eligible_subs, cached_sub=cached_sub)
        skip_reg = bool(sn and self.state_store.is_registered(sn))

        if sn and not opts.no_engine and not opts.dry_run:
            _proc, ok = self.patcher.patch_device(
                sn, model, model_override,
                discover_models=discover_models,
                timeout=opts.inject_timeout,
            )
            if not ok:
                self.logger.log("跳过 SN=%s MODEL=%s：注入未确认成功，不提交错误的 SN/CN" % (
                    sn, model_override or model or "-"))
                return 4, "", active_account

        effective_claim_retries = max(MIN_CLAIM_OFFER_RETRIES, int(opts.transient_retries or 0))
        res = self.ui.run_redeem_attempt(
            cn=cn,
            sn=sn,
            attempts=opts.attempts,
            interval=opts.interval,
            submit_delay=opts.submit_delay,
            dry_run=opts.dry_run,
            force_reload=opts.force_reload,
            expected_sub=expected_sub,
            reload_wait=opts.reload_wait,
            skip_registration=skip_reg,
            post_reg_wait=opts.post_reg_wait,
            transient_retries=effective_claim_retries,
            transient_delay=opts.transient_delay,
        )
        resolved_acc = normalize_email(res.current_account or active_account)
        self.logger.log("worker 退出码 %d%s" % (res.exit_code, "（成功）" if res.exit_code == 0 else ""))

        link = res.link
        if not link and self.saved_link_reader and sn:
            link = self.saved_link_reader(sn)

        ev_set = set(res.events)
        if self.proxy_controller is not None and self.proxy_controller.active and not opts.dry_run:
            if res.exit_code == 0 or link or "REDEEMED" in ev_set or "WAIT_24H" in ev_set:
                self.proxy_controller.report_result(success=True, status_code=200)
            elif "TRANSIENT_ERR" in ev_set or "SERVER_ERR" in ev_set:
                self.proxy_controller.report_result(success=False, status_code=429, rate_limited=True)
        effective_sub = expected_sub
        if not effective_sub:
            if "SUB_PRO" in ev_set:
                effective_sub = "pro"
            elif "SUB_PLUS" in ev_set:
                effective_sub = "plus"

        if link:
            self.logger.log("激活链接：%s" % link)
            try:
                self.offer_output.append_link(output_path, effective_sub, link)
            except PermissionError:
                self.logger.log("写入输出文件失败（文件被占用，请先关闭相关程序）：%s" % output_path)
            except Exception as e:
                self.logger.log("写入输出文件失败：%s" % e)

        if sn and not opts.dry_run:
            rec_acc = resolved_acc if "OTHER_ACCOUNT" not in ev_set else ""
            self.state_store.record_outcome(
                sn=sn,
                model=sub_key,
                cn=cn,
                sub=effective_sub,
                events=res.events,
                link=link,
                wait_hours=opts.wait_hours,
                message=res.message,
                account=rec_acc,
            )
            if rec_acc and any(ev in ev_set for ev in ("REGISTERED_NEW", "REGISTERED_OK", "REDEEMED", "WAIT_24H", "INVALID_CN", "TRANSIENT_ERR")):
                limit = None if rec_acc in self.account_store.accounts else max(1, opts.max_per_account)
                self.account_store.add_or_update(rec_acc, max_devices=limit)
                self.account_store.bind_device(rec_acc, sn)
            if self.coordinator is not None and self.coordinator.active:
                self.coordinator.publish_device_outcome(sn, self.state_store.get(sn))

        return res.exit_code, link, resolved_acc

    def run_batch(
        self,
        *,
        devices: List[DeviceEntry],
        all_devices: List[DeviceEntry],
        opts: BatchOptions,
        input_path: str,
        output_path: str,
        report_path: str,
        eligible_subs: Dict[str, str],
        watch_redis: bool = False,
    ) -> int:
        all_models = [d.model for d in all_devices if d.model]
        per_device_attempts = opts.attempts if opts.attempts > 0 else 1
        self.logger.log("批量模式：%d 台设备（sub=%s），input=%s，output=%s，每台 attempts=%d" % (
            len(devices), opts.sub_filter, input_path, output_path, per_device_attempts))

        ok_count = 0
        skip_count = 0
        ran_live = 0
        prev_model = ""
        active_acc = ""

        def _merge_remote_devices(base_all: List[DeviceEntry], base_filtered: List[DeviceEntry]):
            # Default: do NOT download the shared device list from Redis (only this machine's devices.txt is processed).
            if not (opts.redis_pull_devices or watch_redis):
                return base_all, base_filtered
            if self.coordinator is None or not self.coordinator.active:
                return base_all, base_filtered
            remote_devs = self.coordinator.pull_devices()
            if not remote_devs:
                return base_all, base_filtered
            by_sn = {d.sn: d for d in base_all}
            added = 0
            for rd in remote_devs:
                if rd.sn not in by_sn:
                    by_sn[rd.sn] = rd
                    added += 1
            if added <= 0:
                return base_all, base_filtered
            merged_all = list(by_sn.values())
            if opts.sub_filter and opts.sub_filter != "all":
                merged_filtered = [
                    d for d in merged_all
                    if resolve_model_sub(d.model, eligible_subs, cached_sub=self.state_store.get(d.sn).get("sub") or "") == opts.sub_filter
                ]
            else:
                merged_filtered = merged_all
            self.logger.log("[REDIS] Loaded +%d new device(s) from online queue (total=%d)" % (added, len(merged_filtered)))
            return merged_all, merged_filtered

        try:
            if self.coordinator is not None and self.coordinator.active:
                if not opts.dry_run and all_devices:
                    self.coordinator.push_devices(all_devices)
                all_devices, devices = _merge_remote_devices(all_devices, devices)
                all_models = [d.model for d in all_devices if d.model]

            pass_no = 0
            while True:
                pass_no += 1
                if self.coordinator is not None and self.coordinator.active:
                    merged_items = self.coordinator.sync_state(
                        self.state_store.items, only_sns=[d.sn for d in all_devices]
                    )
                    if merged_items != self.state_store.items:
                        self.state_store.items.clear()
                        self.state_store.items.update(merged_items)
                        self.state_store.save()
                    if pass_no > 1:
                        all_devices, devices = _merge_remote_devices(all_devices, devices)
                        all_models = [d.model for d in all_devices if d.model]

                runnable = []
                for idx, dev in enumerate(devices, 1):
                    srec_init = self.state_store.get(dev.sn)
                    sub_label = resolve_model_sub(dev.model, eligible_subs, cached_sub=srec_init.get("sub") or "") or "unknown"
                    if (
                        opts.skip_ineligible
                        and eligible_subs
                        and not opts.force_retry
                        and not opts.dry_run
                        and sub_label == "unknown"
                        and (srec_init.get("status") or "") not in ("redeemed", "no_offer")
                    ):
                        # Model is not in ASUS's eligible list: record `no_offer` once (and share it via Redis) so no worker
                        # ever spends an account login / injection on it. --force-retry or --no-skip-ineligible bypass this.
                        self.state_store.record_outcome(
                            sn=dev.sn,
                            model=dev.model,
                            cn=dev.cn,
                            sub="",
                            events=("NO_OFFER",),
                            message="model not in eligible list",
                        )
                        if self.coordinator is not None and self.coordinator.active:
                            self.coordinator.publish_device_outcome(dev.sn, self.state_store.get(dev.sn))
                        srec_init = self.state_store.get(dev.sn)
                    if self.saved_link_reader:
                        saved_link = self.saved_link_reader(dev.sn)
                        if saved_link:
                            file_sub = resolve_model_sub(dev.model, eligible_subs, cached_sub=srec_init.get("sub") or "")
                            try:
                                self.offer_output.append_link(output_path, file_sub, saved_link)
                            except Exception:
                                pass
                            if self.state_store.get(dev.sn).get("status") != "redeemed":
                                self.state_store.record_outcome(
                                    sn=dev.sn,
                                    model=dev.model,
                                    cn=dev.cn,
                                    sub=file_sub,
                                    events=("REDEEMED",),
                                    link=saved_link,
                                    wait_hours=opts.wait_hours,
                                )

                    should_run, skip_why = evaluate_device_eligibility(
                        self.state_store.get(dev.sn),
                        dev.cn,
                        only_wait24=opts.only_wait24,
                        only_retry=opts.only_retry,
                        force_retry=opts.force_retry,
                    )
                    if not should_run:
                        if pass_no == 1:
                            skip_count += 1
                            self.logger.log("--- [%d/%d] SKIP SN=%s MODEL=%s (%s): %s ---" % (
                                idx, len(devices), dev.sn, dev.model, sub_label, skip_why))
                        continue

                    owner = normalize_email(self.state_store.get(dev.sn).get("account") or "")
                    runnable.append((idx, dev, sub_label, skip_why, owner))

                if not runnable:
                    if watch_redis and self.coordinator is not None and self.coordinator.active and not opts.dry_run:
                        self.logger.log("[REDIS] Queue empty -> waiting 15s for newly pushed devices (Ctrl+C to stop)...")
                        if self.sleep_fn:
                            self.sleep_fn(15.0)
                        continue
                    break

                if runnable and not opts.no_account_switch and not opts.dry_run and not active_acc:
                    active_acc = normalize_email(self.ui.probe_current_account())
                    if active_acc:
                        self.logger.log("当前 MyASUS 登录账号：%s（单账号上限 %s 台）" % (
                            active_acc, opts.max_per_account if opts.max_per_account > 0 else "不限"))

                if not opts.no_account_switch and runnable:
                    runnable.sort(key=lambda item: (
                        0 if (item[4] and item[4] == active_acc) else (1 if item[4] else 2),
                        item[4] or "",
                        item[2] or "",
                        item[0],
                    ))

                ran_in_pass = 0
                for idx, dev, sub_label, skip_why, _owner in runnable:
                    claimed_remote = False
                    if self.coordinator is not None and self.coordinator.active and not opts.dry_run:
                        if not self.coordinator.try_claim_device(dev.sn):
                            skip_count += 1
                            self.logger.log("--- [%d/%d] SKIP SN=%s MODEL=%s (%s): already claimed/done in Redis ---" % (
                                idx, len(devices), dev.sn, dev.model, sub_label))
                            continue
                        claimed_remote = True

                    try:
                        ran_in_pass += 1
                        if not opts.no_account_switch:
                            active_acc, acc_ok = self.account_switcher.ensure_for_device(
                                dev.sn,
                                max_per_account=opts.max_per_account,
                                current_acc=active_acc,
                                dry_run=opts.dry_run,
                            )
                            if not acc_ok:
                                skip_count += 1
                                self.logger.log("--- [%d/%d] SKIP SN=%s MODEL=%s (%s): user skipped account switch ---" % (
                                    idx, len(devices), dev.sn, dev.model, sub_label))
                                continue

                        if ran_live > 0 and opts.device_delay > 0 and not opts.dry_run and self.sleep_fn:
                            self.sleep_fn(opts.device_delay)
                        if (
                            ran_live > 0
                            and not opts.dry_run
                            and self.proxy_controller is not None
                            and self.proxy_controller.active
                            and self.proxy_controller.rotate_per_device
                        ):
                            self.proxy_controller.rotate(reason=f"device:{dev.sn}", session_id=dev.sn)
                        ran_live += 1
                        self.logger.log("=== [%d/%d] SN=%s MODEL=%s (%s) CN=%s [%s] (acc=%s) ===" % (
                            idx, len(devices), dev.sn, dev.model, sub_label, dev.cn, skip_why, active_acc or "-"))

                        model_override = opts.model_override or dev.model
                        discover = ([prev_model] if prev_model else []) + all_models
                        single_opts = BatchOptions(
                            cn=dev.cn,
                            sn=dev.sn,
                            model=opts.model,
                            model_override=model_override,
                            attempts=per_device_attempts,
                            interval=opts.interval,
                            submit_delay=opts.submit_delay,
                            dry_run=opts.dry_run,
                            no_engine=opts.no_engine,
                            force_reload=(not opts.no_reload) and (not opts.dry_run),
                            no_reload=opts.no_reload,
                            inject_timeout=opts.inject_timeout,
                            reload_wait=opts.reload_wait,
                            post_reg_wait=opts.post_reg_wait,
                            transient_retries=opts.transient_retries,
                            transient_delay=opts.transient_delay,
                            device_delay=opts.device_delay,
                            wait_hours=opts.wait_hours,
                            max_per_account=opts.max_per_account,
                        )
                        rc, link, new_acc = self.run_single(
                            cn=dev.cn,
                            sn=dev.sn,
                            model=opts.model,
                            model_override=model_override,
                            opts=single_opts,
                            output_path=output_path,
                            eligible_subs=eligible_subs,
                            discover_models=discover,
                            active_account=active_acc,
                        )
                        if new_acc:
                            active_acc = new_acc
                        prev_model = model_override
                        if not opts.dry_run:
                            self.refresh_report(report_path, devices=all_devices, eligible_subs=eligible_subs)
                        if rc == 130:
                            self.logger.log("用户中断批量任务")
                            return 130
                        if link:
                            ok_count += 1
                    finally:
                        if claimed_remote and self.coordinator is not None:
                            self.coordinator.release_device(dev.sn)

                if self.coordinator is None or not self.coordinator.active or opts.dry_run:
                    break
                if ran_in_pass == 0 and not watch_redis:
                    break
        except KeyboardInterrupt:
            self.logger.log("用户中断批量任务")
            return 130
        finally:
            if not opts.dry_run:
                self.refresh_report(report_path, devices=all_devices, eligible_subs=eligible_subs)
            close_patcher = getattr(self.patcher, "close", None)
            if callable(close_patcher):
                try:
                    close_patcher()
                except Exception:
                    pass

        self.logger.log("批量完成：成功获取链接 %d 台，跳过缓存 %d 台（总计 %d 台），状态报告：%s" % (
            ok_count, skip_count, len(devices), report_path))
        return 0 if ok_count > 0 else 1
