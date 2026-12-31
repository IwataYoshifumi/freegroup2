"""user_admin グループへ AccessList 作成・変更権限を配布するデータマイグレーション（設計書 §3.4）。

permissions.add_accesslist / permissions.change_accesslist を user_admin グループに付与し、
既存の admin ロール保持者の所属グループへ同期反映する。
permissions.delete_accesslist は使わない方針のため付与しない。
"""

from django.apps import apps as django_apps
from django.contrib.auth.management import create_permissions
from django.db import migrations

ACCESS_LIST_PERMISSIONS = [
    ("permissions", "add_accesslist"),
    ("permissions", "change_accesslist"),
]


def ensure_permissions(apps, schema_editor):
    """post_migrate を待たずに Permission レコードを先に生成する。"""
    for app_config in django_apps.get_app_configs():
        create_permissions(
            app_config,
            apps=apps,
            using=schema_editor.connection.alias,
            verbosity=0,
        )


def forward(apps, schema_editor):
    ensure_permissions(apps, schema_editor)

    Group = apps.get_model("auth", "Group")
    Permission = apps.get_model("auth", "Permission")
    Role = apps.get_model("accounts", "Role")
    CustomUser = apps.get_model("accounts", "CustomUser")

    user_admin_group, _ = Group.objects.get_or_create(name="user_admin")
    for app_label, codename in ACCESS_LIST_PERMISSIONS:
        perm = Permission.objects.get(
            content_type__app_label=app_label,
            codename=codename,
        )
        user_admin_group.permissions.add(perm)

    admin_role = Role.objects.filter(code="admin").first()
    if admin_role is not None:
        if not admin_role.default_groups.filter(pk=user_admin_group.pk).exists():
            admin_role.default_groups.add(user_admin_group)
        default_groups = list(admin_role.default_groups.all())
        for user in CustomUser.objects.filter(role=admin_role):
            user.groups.add(*default_groups)


def reverse(apps, schema_editor):
    Group = apps.get_model("auth", "Group")
    Permission = apps.get_model("auth", "Permission")

    user_admin_group = Group.objects.filter(name="user_admin").first()
    if user_admin_group is not None:
        for app_label, codename in ACCESS_LIST_PERMISSIONS:
            perm = Permission.objects.filter(
                content_type__app_label=app_label,
                codename=codename,
            ).first()
            if perm is not None:
                user_admin_group.permissions.remove(perm)


class Migration(migrations.Migration):

    dependencies = [
        ("permissions", "0001_initial"),
        ("accounts", "0025_usergroup_access_list_usergroup_created_by_and_more"),
    ]

    operations = [
        migrations.RunPython(forward, reverse),
    ]
