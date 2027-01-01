"""担当者に問題があるレコードの一覧抽出・権限検査・一括付け替えサービス（§9.2.2）。"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from typing import Any

from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import Q
from django.urls import reverse
from django.utils import timezone

from actionlogs.models import ActionLog
from activities.models import Activity, ActivityList
from cards.models import OriginalImage
from deals.models import Deal, DealList
from mailings.models import Campaign, CampaignList
from permissions.migration_audit import eligible_active_user_q, is_roleless_active_user
from permissions.models import AccessListUserRole, AclRole
from permissions.services import AccessListService
from quotations.models import Invoice, Quotation, QuotationList
from schedules.models import Calendar, Event
from schedules.services import get_facility_services, lock_event_for_write
from facilities.models import FacilityList, Reservation
from tasks.models import Task, TaskList
from tasks.services import lock_task_for_owner_transfer

OWNER_KIND_CHOICES: tuple[tuple[str, str], ...] = (
    ("deal", "案件"),
    ("quotation", "見積書"),
    ("invoice", "請求書"),
    ("campaign", "キャンペーン"),
    ("activity", "活動"),
    ("original_image", "元画像"),
    ("event", "予定"),
    # 単独の予約だけ。予定に付いた予約は、予定の担当者に合わせて変わる
    ("reservation", "予約"),
    # 最上位のタスクだけ（子は担当者を持たない）
    ("task", "タスク"),
)

OWNER_KIND_LABELS: dict[str, str] = dict(OWNER_KIND_CHOICES)

ISSUE_REASON_LABELS: dict[str, str] = {
    "empty_owner": "担当者未設定",
    "retired_owner": "担当者が退職・無効",
    "temp_superuser_owner": "作成者不明（仮担当）",
}


@dataclass
class ProblematicOwnerItem:
    kind: str
    kind_label: str
    pk: str
    token: str
    title: str
    status_label: str
    is_archived: bool
    current_owner_id: int | None
    current_owner_label: str
    current_owner_is_active: bool
    issue_code: str
    issue_label: str
    effective_list_name: str
    effective_access_list_id: uuid.UUID | None
    effective_access_list_name: str
    effective_editor_count: int | None
    detail_url: str


@dataclass
class BulkReassignPlan:
    new_owner: Any
    valid_items: list[ProblematicOwnerItem] = field(default_factory=list)
    excluded_items: list[tuple[ProblematicOwnerItem, str]] = field(default_factory=list)
    zero_editor_items: list[tuple[ProblematicOwnerItem, str]] = field(default_factory=list)

    @property
    def has_zero_editor_list(self) -> bool:
        return bool(self.zero_editor_items)

    @property
    def can_execute(self) -> bool:
        return (not self.has_zero_editor_list) and bool(self.valid_items)


@dataclass
class BulkReassignExecutionResult:
    new_owner: Any
    updated_count: int
    counts_by_kind: dict[str, int]
    action_log: ActionLog


def parse_record_token(token: str) -> tuple[str, str]:
    raw = (token or "").strip()
    if ":" not in raw:
        raise ValidationError("不正なレコード指定です。")
    kind, pk = raw.split(":", 1)
    if kind not in OWNER_KIND_LABELS or not pk:
        raise ValidationError("不正なレコード種別または ID です。")
    try:
        normalized_pk = str(uuid.UUID(pk))
    except (ValueError, TypeError) as exc:
        raise ValidationError("不正なレコード ID です。") from exc
    return kind, normalized_pk


def _confirmed_document_ids() -> dict[str, set[str]]:
    """作成者不明・仮スーパーユーザー設定後に手動付け替え（または確認変更）済みの帳票 ID を返す。"""
    confirmed: dict[str, set[str]] = {"quotation": set(), "invoice": set()}
    logs = ActionLog.objects.filter(
        action__in=("bulk_owner_changed", "owner_changed")
    ).only("action", "data")
    for log in logs.iterator():
        data = log.data if isinstance(log.data, dict) else {}
        if log.action == "owner_changed":
            ttype = data.get("target_type")
            tid = data.get("target_id")
            if ttype in confirmed and tid:
                confirmed[ttype].add(str(tid))
        elif log.action == "bulk_owner_changed":
            for item in data.get("updated_items") or ():
                if isinstance(item, dict):
                    k = item.get("kind")
                    tid = item.get("id")
                    if k in confirmed and tid:
                        confirmed[k].add(str(tid))
    return confirmed


def _editor_user_ids_by_acl(acl_ids: set[uuid.UUID]) -> dict[uuid.UUID, set[int]]:
    if not acl_ids:
        return {}
    rows = AccessListUserRole.objects.filter(
        access_list_id__in=acl_ids,
        role__in=(AclRole.EDITOR, AclRole.ADMIN),
        user__is_active=True,
    ).values_list("access_list_id", "user_id")
    result: dict[uuid.UUID, set[int]] = {aid: set() for aid in acl_ids}
    for aid, uid in rows:
        result.setdefault(aid, set()).add(int(uid))
    return result


def get_entity_list_acl_ids() -> set[uuid.UUID]:
    """担当者を持つモデルが参照し得るリストの AccessList ID 集合を返す。"""
    acl_ids: set[uuid.UUID] = set()
    for model_cls in (
        DealList,
        QuotationList,
        CampaignList,
        ActivityList,
        Calendar,
        FacilityList,
        TaskList,
    ):
        acl_ids.update(model_cls.objects.values_list("access_list_id", flat=True))
    return acl_ids


def can_user_access_owner_migration_menu(user) -> bool:
    """サイドバーに担当者移行メニューを出せるか（スーパーユーザーまたは対象リストACL管理者）。"""
    if (
        not user
        or not getattr(user, "is_authenticated", False)
        or not getattr(user, "is_active", False)
    ):
        return False
    if getattr(user, "is_superuser", False):
        return True
    admin_acls = AccessListService.administrable_access_list_ids(user)
    if not admin_acls:
        return False
    return bool(admin_acls & get_entity_list_acl_ids())


def can_user_access_owner_migration_view(user) -> bool:
    """問題レコード一覧画面を開けるか（SU・対象ACL管理者・自身の有効担当レコードあり）。"""
    if can_user_access_owner_migration_menu(user):
        return True
    if (
        not user
        or not getattr(user, "is_authenticated", False)
        or not getattr(user, "is_active", False)
    ):
        return False
    return bool(list_problematic_owner_items(user))


def _can_user_reassign_raw(
    user,
    *,
    kind: str,
    owner_id: int | None,
    owner_is_active: bool,
    effective_acl_id: uuid.UUID | None,
    admin_acl_ids: set[uuid.UUID],
) -> bool:
    if (
        not user
        or not getattr(user, "is_authenticated", False)
        or not getattr(user, "is_active", False)
    ):
        return False
    if getattr(user, "is_superuser", False):
        return True
    if kind == "original_image":
        # 元画像はリストを持たないため、現 owner 本人（有効ユーザー）またはスーパーユーザーのみ（§9.2.2(2)(e)）
        return owner_id == user.pk and owner_is_active

    # 退職済み・未設定は ACL 管理者（または SU）のみ。現 owner が有効な場合は owner 本人も可（§9.2.2(4)）
    is_acl_admin = effective_acl_id is not None and effective_acl_id in admin_acl_ids
    if owner_id is None or not owner_is_active:
        return is_acl_admin
    return is_acl_admin or owner_id == user.pk


def _format_owner_label(owner) -> str:
    if owner is None:
        return "未設定"
    suffix = "（無効/退職）" if not owner.is_active else ""
    return f"{owner.display_name} (@{owner.username}){suffix}"


def _build_deal_item(deal: Deal, editors_by_acl: dict[uuid.UUID, set[int]]) -> ProblematicOwnerItem:
    acl_id = deal.deal_list.access_list_id if deal.deal_list_id else None
    acl_name = deal.deal_list.access_list.name if deal.deal_list_id else "-"
    list_name = deal.deal_list.name if deal.deal_list_id else "-"
    issue_code = "empty_owner" if deal.owner_id is None else "retired_owner"
    stage_label = deal.get_stage_display()
    status_label = f"{stage_label} / アーカイブ" if deal.is_archived else stage_label
    return ProblematicOwnerItem(
        kind="deal",
        kind_label=OWNER_KIND_LABELS["deal"],
        pk=str(deal.pk),
        token=f"deal:{deal.pk}",
        title=deal.name,
        status_label=status_label,
        is_archived=bool(deal.is_archived),
        current_owner_id=deal.owner_id,
        current_owner_label=_format_owner_label(deal.owner),
        current_owner_is_active=bool(deal.owner and deal.owner.is_active),
        issue_code=issue_code,
        issue_label=ISSUE_REASON_LABELS[issue_code],
        effective_list_name=f"案件リスト: {list_name}",
        effective_access_list_id=acl_id,
        effective_access_list_name=acl_name,
        effective_editor_count=len(editors_by_acl.get(acl_id, set())) if acl_id else 0,
        detail_url=reverse("deals:deal_detail", kwargs={"pk": deal.pk}),
    )


def _build_doc_item(kind: str, doc, editors_by_acl: dict[uuid.UUID, set[int]]) -> ProblematicOwnerItem:
    if doc.quotation_list_id is not None:
        list_name = f"見積リスト: {doc.quotation_list.name}"
        acl = doc.quotation_list.access_list
    elif doc.deal_id is not None and doc.deal.deal_list_id is not None:
        list_name = f"案件リスト（連動）: {doc.deal.deal_list.name}"
        acl = doc.deal.deal_list.access_list
    else:
        list_name = "-"
        acl = None
    acl_id = acl.pk if acl is not None else None
    acl_name = acl.name if acl is not None else "-"
    issue_code = (
        "retired_owner"
        if (doc.owner is None or not doc.owner.is_active)
        else "temp_superuser_owner"
    )
    st = doc.get_status_display()
    status_label = f"{st} / アーカイブ" if doc.is_archived else st
    url_name = "quotations:quotation_detail" if kind == "quotation" else "quotations:invoice_detail"
    return ProblematicOwnerItem(
        kind=kind,
        kind_label=OWNER_KIND_LABELS[kind],
        pk=str(doc.pk),
        token=f"{kind}:{doc.pk}",
        title=f"{doc.number} {doc.title}".strip(),
        status_label=status_label,
        is_archived=bool(doc.is_archived),
        current_owner_id=doc.owner_id,
        current_owner_label=_format_owner_label(doc.owner),
        current_owner_is_active=bool(doc.owner and doc.owner.is_active),
        issue_code=issue_code,
        issue_label=ISSUE_REASON_LABELS[issue_code],
        effective_list_name=list_name,
        effective_access_list_id=acl_id,
        effective_access_list_name=acl_name,
        effective_editor_count=len(editors_by_acl.get(acl_id, set())) if acl_id else 0,
        detail_url=reverse(url_name, kwargs={"pk": doc.pk}),
    )


def _build_campaign_item(
    campaign: Campaign, editors_by_acl: dict[uuid.UUID, set[int]]
) -> ProblematicOwnerItem:
    acl = campaign.campaign_list.access_list if campaign.campaign_list_id else None
    acl_id = acl.pk if acl is not None else None
    acl_name = acl.name if acl is not None else "-"
    list_name = campaign.campaign_list.name if campaign.campaign_list_id else "-"
    st = campaign.get_status_display()
    status_label = f"{st} / アーカイブ" if campaign.is_archived else st
    return ProblematicOwnerItem(
        kind="campaign",
        kind_label=OWNER_KIND_LABELS["campaign"],
        pk=str(campaign.pk),
        token=f"campaign:{campaign.pk}",
        title=campaign.name,
        status_label=status_label,
        is_archived=bool(campaign.is_archived),
        current_owner_id=campaign.owner_id,
        current_owner_label=_format_owner_label(campaign.owner),
        current_owner_is_active=bool(campaign.owner and campaign.owner.is_active),
        issue_code="retired_owner",
        issue_label=ISSUE_REASON_LABELS["retired_owner"],
        effective_list_name=f"キャンペーンリスト: {list_name}",
        effective_access_list_id=acl_id,
        effective_access_list_name=acl_name,
        effective_editor_count=len(editors_by_acl.get(acl_id, set())) if acl_id else 0,
        detail_url=reverse("mailings:campaign_detail", kwargs={"pk": campaign.pk}),
    )


def _build_activity_item(
    act: Activity, editors_by_acl: dict[uuid.UUID, set[int]]
) -> ProblematicOwnerItem:
    if act.activity_list_id is not None:
        list_name = f"活動リスト: {act.activity_list.name}"
        acl = act.activity_list.access_list
    elif act.deal_id is not None and act.deal.deal_list_id is not None:
        list_name = f"案件リスト（連動）: {act.deal.deal_list.name}"
        acl = act.deal.deal_list.access_list
    elif act.campaign_id is not None and act.campaign.campaign_list_id is not None:
        list_name = f"キャンペーンリスト（連動）: {act.campaign.campaign_list.name}"
        acl = act.campaign.campaign_list.access_list
    else:
        list_name = "-"
        acl = None
    acl_id = acl.pk if acl is not None else None
    acl_name = acl.name if acl is not None else "-"
    type_label = act.get_activity_type_display()
    status_label = f"{type_label} / アーカイブ" if act.is_archived else type_label
    title = (act.title or "").strip() or f"{type_label} ({act.occurred_at:%Y-%m-%d})"
    return ProblematicOwnerItem(
        kind="activity",
        kind_label=OWNER_KIND_LABELS["activity"],
        pk=str(act.pk),
        token=f"activity:{act.pk}",
        title=title,
        status_label=status_label,
        is_archived=bool(act.is_archived),
        current_owner_id=act.owner_id,
        current_owner_label=_format_owner_label(act.owner),
        current_owner_is_active=bool(act.owner and act.owner.is_active),
        issue_code="retired_owner",
        issue_label=ISSUE_REASON_LABELS["retired_owner"],
        effective_list_name=list_name,
        effective_access_list_id=acl_id,
        effective_access_list_name=acl_name,
        effective_editor_count=len(editors_by_acl.get(acl_id, set())) if acl_id else 0,
        detail_url=reverse("activities:activity_detail", kwargs={"pk": act.pk}),
    )


def _build_original_item(oi: OriginalImage) -> ProblematicOwnerItem:
    uploader = oi.user.username if oi.user else "不明"
    return ProblematicOwnerItem(
        kind="original_image",
        kind_label=OWNER_KIND_LABELS["original_image"],
        pk=str(oi.pk),
        token=f"original_image:{oi.pk}",
        title=f"元画像 {str(oi.pk)[:8]}（アップロード: {uploader}）",
        status_label=oi.get_status_display(),
        is_archived=False,
        current_owner_id=oi.owner_id,
        current_owner_label=_format_owner_label(oi.owner),
        current_owner_is_active=bool(oi.owner and oi.owner.is_active),
        issue_code="retired_owner",
        issue_label=ISSUE_REASON_LABELS["retired_owner"],
        effective_list_name="（リストなし・スーパーユーザーのみ変更可）",
        effective_access_list_id=None,
        effective_access_list_name="-",
        effective_editor_count=None,
        detail_url=reverse("originals:original_detail", kwargs={"pk": oi.pk}),
    )


def _build_event_item(
    event: Event, editors_by_acl: dict[uuid.UUID, set[int]]
) -> ProblematicOwnerItem:
    acl = event.calendar.access_list
    start = timezone.localtime(event.start_at)
    return ProblematicOwnerItem(
        kind="event",
        kind_label=OWNER_KIND_LABELS["event"],
        pk=str(event.pk),
        token=f"event:{event.pk}",
        title=event.title,
        status_label=f"{start:%Y-%m-%d}",
        is_archived=False,
        current_owner_id=event.owner_id,
        current_owner_label=_format_owner_label(event.owner),
        current_owner_is_active=bool(event.owner and event.owner.is_active),
        issue_code="retired_owner",
        issue_label=ISSUE_REASON_LABELS["retired_owner"],
        effective_list_name=f"カレンダー: {event.calendar.name}",
        effective_access_list_id=acl.pk,
        effective_access_list_name=acl.name,
        effective_editor_count=len(editors_by_acl.get(acl.pk, set())),
        detail_url=reverse("schedules:event_detail", kwargs={"pk": event.pk}),
    )


def _build_reservation_item(
    reservation: Reservation, editors_by_acl: dict[uuid.UUID, set[int]]
) -> ProblematicOwnerItem:
    facility_list = reservation.facility.facility_list
    acl = facility_list.access_list
    start = timezone.localtime(reservation.start_at)
    return ProblematicOwnerItem(
        kind="reservation",
        kind_label=OWNER_KIND_LABELS["reservation"],
        pk=str(reservation.pk),
        token=f"reservation:{reservation.pk}",
        title=f"{reservation.facility.name}：{reservation.title}",
        status_label=f"{start:%Y-%m-%d}",
        is_archived=False,
        current_owner_id=reservation.owner_id,
        current_owner_label=_format_owner_label(reservation.owner),
        current_owner_is_active=bool(reservation.owner and reservation.owner.is_active),
        issue_code="retired_owner",
        issue_label=ISSUE_REASON_LABELS["retired_owner"],
        effective_list_name=f"施設リスト: {facility_list.name}",
        effective_access_list_id=acl.pk,
        effective_access_list_name=acl.name,
        effective_editor_count=len(editors_by_acl.get(acl.pk, set())),
        detail_url=reverse("facilities:reservation_detail", kwargs={"pk": reservation.pk}),
    )


def _build_task_item(
    task: Task, editors_by_acl: dict[uuid.UUID, set[int]]
) -> ProblematicOwnerItem:
    acl = task.task_list.access_list
    if task.completed_at is not None:
        status_label = "完了"
    elif task.due_date is not None:
        status_label = f"期限 {task.due_date:%Y-%m-%d}"
    else:
        status_label = "期限なし"
    return ProblematicOwnerItem(
        kind="task",
        kind_label=OWNER_KIND_LABELS["task"],
        pk=str(task.pk),
        token=f"task:{task.pk}",
        title=task.title,
        status_label=status_label,
        is_archived=False,
        current_owner_id=task.owner_id,
        current_owner_label=_format_owner_label(task.owner),
        current_owner_is_active=bool(task.owner and task.owner.is_active),
        issue_code="retired_owner",
        issue_label=ISSUE_REASON_LABELS["retired_owner"],
        effective_list_name=f"タスクリスト: {task.task_list.name}",
        effective_access_list_id=acl.pk,
        effective_access_list_name=acl.name,
        effective_editor_count=len(editors_by_acl.get(acl.pk, set())),
        detail_url=reverse("tasks:task_detail", kwargs={"pk": task.pk}),
    )


def _collect_all_problematic_raw():
    confirmed_ids = _confirmed_document_ids()

    deals = list(
        Deal.objects.filter(Q(owner__isnull=True) | Q(owner__is_active=False))
        .select_related("owner", "deal_list__access_list")
        .order_by("name", "pk")
    )

    q_candidates = list(
        Quotation.objects.filter(
            Q(owner__is_active=False) | Q(created_by__isnull=True, owner__is_superuser=True)
        )
        .select_related("owner", "quotation_list__access_list", "deal__deal_list__access_list")
        .order_by("-issued_on", "number", "pk")
    )
    quotations = [
        q
        for q in q_candidates
        if (q.owner is None or not q.owner.is_active)
        or str(q.pk) not in confirmed_ids["quotation"]
    ]

    i_candidates = list(
        Invoice.objects.filter(
            Q(owner__is_active=False) | Q(created_by__isnull=True, owner__is_superuser=True)
        )
        .select_related("owner", "quotation_list__access_list", "deal__deal_list__access_list")
        .order_by("-issued_on", "number", "pk")
    )
    invoices = [
        inv
        for inv in i_candidates
        if (inv.owner is None or not inv.owner.is_active)
        or str(inv.pk) not in confirmed_ids["invoice"]
    ]

    campaigns = list(
        Campaign.objects.filter(owner__is_active=False)
        .select_related("owner", "campaign_list__access_list")
        .order_by("-created_at", "name", "pk")
    )

    activities = list(
        Activity.objects.filter(owner__is_active=False)
        .select_related(
            "owner",
            "activity_list__access_list",
            "deal__deal_list__access_list",
            "campaign__campaign_list__access_list",
        )
        .order_by("-occurred_at", "pk")
    )

    originals = list(
        OriginalImage.objects.filter(owner__is_active=False)
        .select_related("owner", "user")
        .order_by("-created_at", "pk")
    )

    events = list(
        Event.objects.filter(owner__is_active=False)
        .select_related("owner", "calendar__access_list")
        .order_by("-start_at", "pk")
    )

    reservations = list(
        Reservation.objects.filter(owner__is_active=False, event__isnull=True)
        .select_related("owner", "facility__facility_list__access_list")
        .order_by("-start_at", "pk")
    )

    tasks = list(
        Task.objects.filter(owner__is_active=False, parent__isnull=True)
        .select_related("owner", "task_list__access_list")
        .order_by("-created_at", "pk")
    )

    return (
        deals,
        quotations,
        invoices,
        campaigns,
        activities,
        originals,
        events,
        reservations,
        tasks,
    )


def get_problematic_owner_counts() -> dict[str, int]:
    """§9.2.2 (a)〜(e) の問題レコード件数を種別ごとに返す（全体件数）。"""
    deals, quotations, invoices, campaigns, activities, originals, events, reservations, tasks = (
        _collect_all_problematic_raw()
    )
    return {
        "deal": len(deals),
        "quotation": len(quotations),
        "invoice": len(invoices),
        "campaign": len(campaigns),
        "activity": len(activities),
        "original_image": len(originals),
        "event": len(events),
        "reservation": len(reservations),
        "task": len(tasks),
    }


def list_problematic_owner_items(
    user,
    *,
    kind_filter: str = "",
    issue_filter: str = "",
    archive_filter: str = "",
) -> list[ProblematicOwnerItem]:
    """操作者 user が付け替え権限を持つ問題レコード一覧を返す（§9.2.2）。"""
    if (
        not user
        or not getattr(user, "is_authenticated", False)
        or not getattr(user, "is_active", False)
    ):
        return []

    deals, quotations, invoices, campaigns, activities, originals, events, reservations, tasks = (
        _collect_all_problematic_raw()
    )

    acl_ids: set[uuid.UUID] = set()
    for task in tasks:
        acl_ids.add(task.task_list.access_list_id)
    for reservation in reservations:
        acl_ids.add(reservation.facility.facility_list.access_list_id)
    for event in events:
        acl_ids.add(event.calendar.access_list_id)
    for d in deals:
        if d.deal_list_id:
            acl_ids.add(d.deal_list.access_list_id)
    for doc in [*quotations, *invoices]:
        if doc.quotation_list_id:
            acl_ids.add(doc.quotation_list.access_list_id)
        elif doc.deal_id and doc.deal.deal_list_id:
            acl_ids.add(doc.deal.deal_list.access_list_id)
    for c in campaigns:
        if c.campaign_list_id:
            acl_ids.add(c.campaign_list.access_list_id)
    for act in activities:
        if act.activity_list_id:
            acl_ids.add(act.activity_list.access_list_id)
        elif act.deal_id and act.deal.deal_list_id:
            acl_ids.add(act.deal.deal_list.access_list_id)
        elif act.campaign_id and act.campaign.campaign_list_id:
            acl_ids.add(act.campaign.campaign_list.access_list_id)

    editors_by_acl = _editor_user_ids_by_acl(acl_ids)
    admin_acl_ids = (
        set()
        if getattr(user, "is_superuser", False)
        else AccessListService.administrable_access_list_ids(user)
    )

    items: list[ProblematicOwnerItem] = []
    for d in deals:
        items.append(_build_deal_item(d, editors_by_acl))
    for q in quotations:
        items.append(_build_doc_item("quotation", q, editors_by_acl))
    for inv in invoices:
        items.append(_build_doc_item("invoice", inv, editors_by_acl))
    for c in campaigns:
        items.append(_build_campaign_item(c, editors_by_acl))
    for act in activities:
        items.append(_build_activity_item(act, editors_by_acl))
    for oi in originals:
        items.append(_build_original_item(oi))
    for event in events:
        items.append(_build_event_item(event, editors_by_acl))
    for reservation in reservations:
        items.append(_build_reservation_item(reservation, editors_by_acl))
    for task in tasks:
        items.append(_build_task_item(task, editors_by_acl))

    filtered: list[ProblematicOwnerItem] = []
    for item in items:
        if not _can_user_reassign_raw(
            user,
            kind=item.kind,
            owner_id=item.current_owner_id,
            owner_is_active=item.current_owner_is_active,
            effective_acl_id=item.effective_access_list_id,
            admin_acl_ids=admin_acl_ids,
        ):
            continue
        if kind_filter and item.kind != kind_filter:
            continue
        if issue_filter and item.issue_code != issue_filter:
            continue
        if archive_filter == "active" and item.is_archived:
            continue
        if archive_filter == "archived" and not item.is_archived:
            continue
        filtered.append(item)

    return filtered


def _fetch_objects_by_tokens(tokens: list[str]) -> list[tuple[str, Any]]:
    parsed = [parse_record_token(t) for t in tokens]
    # 重複トークン排除（入力順維持）
    seen: set[tuple[str, str]] = set()
    unique_parsed: list[tuple[str, str]] = []
    for k, pk in parsed:
        if (k, pk) not in seen:
            seen.add((k, pk))
            unique_parsed.append((k, pk))

    ids_by_kind: dict[str, list[str]] = {}
    for k, pk in unique_parsed:
        ids_by_kind.setdefault(k, []).append(pk)

    fetched: dict[tuple[str, str], Any] = {}
    if "deal" in ids_by_kind:
        for obj in Deal.objects.filter(pk__in=ids_by_kind["deal"]).select_related(
            "owner", "deal_list__access_list"
        ):
            fetched[("deal", str(obj.pk))] = obj
    if "quotation" in ids_by_kind:
        for obj in Quotation.objects.filter(pk__in=ids_by_kind["quotation"]).select_related(
            "owner", "quotation_list__access_list", "deal__deal_list__access_list"
        ):
            fetched[("quotation", str(obj.pk))] = obj
    if "invoice" in ids_by_kind:
        for obj in Invoice.objects.filter(pk__in=ids_by_kind["invoice"]).select_related(
            "owner", "quotation_list__access_list", "deal__deal_list__access_list"
        ):
            fetched[("invoice", str(obj.pk))] = obj
    if "campaign" in ids_by_kind:
        for obj in Campaign.objects.filter(pk__in=ids_by_kind["campaign"]).select_related(
            "owner", "campaign_list__access_list"
        ):
            fetched[("campaign", str(obj.pk))] = obj
    if "activity" in ids_by_kind:
        for obj in Activity.objects.filter(pk__in=ids_by_kind["activity"]).select_related(
            "owner",
            "activity_list__access_list",
            "deal__deal_list__access_list",
            "campaign__campaign_list__access_list",
        ):
            fetched[("activity", str(obj.pk))] = obj
    if "original_image" in ids_by_kind:
        for obj in OriginalImage.objects.filter(pk__in=ids_by_kind["original_image"]).select_related(
            "owner", "user"
        ):
            fetched[("original_image", str(obj.pk))] = obj
    if "event" in ids_by_kind:
        for obj in Event.objects.filter(pk__in=ids_by_kind["event"]).select_related(
            "owner", "calendar__access_list"
        ):
            fetched[("event", str(obj.pk))] = obj
    if "reservation" in ids_by_kind:
        for obj in Reservation.objects.filter(
            pk__in=ids_by_kind["reservation"], event__isnull=True
        ).select_related("owner", "facility__facility_list__access_list"):
            fetched[("reservation", str(obj.pk))] = obj
    if "task" in ids_by_kind:
        for obj in Task.objects.filter(
            pk__in=ids_by_kind["task"], parent__isnull=True
        ).select_related("owner", "task_list__access_list"):
            fetched[("task", str(obj.pk))] = obj

    ordered: list[tuple[str, Any]] = []
    for k, pk in unique_parsed:
        if (k, pk) not in fetched:
            raise ValidationError(f"選択されたレコードが見つかりません（{OWNER_KIND_LABELS[k]}: {pk}）。")
        ordered.append((k, fetched[(k, pk)]))
    return ordered


def _is_problematic_object(kind: str, obj, confirmed_ids: dict[str, set[str]]) -> bool:
    if kind == "deal":
        return obj.owner_id is None or (obj.owner is not None and not obj.owner.is_active)
    if kind in ("quotation", "invoice"):
        if obj.owner is None or not obj.owner.is_active:
            return True
        return (
            obj.created_by_id is None
            and bool(obj.owner and obj.owner.is_superuser)
            and str(obj.pk) not in confirmed_ids[kind]
        )
    return obj.owner is None or not obj.owner.is_active


def _build_item_for_obj(
    kind: str, obj, editors_by_acl: dict[uuid.UUID, set[int]]
) -> ProblematicOwnerItem:
    if kind == "deal":
        return _build_deal_item(obj, editors_by_acl)
    if kind in ("quotation", "invoice"):
        return _build_doc_item(kind, obj, editors_by_acl)
    if kind == "campaign":
        return _build_campaign_item(obj, editors_by_acl)
    if kind == "activity":
        return _build_activity_item(obj, editors_by_acl)
    if kind == "original_image":
        return _build_original_item(obj)
    if kind == "event":
        return _build_event_item(obj, editors_by_acl)
    if kind == "reservation":
        return _build_reservation_item(obj, editors_by_acl)
    if kind == "task":
        return _build_task_item(obj, editors_by_acl)
    raise ValidationError("不正なレコード種別です。")


def build_bulk_reassign_plan(
    *,
    operator,
    tokens: list[str],
    new_owner,
) -> BulkReassignPlan:
    """選択レコードの権限・編集者0人・移行先権限を検証し、確認画面用の計画を返す（§9.2.2(3)〜(5)）。"""
    if not tokens:
        raise ValidationError("付け替えるレコードを1件以上選択してください。")
    if new_owner is None or not getattr(new_owner, "is_active", False):
        raise ValidationError("付け替え先には有効なユーザーを選択してください。")
    if is_roleless_active_user(new_owner):
        raise ValidationError("ロールが設定されていないユーザーは新しい担当者に指定できません。")

    records = _fetch_objects_by_tokens(tokens)
    confirmed_ids = _confirmed_document_ids()

    acl_ids: set[uuid.UUID] = set()
    for kind, obj in records:
        if kind == "deal" and obj.deal_list_id:
            acl_ids.add(obj.deal_list.access_list_id)
        elif kind == "event":
            acl_ids.add(obj.calendar.access_list_id)
        elif kind == "reservation":
            acl_ids.add(obj.facility.facility_list.access_list_id)
        elif kind == "task":
            acl_ids.add(obj.task_list.access_list_id)
        elif kind in ("quotation", "invoice"):
            if obj.quotation_list_id:
                acl_ids.add(obj.quotation_list.access_list_id)
            elif obj.deal_id and obj.deal.deal_list_id:
                acl_ids.add(obj.deal.deal_list.access_list_id)
        elif kind == "campaign" and obj.campaign_list_id:
            acl_ids.add(obj.campaign_list.access_list_id)
        elif kind == "activity":
            if obj.activity_list_id:
                acl_ids.add(obj.activity_list.access_list_id)
            elif obj.deal_id and obj.deal.deal_list_id:
                acl_ids.add(obj.deal.deal_list.access_list_id)
            elif obj.campaign_id and obj.campaign.campaign_list_id:
                acl_ids.add(obj.campaign.campaign_list.access_list_id)

    editors_by_acl = _editor_user_ids_by_acl(acl_ids)
    admin_acl_ids = (
        set()
        if getattr(operator, "is_superuser", False)
        else AccessListService.administrable_access_list_ids(operator)
    )

    plan = BulkReassignPlan(new_owner=new_owner)
    for kind, obj in records:
        if not _is_problematic_object(kind, obj, confirmed_ids):
            raise ValidationError("問題のある担当者レコード以外のレコードが含まれています。")

        item = _build_item_for_obj(kind, obj, editors_by_acl)
        if not _can_user_reassign_raw(
            operator,
            kind=kind,
            owner_id=item.current_owner_id,
            owner_is_active=item.current_owner_is_active,
            effective_acl_id=item.effective_access_list_id,
            admin_acl_ids=admin_acl_ids,
        ):
            raise PermissionDenied(
                f"「{item.title}」の担当者を変更する権限がありません。"
            )

        if kind != "original_image":
            acl_id = item.effective_access_list_id
            editor_ids = editors_by_acl.get(acl_id, set()) if acl_id is not None else set()
            if not editor_ids:
                plan.zero_editor_items.append(
                    (
                        item,
                        f"「{item.effective_list_name}」（ACL: {item.effective_access_list_name}）に"
                        "編集者以上が1人もいません。先にACLに編集者を追加してください。",
                    )
                )
                continue
            if new_owner.pk not in editor_ids:
                plan.excluded_items.append(
                    (
                        item,
                        f"移行先「{new_owner.display_name}」が「{item.effective_list_name}」の編集者以上ではありません。",
                    )
                )
                continue

        if item.current_owner_id == new_owner.pk and item.issue_code != "temp_superuser_owner":
            plan.excluded_items.append((item, "現在と同じ担当者が指定されています。"))
            continue

        plan.valid_items.append(item)

    return plan


def execute_bulk_reassign(
    *,
    operator,
    tokens: list[str],
    new_owner,
) -> BulkReassignExecutionResult:
    """1 トランザクションで選択レコードの担当者を付け替え、集約 ActionLog を1件記録する（§9.2.2(3)）。"""
    User = get_user_model()
    with transaction.atomic():
        if new_owner is None or not getattr(new_owner, "is_active", False):
            raise ValidationError("付け替え先には有効なユーザーを選択してください。")
        if is_roleless_active_user(new_owner):
            raise ValidationError("ロールが設定されていないユーザーは新しい担当者に指定できません。")
        locked_new_owner = User.objects.filter(eligible_active_user_q(), pk=new_owner.pk).first()
        if locked_new_owner is None:
            raise ValidationError("付け替え先にはロールが設定された有効なユーザーを選択してください。")

        plan = build_bulk_reassign_plan(
            operator=operator,
            tokens=tokens,
            new_owner=locked_new_owner,
        )
        if plan.has_zero_editor_list:
            raise ValidationError(
                "編集者以上が0人のリストが含まれているため実行できません。先にACLに編集者を追加してください。"
            )
        if not plan.valid_items:
            raise ValidationError("付け替え可能なレコードがありません。")

        updated_records_meta: list[dict[str, str]] = []
        counts_by_kind: dict[str, int] = {}

        valid_tokens = [item.token for item in plan.valid_items]
        valid_pairs = [parse_record_token(t) for t in valid_tokens]
        ids_by_kind: dict[str, list[str]] = {}
        for k, pk in valid_pairs:
            ids_by_kind.setdefault(k, []).append(pk)

        if "deal" in ids_by_kind:
            for deal in Deal.objects.select_for_update().filter(pk__in=ids_by_kind["deal"]):
                old_id = deal.owner_id
                deal.deal_users.filter(user=locked_new_owner).delete()
                deal.owner = locked_new_owner
                deal.updated_by = operator
                deal.save(update_fields=["owner", "updated_by", "updated_at"])
                counts_by_kind["deal"] = counts_by_kind.get("deal", 0) + 1
                updated_records_meta.append(
                    {"kind": "deal", "id": str(deal.pk), "old_owner_id": str(old_id) if old_id else ""}
                )

        if "quotation" in ids_by_kind:
            for q in Quotation.objects.select_for_update().filter(pk__in=ids_by_kind["quotation"]):
                old_id = q.owner_id
                q.owner = locked_new_owner
                q.save(update_fields=["owner", "updated_at"])
                counts_by_kind["quotation"] = counts_by_kind.get("quotation", 0) + 1
                updated_records_meta.append(
                    {"kind": "quotation", "id": str(q.pk), "old_owner_id": str(old_id) if old_id else ""}
                )

        if "invoice" in ids_by_kind:
            for inv in Invoice.objects.select_for_update().filter(pk__in=ids_by_kind["invoice"]):
                old_id = inv.owner_id
                inv.owner = locked_new_owner
                inv.save(update_fields=["owner", "updated_at"])
                counts_by_kind["invoice"] = counts_by_kind.get("invoice", 0) + 1
                updated_records_meta.append(
                    {"kind": "invoice", "id": str(inv.pk), "old_owner_id": str(old_id) if old_id else ""}
                )

        if "campaign" in ids_by_kind:
            for camp in Campaign.objects.select_for_update().filter(pk__in=ids_by_kind["campaign"]):
                old_id = camp.owner_id
                camp.owner = locked_new_owner
                camp.save(update_fields=["owner", "updated_at"])
                counts_by_kind["campaign"] = counts_by_kind.get("campaign", 0) + 1
                updated_records_meta.append(
                    {"kind": "campaign", "id": str(camp.pk), "old_owner_id": str(old_id) if old_id else ""}
                )

        if "activity" in ids_by_kind:
            for act in Activity.objects.select_for_update().filter(pk__in=ids_by_kind["activity"]):
                old_id = act.owner_id
                act.owner = locked_new_owner
                act.save(update_fields=["owner", "updated_at"])
                counts_by_kind["activity"] = counts_by_kind.get("activity", 0) + 1
                updated_records_meta.append(
                    {"kind": "activity", "id": str(act.pk), "old_owner_id": str(old_id) if old_id else ""}
                )

        if "original_image" in ids_by_kind:
            for oi in OriginalImage.objects.select_for_update().filter(pk__in=ids_by_kind["original_image"]):
                old_id = oi.owner_id
                oi.owner = locked_new_owner
                oi.save(update_fields=["owner", "updated_at"])
                counts_by_kind["original_image"] = counts_by_kind.get("original_image", 0) + 1
                updated_records_meta.append(
                    {"kind": "original_image", "id": str(oi.pk), "old_owner_id": str(old_id) if old_id else ""}
                )

        if "event" in ids_by_kind:
            for event_id in ids_by_kind["event"]:
                event = lock_event_for_write(event_id)
                old_id = event.owner_id
                event.owner = locked_new_owner
                event.updated_by = operator
                event.save(update_fields=["owner", "updated_by", "updated_at"])
                facility_services = get_facility_services()
                if facility_services is not None:
                    facility_services.follow_event_owner(event)
                counts_by_kind["event"] = counts_by_kind.get("event", 0) + 1
                updated_records_meta.append(
                    {"kind": "event", "id": str(event.pk), "old_owner_id": str(old_id) if old_id else ""}
                )

        if "reservation" in ids_by_kind:
            for reservation in Reservation.objects.select_for_update().filter(
                pk__in=ids_by_kind["reservation"], event__isnull=True
            ):
                old_id = reservation.owner_id
                reservation.owner = locked_new_owner
                reservation.save(update_fields=["owner", "updated_at"])
                counts_by_kind["reservation"] = counts_by_kind.get("reservation", 0) + 1
                updated_records_meta.append(
                    {
                        "kind": "reservation",
                        "id": str(reservation.pk),
                        "old_owner_id": str(old_id) if old_id else "",
                    }
                )

        if "task" in ids_by_kind:
            for task_id in ids_by_kind["task"]:
                task = lock_task_for_owner_transfer(task_id)
                old_id = task.owner_id
                task.owner = locked_new_owner
                task.updated_by = operator
                task.save(update_fields=["owner", "updated_by", "updated_at"])
                counts_by_kind["task"] = counts_by_kind.get("task", 0) + 1
                updated_records_meta.append(
                    {"kind": "task", "id": str(task.pk), "old_owner_id": str(old_id) if old_id else ""}
                )

        log = ActionLog.record(
            user=operator,
            action="bulk_owner_changed",
            object_repr=f"担当者一括付け替え（{len(updated_records_meta)}件 → {locked_new_owner.username}）",
            data={
                "new_owner_id": str(locked_new_owner.pk),
                "new_owner_username": locked_new_owner.username,
                "total_count": len(updated_records_meta),
                "counts_by_kind": counts_by_kind,
                "excluded_count": len(plan.excluded_items),
                "updated_items": updated_records_meta,
            },
        )

        return BulkReassignExecutionResult(
            new_owner=locked_new_owner,
            updated_count=len(updated_records_meta),
            counts_by_kind=counts_by_kind,
            action_log=log,
        )
