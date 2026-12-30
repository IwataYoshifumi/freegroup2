"""見積書の作成・ヘッダ更新・状態遷移・改訂・コピーのサービス（仕様書 §6 / §14 / §15）。"""

from datetime import date, timedelta
from decimal import Decimal
import logging
import secrets

from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.files.base import ContentFile
from django.db import IntegrityError, transaction
from django.db.models import Max
from django.utils import timezone

from actionlogs.models import ActionLog
from attachments.models import Attachment
from common.archive import ARCHIVED_OPERATION_ERROR, ensure_not_archived
from companies.models import Company
from deals.permissions import can_edit_deal
from persons.models import Person
from quotations.currencies import get_enabled_currency_codes
from quotations.models import (
    CompanyProfile,
    DocumentItemType,
    DocumentType,
    Quotation,
    QuotationItem,
    QuotationStatus,
)
from quotations.permissions import (
    can_edit_quotation,
    can_finalize_quotation,
    can_view_quotation,
    validate_editable_quotation_list,
    validate_operator_editable_quotation_list,
)
from quotations.services.calculation import calculate_document_totals
from quotations.services.numbering import issue_document_number

logger = logging.getLogger(__name__)
_UNSET = object()


def lock_quotation_number_group(q_id) -> tuple[Quotation, list[Quotation]]:
    """同じ見積番号の版を枝番・ID昇順で排他取得し、(対象見積, 全版リスト) を返す。"""
    number = Quotation.objects.filter(pk=q_id).values_list("number", flat=True).first()
    if number is None:
        raise Quotation.DoesNotExist("Quotation matching query does not exist.")
    # PostgreSQL READ COMMITTED では行ロック待機中に別トランザクションがINSERT/COMMITした行が
    # 初回の SELECT ... FOR UPDATE 結果に含まれないため、取得PK集合が安定するまで再取得してロックする。
    prev_pks: list = []
    siblings: list[Quotation] = []
    while True:
        siblings = list(
            Quotation.objects.select_for_update(of=("self",))
            .filter(number=number)
            .order_by("branch_no", "id")
        )
        curr_pks = [q.pk for q in siblings]
        if not siblings or curr_pks == prev_pks:
            break
        prev_pks = curr_pks
    target = next((q for q in siblings if q.pk == q_id), None)
    if target is None:
        raise Quotation.DoesNotExist("Quotation matching query does not exist.")
    return target, siblings


def _default_restore_status(source: Quotation) -> str:
    if source.submitted_at is not None:
        return QuotationStatus.SUBMITTED
    if source.finalized_at is not None:
        return QuotationStatus.FINALIZED
    return QuotationStatus.DRAFT


def _collect_superseded_restore_candidates(
    quotation: Quotation, *, action_kind: str
) -> list[tuple[str, str]]:
    """取消・確定取消する版の操作ログから、その版が改訂済にした対象 (id, 元の状態) を返す。"""
    ct = ContentType.objects.get_for_model(Quotation)
    logs = list(
        ActionLog.objects.filter(
            content_type=ct,
            object_id=str(quotation.pk),
            action__in=("quotation_finalized", "quotation_revised"),
        ).order_by("-created_at", "-id")
    )
    finalized_log = next(
        (lg for lg in logs if lg.action == "quotation_finalized"), None
    )
    revised_log = next((lg for lg in logs if lg.action == "quotation_revised"), None)

    candidates: list[tuple[str, str]] = []
    seen_ids: set[str] = set()
    has_recorded_key = False

    def _add_entries(log_obj: ActionLog | None):
        nonlocal has_recorded_key
        if log_obj is None or not isinstance(log_obj.data, dict):
            return
        if "superseded_versions" not in log_obj.data:
            return
        has_recorded_key = True
        raw_list = log_obj.data.get("superseded_versions") or []
        if not isinstance(raw_list, list):
            return
        for entry in raw_list:
            if not isinstance(entry, dict):
                continue
            qid = str(entry.get("quotation_id") or "").strip()
            from_st = str(entry.get("from_status") or "").strip()
            if qid and from_st and qid not in seen_ids:
                seen_ids.add(qid)
                candidates.append((qid, from_st))

    if action_kind == "unfinalize":
        _add_entries(finalized_log)
    else:
        _add_entries(finalized_log)
        _add_entries(revised_log)

    if not has_recorded_key and quotation.revised_from_id:
        # 旧形式ログ（superseded_versions 未記録）互換フォールバック
        candidates.append((str(quotation.revised_from_id), ""))

    return candidates


def _restore_revised_from_if_no_active_revisions(
    quotation: Quotation,
    user,
    *,
    siblings: list[Quotation] | None = None,
    action_kind: str = "cancel",
) -> None:
    """改訂版が取消・確定取消され有効な版がなくなる場合、その版により改訂済になった版を元に戻す。"""
    candidates = _collect_superseded_restore_candidates(
        quotation, action_kind=action_kind
    )
    if not candidates:
        return

    all_siblings = (
        list(siblings)
        if siblings is not None
        else list(Quotation.objects.filter(number=quotation.number))
    )
    by_id_str = {str(s.pk): s for s in all_siblings}

    for target_id_str, recorded_from_status in candidates:
        source = by_id_str.get(target_id_str)
        if source is None:
            source = Quotation.objects.select_for_update(of=("self",)).get(
                pk=target_id_str
            )
        if source.status != QuotationStatus.REVISED:
            continue

        target_status = recorded_from_status or _default_restore_status(source)
        others = [s for s in all_siblings if s.pk != source.pk]
        if target_status == QuotationStatus.DRAFT:
            has_other_active = any(
                s.status not in (QuotationStatus.CANCELLED, QuotationStatus.REVISED)
                for s in others
            )
        else:
            has_other_active = any(
                s.pk != quotation.pk
                and s.status
                in (
                    QuotationStatus.FINALIZED,
                    QuotationStatus.SUBMITTED,
                    QuotationStatus.WON,
                )
                for s in others
            )
        if has_other_active:
            continue

        if source.is_archived:
            raise ValidationError(
                f"元の状態に戻す見積書（{source.display_number}）がアーカイブ済みのため操作できません。先にアーカイブを解除してください。"
            )

        source.status = target_status
        source.updated_by = user
        source.save(update_fields=["status", "updated_by", "updated_at"])
        ActionLog.record(
            user=user,
            action="quotation_revision_reverted",
            content_object=source,
            object_repr=source.display_number,
            data={
                "from_status": QuotationStatus.REVISED,
                "to_status": target_status,
                "triggered_by_quotation_id": str(quotation.id),
            },
        )


def _truncate_to_minute(dt):
    return dt.replace(second=0, microsecond=0)


def _resolve_valid_until(issued_on: date, profile: CompanyProfile) -> date | None:
    if profile.quotation_valid_days and profile.quotation_valid_days > 0:
        return issued_on + timedelta(days=profile.quotation_valid_days)
    return None


def _validate_selected_company_and_person(
    *,
    company: Company | None,
    person: Person | None,
    prev_company_id=None,
    prev_person_id=None,
    allow_archived_unchanged: bool = False,
) -> None:
    """宛先会社・相手先担当者の状態（active / archived / merged）を検証する（§6.1 / v0.6.18-19）。"""
    if company is None and person is None:
        raise ValidationError("会社または相手先担当者のどちらかを指定してください。")

    if company is not None:
        if company.status == Company.Status.MERGED:
            raise ValidationError("統合済みの会社は指定できません。統合先の会社を選択してください。")
        if company.status != Company.Status.ACTIVE:
            unchanged = allow_archived_unchanged and prev_company_id == company.id
            if not unchanged:
                raise ValidationError("有効（active）な会社を選択してください。")

    if person is not None:
        if person.status == Person.Status.MERGED:
            raise ValidationError(
                "マージ済みの相手先担当者は指定できません。統合先のパーソンを選択してください。"
            )
        if person.status != Person.Status.ACTIVE:
            unchanged = allow_archived_unchanged and prev_person_id == person.id
            if not unchanged:
                raise ValidationError("有効（通常）なパーソンを選択してください。")


def snapshot_document_recipient(document) -> tuple[str, str, str]:
    """確定時の宛先名・宛先住所・宛名を組み立てる（§5.8 / §14-33）。

    見積書・請求書（Step 6a 指定）共通:
      - 会社があれば会社名のみ（recipient_name=会社名, recipient_title="御中"）。
      - 会社がなく担当者だけなら担当者氏名（recipient_name=氏名, recipient_title="様"）。
    """
    if document.company_id is not None:
        comp = document.company
        return (comp.organization, comp.address or "", "御中")

    person = document.person
    contact = person.primary_contact or person.effective_contact
    address = ""
    if contact is not None:
        postal = (contact.postal_code or "").strip()
        addr = (contact.address or "").strip()
        if postal and addr:
            address = f"〒{postal} {addr}"
        elif postal:
            address = f"〒{postal}"
        else:
            address = addr
    return (person.display_name, address, "様")


_snapshot_quotation_recipient = snapshot_document_recipient


def validate_document_items_for_finalize(items: list) -> None:
    """確定時の明細行必須チェック・税区分有効性・税率一致を検証する（§5.6 / §14-27）。"""
    if not any(row.item_type == DocumentItemType.DETAIL for row in items):
        raise ValidationError("明細行が 1 行以上必要です。")

    for row in items:
        if row.item_type not in (DocumentItemType.DETAIL, DocumentItemType.DISCOUNT):
            continue
        tax_cat = row.tax_category
        if tax_cat is None:
            raise ValidationError("すべての明細行・値引き行に税区分を設定してください。")
        if not tax_cat.is_active:
            raise ValidationError(
                f"無効な税区分「{tax_cat.name}」を使った行があるため確定できません。税区分を選び直してください。"
            )
        if tax_cat.kind == "taxable":
            if row.tax_rate != tax_cat.rate:
                raise ValidationError(
                    f"明細行「{row.name}」の税率が税区分と一致しません。"
                )
        else:
            if row.tax_rate is not None:
                raise ValidationError(
                    f"明細行「{row.name}」の税率が税区分と一致しません。"
                )


def _clone_quotation_items(
    source: Quotation,
    target: Quotation,
    *,
    recompute_with_target_rounding: bool = False,
) -> None:
    """見積項目を階層ごと複製する（税率は税区分から写し直し、添付は複製しない、§6.6 / §6.7）。"""
    from quotations.services.calculation import calc_item_amount

    source_items = list(
        source.items.select_related("tax_category", "item").order_by("sort_order", "id")
    )
    children_map: dict = {}
    for row in source_items:
        children_map.setdefault(row.parent_id, []).append(row)

    ordered_items: list[QuotationItem] = []

    def _walk(parent_id):
        for child in children_map.get(parent_id, []):
            ordered_items.append(child)
            _walk(child.id)

    _walk(None)

    id_map: dict = {}
    for row in ordered_items:
        new_parent = id_map.get(row.parent_id) if row.parent_id else None
        tax_cat = row.tax_category
        tax_rate = tax_cat.rate if tax_cat is not None else None
        amount = row.amount
        if (
            recompute_with_target_rounding
            and row.item_type == DocumentItemType.DETAIL
            and row.quantity is not None
            and row.unit_price is not None
        ):
            amount = calc_item_amount(
                row.quantity,
                row.unit_price,
                target.amount_rounding,
                target.currency,
            )

        cloned_meta = {}
        if isinstance(row.overhead_meta, dict) and row.overhead_meta:
            cloned_meta = dict(row.overhead_meta)
            cloned_meta["parent_id"] = str(new_parent.id) if new_parent else ""

        cloned = QuotationItem(
            quotation=target,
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
            item=row.item,
            item_unit_price=row.item_unit_price,
            note=row.note,
            cost_unit_price=row.cost_unit_price,
            item_cost_unit_price=row.item_cost_unit_price,
            margin_rate=row.margin_rate,
            is_overhead=row.is_overhead,
            overhead_meta=cloned_meta,
        )
        cloned.save()
        id_map[row.id] = cloned


def create_quotation(
    user,
    *,
    title: str,
    company: Company | None = None,
    person: Person | None = None,
    deal=None,
    quotation_list=None,
    owner=None,
    issued_on: date | None = None,
    valid_until: date | None | object = _UNSET,
    delivery_term: str = "",
    payment_terms: str | object = _UNSET,
    currency: str | object = _UNSET,
    note: str | object = _UNSET,
    memo: str = "",
) -> Quotation:
    """見積書を下書きで新規作成し、番号採番と自社設定初期値反映を行う（§6.3 / §4.12.4）。"""
    if not user or not user.is_authenticated or not user.has_perm("quotations.add_quotation"):
        raise PermissionDenied("見積書を作成する権限がありません。")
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

    profile = CompanyProfile.load()
    eff_issued_on = issued_on if issued_on is not None else timezone.localdate()
    eff_valid_until = (
        _resolve_valid_until(eff_issued_on, profile)
        if valid_until is _UNSET
        else valid_until
    )
    eff_currency = (
        profile.default_currency if currency is _UNSET else (currency or "").strip().upper()
    )
    if eff_currency not in get_enabled_currency_codes():
        raise ValidationError(f"使用が許可されていない通貨です: {eff_currency}")

    with transaction.atomic():
        number = issue_document_number(DocumentType.QUOTATION, target_date=eff_issued_on)
        quotation = Quotation(
            deal=deal,
            quotation_list=eff_quotation_list,
            number=number,
            branch_no=1,
            company=company,
            person=person,
            title=title,
            issued_on=eff_issued_on,
            valid_until=eff_valid_until,
            delivery_term=delivery_term,
            payment_terms=(
                profile.default_payment_terms
                if payment_terms is _UNSET
                else payment_terms
            ),
            currency=eff_currency,
            status=QuotationStatus.DRAFT,
            amount_rounding=profile.amount_rounding,
            tax_rounding=profile.tax_rounding,
            note=profile.quotation_default_note if note is _UNSET else note,
            memo=memo,
            owner=owner or user,
            created_by=user,
            updated_by=user,
        )
        quotation.full_clean()
        quotation.save()

        ActionLog.record(
            user=user,
            action="quotation_created",
            content_object=quotation,
            object_repr=quotation.display_number,
            data={
                "number": quotation.number,
                "branch_no": quotation.branch_no,
                "status": quotation.status,
            },
        )
        return quotation


def update_quotation_header(
    quotation_or_id,
    user,
    *,
    company=_UNSET,
    person=_UNSET,
    title=_UNSET,
    issued_on=_UNSET,
    valid_until=_UNSET,
    delivery_term=_UNSET,
    payment_terms=_UNSET,
    note=_UNSET,
    memo=_UNSET,
) -> Quotation:
    """下書きの見積書ヘッダを更新する（確定後は不可、通常の編集のため操作ログなし。§6.4 / §14-37 / §15.1）。"""
    q_id = quotation_or_id.id if isinstance(quotation_or_id, Quotation) else quotation_or_id

    with transaction.atomic():
        quotation = Quotation.objects.select_for_update(of=("self",)).get(pk=q_id)
        if not can_edit_quotation(user, quotation):
            raise PermissionDenied("この見積書を編集する権限がありません。")
        if quotation.is_archived:
            raise ValidationError(ARCHIVED_OPERATION_ERROR)
        if quotation.status != QuotationStatus.DRAFT:
            raise ValidationError("確定済みの見積書ヘッダは変更できません。")

        prev_company_id = quotation.company_id
        prev_person_id = quotation.person_id
        update_fields = ["updated_by", "updated_at"]

        if company is not _UNSET:
            quotation.company = company
            update_fields.append("company")
        if person is not _UNSET:
            if (person.id if person else None) != prev_person_id:
                # マージ以外で相手先担当者を変えた時は previous_person を空にする（§12.4）
                quotation.previous_person = None
                update_fields.append("previous_person")
            quotation.person = person
            update_fields.append("person")

        _validate_selected_company_and_person(
            company=quotation.company,
            person=quotation.person,
            prev_company_id=prev_company_id,
            prev_person_id=prev_person_id,
            allow_archived_unchanged=True,
        )

        for field_name, val in (
            ("title", title),
            ("issued_on", issued_on),
            ("valid_until", valid_until),
            ("delivery_term", delivery_term),
            ("payment_terms", payment_terms),
            ("note", note),
            ("memo", memo),
        ):
            if val is not _UNSET:
                setattr(quotation, field_name, val)
                update_fields.append(field_name)

        quotation.updated_by = user
        quotation.full_clean()
        quotation.save(update_fields=update_fields)
        return quotation


def _cleanup_orphaned_pdf_file(storage, file_name: str, *, quotation_id=None, doc_id=None) -> None:
    """トランザクション巻き戻し時に、先行保存した PDF 実ファイルを削除する（§6.4 / §14-23）。"""
    if not file_name or storage is None:
        return
    try:
        if storage.exists(file_name):
            storage.delete(file_name)
    except Exception as cleanup_exc:
        logger.exception(
            "巻き戻し後の孤立PDFファイルの削除に失敗しました: doc_id=%s path=%s exception_type=%s",
            doc_id if doc_id is not None else quotation_id,
            file_name,
            type(cleanup_exc).__name__,
        )


def save_finalized_document_pdf_attachment(
    *,
    quotation=None,
    invoice=None,
    auto_generated_kind: str,
    user,
    pdf_bytes: bytes,
    filename: str,
    memo: str,
) -> Attachment:
    """確定済み帳票 PDF を自動保存種別付きで添付ファイルとして保存する（§6.4 / §10.3 / §12.2）。"""
    doc = quotation if quotation is not None else invoice
    att = Attachment(
        quotation=quotation,
        invoice=invoice,
        auto_generated_kind=auto_generated_kind,
        uploaded_by=user,
        memo=memo,
        original_filename=filename,
    )
    saved_storage = None
    saved_name = ""
    try:
        att.file.save(filename, ContentFile(pdf_bytes), save=False)
        saved_storage = att.file.storage
        saved_name = att.file.name
        att.full_clean()
        att.save()
        return att
    except Exception as exc:
        logger.exception(
            "確定済み帳票PDFの添付保存に失敗しました: doc_id=%s exception_type=%s",
            doc.pk if doc is not None else None,
            type(exc).__name__,
        )
        if saved_name and saved_storage is not None:
            _cleanup_orphaned_pdf_file(
                saved_storage,
                saved_name,
                doc_id=doc.pk if doc is not None else None,
            )
        raise


def _save_finalized_quotation_pdf_attachment(
    quotation: Quotation,
    user,
    pdf_bytes: bytes,
    filename: str,
) -> Attachment:
    """確定済み見積書 PDF を自動保存種別付きで添付ファイルとして保存する（§6.4 / §12.2）。"""
    return save_finalized_document_pdf_attachment(
        quotation=quotation,
        auto_generated_kind=Attachment.AutoGeneratedKind.QUOTATION_FINALIZED,
        user=user,
        pdf_bytes=pdf_bytes,
        filename=filename,
        memo="確定時の見積書（自動保存）",
    )


def validate_quotation_for_finalize(
    quotation: Quotation,
    *,
    revised_from: Quotation | None = None,
    siblings: list[Quotation] | None = None,
):
    """見積書確定前の検証を行い、(items, totals) を返す。"""
    if quotation.status != QuotationStatus.DRAFT:
        raise ValidationError("下書き状態の見積書のみ確定できます。")

    if revised_from is not None:
        if revised_from.is_archived:
            raise ValidationError(ARCHIVED_OPERATION_ERROR)

    if siblings is None:
        siblings = list(
            Quotation.objects.filter(number=quotation.number).exclude(pk=quotation.pk)
        )
    else:
        siblings = [s for s in siblings if s.pk != quotation.pk]

    if any(s.status == QuotationStatus.WON for s in siblings):
        raise ValidationError("同じ見積番号に受注済みの版があるため確定できません。")

    if any(
        s.is_archived
        and s.status
        in (
            QuotationStatus.DRAFT,
            QuotationStatus.FINALIZED,
            QuotationStatus.SUBMITTED,
        )
        for s in siblings
    ):
        raise ValidationError(ARCHIVED_OPERATION_ERROR)

    if quotation.company_id is None and quotation.person_id is None:
        raise ValidationError("会社または相手先担当者のどちらかが必須です。")
    if quotation.company_id is not None and quotation.company.status == Company.Status.MERGED:
        raise ValidationError("統合済みの会社が付いているため確定できません。")
    if quotation.person_id is not None and quotation.person.status == Person.Status.MERGED:
        raise ValidationError("マージ済みの相手先担当者が付いているため確定できません。")

    items = list(quotation.items.select_related("tax_category").all())
    validate_document_items_for_finalize(items)

    totals = calculate_document_totals(quotation)
    for entry in totals.tax_breakdown:
        if Decimal(entry["taxable_amount"]) < Decimal("0"):
            raise ValidationError(
                "税率ごとの対象額が負になるため確定できません（値引き額を確認してください）。"
            )
    return items, totals


def get_quotation_finalize_blocker(quotation: Quotation) -> str | None:
    """下書き見積が確定できない理由を返す。確定可能なら None。"""
    try:
        validate_quotation_for_finalize(
            quotation, revised_from=quotation.revised_from
        )
    except ValidationError as exc:
        return " / ".join(exc.messages)
    return None


def finalize_quotation(quotation_or_id, user) -> Quotation:
    """見積書を確定し、合計・税率別内訳・宛先文字・トークンを固定して確定PDFを自動保存する（§6.4 / §14-12）。"""
    q_id = quotation_or_id.id if isinstance(quotation_or_id, Quotation) else quotation_or_id

    with transaction.atomic():
        quotation, siblings = lock_quotation_number_group(q_id)
        if not can_finalize_quotation(user, quotation):
            raise PermissionDenied("この見積書を確定する権限がありません。")
        if quotation.is_archived:
            raise ValidationError(ARCHIVED_OPERATION_ERROR)
        revised_from = None
        if quotation.revised_from_id is not None:
            revised_from = next(
                (s for s in siblings if s.pk == quotation.revised_from_id), None
            )
            if revised_from is None:
                revised_from = Quotation.objects.select_for_update(of=("self",)).get(
                    pk=quotation.revised_from_id
                )

        _, totals = validate_quotation_for_finalize(
            quotation, revised_from=revised_from, siblings=siblings
        )

        recipient_name, recipient_address, recipient_title = _snapshot_quotation_recipient(
            quotation
        )

        quotation.subtotal = totals.subtotal
        quotation.tax_amount = totals.tax_amount
        quotation.total = totals.total
        quotation.tax_breakdown = totals.tax_breakdown
        quotation.recipient_name = recipient_name
        quotation.recipient_address = recipient_address
        quotation.recipient_title = recipient_title
        quotation.order_token = secrets.token_urlsafe(32)
        quotation.finalized_at = timezone.now()
        quotation.finalized_by = user
        quotation.status = QuotationStatus.FINALIZED
        quotation.updated_by = user
        quotation.save(
            update_fields=[
                "subtotal",
                "tax_amount",
                "total",
                "tax_breakdown",
                "recipient_name",
                "recipient_address",
                "recipient_title",
                "order_token",
                "finalized_at",
                "finalized_by",
                "status",
                "updated_by",
                "updated_at",
            ]
        )

        superseded_versions: list[dict[str, str]] = []
        for sibling in siblings:
            if sibling.pk != quotation.pk and sibling.status in (
                QuotationStatus.DRAFT,
                QuotationStatus.FINALIZED,
                QuotationStatus.SUBMITTED,
            ):
                prev_st = sibling.status
                sibling.status = QuotationStatus.REVISED
                sibling.updated_by = user
                sibling.save(update_fields=["status", "updated_by", "updated_at"])
                superseded_versions.append(
                    {
                        "quotation_id": str(sibling.id),
                        "display_number": sibling.display_number,
                        "from_status": prev_st,
                    }
                )

        ActionLog.record(
            user=user,
            action="quotation_finalized",
            content_object=quotation,
            object_repr=quotation.display_number,
            data={
                "from_status": QuotationStatus.DRAFT,
                "to_status": QuotationStatus.FINALIZED,
                "total": str(quotation.total),
                "revised_from_id": str(revised_from.id) if revised_from else None,
                "superseded_versions": superseded_versions,
            },
        )

        # PDF 生成に失敗した場合は確定そのものを失敗（ロールバック）させる（§6.4 / §14-23）
        from quotations.services.pdf import (
            build_quotation_pdf_filename,
            generate_quotation_pdf_bytes,
        )

        filename = build_quotation_pdf_filename(quotation)
        try:
            pdf_bytes = generate_quotation_pdf_bytes(quotation, watermark=False)
        except ValidationError as exc:
            logger.exception(
                "見積書確定時のPDF生成で検証エラーが発生しました: quotation_id=%s exception_type=%s",
                quotation.pk,
                type(exc).__name__,
            )
            raise
        except Exception as exc:
            logger.exception(
                "見積書確定時のPDF生成に失敗しました: quotation_id=%s exception_type=%s",
                quotation.pk,
                type(exc).__name__,
            )
            raise ValidationError(
                "見積書PDFの生成に失敗したため、確定処理を実行できませんでした。時間をおいて再度お試しください。"
            ) from exc

        # ファイル保存は確定処理の最後に行い、失敗・巻き戻し時は実ファイルを削除する
        try:
            _save_finalized_quotation_pdf_attachment(quotation, user, pdf_bytes, filename)
        except ValidationError:
            raise
        except Exception as exc:
            raise ValidationError(
                "見積書PDFの保存に失敗したため、確定処理を実行できませんでした。"
            ) from exc

        return quotation


def unfinalize_quotation(quotation_or_id, user) -> Quotation:
    """確定を取り消して下書きに戻し、発注確認トークン・固定合計・宛先文字を消去する（§6.2）。"""
    q_id = quotation_or_id.id if isinstance(quotation_or_id, Quotation) else quotation_or_id

    with transaction.atomic():
        quotation, siblings = lock_quotation_number_group(q_id)
        if not can_finalize_quotation(user, quotation):
            raise PermissionDenied("この見積書の確定を取り消す権限がありません。")
        if quotation.is_archived:
            raise ValidationError(ARCHIVED_OPERATION_ERROR)
        if quotation.status != QuotationStatus.FINALIZED:
            raise ValidationError("提出前かつ確定状態の見積書のみ確定を取り消せます。")

        quotation.status = QuotationStatus.DRAFT
        quotation.order_token = None
        quotation.recipient_name = ""
        quotation.recipient_address = ""
        quotation.recipient_title = ""
        quotation.subtotal = None
        quotation.tax_amount = None
        quotation.total = None
        quotation.tax_breakdown = []
        quotation.finalized_at = None
        quotation.finalized_by = None
        quotation.updated_by = user
        quotation.save(
            update_fields=[
                "status",
                "order_token",
                "recipient_name",
                "recipient_address",
                "recipient_title",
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
            action="quotation_unfinalized",
            content_object=quotation,
            object_repr=quotation.display_number,
            data={
                "from_status": QuotationStatus.FINALIZED,
                "to_status": QuotationStatus.DRAFT,
            },
        )
        _restore_revised_from_if_no_active_revisions(
            quotation, user, siblings=siblings, action_kind="unfinalize"
        )
        return quotation


def mark_quotation_submitted(quotation_or_id, user) -> Quotation:
    """メールを使わずに見積書を提出済にする（§6.2 / §6.5 / 付録A.10）。"""
    q_id = quotation_or_id.id if isinstance(quotation_or_id, Quotation) else quotation_or_id

    with transaction.atomic():
        quotation, siblings = lock_quotation_number_group(q_id)
        if not can_finalize_quotation(user, quotation):
            raise PermissionDenied("この見積書を提出済にする権限がありません。")
        if quotation.is_archived:
            raise ValidationError(ARCHIVED_OPERATION_ERROR)
        if quotation.status != QuotationStatus.FINALIZED:
            raise ValidationError("確定状態の見積書のみ提出済にできます。")
        if any(s.pk != quotation.pk and s.status == QuotationStatus.WON for s in siblings):
            raise ValidationError("同じ見積番号に受注済みの版があるため提出済にできません。")

        quotation.status = QuotationStatus.SUBMITTED
        quotation.submitted_at = timezone.now()
        quotation.updated_by = user
        quotation.save(
            update_fields=["status", "submitted_at", "updated_by", "updated_at"]
        )

        ActionLog.record(
            user=user,
            action="quotation_submitted",
            content_object=quotation,
            object_repr=quotation.display_number,
            data={
                "from_status": QuotationStatus.FINALIZED,
                "to_status": QuotationStatus.SUBMITTED,
            },
        )
        return quotation


def lose_quotation(
    quotation_or_id, user, *, lost_reason: str, closed_at=None
) -> Quotation:
    """確定または提出済の見積書を失注にする（トークンは維持、§6.2 / §8.2）。"""
    reason = (lost_reason or "").strip()
    if not reason:
        raise ValidationError("失注理由は必須です。")

    eff_closed_at = (
        _truncate_to_minute(closed_at)
        if closed_at is not None
        else _truncate_to_minute(timezone.now())
    )
    now_min = _truncate_to_minute(timezone.now())
    if eff_closed_at > now_min:
        raise ValidationError("失注日時に未来の日時は指定できません。")

    q_id = quotation_or_id.id if isinstance(quotation_or_id, Quotation) else quotation_or_id

    with transaction.atomic():
        quotation = Quotation.objects.select_for_update(of=("self",)).get(pk=q_id)
        if not can_finalize_quotation(user, quotation):
            raise PermissionDenied("この見積書を失注にする権限がありません。")
        if quotation.is_archived:
            raise ValidationError(ARCHIVED_OPERATION_ERROR)
        if quotation.status not in (
            QuotationStatus.FINALIZED,
            QuotationStatus.SUBMITTED,
        ):
            raise ValidationError("確定または提出済の見積書のみ失注にできます。")

        old_status = quotation.status
        quotation.status = QuotationStatus.LOST
        quotation.closed_at = eff_closed_at
        quotation.lost_reason = reason
        quotation.updated_by = user
        quotation.full_clean()
        quotation.save(
            update_fields=[
                "status",
                "closed_at",
                "lost_reason",
                "updated_by",
                "updated_at",
            ]
        )

        ActionLog.record(
            user=user,
            action="quotation_lost",
            content_object=quotation,
            object_repr=quotation.display_number,
            data={
                "from_status": old_status,
                "to_status": QuotationStatus.LOST,
                "lost_reason": reason,
            },
        )
        return quotation


def cancel_quotation(quotation_or_id, user) -> Quotation:
    """下書きまたは確定状態の見積書を取り消す（番号は欠番として残す、§6.2）。"""
    q_id = quotation_or_id.id if isinstance(quotation_or_id, Quotation) else quotation_or_id

    with transaction.atomic():
        quotation, siblings = lock_quotation_number_group(q_id)
        if not can_finalize_quotation(user, quotation):
            raise PermissionDenied("この見積書を取り消す権限がありません。")
        if quotation.is_archived:
            raise ValidationError(ARCHIVED_OPERATION_ERROR)
        if quotation.status not in (
            QuotationStatus.DRAFT,
            QuotationStatus.FINALIZED,
        ):
            raise ValidationError("下書きまたは確定状態の見積書のみ取消できます。")

        old_status = quotation.status
        quotation.status = QuotationStatus.CANCELLED
        quotation.updated_by = user
        quotation.save(update_fields=["status", "updated_by", "updated_at"])

        ActionLog.record(
            user=user,
            action="quotation_cancelled",
            content_object=quotation,
            object_repr=quotation.display_number,
            data={
                "from_status": old_status,
                "to_status": QuotationStatus.CANCELLED,
            },
        )
        _restore_revised_from_if_no_active_revisions(
            quotation, user, siblings=siblings, action_kind="cancel"
        )
        return quotation


def revise_quotation(source_or_id, user) -> Quotation:
    """見積書を改訂し、同じ見積番号で新しい枝番の下書きを作成する（§6.6 / §12.4）。"""
    src_id = source_or_id.id if isinstance(source_or_id, Quotation) else source_or_id
    profile = CompanyProfile.load()

    with transaction.atomic():
        source, siblings = lock_quotation_number_group(src_id)
        if not can_finalize_quotation(user, source):
            raise PermissionDenied("この見積書を改訂する権限がありません。")
        if source.is_archived:
            raise ValidationError(ARCHIVED_OPERATION_ERROR)
        if source.status in (QuotationStatus.WON, QuotationStatus.REVISED):
            raise ValidationError("受注または改訂済みの見積書は改訂できません。")

        if any(s.pk != source.pk and s.status == QuotationStatus.WON for s in siblings):
            raise ValidationError(
                "同じ見積番号に受注済みの版があるため改訂できません。追加の見積は複製（「同じ内容で見積書を作成」）で作成してください。"
            )

        if any(
            s.pk != source.pk and s.status == QuotationStatus.DRAFT
            for s in siblings
        ):
            raise ValidationError("同じ見積番号の改訂下書きがすでに存在します。")

        _validate_selected_company_and_person(
            company=source.company,
            person=source.person,
            prev_company_id=source.company_id,
            prev_person_id=source.person_id,
            allow_archived_unchanged=True,
        )

        issued_on = timezone.localdate()
        valid_until = _resolve_valid_until(issued_on, profile)

        new_quotation = None
        for _attempt in range(3):
            max_branch = (
                Quotation.objects.filter(number=source.number).aggregate(
                    max_b=Max("branch_no")
                )["max_b"]
                or 1
            )
            next_branch = max_branch + 1
            try:
                with transaction.atomic():
                    candidate = Quotation(
                        deal=source.deal,
                        quotation_list=source.quotation_list,
                        number=source.number,
                        branch_no=next_branch,
                        revised_from=source,
                        company=source.company,
                        person=source.person,
                        previous_person=None,  # 改訂では previous_person を写さない（§6.6 / §12.4）
                        title=source.title,
                        issued_on=issued_on,
                        valid_until=valid_until,
                        delivery_term=source.delivery_term,
                        payment_terms=source.payment_terms,
                        currency=source.currency,
                        status=QuotationStatus.DRAFT,
                        amount_rounding=source.amount_rounding,
                        tax_rounding=source.tax_rounding,
                        note=source.note,
                        memo=source.memo,
                        owner=user,
                        created_by=user,
                        updated_by=user,
                    )
                    candidate.full_clean()
                    candidate.save()
                    new_quotation = candidate
                    break
            except IntegrityError:
                continue

        if new_quotation is None:
            raise ValidationError("枝番の採番が競合したため改訂を作成できませんでした。")

        _clone_quotation_items(source, new_quotation, recompute_with_target_rounding=False)

        superseded_versions: list[dict[str, str]] = []
        if source.status == QuotationStatus.DRAFT:
            source.status = QuotationStatus.REVISED
            source.updated_by = user
            source.save(update_fields=["status", "updated_by", "updated_at"])
            superseded_versions.append(
                {
                    "quotation_id": str(source.id),
                    "display_number": source.display_number,
                    "from_status": QuotationStatus.DRAFT,
                }
            )

        ActionLog.record(
            user=user,
            action="quotation_revised",
            content_object=new_quotation,
            object_repr=new_quotation.display_number,
            data={
                "revised_from_id": str(source.id),
                "number": new_quotation.number,
                "branch_no": new_quotation.branch_no,
                "superseded_versions": superseded_versions,
            },
        )
        return new_quotation


def copy_quotation(
    source_or_id,
    user,
    *,
    target_deal=None,
    quotation_list=_UNSET,
) -> Quotation:
    """見積書を別の案件または案件なしへ新しい見積番号でコピーする（§6.7 / §12.4 / §4.12.4）。"""
    if not user or not user.is_authenticated or not user.has_perm("quotations.add_quotation"):
        raise PermissionDenied("見積書を作成する権限がありません。")
    if target_deal is not None and not can_edit_deal(user, target_deal):
        raise PermissionDenied("コピー先の案件を編集する権限がありません。")
    if target_deal is not None and target_deal.is_archived:
        raise ValidationError(ARCHIVED_OPERATION_ERROR)

    if target_deal is None:
        raw_ql = None if quotation_list is _UNSET else quotation_list
        eff_quotation_list = validate_editable_quotation_list(
            user, raw_ql, required=True
        )
    else:
        raw_ql = None if quotation_list is _UNSET else quotation_list
        eff_quotation_list = validate_editable_quotation_list(
            user, raw_ql, required=False
        )

    src_id = source_or_id.id if isinstance(source_or_id, Quotation) else source_or_id
    profile = CompanyProfile.load()

    with transaction.atomic():
        source = Quotation.objects.select_for_update(of=("self",)).get(pk=src_id)
        if not can_view_quotation(user, source):
            raise PermissionDenied("コピー元の見積書を閲覧する権限がありません。")
        issued_on = timezone.localdate()
        valid_until = _resolve_valid_until(issued_on, profile)

        if target_deal is not None:
            deal_company = target_deal.company
            if deal_company is not None:
                deal_company = deal_company.get_surviving_company()
                if deal_company.status != Company.Status.ACTIVE:
                    deal_company = None
            deal_person = target_deal.primary_partner
            if deal_person is not None:
                deal_person = deal_person.get_surviving_person()
                if deal_person.status != Person.Status.ACTIVE:
                    deal_person = None
            target_company = deal_company
            target_person = deal_person
            _validate_selected_company_and_person(
                company=target_company,
                person=target_person,
            )
        else:
            target_company = source.company
            target_person = source.person
            _validate_selected_company_and_person(
                company=target_company,
                person=target_person,
                prev_company_id=source.company_id,
                prev_person_id=source.person_id,
                allow_archived_unchanged=True,
            )

        number = issue_document_number(DocumentType.QUOTATION, target_date=issued_on)
        copied = Quotation(
            deal=target_deal,
            quotation_list=eff_quotation_list,
            number=number,
            branch_no=1,
            revised_from=None,
            company=target_company,
            person=target_person,
            previous_person=None,  # コピーでは previous_person を写さない（§12.4）
            title=source.title,
            issued_on=issued_on,
            valid_until=valid_until,
            delivery_term=source.delivery_term,
            payment_terms=source.payment_terms,
            currency=source.currency,
            status=QuotationStatus.DRAFT,
            amount_rounding=profile.amount_rounding,
            tax_rounding=profile.tax_rounding,
            note=source.note,
            memo=source.memo,
            owner=user,
            created_by=user,
            updated_by=user,
        )
        copied.full_clean()
        copied.save()

        _clone_quotation_items(source, copied, recompute_with_target_rounding=True)

        ActionLog.record(
            user=user,
            action="quotation_copied",
            content_object=copied,
            object_repr=copied.display_number,
            data={
                "copied_from_id": str(source.id),
                "target_deal_id": str(target_deal.id) if target_deal else None,
            },
        )
        return copied


def set_quotation_archived(
    quotation_or_id,
    user,
    *,
    archived: bool,
) -> Quotation:
    """見積書のアーカイブ状態を切り替える（状態・集計・受注判定には影響しない）。"""
    from quotations.permissions import can_edit_quotation

    q_id = (
        quotation_or_id.id
        if isinstance(quotation_or_id, Quotation)
        else quotation_or_id
    )
    target = bool(archived)
    with transaction.atomic():
        quotation = Quotation.objects.select_for_update(of=("self",)).get(pk=q_id)
        if not can_edit_quotation(user, quotation):
            raise PermissionDenied("この見積書をアーカイブする権限がありません。")
        if quotation.is_archived == target:
            return quotation
        quotation.is_archived = target
        quotation.updated_by = user
        quotation.save(update_fields=["is_archived", "updated_by", "updated_at"])
        ActionLog.record(
            user=user,
            action="quotation_archived" if target else "quotation_unarchived",
            content_object=quotation,
            object_repr=quotation.display_number,
            data={
                "is_archived": target,
                "status": quotation.status,
            },
        )
        return quotation
