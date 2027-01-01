"""既存テストおよび管理コマンドで Deal / Person を生成する際の共通ヘルパー。"""

from __future__ import annotations

from django.core.signals import request_finished
from django.db import close_old_connections
from django.utils import timezone

from accounts.models import CustomUser
from activities.models import Activity, ActivityList
from deals.models import Deal, DealList
from facilities.models import FacilityList
from mailings.models import Campaign, CampaignList, EmailTemplate
from permissions.models import AccessList, AclPermissionLevel
from permissions.services import AccessListService
from persons.models import Person, PersonList
from quotations.models import Invoice, Quotation, QuotationList
from schedules.models import Calendar
from tasks.models import TaskList


def close_response(response) -> None:
    """テストクライアントが返した FileResponse を、DB 接続を閉じずに閉じる。

    そのまま response.close() を呼ぶと request_finished で close_old_connections が動き、
    PostgreSQL では TestCase のトランザクション内の接続が閉じられてしまう。
    django.test.Client が通常の応答を閉じるときと同じく、その間だけシグナルを外す。
    """
    request_finished.disconnect(close_old_connections)
    try:
        response.close()
    finally:
        request_finished.connect(close_old_connections)


def _get_or_create_helper_admin() -> CustomUser:
    su = (
        CustomUser.objects.filter(is_superuser=True, is_active=True)
        .order_by("id")
        .first()
    )
    if su is not None:
        return su
    existing = CustomUser.objects.filter(username="__acl_test_admin").first()
    if existing is not None:
        if not existing.is_active or not existing.is_superuser:
            existing.is_active = True
            existing.is_superuser = True
            existing.save(update_fields=["is_active", "is_superuser"])
        return existing
    return CustomUser.objects.create_superuser(
        username="__acl_test_admin",
        email="",
        password="x",
    )


def get_or_create_test_acl(
    *,
    name: str = "テスト全社編集ACL",
    created_by: CustomUser | None = None,
) -> AccessList:
    """テスト用の全ユーザー編集可能 ACL を取得または作成する。"""
    acl = AccessList.objects.filter(name=name).first()
    if acl is not None:
        return acl
    owner = created_by or _get_or_create_helper_admin()
    res = AccessListService.create_access_list(
        name=name,
        created_by=owner,
        description="テスト共通の全ユーザー編集可能アクセスリスト",
        entries=[
            {
                "order": 1,
                "permission_level": AclPermissionLevel.ADMIN,
                "target": owner,
            },
            {
                "order": 2,
                "permission_level": AclPermissionLevel.EDITOR,
                "is_all_users": True,
            },
        ],
        enforce_permissions=False,
    )
    return res.access_list


def get_or_create_test_deal_list(
    *,
    name: str = "テスト案件リスト",
    created_by: CustomUser | None = None,
    access_list: AccessList | None = None,
    edit_scope: str = DealList.EditScope.ALL_EDITORS,
    is_disabled: bool = False,
) -> DealList:
    """テスト用の DealList を取得または作成する（既存の有効リストがあれば非デフォルト優先・既定は全員編集可）。"""
    existing = DealList.objects.filter(name=name).first()
    if existing is not None:
        return existing
    owner = created_by or _get_or_create_helper_admin()
    acl = access_list or get_or_create_test_acl(created_by=owner)
    return DealList.objects.create(
        name=name,
        access_list=acl,
        edit_scope=edit_scope,
        is_disabled=is_disabled,
        is_default=False,
        created_by=owner,
    )


def get_or_create_test_person_list(
    *,
    name: str = "テストパーソンリスト",
    created_by: CustomUser | None = None,
    access_list: AccessList | None = None,
    edit_scope: str = PersonList.EditScope.ALL_EDITORS,
    is_disabled: bool = False,
) -> PersonList:
    """テスト用の PersonList を取得または作成する。"""
    existing = PersonList.objects.filter(name=name).first()
    if existing is not None:
        return existing
    owner = created_by or _get_or_create_helper_admin()
    acl = access_list or get_or_create_test_acl(created_by=owner)
    return PersonList.objects.create(
        name=name,
        access_list=acl,
        edit_scope=edit_scope,
        is_disabled=is_disabled,
        is_default=False,
        created_by=owner,
    )


def create_test_deal(**kwargs) -> Deal:
    """deal_list 未指定時にテスト用 DealList を自動補完して Deal を作成する。"""
    if "deal_list" not in kwargs and "deal_list_id" not in kwargs:
        kwargs["deal_list"] = get_or_create_test_deal_list()
    return Deal.objects.create(**kwargs)


def create_test_person(**kwargs) -> Person:
    """person_list 未指定時にテスト用 PersonList を自動補完して Person を作成する。"""
    if "person_list" not in kwargs and "person_list_id" not in kwargs:
        kwargs["person_list"] = get_or_create_test_person_list()
    return Person.objects.create(**kwargs)


def create_restricted_acl(
    owner: CustomUser,
    *,
    name: str | None = None,
    extra_viewers: tuple[CustomUser, ...] | list[CustomUser] = (),
) -> AccessList:
    """指定ユーザーのみが管理・閲覧できる限定 ACL を作成する。"""
    acl_name = name or f"__restricted_acl_{owner.username}_{AccessList.objects.count() + 1}"
    entries: list[dict] = [
        {
            "order": 1,
            "permission_level": AclPermissionLevel.ADMIN,
            "target": owner,
        },
    ]
    for idx, viewer in enumerate(extra_viewers, start=2):
        if viewer.pk != owner.pk:
            entries.append(
                {
                    "order": idx,
                    "permission_level": AclPermissionLevel.VIEWER,
                    "target": viewer,
                }
            )
    res = AccessListService.create_access_list(
        name=acl_name,
        created_by=owner,
        description="テスト用の限定アクセスリスト",
        entries=entries,
        enforce_permissions=False,
    )
    return res.access_list


def create_restricted_deal_list(
    owner: CustomUser,
    *,
    name: str | None = None,
    edit_scope: str = DealList.EditScope.ALL_EDITORS,
    extra_viewers: tuple[CustomUser, ...] | list[CustomUser] = (),
) -> DealList:
    """指定ユーザーのみが ACL 上アクセス可能な限定 DealList を作成する。"""
    acl = create_restricted_acl(owner, extra_viewers=extra_viewers)
    return DealList.objects.create(
        name=name or f"限定案件リスト_{owner.username}_{DealList.objects.count() + 1}",
        access_list=acl,
        edit_scope=edit_scope,
        is_disabled=False,
        is_default=False,
        created_by=owner,
    )


def create_restricted_person_list(
    owner: CustomUser,
    *,
    name: str | None = None,
    edit_scope: str = PersonList.EditScope.ALL_EDITORS,
    extra_viewers: tuple[CustomUser, ...] | list[CustomUser] = (),
) -> PersonList:
    """指定ユーザーのみが ACL 上アクセス可能な限定 PersonList を作成する。"""
    acl = create_restricted_acl(owner, extra_viewers=extra_viewers)
    return PersonList.objects.create(
        name=name or f"限定パーソンリスト_{owner.username}_{PersonList.objects.count() + 1}",
        access_list=acl,
        edit_scope=edit_scope,
        is_disabled=False,
        is_default=False,
        created_by=owner,
    )


def get_or_create_test_quotation_list(
    *,
    name: str = "テスト見積リスト",
    created_by: CustomUser | None = None,
    access_list: AccessList | None = None,
    edit_scope: str = QuotationList.EditScope.ALL_EDITORS,
    is_disabled: bool = False,
) -> QuotationList:
    """テスト用の QuotationList を取得または作成する（既存のテストリストがあれば再利用・既定は全員編集可）。"""
    existing = QuotationList.objects.filter(name=name).first()
    if existing is not None:
        return existing
    owner = created_by or _get_or_create_helper_admin()
    acl = access_list or get_or_create_test_acl(created_by=owner)
    return QuotationList.objects.create(
        name=name,
        access_list=acl,
        edit_scope=edit_scope,
        is_disabled=is_disabled,
        is_default=False,
        created_by=owner,
    )


def create_restricted_quotation_list(
    owner: CustomUser,
    *,
    name: str | None = None,
    edit_scope: str = QuotationList.EditScope.ALL_EDITORS,
    extra_viewers: tuple[CustomUser, ...] | list[CustomUser] = (),
) -> QuotationList:
    """指定ユーザーのみが ACL 上アクセス可能な限定 QuotationList を作成する。"""
    acl = create_restricted_acl(owner, extra_viewers=extra_viewers)
    return QuotationList.objects.create(
        name=name or f"限定見積リスト_{owner.username}_{QuotationList.objects.count() + 1}",
        access_list=acl,
        edit_scope=edit_scope,
        is_disabled=False,
        is_default=False,
        created_by=owner,
    )


def create_test_quotation(**kwargs) -> Quotation:
    """owner・quotation_list 未指定時にテスト用値を補完して Quotation を作成する。"""
    if "owner" not in kwargs and "owner_id" not in kwargs:
        kwargs["owner"] = kwargs.get("created_by") or _get_or_create_helper_admin()
    if (
        kwargs.get("deal") is None
        and kwargs.get("deal_id") is None
        and "quotation_list" not in kwargs
        and "quotation_list_id" not in kwargs
    ):
        kwargs["quotation_list"] = get_or_create_test_quotation_list()
    return Quotation.objects.create(**kwargs)


def create_test_invoice(**kwargs) -> Invoice:
    """owner・quotation_list 未指定時にテスト用値を補完して Invoice を作成する。"""
    if "owner" not in kwargs and "owner_id" not in kwargs:
        kwargs["owner"] = kwargs.get("created_by") or _get_or_create_helper_admin()
    if (
        kwargs.get("deal") is None
        and kwargs.get("deal_id") is None
        and "quotation_list" not in kwargs
        and "quotation_list_id" not in kwargs
    ):
        kwargs["quotation_list"] = get_or_create_test_quotation_list()
    return Invoice.objects.create(**kwargs)


def get_or_create_test_campaign_list(
    *,
    name: str = "テストキャンペーンリスト",
    created_by: CustomUser | None = None,
    access_list: AccessList | None = None,
    edit_scope: str = CampaignList.EditScope.ALL_EDITORS,
    is_disabled: bool = False,
) -> CampaignList:
    """テスト用の CampaignList を取得または作成する（既存のテストリストがあれば再利用・既定は全員編集可）。"""
    existing = CampaignList.objects.filter(name=name).first()
    if existing is not None:
        return existing
    owner = created_by or _get_or_create_helper_admin()
    acl = access_list or get_or_create_test_acl(created_by=owner)
    return CampaignList.objects.create(
        name=name,
        access_list=acl,
        edit_scope=edit_scope,
        is_disabled=is_disabled,
        is_default=False,
        created_by=owner,
    )


def create_restricted_campaign_list(
    owner: CustomUser,
    *,
    name: str | None = None,
    edit_scope: str = CampaignList.EditScope.ALL_EDITORS,
    extra_viewers: tuple[CustomUser, ...] | list[CustomUser] = (),
) -> CampaignList:
    """指定ユーザーのみが ACL 上アクセス可能な限定 CampaignList を作成する。"""
    acl = create_restricted_acl(owner, extra_viewers=extra_viewers)
    return CampaignList.objects.create(
        name=name or f"限定キャンペーンリスト_{owner.username}_{CampaignList.objects.count() + 1}",
        access_list=acl,
        edit_scope=edit_scope,
        is_disabled=False,
        is_default=False,
        created_by=owner,
    )


def create_test_campaign(**kwargs) -> Campaign:
    """owner・campaign_list・template 未指定時にテスト用値を補完して Campaign を作成する。"""
    if "created_by" not in kwargs and "created_by_id" not in kwargs:
        kwargs["created_by"] = kwargs.get("owner") or _get_or_create_helper_admin()
    if "owner" not in kwargs and "owner_id" not in kwargs:
        kwargs["owner"] = kwargs["created_by"]
    if "campaign_list" not in kwargs and "campaign_list_id" not in kwargs:
        kwargs["campaign_list"] = get_or_create_test_campaign_list()
    if "template" not in kwargs and "template_id" not in kwargs:
        kwargs["template"] = EmailTemplate.objects.create(
            name=kwargs.get("name", "テストテンプレ"),
            subject="件名",
            body="本文",
            created_by=kwargs["created_by"],
        )
    return Campaign.objects.create(**kwargs)


def get_or_create_test_activity_list(
    *,
    name: str = "テスト活動リスト",
    created_by: CustomUser | None = None,
    access_list: AccessList | None = None,
    edit_scope: str = ActivityList.EditScope.ALL_EDITORS,
    is_disabled: bool = False,
) -> ActivityList:
    """テスト用の ActivityList を取得または作成する（既存のテストリストがあれば再利用・既定は全員編集可）。"""
    existing = ActivityList.objects.filter(name=name).first()
    if existing is not None:
        return existing
    owner = created_by or _get_or_create_helper_admin()
    acl = access_list or get_or_create_test_acl(created_by=owner)
    return ActivityList.objects.create(
        name=name,
        access_list=acl,
        edit_scope=edit_scope,
        is_disabled=is_disabled,
        is_default=False,
        created_by=owner,
    )


def create_restricted_activity_list(
    owner: CustomUser,
    *,
    name: str | None = None,
    edit_scope: str = ActivityList.EditScope.ALL_EDITORS,
    extra_viewers: tuple[CustomUser, ...] | list[CustomUser] = (),
) -> ActivityList:
    """指定ユーザーのみが ACL 上アクセス可能な限定 ActivityList を作成する。"""
    acl = create_restricted_acl(owner, extra_viewers=extra_viewers)
    return ActivityList.objects.create(
        name=name or f"限定活動リスト_{owner.username}_{ActivityList.objects.count() + 1}",
        access_list=acl,
        edit_scope=edit_scope,
        is_disabled=False,
        is_default=False,
        created_by=owner,
    )


def create_test_activity(**kwargs) -> Activity:
    """owner・activity_list 未指定時にテスト用値を補完して Activity を作成する。"""
    if "occurred_at" not in kwargs:
        kwargs["occurred_at"] = timezone.now()
    if "owner" not in kwargs and "owner_id" not in kwargs:
        deal = kwargs.get("deal")
        kwargs["owner"] = (
            kwargs.get("created_by")
            or kwargs.get("user")
            or (deal.owner if deal is not None else None)
            or _get_or_create_helper_admin()
        )
    if (
        kwargs.get("deal") is None
        and kwargs.get("deal_id") is None
        and kwargs.get("campaign") is None
        and kwargs.get("campaign_id") is None
        and "activity_list" not in kwargs
        and "activity_list_id" not in kwargs
    ):
        kwargs["activity_list"] = get_or_create_test_activity_list()
    return Activity.objects.create(**kwargs)


def _get_or_create_test_scoped_list(model_cls, *, name, created_by, access_list, **fields):
    existing = model_cls.objects.filter(name=name).first()
    if existing is not None:
        return existing
    owner = created_by or _get_or_create_helper_admin()
    acl = access_list or get_or_create_test_acl(created_by=owner)
    return model_cls.objects.create(
        name=name,
        access_list=acl,
        is_default=False,
        created_by=owner,
        **fields,
    )


def get_or_create_test_calendar(
    *,
    name: str = "テストカレンダー",
    created_by: CustomUser | None = None,
    access_list: AccessList | None = None,
    **fields,
) -> Calendar:
    """テスト用の Calendar を取得または作成する（既定は全員編集可）。"""
    return _get_or_create_test_scoped_list(
        Calendar, name=name, created_by=created_by, access_list=access_list, **fields
    )


def get_or_create_test_facility_list(
    *,
    name: str = "テスト施設リスト",
    created_by: CustomUser | None = None,
    access_list: AccessList | None = None,
    **fields,
) -> FacilityList:
    """テスト用の FacilityList を取得または作成する（既定は全員編集可）。"""
    return _get_or_create_test_scoped_list(
        FacilityList, name=name, created_by=created_by, access_list=access_list, **fields
    )


def get_or_create_test_task_list(
    *,
    name: str = "テストタスクリスト",
    created_by: CustomUser | None = None,
    access_list: AccessList | None = None,
    **fields,
) -> TaskList:
    """テスト用の TaskList を取得または作成する（既定は全員編集可）。"""
    return _get_or_create_test_scoped_list(
        TaskList, name=name, created_by=created_by, access_list=access_list, **fields
    )
