"""マスタ系（自社設定・自社口座・税区分・品目カテゴリー・品目）のサービス関数。"""

from django.core.exceptions import ValidationError
from django.db import transaction

from actionlogs.models import ActionLog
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
