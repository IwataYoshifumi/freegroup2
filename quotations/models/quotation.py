"""見積書モデル（仕様書 §6.1 / 付録A.4）。"""

import uuid

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models
from django.utils import timezone

from quotations.currencies import CURRENCIES, format_currency_amount
from quotations.models.choices import OrderChannel, QuotationStatus, RoundingMethod
from quotations.models.quotation_list import (
    get_document_access_right_display,
    get_document_effective_access_list,
)


class Quotation(models.Model):
    """見積書（仕様書 §6）。"""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    deal = models.ForeignKey(
        "deals.Deal",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="quotations",
        verbose_name="案件",
    )
    quotation_list = models.ForeignKey(
        "quotations.QuotationList",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="quotations",
        verbose_name="見積リスト",
    )
    number = models.CharField("見積番号", max_length=30)
    branch_no = models.PositiveIntegerField("枝番", default=1)
    revised_from = models.ForeignKey(
        "self",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="revisions",
        verbose_name="改訂元",
    )
    company = models.ForeignKey(
        "companies.Company",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="quotations",
        verbose_name="宛先会社",
    )
    person = models.ForeignKey(
        "persons.Person",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="quotations",
        verbose_name="相手先担当者",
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
    title = models.CharField("件名", max_length=255)
    issued_on = models.DateField("見積日")
    valid_until = models.DateField("有効期限", null=True, blank=True)
    delivery_term = models.CharField("納期", max_length=255, blank=True, default="")
    payment_terms = models.CharField("支払条件", max_length=255, blank=True, default="")
    currency = models.CharField("通貨", max_length=3, default="JPY")
    status = models.CharField(
        "状態",
        max_length=20,
        choices=QuotationStatus.choices,
        default=QuotationStatus.DRAFT,
    )
    is_archived = models.BooleanField("アーカイブ済み", default=False)
    closed_at = models.DateTimeField("受注・失注日時", null=True, blank=True)
    lost_reason = models.CharField("失注理由", max_length=255, blank=True, default="")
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
    submitted_at = models.DateTimeField("提出日時", null=True, blank=True)
    order_token = models.CharField(
        "発注確認トークン", max_length=64, null=True, blank=True
    )
    orderer_name = models.CharField("発注者氏名", max_length=255, blank=True, default="")
    orderer_organization = models.CharField(
        "発注者会社名・部署", max_length=255, blank=True, default=""
    )
    orderer_email = models.CharField(
        "発注者メール", max_length=255, blank=True, default=""
    )
    orderer_phone = models.CharField("発注者電話", max_length=50, blank=True, default="")
    customer_order_number = models.CharField(
        "先方注文番号", max_length=100, blank=True, default=""
    )
    orderer_comment = models.TextField("発注者コメント", blank=True, default="")
    order_channel = models.CharField(
        "発注受付経路",
        max_length=20,
        choices=OrderChannel.choices,
        blank=True,
        default="",
    )
    order_ip = models.GenericIPAddressField("発注元IPアドレス", null=True, blank=True)
    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="owned_quotations",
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
        verbose_name = "見積書"
        verbose_name_plural = "見積書"
        constraints = [
            models.UniqueConstraint(
                fields=["number", "branch_no"],
                name="unique_quotation_number_branch",
            ),
            models.UniqueConstraint(
                fields=["order_token"],
                condition=models.Q(order_token__isnull=False),
                name="unique_quotation_order_token",
            ),
            models.CheckConstraint(
                condition=models.Q(company__isnull=False) | models.Q(person__isnull=False),
                name="quotation_require_company_or_person",
            ),
            models.CheckConstraint(
                condition=models.Q(deal__isnull=False) | models.Q(quotation_list__isnull=False),
                name="quotation_require_deal_or_quotation_list",
            ),
        ]
        permissions = [
            ("finalize_quotation", "見積書を確定できる"),
        ]

    @property
    def status_badge_style(self) -> str:
        """一覧・詳細用の視認性の高い状態バッジスタイルを返す。"""
        base = "font-size: 13px; font-weight: 700; padding: 3px 9px;"
        styles = {
            QuotationStatus.DRAFT: "background: #e2e8f0; color: #1e293b;",
            QuotationStatus.FINALIZED: "background: #dbeafe; color: #1e40af;",
            QuotationStatus.SUBMITTED: "background: #cffafe; color: #155e75;",
            QuotationStatus.WON: "background: #dcfce7; color: #166534;",
            QuotationStatus.LOST: "background: #fef3c7; color: #78350f;",
            QuotationStatus.REVISED: "background: #e2e8f0; color: #334155;",
            QuotationStatus.CANCELLED: "background: #e2e8f0; color: #334155; text-decoration: line-through;",
        }
        return base + " " + styles.get(self.status, "background: #e2e8f0; color: #1e293b;")

    @property
    def display_number(self) -> str:
        """表示用の番号（枝番1なら Q-2026-0001、2以上なら Q-2026-0001-2）。"""
        if self.branch_no and self.branch_no >= 2:
            return f"{self.number}-{self.branch_no}"
        return self.number

    @property
    def is_expired(self) -> bool:
        """状態が確定・提出済で、有効期限が今日より前なら True。"""
        if self.status not in (QuotationStatus.FINALIZED, QuotationStatus.SUBMITTED):
            return False
        if self.valid_until is None:
            return False
        return self.valid_until < timezone.localdate()

    @property
    def can_be_ordered(self) -> bool:
        """状態が確定・提出済で、失効していないなら True。"""
        return (
            self.status in (QuotationStatus.FINALIZED, QuotationStatus.SUBMITTED)
            and not self.is_expired
        )

    @property
    def can_be_revised(self) -> bool:
        """アーカイブ済み・受注・改訂済・同一番号に受注版がある場合は改訂不可（§6.6）。"""
        if self.is_archived or self.status in (
            QuotationStatus.WON,
            QuotationStatus.REVISED,
        ):
            return False
        if self.number and Quotation.objects.filter(
            number=self.number,
            status=QuotationStatus.WON,
        ).exclude(pk=self.pk).exists():
            return False
        return True

    @property
    def currency_display(self) -> str:
        """フォームと同じ通貨表示名（例: '日本円 (JPY)'）を返す。"""
        spec = CURRENCIES.get(self.currency)
        return spec.name if spec is not None else self.currency

    @property
    def display_status(self) -> str:
        """失効状態を含めた表示用ステータス名を返す（§6.2）。"""
        label = self.get_status_display()
        if self.is_expired:
            return f"{label}（失効）"
        return label

    @property
    def display_recipient(self) -> str:
        """一覧・検索用の宛先表示名を返す（確定後はスナップショット優先）。"""
        if self.status != QuotationStatus.DRAFT and self.recipient_name:
            return self.recipient_name
        if self.company_id is not None:
            return self.company.organization
        if self.person_id is not None:
            return str(self.person)
        return ""

    @property
    def formatted_total(self) -> str:
        """下書きは '—'、確定以降は通貨整形済みの税込合計を返す（§6.7）。"""
        if self.status == QuotationStatus.DRAFT or self.total is None:
            return "—"
        return format_currency_amount(self.total, self.currency)

    def calculate_totals(self):
        """共通の金額計算関数（§5.6）で合計・税率別内訳を計算して返す。"""
        from quotations.services.calculation import calculate_document_totals

        return calculate_document_totals(self)

    def cost_summary(self):
        """原価集計（仕入れ金額合計・見積粗利額・粗利率・原価未入力件数）を返す。"""
        from quotations.services.calculation import calculate_quotation_cost_summary

        return calculate_quotation_cost_summary(self)

    @property
    def effective_access_list(self):
        """この見積書の実効 AccessList を返す（§4.12.3）。"""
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
            errors["company"] = "会社または相手先担当者のどちらかを指定してください。"
        currency = (self.currency or "").strip().upper()
        self.currency = currency
        if currency not in CURRENCIES:
            errors["currency"] = f"未対応の通貨コードです: {currency}"
        if self.issued_on and self.valid_until and self.valid_until < self.issued_on:
            errors["valid_until"] = "有効期限は見積日以降の日付を指定してください。"
        if self.status in (QuotationStatus.WON, QuotationStatus.LOST):
            if self.closed_at is None:
                errors["closed_at"] = "受注・失注時は受注・失注日時が必須です。"
            if self.status == QuotationStatus.LOST and not (self.lost_reason or "").strip():
                errors["lost_reason"] = "失注時は失注理由が必須です。"
        if self.closed_at is not None:
            now_min = timezone.now().replace(second=0, microsecond=0)
            closed_min = self.closed_at.replace(second=0, microsecond=0)
            if closed_min > now_min:
                errors["closed_at"] = "受注・失注日時に未来の日時は指定できません。"
        if errors:
            raise ValidationError(errors)

    def __str__(self):
        return f"{self.display_number} {self.title}".strip()
