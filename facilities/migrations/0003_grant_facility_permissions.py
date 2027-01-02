"""施設・予約の権限を schedule_* グループに足すデータマイグレーション（仕様書 §5.5・§17 段階5a）。

予定に施設を付ける人には予約の権限が要るので、予定と同じグループに配る。
閲覧のみのグループには view だけを入れる。誰が施設を登録・変更できるかは、施設リストの
ACL の管理者だけで決まる。
"""

from django.apps import apps as django_apps
from django.contrib.auth.management import create_permissions
from django.db import migrations

GROUP_PERMISSIONS = {
    "schedule_editor": [
        f"{action}_{model}"
        for model in ("facility", "reservation")
        for action in ("view", "add", "change", "delete")
    ],
    "schedule_viewer": ["view_facility", "view_reservation"],
}


def ensure_permissions(apps, schema_editor):
    """post_migrate を待たずに Permission レコードを先に生成する。"""
    for app_config in django_apps.get_app_configs():
        if app_config.label != "facilities":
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
                Permission.objects.get(content_type__app_label="facilities", codename=codename)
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
            *Permission.objects.filter(
                content_type__app_label="facilities", codename__in=codenames
            )
        )


class Migration(migrations.Migration):

    dependencies = [
        ("accounts", "0031_add_schedule_task_groups"),
        ("facilities", "0002_facility_reservation"),
    ]

    operations = [
        migrations.RunPython(forward, reverse),
    ]
