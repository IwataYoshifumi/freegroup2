"""見積書DB 権限グループ（帳票管理者・帳票編集者・帳票閲覧者）の作成・既存ロール反映（仕様書 §13.3 / 付録A.9）。"""

from django.apps import apps as django_apps
from django.contrib.auth.management import create_permissions
from django.db import migrations

GROUP_PERMISSIONS = {
    "document_admin": [
        ("quotations", "view_quotation"),
        ("quotations", "add_quotation"),
        ("quotations", "change_quotation"),
        ("quotations", "finalize_quotation"),
        ("quotations", "view_invoice"),
        ("quotations", "add_invoice"),
        ("quotations", "change_invoice"),
        ("quotations", "finalize_invoice"),
        ("quotations", "manage_company_profile"),
        ("quotations", "manage_item"),
        ("attachments", "view_attachment"),
        ("attachments", "add_attachment"),
        ("attachments", "change_attachment"),
        ("attachments", "delete_attachment"),
    ],
    "document_editor": [
        ("quotations", "view_quotation"),
        ("quotations", "add_quotation"),
        ("quotations", "change_quotation"),
        ("quotations", "finalize_quotation"),
        ("quotations", "view_invoice"),
        ("quotations", "add_invoice"),
        ("quotations", "change_invoice"),
        ("quotations", "finalize_invoice"),
        ("quotations", "manage_item"),
        ("attachments", "view_attachment"),
        ("attachments", "add_attachment"),
        ("attachments", "change_attachment"),
        ("attachments", "delete_attachment"),
    ],
    "document_viewer": [
        ("quotations", "view_quotation"),
        ("quotations", "view_invoice"),
        ("attachments", "view_attachment"),
    ],
}

ROLE_DEFAULT_GROUPS_ADD = {
    "admin": ["document_admin"],
    "sales": ["document_editor"],
    "viewer": ["document_viewer"],
}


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

    for group_name, perms in GROUP_PERMISSIONS.items():
        group, _ = Group.objects.get_or_create(name=group_name)
        for app_label, codename in perms:
            perm = Permission.objects.get(
                content_type__app_label=app_label,
                codename=codename,
            )
            group.permissions.add(perm)

    for code, group_names in ROLE_DEFAULT_GROUPS_ADD.items():
        role = Role.objects.filter(code=code).first()
        if role is None:
            continue
        groups = [Group.objects.get_or_create(name=n)[0] for n in group_names]
        role.default_groups.add(*groups)
        for user in CustomUser.objects.filter(role=role):
            user.groups.add(*groups)


def reverse(apps, schema_editor):
    Group = apps.get_model("auth", "Group")
    Role = apps.get_model("accounts", "Role")

    for code, group_names in ROLE_DEFAULT_GROUPS_ADD.items():
        role = Role.objects.filter(code=code).first()
        if role is not None:
            groups = Group.objects.filter(name__in=group_names)
            role.default_groups.remove(*groups)

    Group.objects.filter(name__in=GROUP_PERMISSIONS.keys()).delete()


class Migration(migrations.Migration):

    dependencies = [
        ("accounts", "0020_passwordresetrequest"),
        ("attachments", "0001_initial"),
        ("quotations", "0001_initial"),
    ]

    operations = [
        migrations.RunPython(forward, reverse),
    ]
