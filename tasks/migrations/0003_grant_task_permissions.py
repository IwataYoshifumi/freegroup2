"""タスクの権限を task_* グループに足すデータマイグレーション（仕様書 §5.5・§17 段階6）。

閲覧のみのグループには view だけを入れる。テンプレートの権限は、モデルを足す段階7で足す。
"""

from django.apps import apps as django_apps
from django.contrib.auth.management import create_permissions
from django.db import migrations

GROUP_PERMISSIONS = {
    "task_editor": ["view_task", "add_task", "change_task", "delete_task"],
    "task_viewer": ["view_task"],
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
        ("accounts", "0031_add_schedule_task_groups"),
        ("tasks", "0002_task_taskperson_taskuser_and_more"),
    ]

    operations = [
        migrations.RunPython(forward, reverse),
    ]
