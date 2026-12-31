"""請求書モデル（仕様書 §10.1 / 付録A.5）。"""

import uuid

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models

from quotations.currencies import CURRENCIES, format_currency_amount
from quotations.models.choices import InvoiceStatus, RoundingMethod
from quotations.models.quotation_list import (
    get_document_access_right_display,
    get_document_effective_access_list,
)


class Invoice(models.Model):
    """請求書（仕様書 §10）。"""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    deal = models.ForeignKey(
        "deals.Deal",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="invoices",
        verbose_name="案件",
    )
    quotation_list = models.ForeignKey(
        "quotations.QuotationList",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="invoices",
        verbose_name="見積リスト",
    )
    number = models.CharField("請求番号", max_length=30, unique=True)
    company = models.ForeignKey(
        "companies.Company",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="invoices",
        verbose_name="宛先会社",
    )
    person = models.ForeignKey(
        "persons.Person",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="invoices",
        verbose_name="請求先担当者",
    )
    previous_person = models.ForeignKey(
        "persons.Person",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
        verbose_name="元のパーソン",
    )
    recipient_name = models.CharField("宛先名", max_length=255, blank=True, default="")
    recipient_address = models.TextField("宛先住所", blank=True, default="")
    recipient_title = models.CharField("宛名", max_length=255, blank=True, default="")
    mail_sending_at = models.DateTimeField("送付中の印", null=True, blank=True)
    corrected_from = models.ForeignKey(
        "self",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="corrections",
        verbose_name="訂正元",
    )
    title = models.CharField("件名", max_length=255)
    issued_on = models.DateField("請求日")
    transaction_on = models.DateField("取引日")
    due_on = models.DateField("支払期限", null=True, blank=True)
    bank_accounts = models.ManyToManyField(
        "quotations.BankAccount",
        blank=True,
        related_name="invoices",
        verbose_name="振込先口座",
    )
    bank_account_text = models.TextField("振込先", blank=True, default="")
    registration_number = models.CharField(
        "登録番号", max_length=14, blank=True, default=""
    )
    currency = models.CharField("通貨", max_length=3, default="JPY")
    status = models.CharField(
        "状態",
        max_length=20,
        choices=InvoiceStatus.choices,
        default=InvoiceStatus.DRAFT,
    )
    is_archived = models.BooleanField("アーカイブ済み", default=False)
    paid_on = models.DateField("入金日", null=True, blank=True)
    cancel_reason = models.CharField("取消理由", max_length=255, blank=True, default="")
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
    subtotal = models.DecimalField(
        "税抜合計", max_digits=15, decimal_places=2, null=True, blank=True
    )
    tax_amount = models.DecimalField(
        "消費税額", max_digits=15, decimal_places=2, null=True, blank=True
    )
    total = models.DecimalField(
        "税込合計", max_digits=15, decimal_places=2, null=True, blank=True
    )
    tax_breakdown = models.JSONField("税率別内訳", default=list, blank=True)
    note = models.TextField("備考（社外向け）", blank=True, default="")
    memo = models.TextField("社内メモ", blank=True, default="")
    finalized_at = models.DateTimeField("確定日時", null=True, blank=True)
    finalized_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
        verbose_name="確定者",
    )
    issued_at = models.DateTimeField("発行日時", null=True, blank=True)
    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="owned_invoices",
        verbose_name="担当者",
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
        verbose_name="作成者",
    )
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
        verbose_name="更新者",
    )
    created_at = models.DateTimeField("作成日時", auto_now_add=True)
    updated_at = models.DateTimeField("更新日時", auto_now=True)

    class Meta:
        ordering = ["-issued_on", "-created_at"]
        verbose_name = "請求書"
        verbose_name_plural = "請求書"
        constraints = [
            models.CheckConstraint(
                condition=models.Q(company__isnull=False) | models.Q(person__isnull=False),
                name="invoice_require_company_or_person",
            ),
            models.CheckConstraint(
                condition=models.Q(deal__isnull=False) | models.Q(quotation_list__isnull=False),
                name="invoice_require_deal_or_quotation_list",
            ),
        ]
        permissions = [
            ("finalize_invoice", "請求書を確定できる"),
        ]

    @property
    def status_badge_style(self) -> str:
        """一覧・詳細用の視認性の高い状態バッジスタイルを返す。"""
        base = "font-size: 13px; font-weight: 700; padding: 3px 9px;"
        styles = {
            InvoiceStatus.DRAFT: "background: #e2e8f0; color: #1e293b;",
            InvoiceStatus.FINALIZED: "background: #dbeafe; color: #1e40af;",
            InvoiceStatus.ISSUED: "background: #dbeafe; color: #1e40af;",
            InvoiceStatus.PAID: "background: #dcfce7; color: #166534;",
            InvoiceStatus.CANCELLED: "background: #e2e8f0; color: #334155; text-decoration: line-through;",
        }
        return base + " " + styles.get(self.status, "background: #e2e8f0; color: #1e293b;")

    @property
    def display_number(self) -> str:
        """表示用の請求番号（見積との共通UI参照用）。"""
        return self.number

    @property
    def currency_display(self) -> str:
        """フォームと同じ通貨表示名（例: '日本円 (JPY)'）を返す。"""
        spec = CURRENCIES.get(self.currency)
        return spec.name if spec is not None else self.currency

    @property
    def display_status(self) -> str:
        """表示用ステータス名を返す。"""
        return self.get_status_display()

    @property
    def display_recipient(self) -> str:
        """一覧・検索用の宛先表示名を返す（確定後はスナップショット優先）。"""
        if self.status != InvoiceStatus.DRAFT and self.recipient_name:
            return self.recipient_name
        if self.company_id is not None:
            return self.company.organization
        if self.person_id is not None:
            return str(self.person)
        return ""

    @property
    def formatted_total(self) -> str:
        """下書きは '—'、確定以降は通貨整形済みの税込合計を返す。"""
        if self.status == InvoiceStatus.DRAFT or self.total is None:
            return "—"
        return format_currency_amount(self.total, self.currency)

    def calculate_totals(self):
        """共通の金額計算関数（§5.6）で合計・税率別内訳を計算して返す。"""
        from quotations.services.calculation import calculate_document_totals

        return calculate_document_totals(self)

    @property
    def effective_access_list(self):
        """この請求書の実効 AccessList を返す（§4.12.3）。"""
        return get_document_effective_access_list(self)

    @property
    def access_right_display(self) -> str:
        """詳細表示用のアクセス権表記（見積リスト名、または「案件に連動」）を返す。"""
        return get_document_access_right_display(self)

    def clean(self):
        super().clean()
        errors = {}
        if self.deal_id is None and self.quotation_list_id is None:
            errors["quotation_list"] = "案件がない場合は見積リストを指定してください。"
        if self.company_id is None and self.person_id is None:
            errors["company"] = "会社または請求先担当者のどちらかを指定してください。"
        currency = (self.currency or "").strip().upper()
        self.currency = currency
        if currency not in CURRENCIES:
            errors["currency"] = f"未対応の通貨コードです: {currency}"
        if self.due_on is not None and self.issued_on is not None and self.due_on < self.issued_on:
            errors["due_on"] = "支払期限は請求日以降の日付を指定してください。"
        if self.status == InvoiceStatus.PAID and self.paid_on is None:
            errors["paid_on"] = "入金済の請求書には入金日が必須です。"
        if errors:
            raise ValidationError(errors)

    def __str__(self):
        return f"{self.number} {self.title}".strip()
