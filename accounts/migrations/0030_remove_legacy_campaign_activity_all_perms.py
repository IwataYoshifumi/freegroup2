"""mailings.view_all_campaigns / activities.view_all_activities / activities.edit_all_activities を権限グループから外すマイグレーション（ACL 5-2 / 別表I）。"""

from django.db import migrations

REMOVALS = (
    ("campaign_admin", "mailings", "view_all_campaigns"),
    ("activity_admin", "activities", "view_all_activities"),
    ("activity_admin", "activities", "edit_all_activities"),
)


def forward(apps, schema_editor):
    Group = apps.get_model("auth", "Group")
    Permission = apps.get_model("auth", "Permission")

    for _group_name, app_label, codename in REMOVALS:
        perm = Permission.objects.filter(
            content_type__app_label=app_label,
            codename=codename,
        ).first()
        if perm is None:
            continue
        for grp in Group.objects.filter(permissions=perm):
            grp.permissions.remove(perm)


def reverse(apps, schema_editor):
    Group = apps.get_model("auth", "Group")
    Permission = apps.get_model("auth", "Permission")

    for group_name, app_label, codename in REMOVALS:
        grp = Group.objects.filter(name=group_name).first()
        perm = Permission.objects.filter(
            content_type__app_label=app_label,
            codename=codename,
        ).first()
        if grp is not None and perm is not None:
            grp.permissions.add(perm)


class Migration(migrations.Migration):

    dependencies = [
        ("accounts", "0029_remove_legacy_all_perms_from_groups"),
    ]

    operations = [
        migrations.RunPython(forward, reverse),
    ]
