"""user_admin グループへ accounts.add_usergroup 権限を配布するデータマイグレーション（設計書 §3.4 / §4.4）。

UserGroup の作成のみ機能権限（accounts.add_usergroup）を使い、編集・削除は
グループ自身の ACL 管理者で判定するため change_usergroup / delete_usergroup は配布しない。
"""

from django.apps import apps as django_apps
from django.contrib.auth.management import create_permissions
from django.db import migrations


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
    perm = Permission.objects.get(
        content_type__app_label="accounts",
        codename="add_usergroup",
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
        perm = Permission.objects.filter(
            content_type__app_label="accounts",
            codename="add_usergroup",
        ).first()
        if perm is not None:
            user_admin_group.permissions.remove(perm)


class Migration(migrations.Migration):

    dependencies = [
        ("accounts", "0025_usergroup_access_list_usergroup_created_by_and_more"),
    ]

    operations = [
        migrations.RunPython(forward, reverse),
    ]
