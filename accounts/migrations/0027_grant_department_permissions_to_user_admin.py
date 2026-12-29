"""user_admin グループへ accounts の部署（Department）追加・変更・削除権限を配布する（指示書 2-2c）。"""

from django.apps import apps as django_apps
from django.contrib.auth.management import create_permissions
from django.db import migrations


DEPARTMENT_PERM_CODENAMES = (
    "add_department",
    "change_department",
    "delete_department",
)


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
    perms = list(
        Permission.objects.filter(
            content_type__app_label="accounts",
            codename__in=DEPARTMENT_PERM_CODENAMES,
        )
    )
    if len(perms) != len(DEPARTMENT_PERM_CODENAMES):
        found = {p.codename for p in perms}
        missing = set(DEPARTMENT_PERM_CODENAMES) - found
        raise RuntimeError(f"Missing Department permissions: {sorted(missing)}")
    user_admin_group.permissions.add(*perms)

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
        perms = list(
            Permission.objects.filter(
                content_type__app_label="accounts",
                codename__in=DEPARTMENT_PERM_CODENAMES,
            )
        )
        if perms:
            user_admin_group.permissions.remove(*perms)


class Migration(migrations.Migration):

    dependencies = [
        ("accounts", "0026_grant_add_usergroup_to_user_admin"),
    ]

    operations = [
        migrations.RunPython(forward, reverse),
    ]
