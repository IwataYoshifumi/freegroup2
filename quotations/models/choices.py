"""quotations アプリ共通の選択肢定義（仕様書 付録A.8）。"""

from django.db import models


class RoundingMethod(models.TextChoices):
    """端数処理方式（付録A.8）。"""

    FLOOR = "floor", "切捨て"
    ROUND_HALF_UP = "round_half_up", "四捨五入"
    CEIL = "ceil", "切上げ"


class TaxCategoryKind(models.TextChoices):
    """税区分の種類（付録A.8）。"""

    TAXABLE = "taxable", "課税"
    NON_TAXABLE = "non_taxable", "非課税"
    EXEMPT = "exempt", "免税"


class BankAccountType(models.TextChoices):
    """口座種別（付録A.8）。"""

    ORDINARY = "ordinary", "普通"
    CHECKING = "checking", "当座"


class DocumentType(models.TextChoices):
    """採番管理用の帳票種別（付録A.8）。"""

    QUOTATION = "quotation", "見積"
    INVOICE = "invoice", "請求"


class DocumentItemType(models.TextChoices):
    """明細行の行種別（付録A.8）。"""

    HEADING = "heading", "見出し"
    DETAIL = "detail", "明細"
    DISCOUNT = "discount", "値引き"
    NOTE = "note", "メモ"


class QuotationStatus(models.TextChoices):
    """見積書の状態（付録A.8）。"""

    DRAFT = "draft", "下書き"
    FINALIZED = "finalized", "確定"
    SUBMITTED = "submitted", "提出済"
    WON = "won", "受注"
    LOST = "lost", "失注"
    REVISED = "revised", "改訂済"
    CANCELLED = "cancelled", "取消"


class InvoiceStatus(models.TextChoices):
    """請求書の状態（付録A.8）。"""

    DRAFT = "draft", "下書き"
    FINALIZED = "finalized", "確定"
    ISSUED = "issued", "発行済"
    PAID = "paid", "入金済"
    CANCELLED = "cancelled", "取消"


class OrderChannel(models.TextChoices):
    """発注受付経路（付録A.8）。"""

    WEB = "web", "Web"
    FAX = "fax", "FAX"
    EMAIL = "email", "メール"
    PHONE = "phone", "電話"
    OTHER = "other", "その他"
