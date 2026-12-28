"""自社設定モデル（シングルトン id=1、仕様書 §5.1 / 付録A.2）。"""

import re
import uuid
from pathlib import Path

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models

from quotations.currencies import CURRENCIES
from quotations.models.choices import RoundingMethod

REGISTRATION_NUMBER_RE = re.compile(r"^T\d{13}$")


def get_quotation_protected_storage():
    """既存の保護ストレージ定義を遅延読み込みで返す（attachments との循環参照を回避）。"""
    from attachments.models import get_protected_storage

    return get_protected_storage()


def company_logo_upload_to(instance, filename: str) -> str:
    ext = Path(filename).suffix.lower()
    return f"quotations/company_profile/logo_{uuid.uuid4()}{ext}"


def company_seal_upload_to(instance, filename: str) -> str:
    ext = Path(filename).suffix.lower()
    return f"quotations/company_profile/seal_{uuid.uuid4()}{ext}"


class CompanyProfile(models.Model):
    """自社設定（シングルトン、整数主キー id=1 固定。仕様書 §5.1）。"""

    id = models.IntegerField(primary_key=True, default=1)
    company_name = models.CharField("会社名", max_length=255, blank=True, default="")
    postal_code = models.CharField("郵便番号", max_length=20, blank=True, default="")
    address = models.CharField("住所", max_length=500, blank=True, default="")
    phone = models.CharField("電話番号", max_length=50, blank=True, default="")
    fax = models.CharField("FAX番号", max_length=50, blank=True, default="")
    email = models.EmailField("メールアドレス", max_length=255, blank=True, default="")
    website = models.CharField("ウェブサイト", max_length=500, blank=True, default="")
    logo = models.ImageField(
        "ロゴ画像",
        storage=get_quotation_protected_storage,
        upload_to=company_logo_upload_to,
        blank=True,
        default="",
    )
    seal_image = models.ImageField(
        "角印画像",
        storage=get_quotation_protected_storage,
        upload_to=company_seal_upload_to,
        blank=True,
        default="",
    )
    registration_number = models.CharField(
        "インボイス登録番号",
        max_length=14,
        blank=True,
        default="",
    )
    default_currency = models.CharField("既定通貨", max_length=3, default="JPY")
    amount_rounding = models.CharField(
        "金額の端数処理",
        max_length=20,
        choices=RoundingMethod.choices,
        default=RoundingMethod.FLOOR,
    )
    tax_rounding = models.CharField(
        "消費税の端数処理",
        max_length=20,
        choices=RoundingMethod.choices,
        default=RoundingMethod.FLOOR,
    )
    quotation_valid_days = models.PositiveIntegerField(
        "見積の有効日数",
        default=30,
        validators=[MinValueValidator(0), MaxValueValidator(3650)],
    )
    default_payment_terms = models.CharField(
        "既定の支払条件", max_length=255, blank=True, default=""
    )
    quotation_default_note = models.TextField("見積書の既定備考", blank=True, default="")
    invoice_default_note = models.TextField("請求書の既定備考", blank=True, default="")
    quotation_prefix = models.CharField("見積番号の接頭辞", max_length=10, default="Q")
    invoice_prefix = models.CharField("請求番号の接頭辞", max_length=10, default="INV")
    email_signature = models.TextField("送付メールの署名", blank=True, default="")
    updated_at = models.DateTimeField("更新日時", auto_now=True)
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
        verbose_name="更新者",
    )

    class Meta:
        ordering = ["id"]
        verbose_name = "自社設定"
        verbose_name_plural = "自社設定"
        constraints = [
            models.CheckConstraint(
                condition=models.Q(id=1),
                name="company_profile_singleton",
            ),
            models.CheckConstraint(
                condition=models.Q(
                    quotation_valid_days__gte=0, quotation_valid_days__lte=3650
                ),
                name="company_profile_valid_days_range",
            ),
        ]
        permissions = [
            ("manage_company_profile", "自社設定を管理できる"),
        ]

    def clean(self):
        super().clean()
        errors = {}
        reg = (self.registration_number or "").strip()
        if reg and not REGISTRATION_NUMBER_RE.match(reg):
            errors["registration_number"] = (
                "インボイス登録番号は「T」＋13桁の数字で入力してください。"
            )
        currency = (self.default_currency or "").strip().upper()
        if currency not in CURRENCIES:
            errors["default_currency"] = f"未対応の通貨コードです: {currency}"
        if not (self.quotation_prefix or "").strip():
            errors["quotation_prefix"] = "見積番号の接頭辞は空にできません。"
        if not (self.invoice_prefix or "").strip():
            errors["invoice_prefix"] = "請求番号の接頭辞は空にできません。"
        if errors:
            raise ValidationError(errors)

    def save(self, *args, **kwargs):
        self.id = 1
        super().save(*args, **kwargs)

    @classmethod
    def load(cls) -> "CompanyProfile":
        """シングルトン行（id=1）を取得する。未作成時は初期値で作って返す。"""
        obj, _ = cls.objects.get_or_create(pk=1)
        return obj

    def __str__(self):
        return self.company_name or "自社設定"
