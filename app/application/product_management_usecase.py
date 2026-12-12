# -*- coding: utf-8 -*-
"""ASUS Member Portal registered-product management use case (list & delete + state sync)."""

import time
from typing import Callable, Optional

from app.application.account_switch_usecase import AccountSwitcher
from app.application.ports import (
    AccountStorePort,
    MyAsusUiPort,
    ProductsApiPort,
    SsoTicketResolverPort,
    StateStorePort,
    UserPromptPort,
)
from app.domain.policies import extract_email_from_login_info, normalize_email, normalize_sn


def manage_registered_products(
    *,
    api: ProductsApiPort,
    ticket_resolver: SsoTicketResolverPort,
    account_store: AccountStorePort,
    state_store: Optional[StateStorePort],
    prompter: UserPromptPort,
    account_arg: str = "",
    ticket_arg: str = "",
    list_products: bool = False,
    delete_product: str = "",
    delete_all: bool = False,
    keep_sn: str = "",
    dry_run: bool = False,
    ui: Optional[MyAsusUiPort] = None,
    switcher_factory: Optional[Callable[[], AccountSwitcher]] = None,
) -> int:
    """Resolve an aticket (auto-switching MyASUS if needed), list or delete products, and sync local stores."""
    target_account = normalize_email(account_arg)

    ticket, src = ticket_resolver.resolve_ticket(ticket_arg)
    acc_email = ""
    if ticket:
        try:
            acc_email = extract_email_from_login_info(api.get_login_info(ticket))
        except Exception:
            acc_email = ""

    if target_account and not ticket_arg and (not ticket or (acc_email and acc_email != target_account)):
        if ui is not None and ui.is_running() and callable(switcher_factory):
            prompter.print_line(f"[SWITCH] Switching MyASUS to '{target_account}' to obtain its ASUS aticket...")
            switcher = switcher_factory()
            resolved, ok_sw = switcher.switch_to_account(
                target_account,
                max_per_account=account_store.default_max_devices,
                sn_context="DELETE_PRODUCTS",
                dry_run=False,
            )
            if not ok_sw or normalize_email(resolved) != target_account:
                prompter.print_line(f"[ERR] Khong the chuyen sang tai khoan '{target_account}' tren MyASUS.")
                return 1
            for _ in range(5):
                ticket, src = ticket_resolver.resolve_ticket("")
                if ticket:
                    try:
                        acc_email = extract_email_from_login_info(api.get_login_info(ticket))
                    except Exception:
                        acc_email = ""
                    if not acc_email or acc_email == target_account:
                        break
                time.sleep(1.0)

    if not ticket:
        prompter.print_line(
            "[ERR] Khong tim thay ASUS aticket (32-hex). Hay dang nhap tai khoan tren MyASUS/account.asus.com "
            "(CDP port 9222) hoac truyen --ticket <aticket|cookie|path_to_har>."
        )
        return 1

    if target_account and acc_email and acc_email != target_account:
        prompter.print_line(
            f"[ERR] Safety stop: aticket thuoc ve '{acc_email}', KHONG phai '{target_account}'. "
            "Hay dang nhap dung tai khoan hoac truyen dung --ticket cua tai khoan do."
        )
        return 1

    effective_acc = acc_email or target_account
    prompter.print_line(
        f"[TICKET] source={src} ticket={ticket[:8]}...{ticket[-4:]} account={effective_acc or '(unknown)'}"
    )

    if list_products or delete_all:
        try:
            products = api.list_products(ticket)
        except Exception as exc:
            prompter.print_line(f"[ERR] GetMyProducts failed: {exc}")
            return 1
        prompter.print_line(f"=== Registered Products ({len(products)}) ===")
        if not products:
            prompter.print_line("  (none)")
        else:
            for idx, item in enumerate(products, 1):
                brand_lbl = "ROG" if item["brand_id"] == 1 else "ASUS"
                prompter.print_line(f"  [{idx:2d}] {item['sn']:<16} {brand_lbl:<4} {item['model']}")
        if list_products and not delete_all and not delete_product:
            return 0
    else:
        products = []

    target_sns = []
    if delete_product:
        for raw_sn in delete_product.replace(";", ",").split(","):
            s = normalize_sn(raw_sn)
            if s and s not in target_sns:
                target_sns.append(s)
    elif delete_all:
        keep_set = {normalize_sn(x) for x in keep_sn.replace(";", ",").split(",") if normalize_sn(x)}
        for item in products:
            s = normalize_sn(item.get("sn") or "")
            if s and s not in keep_set and s not in target_sns:
                target_sns.append(s)

    if not target_sns:
        prompter.print_line("[INFO] Khong co SN nao can xoa.")
        return 0

    deleted_ok = []
    failed = []
    for sn in target_sns:
        if dry_run:
            prompter.print_line(f"  [DRY-RUN] Would delete SN={sn}")
            continue
        try:
            ok, resp = api.delete_product(ticket, sn)
        except Exception as exc:
            prompter.print_line(f"  [FAIL] SN={sn}: {exc}")
            failed.append(sn)
            continue
        if ok:
            prompter.print_line(
                f"  [OK  ] Deleted SN={sn} (StatusCode={resp.get('StatusCode')}, Message={resp.get('Message')})"
            )
            deleted_ok.append(sn)
        else:
            prompter.print_line(f"  [FAIL] SN={sn}: {resp}")
            failed.append(sn)

    if deleted_ok:
        deleted_set = set(deleted_ok)
        changed = False
        for email_key, rec in account_store.accounts.items():
            if effective_acc and normalize_email(email_key) != effective_acc:
                continue
            devs = rec.get("devices") or []
            new_devs = [d for d in devs if normalize_sn(d) not in deleted_set]
            if len(new_devs) != len(devs):
                rec["devices"] = new_devs
                changed = True
        if changed:
            account_store.save()
            prompter.print_line(
                f"[SYNC] Updated {account_store.path}: removed {len(deleted_ok)} deleted SN(s) from local pool."
            )

        if state_store is not None:
            reset_sns = []
            kept_redeemed = []
            state_dirty = False
            for sn in deleted_ok:
                rec = state_store.items.get(sn)
                if not rec:
                    continue
                if rec.get("status") == "redeemed":
                    if rec.get("registered") or rec.get("account"):
                        rec["registered"] = False
                        rec["account"] = ""
                        state_dirty = True
                    kept_redeemed.append(sn)
                    continue
                if effective_acc and rec.get("account") and normalize_email(rec.get("account")) != effective_acc:
                    continue
                del state_store.items[sn]
                reset_sns.append(sn)
                state_dirty = True
            if state_dirty:
                state_store.save()
            if reset_sns:
                prompter.print_line(
                    f"[SYNC] Reset {len(reset_sns)} SN(s) back to 'new' "
                    f"so redeem_worker.py will re-register them on fresh accounts: {', '.join(reset_sns)}"
                )
            if kept_redeemed:
                prompter.print_line(
                    f"[SYNC] Kept {len(kept_redeemed)} already-redeemed SN(s) cached as 'redeemed' "
                    f"(will NOT be added to any other account): {', '.join(kept_redeemed)}"
                )

    prompter.print_line(
        f"Summary: deleted={len(deleted_ok)}, failed={len(failed)}" + (" (dry-run)" if dry_run else "")
    )
    return 0 if not failed else 1
