"""5リスト管理権限 15 個を持つ list_admin グループを作成し admin ロールへ付与するデータマイグレーション（設計書 §3.4 / 別表I）。"""

from django.apps import apps as django_apps
from django.contrib.auth.management import create_permissions
from django.db import migrations

LIST_ADMIN_PERMISSIONS = [
    ("deals", "add_deallist"),
    ("deals", "change_deallist"),
    ("deals", "delete_deallist"),
    ("persons", "add_personlist"),
    ("persons", "change_personlist"),
    ("persons", "delete_personlist"),
    ("quotations", "add_quotationlist"),
    ("quotations", "change_quotationlist"),
    ("quotations", "delete_quotationlist"),
    ("mailings", "add_campaignlist"),
    ("mailings", "change_campaignlist"),
    ("mailings", "delete_campaignlist"),
    ("activities", "add_activitylist"),
    ("activities", "change_activitylist"),
    ("activities", "delete_activitylist"),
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

    list_admin_group, _ = Group.objects.get_or_create(name="list_admin")
    for app_label, codename in LIST_ADMIN_PERMISSIONS:
        perm = Permission.objects.get(
            content_type__app_label=app_label,
            codename=codename,
        )
        list_admin_group.permissions.add(perm)

    admin_role = Role.objects.filter(code="admin").first()
    if admin_role is not None:
        if not admin_role.default_groups.filter(pk=list_admin_group.pk).exists():
            admin_role.default_groups.add(list_admin_group)
        default_groups = list(admin_role.default_groups.all())
        for user in CustomUser.objects.filter(role=admin_role):
            user.groups.add(*default_groups)


def reverse(apps, schema_editor):
    Group = apps.get_model("auth", "Group")
    Permission = apps.get_model("auth", "Permission")
    Role = apps.get_model("accounts", "Role")

    list_admin_group = Group.objects.filter(name="list_admin").first()
    if list_admin_group is not None:
        admin_role = Role.objects.filter(code="admin").first()
        if admin_role is not None:
            admin_role.default_groups.remove(list_admin_group)
        for app_label, codename in LIST_ADMIN_PERMISSIONS:
            perm = Permission.objects.filter(
                content_type__app_label=app_label,
                codename=codename,
            ).first()
            if perm is not None:
                list_admin_group.permissions.remove(perm)


class Migration(migrations.Migration):

    dependencies = [
        ("accounts", "0027_grant_department_permissions_to_user_admin"),
        ("deals", "0008_deallist"),
        ("persons", "0004_personlist"),
        ("quotations", "0008_quotationlist"),
        ("mailings", "0012_campaignlist"),
        ("activities", "0007_activitylist"),
    ]

    operations = [
        migrations.RunPython(forward, reverse),
    ]
