"""見積書の受注・受注取り消しサービス（仕様書 §6.2 / §8.1 / §8.3〜§8.4 / §15）。"""

from dataclasses import dataclass
from functools import partial
import logging
from pathlib import Path

from django.conf import settings
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.validators import validate_email
from django.db import transaction
from django.urls import reverse
from django.utils import timezone

from actionlogs.models import ActionLog
from activities.models import Activity
from attachments.forms import BLOCKED_EXTENSIONS, MAX_ATTACHMENT_SIZE
from attachments.models import Attachment
from common.archive import ARCHIVED_OPERATION_ERROR, ensure_not_archived
from common.mail import send_mail_safely
from config.constants import MAILING_SITE_URL
from deals.models import Stage
from quotations.models import (
    CompanyProfile,
    OrderChannel,
    Quotation,
    QuotationStatus,
)
from quotations.permissions import can_edit_quotation

logger = logging.getLogger(__name__)

INTERNAL_ORDER_CHANNELS = (
    OrderChannel.FAX,
    OrderChannel.EMAIL,
    OrderChannel.PHONE,
    OrderChannel.OTHER,
)


@dataclass(frozen=True)
class QuotationOrderResult:
    """見積書受注処理の結果。"""

    quotation: Quotation
    activity: Activity | None
    activity_error: bool


def _build_order_action_log_snapshot(quotation: Quotation) -> dict:
    """受注・受注取消の操作ログに保存する受付内容スナップショットを組み立てる（JSON互換）。"""
    return {
        "closed_at": (
            quotation.closed_at.isoformat()
            if quotation.closed_at is not None
            else None
        ),
        "order_channel": quotation.order_channel or "",
        "orderer_name": quotation.orderer_name or "",
        "orderer_organization": quotation.orderer_organization or "",
        "orderer_email": quotation.orderer_email or "",
        "orderer_phone": quotation.orderer_phone or "",
        "orderer_comment": quotation.orderer_comment or "",
        "customer_order_number": quotation.customer_order_number or "",
        "order_ip": quotation.order_ip or "",
        "recipient_name": quotation.recipient_name or "",
        "recipient_address": quotation.recipient_address or "",
        "recipient_title": quotation.recipient_title or "",
        "subtotal": str(quotation.subtotal) if quotation.subtotal is not None else None,
        "tax_amount": (
            str(quotation.tax_amount) if quotation.tax_amount is not None else None
        ),
        "total": str(quotation.total) if quotation.total is not None else None,
        "currency": quotation.currency or "",
    }


def _truncate_to_minute(dt):
    return dt.replace(second=0, microsecond=0)


def _cleanup_orphaned_file(storage, file_name: str, *, quotation_id) -> None:
    """トランザクション・セーブポイント巻き戻し時に孤立した実ファイルを削除する。"""
    if not file_name or storage is None:
        return
    try:
        if storage.exists(file_name):
            storage.delete(file_name)
    except Exception as exc:
        logger.exception(
            "孤立ファイルの削除に失敗しました: quotation_id=%s path=%s exception_type=%s",
            quotation_id,
            file_name,
            type(exc).__name__,
        )


def _validate_uploaded_files(uploaded_files) -> list:
    files = [f for f in (uploaded_files or []) if f is not None]
    for f in files:
        if f.size > MAX_ATTACHMENT_SIZE:
            raise ValidationError(
                f"「{f.name}」: ファイルサイズは15MB以下にしてください。"
            )
        ext = Path(f.name).suffix.lower()
        if ext in BLOCKED_EXTENSIONS:
            raise ValidationError(
                f"「{f.name}」: このファイル形式はセキュリティ上の理由によりアップロードできません。"
            )
    return files


def _build_internal_quotation_detail_url(
    quotation: Quotation, *, base_url: str = ""
) -> str:
    path = reverse("quotations:quotation_detail", kwargs={"pk": quotation.pk})
    raw_base = (base_url or "").strip() or (
        getattr(settings, "SITE_URL", "") or MAILING_SITE_URL
    )
    return f"{raw_base.rstrip('/')}{path}"


def _resolve_web_order_notify_emails(
    quotation: Quotation, profile: CompanyProfile
) -> list[str]:
    """Web 受注通知の宛先メールアドレス一覧を解決する。

    対象候補（案件あり: 案件担当者・案件社内参加者・見積担当者／案件なし: 見積担当者）から、
    有効・ロールあり（またはスーパーユーザー）・対象見積を編集可能・メールありの利用者を集め、
    同一人物・同一メールアドレス（大小文字無視）を 1 通へ重複排除して返す。
    該当者が 0 名のときは自社設定．メールアドレスへフォールバックし、それも空なら空リストを返す。
    """
    from permissions.migration_audit import is_roleless_active_user

    candidates = []
    if quotation.deal_id is not None:
        deal = quotation.deal
        if deal.owner_id is not None:
            candidates.append(deal.owner)
        for du in deal.deal_users.select_related("user__role").order_by(
            "created_at", "id"
        ):
            candidates.append(du.user)
    if quotation.owner_id is not None:
        candidates.append(quotation.owner)

    notify_emails: list[str] = []
    seen_user_ids: set[int] = set()
    seen_emails: set[str] = set()

    for candidate in candidates:
        if candidate is None or candidate.pk in seen_user_ids:
            continue
        seen_user_ids.add(candidate.pk)
        if not getattr(candidate, "is_active", False):
            continue
        if is_roleless_active_user(candidate):
            continue
        clean_email = (getattr(candidate, "email", "") or "").strip()
        if not clean_email:
            continue
        if not can_edit_quotation(candidate, quotation):
            continue
        norm_email = clean_email.casefold()
        if norm_email in seen_emails:
            continue
        seen_emails.add(norm_email)
        notify_emails.append(clean_email)

    if notify_emails:
        return notify_emails

    fallback_email = (getattr(profile, "email", "") or "").strip()
    return [fallback_email] if fallback_email else []


def _resolve_order_activity_performer(
    quotation: Quotation, *, is_web: bool, acting_user
):
    """受注時自動作成活動の実施者を解決する（§8.4 / §12.1）。

    - Web 発注: 案件オーナー → 見積書．作成者 → None（操作した利用者は使わない）
    - 社内受注: 案件オーナー → 見積書．作成者 → 操作した利用者
    """
    if quotation.deal_id is not None and quotation.deal.owner_id is not None:
        return quotation.deal.owner
    if quotation.created_by_id is not None:
        return quotation.created_by
    if is_web:
        return None
    return acting_user


def _send_web_order_emails(
    *,
    quotation_id,
    display_number: str,
    title: str,
    formatted_total: str,
    closed_at_display: str,
    orderer_name: str,
    orderer_organization: str,
    orderer_email: str,
    orderer_phone: str,
    customer_order_number: str,
    orderer_comment: str,
    order_ip: str,
    deal_name: str,
    notify_emails: list[str] | tuple[str, ...] | None = None,
    notify_email: str = "",
    detail_url: str,
    email_signature: str,
) -> None:
    """DB 確定後（on_commit）に受付確認メール・受注通知メールを送信する（§8.4 / §15.2）。

    送信失敗しても例外を外へ出さずエラーログに残す（受注自体は取り消さない）。
    社内向け通知は1人への送信が失敗しても、残りの宛先への送信を継続する。
    """
    clean_customer_email = (orderer_email or "").strip()
    raw_notify_list = (
        list(notify_emails)
        if notify_emails is not None
        else ([notify_email] if notify_email else [])
    )
    clean_notify_emails = [e.strip() for e in raw_notify_list if e and e.strip()]

    if not clean_customer_email and not clean_notify_emails:
        logger.error(
            "Web受注メールの宛先がすべて空のため送信しませんでした: quotation_id=%s",
            quotation_id,
        )
        return

    # 1. お客様向け：受付確認メール（社内URL・原価・社内メモは絶対に含めない）
    if clean_customer_email:
        cust_subject = f"ご発注を受け付けました（{display_number}：{title}）"
        cust_greeting = (
            f"{orderer_organization} {orderer_name} 様".strip()
            if orderer_organization
            else f"{orderer_name} 様"
        )
        cust_lines = [
            cust_greeting,
            "",
            "このたびはご発注いただき誠にありがとうございます。",
            "下記のとおりご発注を受け付けいたしました。",
            "",
            f"見積番号：{display_number}",
            f"件名：{title}",
            f"ご発注金額（税込）：{formatted_total}",
            f"受付日時：{closed_at_display}",
            f"ご発注者：{orderer_name}",
        ]
        if orderer_organization:
            cust_lines.append(f"会社名・部署：{orderer_organization}")
        if customer_order_number:
            cust_lines.append(f"先方注文番号：{customer_order_number}")
        if orderer_comment:
            cust_lines.extend(["", "コメント：", orderer_comment])
        if email_signature:
            cust_lines.extend(["", "--", email_signature])

        try:
            sent_cust = send_mail_safely(
                to=clean_customer_email,
                subject=cust_subject,
                body="\n".join(cust_lines),
            )
            if not sent_cust:
                logger.error(
                    "Web発注受付確認メールの送信に失敗しました: quotation_id=%s",
                    quotation_id,
                )
        except Exception as exc:
            logger.exception(
                "Web発注受付確認メール送信中に例外が発生しました: quotation_id=%s exception_type=%s",
                quotation_id,
                type(exc).__name__,
            )
    else:
        logger.error(
            "Web発注受付確認メールの宛先が空のため送信しませんでした: quotation_id=%s",
            quotation_id,
        )

    # 2. 社内向け：受注通知メール（見積詳細の社内画面 URL を含める）
    if clean_notify_emails:
        internal_subject = f"Web で受注しました（{display_number}：{title}）"
        internal_lines = [
            "Web 発注確認ページから発注を受け付けました。",
            "",
            f"見積番号：{display_number}",
            f"件名：{title}",
            f"案件：{deal_name or '案件なし'}",
            f"金額（税込）：{formatted_total}",
            f"受付日時：{closed_at_display}",
            f"発注者氏名：{orderer_name}",
            f"会社名・部署：{orderer_organization or '-'}",
            f"発注者メール：{clean_customer_email or '-'}",
            f"発注者電話：{orderer_phone or '-'}",
            f"先方注文番号：{customer_order_number or '-'}",
            f"接続元IP：{order_ip or '-'}",
            f"見積詳細URL：{detail_url}",
        ]
        if orderer_comment:
            internal_lines.extend(["", "発注者コメント：", orderer_comment])
        internal_body = "\n".join(internal_lines)

        for target_email in clean_notify_emails:
            try:
                sent_internal = send_mail_safely(
                    to=target_email,
                    subject=internal_subject,
                    body=internal_body,
                )
                if not sent_internal:
                    logger.error(
                        "Web受注通知メールの送信に失敗しました: quotation_id=%s to=%s",
                        quotation_id,
                        target_email,
                    )
            except Exception as exc:
                logger.exception(
                    "Web受注通知メール送信中に例外が発生しました: quotation_id=%s to=%s exception_type=%s",
                    quotation_id,
                    target_email,
                    type(exc).__name__,
                )
    else:
        logger.error(
            "Web受注通知メールの宛先（案件担当者・案件参加者・見積担当者・自社設定）が空のため送信しませんでした: quotation_id=%s",
            quotation_id,
        )


def _execute_quotation_order(
    quotation_or_id,
    *,
    is_web: bool,
    acting_user=None,
    order_channel: str,
    closed_at=None,
    orderer_name: str = "",
    orderer_organization: str = "",
    orderer_email: str = "",
    orderer_phone: str = "",
    customer_order_number: str = "",
    orderer_comment: str = "",
    order_ip: str | None = None,
    uploaded_files=None,
    base_url: str = "",
) -> QuotationOrderResult:
    """Web 発注・社内受注登録の両経路共通の受注処理本体（§8.4 / §14-12）。"""
    q_id = quotation_or_id.id if isinstance(quotation_or_id, Quotation) else quotation_or_id

    clean_orderer_name = (orderer_name or "").strip()
    clean_orderer_org = (orderer_organization or "").strip()
    clean_orderer_email = (orderer_email or "").strip()
    clean_orderer_phone = (orderer_phone or "").strip()
    clean_customer_order_number = (customer_order_number or "").strip()
    clean_orderer_comment = (orderer_comment or "").strip()
    clean_order_ip = (order_ip or "").strip() or None if is_web else None

    validated_files: list = []
    if is_web:
        if not clean_orderer_name:
            raise ValidationError("発注者氏名を入力してください。")
        if not clean_orderer_email:
            raise ValidationError("発注者メールアドレスを入力してください。")
        validate_email(clean_orderer_email)
        order_channel = OrderChannel.WEB
    else:
        if order_channel not in INTERNAL_ORDER_CHANNELS:
            raise ValidationError("有効な発注受付経路を選択してください。")
        validated_files = _validate_uploaded_files(uploaded_files)

    profile = CompanyProfile.load()

    from quotations.services.quotation_status import lock_quotation_number_group

    with transaction.atomic():
        # 1. 同じ見積番号の全版を排他取得し、状態・条件・二重受注を検証する（§8.1 / §8.4 / §14-12）
        quotation, siblings = lock_quotation_number_group(q_id)

        if not is_web and not can_edit_quotation(acting_user, quotation):
            raise PermissionDenied("この見積書を受注登録する権限がありません。")

        if quotation.is_archived:
            if is_web:
                raise ValidationError("この見積は現在発注を受け付けられません。")
            raise ValidationError(ARCHIVED_OPERATION_ERROR)

        if quotation.status not in (
            QuotationStatus.FINALIZED,
            QuotationStatus.SUBMITTED,
        ):
            raise ValidationError("確定済みまたは提出済みの見積書のみ受注できます。")

        if any(s.pk != quotation.pk and s.status == QuotationStatus.WON for s in siblings):
            if is_web:
                raise ValidationError("この見積はすでに別の版で受注されているため発注できません。")
            raise ValidationError("同じ見積番号で別の版がすでに受注されているため受注登録できません。")

        if is_web:
            if quotation.is_expired:
                raise ValidationError("有効期限を過ぎているため発注できません。")
            if quotation.deal_id is not None and (
                quotation.deal.stage in (Stage.WON, Stage.LOST)
                or quotation.deal.is_archived
            ):
                raise ValidationError("この見積は現在発注を受け付けられません。")
            # 行ロック＋状態確認の直後に現在時刻を確定する（§8.4 / v0.6.9）
            eff_closed_at = timezone.now()
        else:
            now_min = _truncate_to_minute(timezone.now())
            eff_closed_at = (
                _truncate_to_minute(closed_at) if closed_at is not None else now_min
            )
            if eff_closed_at > now_min:
                raise ValidationError("受注日時に未来の日時は指定できません。")

        # 2. 見積を受注状態へ更新（宛先会社 quotation.company / recipient_* は変更しない）
        old_status = quotation.status
        quotation.status = QuotationStatus.WON
        quotation.closed_at = eff_closed_at
        quotation.lost_reason = ""
        quotation.order_channel = order_channel
        quotation.orderer_name = clean_orderer_name
        quotation.orderer_organization = clean_orderer_org if is_web else ""
        quotation.orderer_email = clean_orderer_email if is_web else ""
        quotation.orderer_phone = clean_orderer_phone if is_web else ""
        quotation.customer_order_number = clean_customer_order_number
        quotation.orderer_comment = clean_orderer_comment if is_web else ""
        quotation.order_ip = clean_order_ip
        update_fields = [
            "status",
            "closed_at",
            "lost_reason",
            "order_channel",
            "orderer_name",
            "orderer_organization",
            "orderer_email",
            "orderer_phone",
            "customer_order_number",
            "orderer_comment",
            "order_ip",
            "updated_at",
        ]
        if acting_user is not None:
            quotation.updated_by = acting_user
            update_fields.append("updated_by")
        quotation.full_clean()
        quotation.save(update_fields=update_fields)

        # 社内受注登録で添付された注文書等（手動添付扱い：auto_generated_kind=""）
        saved_manual_files: list[tuple] = []
        try:
            for f in validated_files:
                att = Attachment(
                    quotation=quotation,
                    auto_generated_kind="",
                    uploaded_by=acting_user,
                    original_filename=f.name,
                    memo="受注登録時の添付",
                )
                att.file.save(f.name, f, save=False)
                saved_manual_files.append((att.file.storage, att.file.name))
                att.full_clean()
                att.save()
                ActionLog.record(
                    user=acting_user,
                    action="attachment_uploaded",
                    content_object=att,
                    object_repr=att.original_filename,
                    data={
                        "original_filename": att.original_filename,
                        "target_type": "quotation",
                        "target_id": str(quotation.pk),
                    },
                )
        except Exception:
            for storage, file_name in saved_manual_files:
                _cleanup_orphaned_file(storage, file_name, quotation_id=quotation.pk)
            raise

        # 3. 操作ログ記録（§15.1 / 付録A.10）
        order_snapshot = _build_order_action_log_snapshot(quotation)
        if is_web:
            ActionLog.record(
                user=None,
                action="quotation_web_ordered",
                content_object=quotation,
                object_repr=quotation.display_number,
                data={
                    "from_status": old_status,
                    "to_status": QuotationStatus.WON,
                    **order_snapshot,
                },
            )
        else:
            ActionLog.record(
                user=acting_user,
                action="quotation_won",
                content_object=quotation,
                object_repr=quotation.display_number,
                data={
                    "from_status": old_status,
                    "to_status": QuotationStatus.WON,
                    **order_snapshot,
                },
            )

        # 6. Web 発注時は DB コミット後にメール送信（送信失敗で受注を取り消さない）
        if is_web:
            notify_emails = _resolve_web_order_notify_emails(quotation, profile)
            detail_url = _build_internal_quotation_detail_url(
                quotation, base_url=base_url
            )
            closed_at_disp = timezone.localtime(quotation.closed_at).strftime(
                "%Y年%m月%d日 %H:%M"
            )
            deal_name = quotation.deal.name if quotation.deal_id is not None else ""
            formatted_total = quotation.formatted_total
            email_signature = (profile.email_signature or "").strip()
            transaction.on_commit(
                partial(
                    _send_web_order_emails,
                    quotation_id=quotation.pk,
                    display_number=quotation.display_number,
                    title=quotation.title,
                    formatted_total=formatted_total,
                    closed_at_display=closed_at_disp,
                    orderer_name=clean_orderer_name,
                    orderer_organization=clean_orderer_org,
                    orderer_email=clean_orderer_email,
                    orderer_phone=clean_orderer_phone,
                    customer_order_number=clean_customer_order_number,
                    orderer_comment=clean_orderer_comment,
                    order_ip=clean_order_ip or "",
                    deal_name=deal_name,
                    notify_emails=notify_emails,
                    detail_url=detail_url,
                    email_signature=email_signature,
                )
            )

        return QuotationOrderResult(
            quotation=quotation,
            activity=None,
            activity_error=False,
        )


def register_internal_quotation_order(
    quotation_or_id,
    user,
    *,
    order_channel: str,
    closed_at=None,
    orderer_name: str = "",
    customer_order_number: str = "",
    uploaded_files=None,
) -> QuotationOrderResult:
    """社内の受注登録を実行する（§8.3 / §8.4）。"""
    return _execute_quotation_order(
        quotation_or_id,
        is_web=False,
        acting_user=user,
        order_channel=order_channel,
        closed_at=closed_at,
        orderer_name=orderer_name,
        customer_order_number=customer_order_number,
        uploaded_files=uploaded_files,
    )


def register_web_quotation_order(
    quotation_or_id,
    *,
    orderer_name: str,
    orderer_organization: str = "",
    orderer_email: str,
    orderer_phone: str = "",
    customer_order_number: str = "",
    orderer_comment: str = "",
    order_ip: str | None = None,
    base_url: str = "",
) -> QuotationOrderResult:
    """Web 発注確認ページからの受注登録を実行する（§8.2 / §8.4）。Step 4b の公開ページから呼び出す。"""
    return _execute_quotation_order(
        quotation_or_id,
        is_web=True,
        acting_user=None,
        order_channel=OrderChannel.WEB,
        closed_at=None,
        orderer_name=orderer_name,
        orderer_organization=orderer_organization,
        orderer_email=orderer_email,
        orderer_phone=orderer_phone,
        customer_order_number=customer_order_number,
        orderer_comment=orderer_comment,
        order_ip=order_ip,
        base_url=base_url,
    )


def cancel_quotation_order(quotation_or_id, user, *, reason: str) -> Quotation:
    """見積書の受注を取り消し、提出日時があれば提出済・なければ確定へ戻す（§6.2 / §15.1）。

    受注・失注日時、発注者関連項目、先方注文番号、発注者コメント、受付経路、発注元IP を消去し、
    消去前の受付内容全項目と取り消し理由を操作ログに保存する。
    提出日時・発注確認トークン・既存添付ファイル・案件ステージはそのまま残す。
    """
    clean_reason = (reason or "").strip()
    if not clean_reason:
        raise ValidationError("取り消し理由は必須です。")

    q_id = quotation_or_id.id if isinstance(quotation_or_id, Quotation) else quotation_or_id

    from quotations.services.quotation_status import lock_quotation_number_group

    with transaction.atomic():
        quotation, _siblings = lock_quotation_number_group(q_id)
        if not can_edit_quotation(user, quotation):
            raise PermissionDenied("この見積書の受注を取り消す権限がありません。")
        ensure_not_archived(quotation)
        if quotation.status != QuotationStatus.WON:
            raise ValidationError("受注状態の見積書のみ受注を取り消せます。")

        next_status = (
            QuotationStatus.SUBMITTED
            if quotation.submitted_at is not None
            else QuotationStatus.FINALIZED
        )
        prev_closed_at = quotation.closed_at
        prev_channel = quotation.order_channel
        order_snapshot = _build_order_action_log_snapshot(quotation)

        quotation.status = next_status
        quotation.closed_at = None
        quotation.orderer_name = ""
        quotation.orderer_organization = ""
        quotation.orderer_email = ""
        quotation.orderer_phone = ""
        quotation.customer_order_number = ""
        quotation.orderer_comment = ""
        quotation.order_channel = ""
        quotation.order_ip = None
        quotation.updated_by = user
        quotation.full_clean()
        quotation.save(
            update_fields=[
                "status",
                "closed_at",
                "orderer_name",
                "orderer_organization",
                "orderer_email",
                "orderer_phone",
                "customer_order_number",
                "orderer_comment",
                "order_channel",
                "order_ip",
                "updated_by",
                "updated_at",
            ]
        )

        ActionLog.record(
            user=user,
            action="quotation_order_cancelled",
            content_object=quotation,
            object_repr=quotation.display_number,
            data={
                "from_status": QuotationStatus.WON,
                "to_status": next_status,
                "previous_closed_at": prev_closed_at.isoformat() if prev_closed_at else None,
                "previous_order_channel": prev_channel,
                "reason": clean_reason,
                **order_snapshot,
            },
            note=clean_reason,
        )
        return quotation
