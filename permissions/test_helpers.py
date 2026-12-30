"""既存テストおよび管理コマンドで Deal / Person を生成する際の共通ヘルパー。"""

from __future__ import annotations

from accounts.models import CustomUser
from deals.models import Deal, DealList
from permissions.models import AccessList, AclPermissionLevel
from permissions.services import AccessListService
from persons.models import Person, PersonList
from quotations.models import Invoice, Quotation, QuotationList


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
