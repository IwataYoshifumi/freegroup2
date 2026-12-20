"""マスタ系（自社設定・自社口座・税区分・品目カテゴリー・品目）のサービス関数。"""

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import Exists, Max, OuterRef
from django.urls import reverse

from actionlogs.models import ActionLog
from quotations.currencies import format_currency_amount
from quotations.models.bank_account import BankAccount
from quotations.models.choices import TaxCategoryKind
from quotations.models.company_profile import CompanyProfile
from quotations.models.tax_category import TaxCategory


COMPANY_PROFILE_LOG_FIELDS = (
    "company_name",
    "postal_code",
    "address",
    "phone",
    "fax",
    "email",
    "website",
    "logo",
    "seal_image",
    "registration_number",
    "default_currency",
    "amount_rounding",
    "tax_rounding",
    "quotation_valid_days",
    "default_payment_terms",
    "quotation_default_note",
    "invoice_default_note",
    "quotation_prefix",
    "invoice_prefix",
    "email_signature",
)


def _snapshot_company_profile(profile: CompanyProfile) -> dict:
    """操作ログ用に自社設定の現在値を辞書化する（画像はファイル名のみ、§5.1）。"""
    snap = {}
    for field_name in COMPANY_PROFILE_LOG_FIELDS:
        val = getattr(profile, field_name)
        if field_name in ("logo", "seal_image"):
            snap[field_name] = val.name if val else ""
        else:
            snap[field_name] = val
    return snap


def save_company_profile(profile: CompanyProfile, user) -> CompanyProfile:
    """自社設定を検証・保存し、変更前後を操作ログ（company_profile_updated）に記録する。"""
    with transaction.atomic():
        before = {}
        existing = CompanyProfile.objects.filter(pk=1).first()
        if existing is not None:
            before = _snapshot_company_profile(existing)

        profile.id = 1
        profile.updated_by = user
        profile.full_clean()
        profile.save()
        after = _snapshot_company_profile(profile)

        changes = {
            k: {"before": before.get(k), "after": after[k]}
            for k in COMPANY_PROFILE_LOG_FIELDS
            if before.get(k) != after[k]
        }
        ActionLog.record(
            user=user,
            action="company_profile_updated",
            content_object=profile,
            object_repr=str(profile),
            data={"changes": changes},
        )
    return profile


def switch_default_tax_category(new_default: TaxCategory, user) -> TaxCategory:
    """既定の税区分を切り替え専用の1トランザクションで変更する（§5.3）。"""
    if not new_default.is_active:
        raise ValidationError("無効な税区分は既定にできません。")
    if new_default.kind != TaxCategoryKind.TAXABLE:
        raise ValidationError("既定にできるのは課税の税区分だけです。")

    with transaction.atomic():
        old_defaults = list(
            TaxCategory.objects.select_for_update()
            .filter(is_default=True)
            .exclude(pk=new_default.pk)
        )
        old_ids = [str(tc.id) for tc in old_defaults]
        for old in old_defaults:
            old.is_default = False
            old.save(update_fields=["is_default"])

        locked_new = TaxCategory.objects.select_for_update().get(pk=new_default.pk)
        if not locked_new.is_active or locked_new.kind != TaxCategoryKind.TAXABLE:
            raise ValidationError("有効な課税の税区分を指定してください。")
        locked_new.is_default = True
        locked_new.save(update_fields=["is_default"])

        ActionLog.record(
            user=user,
            action="tax_category_updated",
            content_object=locked_new,
            object_repr=locked_new.name,
            data={
                "operation": "switch_default",
                "old_default_ids": old_ids,
                "new_default_id": str(locked_new.id),
            },
        )
    return locked_new


def _snapshot_item(item) -> dict:
    return {
        "name": item.name,
        "maker_name": item.maker_name,
        "model_number": item.model_number,
        "category_id": str(item.category_id) if item.category_id else None,
        "unit": item.unit,
        "currency": item.currency,
        "standard_unit_price": str(item.standard_unit_price) if item.standard_unit_price is not None else None,
        "standard_cost_unit_price": str(item.standard_cost_unit_price) if item.standard_cost_unit_price is not None else None,
        "default_tax_category_id": str(item.default_tax_category_id) if item.default_tax_category_id else None,
        "sort_order": item.sort_order,
        "is_active": item.is_active,
        "memo": item.memo,
    }


def save_item(item, user) -> object:
    """品目を検証・保存し、変更前後の値（標準仕入れ単価含む）を操作ログに記録する（§15.1）。"""
    with transaction.atomic():
        before = None
        if item.pk:
            from quotations.models import Item

            orig = Item.objects.filter(pk=item.pk).first()
            if orig is not None:
                before = _snapshot_item(orig)
        if not item.created_by_id:
            item.created_by = user
        item.updated_by = user
        item.full_clean()
        item.save()
        after = _snapshot_item(item)

        ActionLog.record(
            user=user,
            action="item_updated",
            content_object=item,
            object_repr=str(item),
            data={"before": before, "after": after},
        )
    return item


def build_item_category_tree_rows(*, active_only: bool = False) -> list[dict]:
    """品目カテゴリーを階層順（親 → その子 → 次の親）で返す。"""
    from quotations.models import Item, ItemCategory

    qs = (
        ItemCategory.objects.select_related("parent")
        .annotate(
            has_items=Exists(Item.objects.filter(category_id=OuterRef("pk"))),
            has_any_children=Exists(ItemCategory.objects.filter(parent_id=OuterRef("pk"))),
        )
        .order_by("sort_order", "id")
    )
    if active_only:
        qs = qs.filter(is_active=True)
    all_cats = list(qs)
    top_cats = [c for c in all_cats if c.parent_id is None]
    children_map: dict = {}
    for c in all_cats:
        if c.parent_id is not None:
            children_map.setdefault(c.parent_id, []).append(c)

    rows: list[dict] = []
    top_len = len(top_cats)
    for t_idx, parent in enumerate(top_cats):
        children = children_map.get(parent.id, [])
        parent_has_children = bool(getattr(parent, "has_any_children", bool(children)))
        parent_has_items = bool(getattr(parent, "has_items", False))
        rows.append(
            {
                "category": parent,
                "is_child": False,
                "has_children": parent_has_children,
                "has_visible_children": bool(children),
                "can_delete": not parent_has_children and not parent_has_items,
                "parent_is_inactive": False,
                "display_name": parent.display_hierarchy_name,
                "can_move_up": t_idx > 0,
                "can_move_down": t_idx < top_len - 1,
            }
        )
        c_len = len(children)
        for c_idx, child in enumerate(children):
            child_has_children = bool(getattr(child, "has_any_children", False))
            child_has_items = bool(getattr(child, "has_items", False))
            rows.append(
                {
                    "category": child,
                    "is_child": True,
                    "has_children": child_has_children,
                    "has_visible_children": False,
                    "can_delete": not child_has_children and not child_has_items,
                    "parent_is_inactive": not parent.is_active,
                    "display_name": child.display_hierarchy_name,
                    "can_move_up": c_idx > 0,
                    "can_move_down": c_idx < c_len - 1,
                }
            )
    return rows


def delete_item_category(category_or_id, user) -> str:
    """未使用（品目 0 件かつ子 0 件）の品目カテゴリーを排他取得して物理削除し、操作ログに記録する。"""
    from quotations.models import Item, ItemCategory
    from quotations.permissions import is_document_admin

    if not user or not user.is_authenticated or not (
        user.has_perm("quotations.manage_item") or is_document_admin(user)
    ):
        raise PermissionDenied("品目カテゴリーを削除する権限がありません。")

    cat_id = getattr(category_or_id, "pk", category_or_id)
    with transaction.atomic():
        cat = ItemCategory.objects.select_for_update().filter(pk=cat_id).first()
        if cat is None:
            raise ValidationError("指定されたカテゴリが見つかりません。")
        if Item.objects.filter(category_id=cat.pk).exists():
            raise ValidationError("品目が登録されているカテゴリは削除できません。")
        if ItemCategory.objects.filter(parent_id=cat.pk).exists():
            raise ValidationError("子があるカテゴリは削除できません。")

        deleted_name = cat.name
        deleted_snapshot = {
            "id": str(cat.pk),
            "name": cat.name,
            "parent_id": str(cat.parent_id) if cat.parent_id else None,
            "sort_order": cat.sort_order,
            "is_active": cat.is_active,
        }
        ActionLog.record(
            user=user,
            action="item_category_deleted",
            content_object=cat,
            object_repr=deleted_name,
            data={"deleted": deleted_snapshot},
        )
        cat.delete()
    return deleted_name


def save_item_category(category, user) -> object:
    """品目カテゴリーを検証・保存し、親無効化時は子も無効化して操作ログに記録する（§15.1）。"""
    from quotations.models import ItemCategory

    with transaction.atomic():
        before = None
        is_new = category.pk is None
        parent_changed = False
        if category.pk:
            orig = ItemCategory.objects.select_for_update().filter(pk=category.pk).first()
            if orig is not None:
                before = {
                    "name": orig.name,
                    "parent_id": str(orig.parent_id) if orig.parent_id else None,
                    "sort_order": orig.sort_order,
                    "is_active": orig.is_active,
                }
                parent_changed = orig.parent_id != category.parent_id

        if is_new or parent_changed:
            max_sort = ItemCategory.objects.filter(
                parent_id=category.parent_id
            ).aggregate(m=Max("sort_order"))["m"]
            category.sort_order = 1 if max_sort is None else max_sort + 1

        category.full_clean()
        category.save()

        deactivated_children = []
        if not category.is_active and category.parent_id is None:
            active_children = list(
                ItemCategory.objects.select_for_update().filter(
                    parent_id=category.pk, is_active=True
                )
            )
            for child in active_children:
                child.is_active = False
                child.save(update_fields=["is_active"])
                deactivated_children.append(str(child.pk))
                ActionLog.record(
                    user=user,
                    action="item_category_updated",
                    content_object=child,
                    object_repr=child.name,
                    data={
                        "before": {"is_active": True},
                        "after": {"is_active": False},
                        "deactivated_by_parent_id": str(category.pk),
                    },
                )

        after = {
            "name": category.name,
            "parent_id": str(category.parent_id) if category.parent_id else None,
            "sort_order": category.sort_order,
            "is_active": category.is_active,
        }
        ActionLog.record(
            user=user,
            action="item_category_updated",
            content_object=category,
            object_repr=category.name,
            data={
                "before": before,
                "after": after,
                "deactivated_children": deactivated_children,
            },
        )
    return category


def reorder_item_categories(
    user, *, parent_id=None, ordered_ids: list, moved_category_id=None
) -> list:
    """同じ親カテゴリー配下（または階層変更を伴う移動先）の並び順を一括更新し操作ログに記録する。"""
    from quotations.models import ItemCategory
    from quotations.permissions import is_document_admin

    if not user or not user.is_authenticated or not (
        user.has_perm("quotations.manage_item") or is_document_admin(user)
    ):
        raise PermissionDenied("品目カテゴリーを並べ替える権限がありません。")

    norm_parent_id = parent_id or None
    with transaction.atomic():
        old_parent_id = None
        moved_str = str(moved_category_id) if moved_category_id else None
        if moved_str:
            moved_cat = (
                ItemCategory.objects.select_for_update().filter(pk=moved_str).first()
            )
            if moved_cat is None:
                raise ValidationError("指定されたカテゴリが見つかりません。")
            old_parent_id = moved_cat.parent_id
            if str(old_parent_id or "") != str(norm_parent_id or ""):
                new_parent = None
                if norm_parent_id is not None:
                    new_parent = (
                        ItemCategory.objects.select_for_update()
                        .filter(pk=norm_parent_id)
                        .first()
                    )
                    if new_parent is None:
                        raise ValidationError("指定された親カテゴリが見つかりません。")
                moved_cat.parent = new_parent
                moved_cat.full_clean()
                moved_cat.save(update_fields=["parent"])

                old_siblings = list(
                    ItemCategory.objects.select_for_update()
                    .filter(parent_id=old_parent_id)
                    .order_by("sort_order", "id")
                )
                for idx, old_row in enumerate(old_siblings, start=1):
                    if old_row.sort_order != idx:
                        old_row.sort_order = idx
                        old_row.save(update_fields=["sort_order"])

        siblings = list(
            ItemCategory.objects.select_for_update()
            .filter(parent_id=norm_parent_id)
            .order_by("sort_order", "id")
        )
        sibling_map = {str(s.pk): s for s in siblings}
        ordered_strs = [str(x) for x in ordered_ids]
        active_ids = [str(s.pk) for s in siblings if s.is_active]
        inactive_siblings = [s for s in siblings if not s.is_active]

        if len(ordered_strs) == len(siblings) and set(ordered_strs) == set(sibling_map.keys()):
            final_rows = [sibling_map[cid] for cid in ordered_strs]
        elif (
            inactive_siblings
            and len(ordered_strs) == len(active_ids)
            and set(ordered_strs) == set(active_ids)
        ):
            # 無効カテゴリーを非表示にしている場合、有効行の順序を先頭に詰め、非表示の無効行は末尾に相対順を維持する
            final_rows = [sibling_map[cid] for cid in ordered_strs] + inactive_siblings
        else:
            raise ValidationError("同じ親のカテゴリをすべて指定してください。")

        updated_rows = []
        for idx, row in enumerate(final_rows, start=1):
            if row.sort_order != idx:
                row.sort_order = idx
                row.save(update_fields=["sort_order"])
            updated_rows.append(row)

        if updated_rows:
            log_data = {
                "parent_id": str(norm_parent_id) if norm_parent_id else None,
                "ordered_ids": ordered_strs,
            }
            if moved_str and str(old_parent_id or "") != str(norm_parent_id or ""):
                log_data["moved_category_id"] = moved_str
                log_data["old_parent_id"] = str(old_parent_id) if old_parent_id else None
            ActionLog.record(
                user=user,
                action="item_category_reordered",
                content_object=updated_rows[0],
                object_repr=updated_rows[0].name,
                data=log_data,
            )
    return updated_rows


def move_item_category(category_or_id, user, *, direction: str):
    """同じ親の中でカテゴリーを 1 つ上または下へ移動する。"""
    from quotations.models import ItemCategory
    from quotations.permissions import is_document_admin

    if not user or not user.is_authenticated or not (
        user.has_perm("quotations.manage_item") or is_document_admin(user)
    ):
        raise PermissionDenied("品目カテゴリーを並べ替える権限がありません。")

    cat_id = category_or_id.id if isinstance(category_or_id, ItemCategory) else category_or_id
    with transaction.atomic():
        target = ItemCategory.objects.select_for_update().get(pk=cat_id)
        siblings = list(
            ItemCategory.objects.select_for_update()
            .filter(parent_id=target.parent_id)
            .order_by("sort_order", "id")
        )
        idx = next((i for i, s in enumerate(siblings) if s.pk == target.pk), None)
        if idx is None:
            return target
        swap_idx = idx - 1 if direction == "up" else idx + 1
        if swap_idx < 0 or swap_idx >= len(siblings):
            return target
        siblings[idx], siblings[swap_idx] = siblings[swap_idx], siblings[idx]
        reorder_item_categories(
            user,
            parent_id=target.parent_id,
            ordered_ids=[s.pk for s in siblings],
        )
        target.refresh_from_db()
        return target


def _snapshot_bank_account(account: BankAccount) -> dict:
    return {
        "bank_name": account.bank_name,
        "branch_name": account.branch_name,
        "account_type": account.account_type,
        "account_number": account.account_number,
        "account_holder": account.account_holder,
        "is_default": account.is_default,
        "sort_order": account.sort_order,
        "is_active": account.is_active,
    }


def save_bank_account(account: BankAccount, user) -> BankAccount:
    """自社口座を検証・保存し、既定の排他制御（高々1件）と操作ログ記録を行う（§5.2 / §15.1）。"""
    if not account.is_active and account.is_default:
        raise ValidationError("無効な口座は既定にできません。先に有効化してください。")

    with transaction.atomic():
        before = None
        is_new = True
        if account.pk:
            orig = BankAccount.objects.select_for_update().filter(pk=account.pk).first()
            if orig is not None:
                before = _snapshot_bank_account(orig)
                is_new = False

        if is_new and account.sort_order == 0:
            max_sort = BankAccount.objects.aggregate(m=Max("sort_order"))["m"]
            account.sort_order = 1 if max_sort is None else max_sort + 1

        account.full_clean()
        account.save()
        after = _snapshot_bank_account(account)

        ActionLog.record(
            user=user,
            action="bank_account_updated",
            content_object=account,
            object_repr=str(account),
            data={"before": before, "after": after},
        )
    return account


def switch_default_bank_account(account_or_id, user) -> BankAccount:
    """自社口座の既定フラグを切り替える（有効な口座のみ・複数既定可、§5.2 / §15.1）。"""
    acc_id = account_or_id.id if isinstance(account_or_id, BankAccount) else account_or_id

    with transaction.atomic():
        locked = BankAccount.objects.select_for_update().get(pk=acc_id)
        if not locked.is_active:
            raise ValidationError("無効な口座は既定にできません。")

        locked.is_default = not locked.is_default
        locked.full_clean()
        locked.save(update_fields=["is_default"])

        ActionLog.record(
            user=user,
            action="bank_account_updated",
            content_object=locked,
            object_repr=str(locked),
            data={
                "operation": "toggle_default",
                "account_id": str(locked.id),
                "is_default": locked.is_default,
            },
        )
    return locked


def toggle_bank_account_active(account_or_id, user) -> BankAccount:
    """自社口座の有効／無効を切り替える（無効化時は既定フラグも外す、§5.2 / §15.1）。"""
    acc_id = account_or_id.id if isinstance(account_or_id, BankAccount) else account_or_id

    with transaction.atomic():
        locked = BankAccount.objects.select_for_update().get(pk=acc_id)
        before = _snapshot_bank_account(locked)
        locked.is_active = not locked.is_active
        if not locked.is_active:
            locked.is_default = False
        locked.full_clean()
        locked.save(update_fields=["is_active", "is_default"])
        after = _snapshot_bank_account(locked)

        ActionLog.record(
            user=user,
            action="bank_account_updated",
            content_object=locked,
            object_repr=str(locked),
            data={
                "operation": "toggle_active",
                "before": before,
                "after": after,
            },
        )
    return locked


def reorder_bank_accounts(user, *, ordered_ids: list) -> list[BankAccount]:
    """自社口座の並び順を一括更新し操作ログに記録する。"""
    from quotations.permissions import is_document_admin

    if not user or not user.is_authenticated or not (
        user.has_perm("quotations.manage_company_profile") or is_document_admin(user)
    ):
        raise PermissionDenied("自社口座を並べ替える権限がありません。")

    with transaction.atomic():
        all_accounts = list(
            BankAccount.objects.select_for_update().order_by("sort_order", "id")
        )
        acc_map = {str(a.pk): a for a in all_accounts}
        ordered_strs = [str(x) for x in ordered_ids]
        if len(ordered_strs) != len(set(ordered_strs)) or any(
            cid not in acc_map for cid in ordered_strs
        ):
            raise ValidationError("並び替える口座の指定が不正です。")

        new_order = [acc_map[cid] for cid in ordered_strs] + [
            a for a in all_accounts if str(a.pk) not in set(ordered_strs)
        ]
        for idx, acc in enumerate(new_order, start=1):
            if acc.sort_order != idx:
                acc.sort_order = idx
                acc.save(update_fields=["sort_order"])

        if new_order:
            ActionLog.record(
                user=user,
                action="bank_account_reordered",
                content_object=new_order[0],
                object_repr=str(new_order[0]),
                data={"ordered_ids": [str(a.pk) for a in new_order]},
            )
    return new_order


def serialize_item_master_detail(
    item,
    *,
    show_cost: bool,
    can_manage: bool = False,
) -> dict:
    """品目マスタ詳細モーダル用の辞書を組み立てる（原価・社内メモは権限時のみ）。"""
    payload = {
        "id": str(item.pk),
        "name": item.name,
        "maker_name": item.maker_name or "-",
        "model_number": item.model_number or "-",
        "category_name": item.category.name if item.category else "-",
        "unit": item.unit or "-",
        "currency": item.currency,
        "currency_display": item.currency_display,
        "standard_unit_price_display": (
            format_currency_amount(item.standard_unit_price, item.currency)
            if item.standard_unit_price is not None
            else "-"
        ),
        "default_tax_category_name": (
            item.default_tax_category.name if item.default_tax_category else "-"
        ),
        "sort_order": item.sort_order,
        "is_active": bool(item.is_active),
        "is_active_display": "有効" if item.is_active else "無効",
        "can_view_cost": bool(show_cost),
        "can_manage_item": bool(can_manage),
        "edit_url": (
            reverse("quotations:item_edit", kwargs={"pk": item.pk})
            if can_manage
            else ""
        ),
    }
    if show_cost:
        payload["standard_cost_unit_price_display"] = (
            format_currency_amount(item.standard_cost_unit_price, item.currency)
            if item.standard_cost_unit_price is not None
            else "-"
        )
        payload["memo"] = item.memo or "-"
    return payload
