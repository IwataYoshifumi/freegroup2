"""予定の権限を schedule_* グループに足すデータマイグレーション（仕様書 §5.5・§17 段階2a）。

閲覧のみのグループには view だけを入れる。
"""

from django.apps import apps as django_apps
from django.contrib.auth.management import create_permissions
from django.db import migrations

GROUP_PERMISSIONS = {
    "schedule_editor": ["view_event", "add_event", "change_event", "delete_event"],
    "schedule_viewer": ["view_event"],
}


def ensure_permissions(apps, schema_editor):
    """post_migrate を待たずに Permission レコードを先に生成する。"""
    for app_config in django_apps.get_app_configs():
        if app_config.label != "schedules":
            continue
        create_permissions(
            app_config,
            apps=apps,
            using=schema_editor.connection.alias,
            verbosity=0,
        )


def _permissions(Permission, codenames):
    return [
        Permission.objects.get(content_type__app_label="schedules", codename=codename)
        for codename in codenames
    ]


def forward(apps, schema_editor):
    ensure_permissions(apps, schema_editor)

    Group = apps.get_model("auth", "Group")
    Permission = apps.get_model("auth", "Permission")
    for group_name, codenames in GROUP_PERMISSIONS.items():
        group, _ = Group.objects.get_or_create(name=group_name)
        group.permissions.add(*_permissions(Permission, codenames))


def reverse(apps, schema_editor):
    Group = apps.get_model("auth", "Group")
    Permission = apps.get_model("auth", "Permission")
    for group_name, codenames in GROUP_PERMISSIONS.items():
        group = Group.objects.filter(name=group_name).first()
        if group is None:
            continue
        group.permissions.remove(
            *Permission.objects.filter(
                content_type__app_label="schedules", codename__in=codenames
            )
        )


class Migration(migrations.Migration):

    dependencies = [
        ("accounts", "0031_add_schedule_task_groups"),
        ("schedules", "0002_event_eventperson_eventuser_and_more"),
    ]

    operations = [
        migrations.RunPython(forward, reverse),
    ]
