"""deals.view_all_deals / deals.edit_all_deals / contacts.edit_all_contacts を権限グループから外すマイグレーション（ACL 3-2b / 別表I）。"""

from django.db import migrations

REMOVALS = (
    ("deal_admin", "deals", "view_all_deals"),
    ("deal_admin", "deals", "edit_all_deals"),
    ("contact_admin", "contacts", "edit_all_contacts"),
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
        ("accounts", "0028_create_list_admin_group"),
    ]

    operations = [
        migrations.RunPython(forward, reverse),
    ]
