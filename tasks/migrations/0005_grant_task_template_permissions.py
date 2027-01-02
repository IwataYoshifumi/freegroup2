"""テンプレートの権限を task_* グループに足すデータマイグレーション（仕様書 §5.5・§17 段階7）。

閲覧のみのグループには view だけを入れる。項目の権限は配らない（テンプレートの権限で扱う）。
"""

from django.apps import apps as django_apps
from django.contrib.auth.management import create_permissions
from django.db import migrations

GROUP_PERMISSIONS = {
    "task_editor": [
        "view_tasktemplate",
        "add_tasktemplate",
        "change_tasktemplate",
        "delete_tasktemplate",
    ],
    "task_viewer": ["view_tasktemplate"],
}


def ensure_permissions(apps, schema_editor):
    """post_migrate を待たずに Permission レコードを先に生成する。"""
    for app_config in django_apps.get_app_configs():
        if app_config.label != "tasks":
            continue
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
    for group_name, codenames in GROUP_PERMISSIONS.items():
        group, _ = Group.objects.get_or_create(name=group_name)
        group.permissions.add(
            *[
                Permission.objects.get(content_type__app_label="tasks", codename=codename)
                for codename in codenames
            ]
        )


def reverse(apps, schema_editor):
    Group = apps.get_model("auth", "Group")
    Permission = apps.get_model("auth", "Permission")
    for group_name, codenames in GROUP_PERMISSIONS.items():
        group = Group.objects.filter(name=group_name).first()
        if group is None:
            continue
        group.permissions.remove(
            *Permission.objects.filter(content_type__app_label="tasks", codename__in=codenames)
        )


class Migration(migrations.Migration):

    dependencies = [
        ("tasks", "0003_grant_task_permissions"),
        ("tasks", "0004_tasktemplate_tasktemplateitem"),
    ]

    operations = [
        migrations.RunPython(forward, reverse),
    ]
