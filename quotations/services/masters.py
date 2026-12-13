"""マスタ系（自社設定・自社口座・税区分・品目カテゴリー・品目）のサービス関数。"""

from django.core.exceptions import ValidationError
from django.db import transaction

from actionlogs.models import ActionLog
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


def save_item_category(category, user) -> object:
    """品目カテゴリーを検証・保存し、操作ログに記録する（§15.1）。"""
    with transaction.atomic():
        before = None
        if category.pk:
            from quotations.models import ItemCategory

            orig = ItemCategory.objects.filter(pk=category.pk).first()
            if orig is not None:
                before = {
                    "name": orig.name,
                    "sort_order": orig.sort_order,
                    "is_active": orig.is_active,
                }
        category.full_clean()
        category.save()
        after = {
            "name": category.name,
            "sort_order": category.sort_order,
            "is_active": category.is_active,
        }
        ActionLog.record(
            user=user,
            action="item_category_updated",
            content_object=category,
            object_repr=category.name,
            data={"before": before, "after": after},
        )
    return category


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
        if account.pk:
            orig = BankAccount.objects.select_for_update().filter(pk=account.pk).first()
            if orig is not None:
                before = _snapshot_bank_account(orig)

        if account.is_default and account.is_active:
            qs = BankAccount.objects.select_for_update().filter(is_default=True)
            if account.pk:
                qs = qs.exclude(pk=account.pk)
            for old in qs:
                old.is_default = False
                old.save(update_fields=["is_default"])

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
    """既定の自社口座を切り替える（有効な口座のみ・常に高々1件、§5.2 / §15.1）。"""
    acc_id = account_or_id.id if isinstance(account_or_id, BankAccount) else account_or_id

    with transaction.atomic():
        locked = BankAccount.objects.select_for_update().get(pk=acc_id)
        if not locked.is_active:
            raise ValidationError("無効な口座は既定にできません。")

        old_defaults = list(
            BankAccount.objects.select_for_update()
            .filter(is_default=True)
            .exclude(pk=locked.pk)
        )
        old_ids = [str(ba.id) for ba in old_defaults]
        for old in old_defaults:
            old.is_default = False
            old.save(update_fields=["is_default"])

        locked.is_default = True
        locked.full_clean()
        locked.save(update_fields=["is_default"])

        ActionLog.record(
            user=user,
            action="bank_account_updated",
            content_object=locked,
            object_repr=str(locked),
            data={
                "operation": "switch_default",
                "old_default_ids": old_ids,
                "new_default_id": str(locked.id),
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
