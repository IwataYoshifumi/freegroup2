"""請求書の作成・ヘッダ更新・状態遷移・訂正再発行のサービス（仕様書 §10 / §14 / §15）。"""

from datetime import date, timedelta
from decimal import Decimal
import logging

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.utils import timezone

from actionlogs.models import ActionLog
from attachments.models import Attachment
from common.archive import ARCHIVED_OPERATION_ERROR
from companies.models import Company
from deals.permissions import can_edit_deal
from persons.models import Person
from quotations.currencies import get_enabled_currency_codes
from quotations.models import (
    BankAccount,
    CompanyProfile,
    DocumentItemType,
    DocumentType,
    Invoice,
    InvoiceItem,
    InvoiceStatus,
    Quotation,
    QuotationStatus,
    TaxCategory,
    TaxCategoryKind,
)
from quotations.permissions import (
    can_edit_invoice,
    can_finalize_invoice,
    can_view_quotation,
    validate_editable_quotation_list,
    validate_operator_editable_quotation_list,
)
from quotations.services.calculation import calc_item_amount, calculate_document_totals
from quotations.services.numbering import issue_document_number
from quotations.services.quotation_status import (
    _validate_selected_company_and_person,
    save_finalized_document_pdf_attachment,
    snapshot_document_recipient,
    validate_document_items_for_finalize,
)

logger = logging.getLogger(__name__)
_UNSET = object()

INVOICE_COPY_MODE_ALL = "all"
INVOICE_COPY_MODE_SUMMARIZE_HEADINGS = "summarize_headings"


MAX_INVOICE_BANK_ACCOUNTS = 5


def end_of_next_month(base_date: date) -> date:
    """基準日（請求日）の翌月末日を返す。"""
    next_month_first = (base_date.replace(day=1) + timedelta(days=32)).replace(day=1)
    month_after_first = (next_month_first + timedelta(days=32)).replace(day=1)
    return month_after_first - timedelta(days=1)


def _resolve_default_bank_accounts() -> list[BankAccount]:
    """有効な既定口座を並び順で最大5件まで返す。"""
    return list(
        BankAccount.objects.filter(is_active=True, is_default=True)
        .order_by("sort_order", "id")[:MAX_INVOICE_BANK_ACCOUNTS]
    )


def _normalize_and_validate_bank_accounts(
    bank_accounts,
    *,
    prev_account_ids: set | None = None,
    allow_inactive_unchanged: bool = False,
) -> list[BankAccount]:
    if bank_accounts is None:
        return []
    seen: set = set()
    result: list[BankAccount] = []
    for acc in bank_accounts:
        if acc is None or acc.id in seen:
            continue
        seen.add(acc.id)
        if not acc.is_active:
            unchanged = allow_inactive_unchanged and prev_account_ids and acc.id in prev_account_ids
            if not unchanged:
                raise ValidationError("無効な振込先口座は選択できません。")
        result.append(acc)
    if len(result) > MAX_INVOICE_BANK_ACCOUNTS:
        raise ValidationError(f"振込先口座は最大{MAX_INVOICE_BANK_ACCOUNTS}件まで選択できます。")
    return result


def _copy_quotation_items_all(source: Quotation, target: Invoice) -> None:
    """見積項目を階層ごと請求項目へコピーする（原価・添付はコピーしない、§10.2）。"""
    source_items = list(
        source.items.select_related("tax_category", "item").order_by("sort_order", "id")
    )
    children_map: dict = {}
    for row in source_items:
        children_map.setdefault(row.parent_id, []).append(row)

    ordered: list = []

    def _walk(parent_id):
        for child in children_map.get(parent_id, []):
            ordered.append(child)
            _walk(child.id)

    _walk(None)

    id_map: dict = {}
    for row in ordered:
        new_parent = id_map.get(row.parent_id) if row.parent_id else None
        tax_cat = row.tax_category
        tax_rate = tax_cat.rate if tax_cat is not None else None
        amount = row.amount
        if (
            row.item_type == DocumentItemType.DETAIL
            and row.quantity is not None
            and row.unit_price is not None
        ):
            amount = calc_item_amount(
                row.quantity,
                row.unit_price,
                target.amount_rounding,
                target.currency,
            )

        cloned = InvoiceItem(
            invoice=target,
            parent=new_parent,
            sort_order=row.sort_order,
            item_type=row.item_type,
            name=row.name,
            quantity=row.quantity,
            unit=row.unit,
            unit_price=row.unit_price,
            amount=amount,
            tax_category=tax_cat,
            tax_rate=tax_rate,
            item=row.item if row.item_type == DocumentItemType.DETAIL else None,
            item_unit_price=(
                row.item_unit_price if row.item_type == DocumentItemType.DETAIL else None
            ),
            note=row.note,
        )
        cloned.full_clean()
        cloned.save()
        id_map[row.id] = cloned


def _copy_quotation_items_summarize_headings(
    source: Quotation, target: Invoice
) -> None:
    """最上位見出し単位でまとめた請求項目を作成する（§10.2）。

    - 配下の行の税率が1つならその税区分を引き継ぎ、混在する場合は税率ごとに行を分ける。
    - 配下の値引き行（負）も合計に含める。
    - 合計が負なら値引き行、0 なら単価 0 の明細行として作成する。
    - 最上位の見出し以外の行はそのままコピーする。
    - 見出しまとめで作った行は品目参照（item / item_unit_price）を持たない。
    """
    source_items = list(
        source.items.select_related("tax_category", "item").order_by("sort_order", "id")
    )
    children_map: dict = {}
    for row in source_items:
        children_map.setdefault(row.parent_id, []).append(row)

    def _collect_billable_descendants(heading_id) -> list:
        found = []
        for child in children_map.get(heading_id, []):
            if child.item_type in (DocumentItemType.DETAIL, DocumentItemType.DISCOUNT):
                found.append(child)
            elif child.item_type == DocumentItemType.HEADING:
                found.extend(_collect_billable_descendants(child.id))
        return found

    def _group_sort_key(item_kv):
        (kind, rate_dec), _ = item_kv
        if kind == TaxCategoryKind.TAXABLE:
            return (0, -(rate_dec or Decimal("0")))
        if kind == TaxCategoryKind.NON_TAXABLE:
            return (1, Decimal("0"))
        return (2, Decimal("0"))

    sort_no = 1
    for top_row in children_map.get(None, []):
        if top_row.item_type != DocumentItemType.HEADING:
            tax_cat = top_row.tax_category
            tax_rate = tax_cat.rate if tax_cat is not None else None
            amount = top_row.amount
            if (
                top_row.item_type == DocumentItemType.DETAIL
                and top_row.quantity is not None
                and top_row.unit_price is not None
            ):
                amount = calc_item_amount(
                    top_row.quantity,
                    top_row.unit_price,
                    target.amount_rounding,
                    target.currency,
                )
            cloned = InvoiceItem(
                invoice=target,
                parent=None,
                sort_order=sort_no,
                item_type=top_row.item_type,
                name=top_row.name,
                quantity=top_row.quantity,
                unit=top_row.unit,
                unit_price=top_row.unit_price,
                amount=amount,
                tax_category=tax_cat,
                tax_rate=tax_rate,
                item=top_row.item if top_row.item_type == DocumentItemType.DETAIL else None,
                item_unit_price=(
                    top_row.item_unit_price
                    if top_row.item_type == DocumentItemType.DETAIL
                    else None
                ),
                note=top_row.note,
            )
            cloned.full_clean()
            cloned.save()
            sort_no += 1
            continue

        descendants = _collect_billable_descendants(top_row.id)
        if not descendants:
            default_tax = (
                TaxCategory.objects.filter(is_default=True, is_active=True).first()
                or TaxCategory.objects.filter(is_active=True)
                .order_by("sort_order", "id")
                .first()
            )
            if default_tax is None:
                raise ValidationError("有効な税区分が存在しません。")
            row = InvoiceItem(
                invoice=target,
                parent=None,
                sort_order=sort_no,
                item_type=DocumentItemType.DETAIL,
                name=top_row.name[:255],
                quantity=Decimal("1"),
                unit="式",
                unit_price=Decimal("0"),
                amount=Decimal("0"),
                tax_category=default_tax,
                tax_rate=default_tax.rate,
                item=None,
                item_unit_price=None,
                note=top_row.note,
            )
            row.full_clean()
            row.save()
            sort_no += 1
            continue

        groups: dict[tuple[str, Decimal | None], dict] = {}
        for d in descendants:
            tax_cat = d.tax_category
            if tax_cat is None:
                raise ValidationError(
                    f"見積明細「{d.name}」に税区分が設定されていないためまとめられません。"
                )
            if d.item_type == DocumentItemType.DETAIL:
                line_amt = calc_item_amount(
                    d.quantity,
                    d.unit_price,
                    target.amount_rounding,
                    target.currency,
                )
            else:
                line_amt = Decimal(d.amount)

            if tax_cat.kind == TaxCategoryKind.TAXABLE:
                rate_dec = Decimal(tax_cat.rate).quantize(Decimal("0.01"))
            else:
                rate_dec = None

            key = (tax_cat.kind, rate_dec)
            if key not in groups:
                groups[key] = {
                    "tax_category": tax_cat,
                    "sum": Decimal("0"),
                }
            groups[key]["sum"] += line_amt

        mixed_taxes = len(groups) > 1
        for _key, g in sorted(groups.items(), key=_group_sort_key):
            tax_cat = g["tax_category"]
            group_sum: Decimal = g["sum"]
            if mixed_taxes:
                row_name = f"{top_row.name}（{tax_cat.print_label}対象）"[:255]
            else:
                row_name = top_row.name[:255]

            if group_sum < Decimal("0"):
                row = InvoiceItem(
                    invoice=target,
                    parent=None,
                    sort_order=sort_no,
                    item_type=DocumentItemType.DISCOUNT,
                    name=row_name,
                    quantity=None,
                    unit="",
                    unit_price=None,
                    amount=group_sum,
                    tax_category=tax_cat,
                    tax_rate=tax_cat.rate,
                    item=None,
                    item_unit_price=None,
                    note=top_row.note,
                )
            else:
                row = InvoiceItem(
                    invoice=target,
                    parent=None,
                    sort_order=sort_no,
                    item_type=DocumentItemType.DETAIL,
                    name=row_name,
                    quantity=Decimal("1"),
                    unit="式",
                    unit_price=group_sum,
                    amount=group_sum,
                    tax_category=tax_cat,
                    tax_rate=tax_cat.rate,
                    item=None,
                    item_unit_price=None,
                    note=top_row.note,
                )
            row.full_clean()
            row.save()
            sort_no += 1


def _clone_invoice_items(source: Invoice, target: Invoice) -> None:
    """請求項目を階層ごと複製する（税率は税区分から写し直す、§10.3 訂正再発行用）。"""
    source_items = list(
        source.items.select_related("tax_category", "item").order_by("sort_order", "id")
    )
    children_map: dict = {}
    for row in source_items:
        children_map.setdefault(row.parent_id, []).append(row)

    ordered: list[InvoiceItem] = []

    def _walk(parent_id):
        for child in children_map.get(parent_id, []):
            ordered.append(child)
            _walk(child.id)

    _walk(None)

    id_map: dict = {}
    for row in ordered:
        new_parent = id_map.get(row.parent_id) if row.parent_id else None
        tax_cat = row.tax_category
        tax_rate = tax_cat.rate if tax_cat is not None else None
        amount = row.amount
        if (
            row.item_type == DocumentItemType.DETAIL
            and row.quantity is not None
            and row.unit_price is not None
        ):
            amount = calc_item_amount(
                row.quantity,
                row.unit_price,
                target.amount_rounding,
                target.currency,
            )

        cloned = InvoiceItem(
            invoice=target,
            parent=new_parent,
            sort_order=row.sort_order,
            item_type=row.item_type,
            name=row.name,
            quantity=row.quantity,
            unit=row.unit,
            unit_price=row.unit_price,
            amount=amount,
            tax_category=tax_cat,
            tax_rate=tax_rate,
            item=row.item if row.item_type == DocumentItemType.DETAIL else None,
            item_unit_price=(
                row.item_unit_price if row.item_type == DocumentItemType.DETAIL else None
            ),
            note=row.note,
        )
        cloned.full_clean()
        cloned.save()
        id_map[row.id] = cloned


def create_invoice(
    user,
    *,
    title: str,
    company: Company | None = None,
    person: Person | None = None,
    deal=None,
    quotation_list=None,
    owner=None,
    issued_on: date | None = None,
    transaction_on: date | None = None,
    due_on: date | None = None,
    bank_accounts: list[BankAccount] | tuple | object = _UNSET,
    currency: str | object = _UNSET,
    note: str | object = _UNSET,
    memo: str = "",
) -> Invoice:
    """空の請求書を下書きで新規作成する（§10.2 / §14-1 / §4.12.4）。"""
    if not user or not user.is_authenticated or not user.has_perm("quotations.add_invoice"):
        raise PermissionDenied("請求書を作成する権限がありません。")
    if deal is not None and not can_edit_deal(user, deal):
        raise PermissionDenied("指定された案件を編集する権限がありません。")
    if deal is not None and deal.is_archived:
        raise ValidationError(ARCHIVED_OPERATION_ERROR)
    eff_owner = owner or user
    eff_quotation_list = validate_operator_editable_quotation_list(
        user,
        quotation_list,
        owner_id=eff_owner.pk,
        required=(deal is None),
    )
    _validate_selected_company_and_person(company=company, person=person)

    eff_banks = (
        _resolve_default_bank_accounts()
        if bank_accounts is _UNSET
        else _normalize_and_validate_bank_accounts(bank_accounts)
    )

    profile = CompanyProfile.load()
    eff_issued_on = issued_on if issued_on is not None else timezone.localdate()
    eff_transaction_on = transaction_on if transaction_on is not None else eff_issued_on
    eff_due_on = due_on

    eff_currency = (
        profile.default_currency if currency is _UNSET else (currency or "").strip().upper()
    )
    if eff_currency not in get_enabled_currency_codes():
        raise ValidationError(f"使用が許可されていない通貨です: {eff_currency}")

    with transaction.atomic():
        number = issue_document_number(DocumentType.INVOICE, target_date=eff_issued_on)
        invoice = Invoice(
            deal=deal,
            quotation_list=eff_quotation_list,
            number=number,
            company=company,
            person=person,
            previous_person=None,
            recipient_name="",
            recipient_address="",
            recipient_title="",
            title=title,
            issued_on=eff_issued_on,
            transaction_on=eff_transaction_on,
            due_on=eff_due_on,
            currency=eff_currency,
            status=InvoiceStatus.DRAFT,
            amount_rounding=profile.amount_rounding,
            tax_rounding=profile.tax_rounding,
            note=profile.invoice_default_note if note is _UNSET else note,
            memo=memo,
            owner=owner or user,
            created_by=user,
            updated_by=user,
        )
        invoice.full_clean()
        invoice.save()
        if eff_banks:
            invoice.bank_accounts.set(eff_banks)

        ActionLog.record(
            user=user,
            action="invoice_created",
            content_object=invoice,
            object_repr=invoice.number,
            data={
                "number": invoice.number,
                "status": invoice.status,
            },
        )
        return invoice


def create_invoice_from_quotation(
    quotation_or_id,
    user,
    *,
    copy_mode: str = INVOICE_COPY_MODE_ALL,
    quotation_list=_UNSET,
    owner=None,
    title: str | object = _UNSET,
    issued_on: date | None = None,
    transaction_on: date | None = None,
    due_on: date | None = None,
    bank_accounts: list[BankAccount] | tuple | object = _UNSET,
    note: str | object = _UNSET,
    memo: str = "",
) -> Invoice:
    """受注済み見積書から請求書を下書きで作成する（同じ見積から2通目以降も作成可、§10.2 / §4.12.4）。"""
    if not user or not user.is_authenticated or not user.has_perm("quotations.add_invoice"):
        raise PermissionDenied("請求書を作成する権限がありません。")
    if copy_mode not in (
        INVOICE_COPY_MODE_ALL,
        INVOICE_COPY_MODE_SUMMARIZE_HEADINGS,
    ):
        raise ValidationError(f"不正な明細コピー方式です: {copy_mode!r}")

    q_id = quotation_or_id.id if isinstance(quotation_or_id, Quotation) else quotation_or_id

    with transaction.atomic():
        quotation = Quotation.objects.select_related(
            "deal", "quotation_list", "company", "person"
        ).get(pk=q_id)
        if not can_view_quotation(user, quotation):
            raise PermissionDenied("元の見積書を閲覧する権限がありません。")
        if quotation.is_archived:
            raise ValidationError(ARCHIVED_OPERATION_ERROR)
        elif quotation.deal is not None and quotation.deal.is_archived:
            raise ValidationError(ARCHIVED_OPERATION_ERROR)
        if quotation.status != QuotationStatus.WON:
            raise ValidationError("請求書を作成できるのは受注済みの見積書だけです。")

        eff_owner_id = (owner or user).pk
        if quotation.deal_id is not None:
            if quotation_list is _UNSET:
                if quotation.quotation_list_id is None:
                    if not can_edit_deal(user, quotation.deal):
                        raise PermissionDenied("元の見積書の案件を編集する権限がありません。")
                    eff_quotation_list = None
                else:
                    eff_quotation_list = validate_operator_editable_quotation_list(
                        user,
                        quotation.quotation_list,
                        owner_id=eff_owner_id,
                        required=True,
                    )
            else:
                eff_quotation_list = validate_operator_editable_quotation_list(
                    user,
                    quotation_list,
                    owner_id=eff_owner_id,
                    required=False,
                )
                if eff_quotation_list is None and not can_edit_deal(
                    user, quotation.deal
                ):
                    raise PermissionDenied("元の見積書の案件を編集する権限がありません。")
        else:
            candidate_ql = (
                quotation.quotation_list if quotation_list is _UNSET else quotation_list
            )
            eff_quotation_list = validate_operator_editable_quotation_list(
                user,
                candidate_ql,
                owner_id=eff_owner_id,
                required=True,
            )

        _validate_selected_company_and_person(
            company=quotation.company,
            person=quotation.person,
            prev_company_id=quotation.company_id,
            prev_person_id=quotation.person_id,
            allow_archived_unchanged=True,
        )

        eff_banks = (
            _resolve_default_bank_accounts()
            if bank_accounts is _UNSET
            else _normalize_and_validate_bank_accounts(bank_accounts)
        )

        profile = CompanyProfile.load()
        eff_issued_on = issued_on if issued_on is not None else timezone.localdate()
        eff_transaction_on = (
            transaction_on if transaction_on is not None else eff_issued_on
        )
        eff_due_on = due_on

        number = issue_document_number(DocumentType.INVOICE, target_date=eff_issued_on)
        invoice = Invoice(
            deal=quotation.deal,
            quotation_list=eff_quotation_list,
            number=number,
            company=quotation.company,
            person=quotation.person,
            previous_person=None,  # 元のパーソンは見積書から写さない（§10.2 / §12.4）
            recipient_name="",
            recipient_address="",
            recipient_title="",
            title=quotation.title if title is _UNSET else title,
            issued_on=eff_issued_on,
            transaction_on=eff_transaction_on,
            due_on=eff_due_on,
            currency=quotation.currency,
            status=InvoiceStatus.DRAFT,
            amount_rounding=profile.amount_rounding,
            tax_rounding=profile.tax_rounding,
            note=profile.invoice_default_note if note is _UNSET else note,
            memo=memo,
            owner=owner or user,
            created_by=user,
            updated_by=user,
        )
        invoice.full_clean()
        invoice.save()
        if eff_banks:
            invoice.bank_accounts.set(eff_banks)

        if copy_mode == INVOICE_COPY_MODE_SUMMARIZE_HEADINGS:
            _copy_quotation_items_summarize_headings(quotation, invoice)
        else:
            _copy_quotation_items_all(quotation, invoice)

        ActionLog.record(
            user=user,
            action="invoice_created",
            content_object=invoice,
            object_repr=invoice.number,
            data={
                "number": invoice.number,
                "status": invoice.status,
                "source_quotation_id": str(quotation.id),
                "copy_mode": copy_mode,
            },
        )
        return invoice


def update_invoice_header(
    invoice_or_id,
    user,
    *,
    company=_UNSET,
    person=_UNSET,
    title=_UNSET,
    issued_on=_UNSET,
    transaction_on=_UNSET,
    due_on=_UNSET,
    bank_accounts=_UNSET,
    note=_UNSET,
    memo=_UNSET,
) -> Invoice:
    """下書きの請求書ヘッダを更新する（確定後は不可、通常の編集のため操作ログなし。§10 / §14-37 / §15.1）。"""
    inv_id = invoice_or_id.id if isinstance(invoice_or_id, Invoice) else invoice_or_id

    with transaction.atomic():
        invoice = Invoice.objects.select_for_update(of=("self",)).get(pk=inv_id)
        if not can_edit_invoice(user, invoice):
            raise PermissionDenied("この請求書を編集する権限がありません。")
        if invoice.is_archived:
            raise ValidationError(ARCHIVED_OPERATION_ERROR)
        if invoice.status != InvoiceStatus.DRAFT:
            raise ValidationError("確定済みの請求書ヘッダは変更できません。")

        prev_company_id = invoice.company_id
        prev_person_id = invoice.person_id
        prev_bank_account_ids = set(
            invoice.bank_accounts.values_list("id", flat=True)
        )
        update_fields = ["updated_by", "updated_at"]

        if company is not _UNSET:
            invoice.company = company
            update_fields.append("company")
        if person is not _UNSET:
            if (person.id if person else None) != prev_person_id:
                # マージ以外で請求先担当者を変えた時は previous_person を空にする（§10.1 / §12.4）
                invoice.previous_person = None
                update_fields.append("previous_person")
            invoice.person = person
            update_fields.append("person")
        eff_banks = None
        if bank_accounts is not _UNSET:
            eff_banks = _normalize_and_validate_bank_accounts(
                bank_accounts,
                prev_account_ids=prev_bank_account_ids,
                allow_inactive_unchanged=True,
            )

        _validate_selected_company_and_person(
            company=invoice.company,
            person=invoice.person,
            prev_company_id=prev_company_id,
            prev_person_id=prev_person_id,
            allow_archived_unchanged=True,
        )

        for field_name, val in (
            ("title", title),
            ("issued_on", issued_on),
            ("transaction_on", transaction_on),
            ("due_on", due_on),
            ("note", note),
            ("memo", memo),
        ):
            if val is not _UNSET:
                setattr(invoice, field_name, val)
                update_fields.append(field_name)

        invoice.updated_by = user
        invoice.full_clean()
        invoice.save(update_fields=update_fields)
        if eff_banks is not None:
            invoice.bank_accounts.set(eff_banks)
        return invoice


def validate_invoice_for_finalize(invoice: Invoice):
    """請求書確定前の検証を行い、(items, totals) を返す。"""
    if invoice.status != InvoiceStatus.DRAFT:
        raise ValidationError("下書き状態の請求書のみ確定できます。")
    if (
        invoice.due_on is not None
        and invoice.issued_on is not None
        and invoice.due_on < invoice.issued_on
    ):
        raise ValidationError("支払期限は請求日以降の日付を指定してください。")

    if invoice.company_id is None and invoice.person_id is None:
        raise ValidationError("会社または請求先担当者のどちらかが必須です。")
    if invoice.company_id is not None and invoice.company.status == Company.Status.MERGED:
        raise ValidationError("統合済みの会社が付いているため確定できません。")
    if invoice.person_id is not None and invoice.person.status == Person.Status.MERGED:
        raise ValidationError("マージ済みの請求先担当者が付いているため確定できません。")

    if not BankAccount.objects.filter(is_active=True).exists():
        raise ValidationError("自社口座で口座を登録してください")

    selected_banks = list(invoice.bank_accounts.order_by("sort_order", "id"))
    if not selected_banks:
        default_banks = _resolve_default_bank_accounts()
        if not default_banks:
            raise ValidationError("振込先口座を選択してください。")
    else:
        for acc in selected_banks:
            if not acc.is_active:
                raise ValidationError(
                    "無効な振込先口座が設定されているため確定できません。有効な口座を選択してください。"
                )

    items = list(invoice.items.select_related("tax_category").all())
    validate_document_items_for_finalize(items)

    totals = calculate_document_totals(invoice)
    for entry in totals.tax_breakdown:
        if Decimal(entry["taxable_amount"]) < Decimal("0"):
            raise ValidationError(
                "税率ごとの対象額が負になるため確定できません（値引き額を確認してください）。"
            )
    return items, totals


def get_invoice_finalize_blocker(invoice: Invoice) -> str | None:
    """下書き請求書が確定できない理由を返す。確定可能なら None。"""
    try:
        validate_invoice_for_finalize(invoice)
    except ValidationError as exc:
        return " / ".join(exc.messages)
    return None


def finalize_invoice(invoice_or_id, user) -> Invoice:
    """請求書を確定し、宛先3項目・振込先口座・登録番号を文字で写し、合計を固定する（§10.3 / §14-12）。"""
    inv_id = invoice_or_id.id if isinstance(invoice_or_id, Invoice) else invoice_or_id

    with transaction.atomic():
        invoice = Invoice.objects.select_for_update(of=("self",)).get(pk=inv_id)
        if not can_finalize_invoice(user, invoice):
            raise PermissionDenied("この請求書を確定する権限がありません。")
        if invoice.is_archived:
            raise ValidationError(ARCHIVED_OPERATION_ERROR)
        _, totals = validate_invoice_for_finalize(invoice)

        recipient_name, recipient_address, recipient_title = snapshot_document_recipient(
            invoice
        )
        profile = CompanyProfile.load()

        selected_banks = list(invoice.bank_accounts.order_by("sort_order", "id"))
        if not selected_banks:
            selected_banks = _resolve_default_bank_accounts()
            invoice.bank_accounts.set(selected_banks)

        invoice.subtotal = totals.subtotal
        invoice.tax_amount = totals.tax_amount
        invoice.total = totals.total
        invoice.tax_breakdown = totals.tax_breakdown
        invoice.recipient_name = recipient_name
        invoice.recipient_address = recipient_address
        invoice.recipient_title = recipient_title
        invoice.bank_account_text = "\n".join(
            acc.format_transfer_text() for acc in selected_banks
        )
        invoice.registration_number = profile.registration_number or ""
        invoice.finalized_at = timezone.now()
        invoice.finalized_by = user
        invoice.status = InvoiceStatus.FINALIZED
        invoice.updated_by = user
        invoice.save(
            update_fields=[
                "subtotal",
                "tax_amount",
                "total",
                "tax_breakdown",
                "recipient_name",
                "recipient_address",
                "recipient_title",
                "bank_account_text",
                "registration_number",
                "finalized_at",
                "finalized_by",
                "status",
                "updated_by",
                "updated_at",
            ]
        )

        ActionLog.record(
            user=user,
            action="invoice_finalized",
            content_object=invoice,
            object_repr=invoice.number,
            data={
                "from_status": InvoiceStatus.DRAFT,
                "to_status": InvoiceStatus.FINALIZED,
                "total": str(invoice.total),
            },
        )

        # PDF 生成に失敗した場合は確定そのものを失敗（ロールバック）させる（§10.3 / §6.4 / §14-23）
        from quotations.services.pdf import (
            build_invoice_pdf_filename,
            generate_invoice_pdf_bytes,
        )

        filename = build_invoice_pdf_filename(invoice)
        try:
            pdf_bytes = generate_invoice_pdf_bytes(invoice, watermark=False)
        except ValidationError as exc:
            logger.exception(
                "請求書確定時のPDF生成で検証エラーが発生しました: invoice_id=%s exception_type=%s",
                invoice.pk,
                type(exc).__name__,
            )
            raise
        except Exception as exc:
            logger.exception(
                "請求書確定時のPDF生成に失敗しました: invoice_id=%s exception_type=%s",
                invoice.pk,
                type(exc).__name__,
            )
            raise ValidationError(
                "請求書PDFの生成に失敗したため、確定処理を実行できませんでした。時間をおいて再度お試しください。"
            ) from exc

        # ファイル保存は確定処理の最後に行い、失敗・巻き戻し時は実ファイルを削除する
        try:
            save_finalized_document_pdf_attachment(
                invoice=invoice,
                auto_generated_kind=Attachment.AutoGeneratedKind.INVOICE_FINALIZED,
                user=user,
                pdf_bytes=pdf_bytes,
                filename=filename,
                memo="確定時の請求書（自動保存）",
            )
        except ValidationError:
            raise
        except Exception as exc:
            raise ValidationError(
                "請求書PDFの保存に失敗したため、確定処理を実行できませんでした。"
            ) from exc

        return invoice


def unfinalize_invoice(invoice_or_id, user) -> Invoice:
    """確定を取り消して下書きに戻し、固定合計・宛先文字・振込先写しを消去する（発行済になる前だけ、§10.3）。"""
    inv_id = invoice_or_id.id if isinstance(invoice_or_id, Invoice) else invoice_or_id

    with transaction.atomic():
        invoice = Invoice.objects.select_for_update(of=("self",)).get(pk=inv_id)
        if not can_finalize_invoice(user, invoice):
            raise PermissionDenied("この請求書の確定を取り消す権限がありません。")
        if invoice.is_archived:
            raise ValidationError(ARCHIVED_OPERATION_ERROR)
        if invoice.status != InvoiceStatus.FINALIZED:
            raise ValidationError("発行前かつ確定状態の請求書のみ確定を取り消せます。")

        invoice.status = InvoiceStatus.DRAFT
        invoice.recipient_name = ""
        invoice.recipient_address = ""
        invoice.recipient_title = ""
        invoice.bank_account_text = ""
        invoice.registration_number = ""
        invoice.subtotal = None
        invoice.tax_amount = None
        invoice.total = None
        invoice.tax_breakdown = []
        invoice.finalized_at = None
        invoice.finalized_by = None
        invoice.updated_by = user
        invoice.save(
            update_fields=[
                "status",
                "recipient_name",
                "recipient_address",
                "recipient_title",
                "bank_account_text",
                "registration_number",
                "subtotal",
                "tax_amount",
                "total",
                "tax_breakdown",
                "finalized_at",
                "finalized_by",
                "updated_by",
                "updated_at",
            ]
        )

        ActionLog.record(
            user=user,
            action="invoice_unfinalized",
            content_object=invoice,
            object_repr=invoice.number,
            data={
                "from_status": InvoiceStatus.FINALIZED,
                "to_status": InvoiceStatus.DRAFT,
            },
        )
        return invoice


def mark_invoice_issued(invoice_or_id, user) -> Invoice:
    """確定済みの請求書を手動で「発行済」にする（メール送信なし・活動作成なし、§10.3）。"""
    inv_id = invoice_or_id.id if isinstance(invoice_or_id, Invoice) else invoice_or_id

    with transaction.atomic():
        invoice = Invoice.objects.select_for_update(of=("self",)).get(pk=inv_id)
        if not can_finalize_invoice(user, invoice):
            raise PermissionDenied("この請求書を発行済にする権限がありません。")
        if invoice.is_archived:
            raise ValidationError(ARCHIVED_OPERATION_ERROR)
        if invoice.status != InvoiceStatus.FINALIZED:
            raise ValidationError("確定状態の請求書のみ発行済にできます。")

        invoice.status = InvoiceStatus.ISSUED
        invoice.issued_at = timezone.now()
        invoice.updated_by = user
        invoice.save(update_fields=["status", "issued_at", "updated_by", "updated_at"])

        ActionLog.record(
            user=user,
            action="invoice_issued",
            content_object=invoice,
            object_repr=invoice.number,
            data={
                "from_status": InvoiceStatus.FINALIZED,
                "to_status": InvoiceStatus.ISSUED,
                "method": "manual",
            },
        )
        return invoice


def mark_invoice_paid(invoice_or_id, user, *, paid_on: date) -> Invoice:
    """発行済の請求書を入金済にする（入金日必須、§10.3）。"""
    if paid_on is None:
        raise ValidationError("入金日は必須です。")

    inv_id = invoice_or_id.id if isinstance(invoice_or_id, Invoice) else invoice_or_id

    with transaction.atomic():
        invoice = Invoice.objects.select_for_update(of=("self",)).get(pk=inv_id)
        if not can_finalize_invoice(user, invoice):
            raise PermissionDenied("この請求書を入金済にする権限がありません。")
        if invoice.is_archived:
            raise ValidationError(ARCHIVED_OPERATION_ERROR)
        if invoice.status != InvoiceStatus.ISSUED:
            raise ValidationError("発行済の請求書のみ入金済にできます。")

        invoice.status = InvoiceStatus.PAID
        invoice.paid_on = paid_on
        invoice.updated_by = user
        invoice.full_clean()
        invoice.save(update_fields=["status", "paid_on", "updated_by", "updated_at"])

        ActionLog.record(
            user=user,
            action="invoice_paid",
            content_object=invoice,
            object_repr=invoice.number,
            data={
                "from_status": InvoiceStatus.ISSUED,
                "to_status": InvoiceStatus.PAID,
                "paid_on": paid_on.isoformat(),
            },
        )
        return invoice


def cancel_invoice_payment(invoice_or_id, user) -> Invoice:
    """入金済の請求書の入金を取り消して発行済に戻す（誤操作訂正用、§10.3）。"""
    inv_id = invoice_or_id.id if isinstance(invoice_or_id, Invoice) else invoice_or_id

    with transaction.atomic():
        invoice = Invoice.objects.select_for_update(of=("self",)).get(pk=inv_id)
        if not can_finalize_invoice(user, invoice):
            raise PermissionDenied("この請求書の入金を取り消す権限がありません。")
        if invoice.is_archived:
            raise ValidationError(ARCHIVED_OPERATION_ERROR)
        if invoice.status != InvoiceStatus.PAID:
            raise ValidationError("入金済の請求書のみ入金を取り消せます。")

        prev_paid_on = invoice.paid_on.isoformat() if invoice.paid_on else None
        invoice.status = InvoiceStatus.ISSUED
        invoice.paid_on = None
        invoice.updated_by = user
        invoice.save(update_fields=["status", "paid_on", "updated_by", "updated_at"])

        ActionLog.record(
            user=user,
            action="invoice_payment_cancelled",
            content_object=invoice,
            object_repr=invoice.number,
            data={
                "from_status": InvoiceStatus.PAID,
                "to_status": InvoiceStatus.ISSUED,
                "previous_paid_on": prev_paid_on,
            },
        )
        return invoice


def cancel_invoice(invoice_or_id, user, *, cancel_reason: str = "") -> Invoice:
    """請求書を取り消す（発行済からの取消は取消理由必須、入金済は不可、§10.3）。"""
    inv_id = invoice_or_id.id if isinstance(invoice_or_id, Invoice) else invoice_or_id
    reason = (cancel_reason or "").strip()

    with transaction.atomic():
        invoice = Invoice.objects.select_for_update(of=("self",)).get(pk=inv_id)
        if not can_finalize_invoice(user, invoice):
            raise PermissionDenied("この請求書を取り消す権限がありません。")
        if invoice.is_archived:
            raise ValidationError(ARCHIVED_OPERATION_ERROR)
        if invoice.status == InvoiceStatus.PAID:
            raise ValidationError("入金済の請求書は取り消せません。先に入金を取り消してください。")
        if invoice.status not in (
            InvoiceStatus.DRAFT,
            InvoiceStatus.FINALIZED,
            InvoiceStatus.ISSUED,
        ):
            raise ValidationError("下書き・確定・発行済の請求書のみ取り消せます。")
        if invoice.status == InvoiceStatus.ISSUED and not reason:
            raise ValidationError("発行済の請求書を取り消す場合は取消理由が必須です。")

        old_status = invoice.status
        invoice.status = InvoiceStatus.CANCELLED
        invoice.cancel_reason = reason
        invoice.updated_by = user
        invoice.save(
            update_fields=["status", "cancel_reason", "updated_by", "updated_at"]
        )

        ActionLog.record(
            user=user,
            action="invoice_cancelled",
            content_object=invoice,
            object_repr=invoice.number,
            data={
                "from_status": old_status,
                "to_status": InvoiceStatus.CANCELLED,
                "cancel_reason": reason,
            },
        )
        return invoice


def reissue_invoice(
    source_or_id,
    user,
    *,
    cancel_reason: str = "訂正のため",
) -> Invoice:
    """発行済の請求書を取り消して訂正用の新しい下書き請求書を作成する（§10.3 / §12.4）。

    - 請求日は今日、取引日・端数処理は元の請求書から引き継ぐ。
    - 支払期限は元の支払期限が新しい請求日より前なら請求日の翌月末、それ以外は元の期限を引き継ぐ。
    - 宛先3項目（recipient_*）は空で作る。previous_person は写さない。
    - 会社・請求先担当者は archived でも引き継ぎ、merged だけ拒否する。
    """
    src_id = source_or_id.id if isinstance(source_or_id, Invoice) else source_or_id
    reason = (cancel_reason or "").strip()
    if not reason:
        raise ValidationError("取消理由は必須です。")

    with transaction.atomic():
        source = Invoice.objects.select_for_update(of=("self",)).get(pk=src_id)
        if not can_finalize_invoice(user, source):
            raise PermissionDenied("この請求書を訂正して再発行する権限がありません。")
        if source.is_archived:
            raise ValidationError(ARCHIVED_OPERATION_ERROR)
        if source.status != InvoiceStatus.ISSUED:
            raise ValidationError("発行済の請求書のみ訂正して再発行できます。")

        _validate_selected_company_and_person(
            company=source.company,
            person=source.person,
            prev_company_id=source.company_id,
            prev_person_id=source.person_id,
            allow_archived_unchanged=True,
        )

        today = timezone.localdate()
        new_number = issue_document_number(DocumentType.INVOICE, target_date=today)
        next_due_on = (
            end_of_next_month(today)
            if source.due_on is not None and source.due_on < today
            else source.due_on
        )

        source.status = InvoiceStatus.CANCELLED
        source.cancel_reason = reason
        source.updated_by = user
        source.save(
            update_fields=["status", "cancel_reason", "updated_by", "updated_at"]
        )

        new_invoice = Invoice(
            deal=source.deal,
            quotation_list=source.quotation_list,
            number=new_number,
            company=source.company,
            person=source.person,
            previous_person=None,  # 訂正再発行では previous_person を写さない（§10.3）
            recipient_name="",
            recipient_address="",
            recipient_title="",
            corrected_from=source,
            title=source.title,
            issued_on=today,
            transaction_on=source.transaction_on,
            due_on=next_due_on,
            currency=source.currency,
            status=InvoiceStatus.DRAFT,
            amount_rounding=source.amount_rounding,
            tax_rounding=source.tax_rounding,
            note=source.note,
            memo=source.memo,
            owner=user,
            created_by=user,
            updated_by=user,
        )
        new_invoice.full_clean()
        new_invoice.save()
        default_banks = _resolve_default_bank_accounts()
        if default_banks:
            new_invoice.bank_accounts.set(default_banks)

        _clone_invoice_items(source, new_invoice)

        ActionLog.record(
            user=user,
            action="invoice_cancelled",
            content_object=source,
            object_repr=source.number,
            data={
                "from_status": InvoiceStatus.ISSUED,
                "to_status": InvoiceStatus.CANCELLED,
                "cancel_reason": reason,
                "reissued_invoice_id": str(new_invoice.id),
            },
        )
        ActionLog.record(
            user=user,
            action="invoice_corrected",
            content_object=new_invoice,
            object_repr=new_invoice.number,
            data={
                "corrected_from_id": str(source.id),
                "corrected_from_number": source.number,
                "number": new_invoice.number,
            },
        )
        return new_invoice


def set_invoice_archived(
    invoice_or_id,
    user,
    *,
    archived: bool,
) -> Invoice:
    """請求書のアーカイブ状態を切り替える（状態・集計・請求判定には影響しない）。"""
    from quotations.permissions import can_edit_invoice

    inv_id = invoice_or_id.id if isinstance(invoice_or_id, Invoice) else invoice_or_id
    target = bool(archived)
    with transaction.atomic():
        invoice = Invoice.objects.select_for_update(of=("self",)).get(pk=inv_id)
        if not can_edit_invoice(user, invoice):
            raise PermissionDenied("この請求書をアーカイブする権限がありません。")
        if invoice.is_archived == target:
            return invoice
        invoice.is_archived = target
        invoice.updated_by = user
        invoice.save(update_fields=["is_archived", "updated_by", "updated_at"])
        ActionLog.record(
            user=user,
            action="invoice_archived" if target else "invoice_unarchived",
            content_object=invoice,
            object_repr=invoice.number,
            data={
                "is_archived": target,
                "status": invoice.status,
            },
        )
        return invoice
