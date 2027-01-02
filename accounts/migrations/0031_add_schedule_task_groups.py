"""スケジュールとタスクの権限グループを作り、list_admin に9権限を足すデータマイグレーション（仕様書 §5.5・§17 段階1c）。

4つのグループに入れるのは添付の権限だけ。予定・施設・予約・タスク・テンプレートの権限は
モデルがまだ無いので、それぞれのモデルを足す段階の移行で、このグループに足す。
"""

from django.apps import apps as django_apps
from django.contrib.auth.management import create_permissions
from django.db import migrations

ATTACHMENT_EDITOR_PERMISSIONS = [
    ("attachments", "view_attachment"),
    ("attachments", "add_attachment"),
    ("attachments", "change_attachment"),
    ("attachments", "delete_attachment"),
]
ATTACHMENT_VIEWER_PERMISSIONS = [("attachments", "view_attachment")]

GROUP_PERMISSIONS = {
    "schedule_editor": ATTACHMENT_EDITOR_PERMISSIONS,
    "schedule_viewer": ATTACHMENT_VIEWER_PERMISSIONS,
    "task_editor": ATTACHMENT_EDITOR_PERMISSIONS,
    "task_viewer": ATTACHMENT_VIEWER_PERMISSIONS,
}

ROLE_DEFAULT_GROUPS_ADD = {
    "admin": ["schedule_editor", "task_editor"],
    "sales": ["schedule_editor", "task_editor"],
    "viewer": ["schedule_viewer", "task_viewer"],
}

LIST_ADMIN_PERMISSIONS = [
    ("schedules", "add_calendar"),
    ("schedules", "change_calendar"),
    ("schedules", "delete_calendar"),
    ("schedules", "add_facilitylist"),
    ("schedules", "change_facilitylist"),
    ("schedules", "delete_facilitylist"),
    ("tasks", "add_tasklist"),
    ("tasks", "change_tasklist"),
    ("tasks", "delete_tasklist"),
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


def _current_pairs(apps, pairs):
    """施設リストは段階1dで facilities に移る。移ったあとの状態で呼ばれたら、移った先を指す。"""
    try:
        apps.get_model("facilities", "FacilityList")
    except LookupError:
        return pairs
    return [
        ("facilities" if codename.endswith("_facilitylist") else app_label, codename)
        for app_label, codename in pairs
    ]


def _permissions(Permission, pairs):
    return [
        Permission.objects.get(content_type__app_label=app_label, codename=codename)
        for app_label, codename in pairs
    ]


def forward(apps, schema_editor):
    ensure_permissions(apps, schema_editor)

    Group = apps.get_model("auth", "Group")
    Permission = apps.get_model("auth", "Permission")
    Role = apps.get_model("accounts", "Role")
    CustomUser = apps.get_model("accounts", "CustomUser")

    for group_name, pairs in GROUP_PERMISSIONS.items():
        group, _ = Group.objects.get_or_create(name=group_name)
        group.permissions.add(*_permissions(Permission, pairs))

    list_admin_group, _ = Group.objects.get_or_create(name="list_admin")
    list_admin_group.permissions.add(
        *_permissions(Permission, _current_pairs(apps, LIST_ADMIN_PERMISSIONS))
    )

    # default_groups はロール付与のときだけ効くので、今いるユーザーにも付ける。
    # 足すのは今回のグループだけ（手で外した既存のグループを戻さない）。
    for code, group_names in ROLE_DEFAULT_GROUPS_ADD.items():
        role = Role.objects.filter(code=code).first()
        if role is None:
            continue
        groups = [Group.objects.get(name=name) for name in group_names]
        role.default_groups.add(*groups)
        for user in CustomUser.objects.filter(role=role):
            user.groups.add(*groups)


def reverse(apps, schema_editor):
    Group = apps.get_model("auth", "Group")
    Permission = apps.get_model("auth", "Permission")

    list_admin_group = Group.objects.filter(name="list_admin").first()
    if list_admin_group is not None:
        for app_label, codename in _current_pairs(apps, LIST_ADMIN_PERMISSIONS):
            list_admin_group.permissions.remove(
                *Permission.objects.filter(
                    content_type__app_label=app_label, codename=codename
                )
            )
    # グループを消すと、ロールの default_groups とユーザーの所属からも外れる
    Group.objects.filter(name__in=GROUP_PERMISSIONS.keys()).delete()


class Migration(migrations.Migration):

    dependencies = [
        ("accounts", "0030_remove_legacy_campaign_activity_all_perms"),
        ("attachments", "0001_initial"),
        ("schedules", "0001_initial"),
        ("tasks", "0001_initial"),
    ]

    operations = [
        migrations.RunPython(forward, reverse),
    ]
