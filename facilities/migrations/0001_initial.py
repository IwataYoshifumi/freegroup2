"""施設リストを schedules から facilities へ移す（仕様書 §3.3・§17 段階1d）。

データは作り直さない。表の名前を付け替え、コンテントタイプの app_label を書き換える
（権限の行はそのまま残るので、グループとユーザーに付いた権限も残る）。
"""

import uuid

import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models
from django.db.models import Q

import permissions.models

SOURCE_APP = "schedules"
TARGET_APP = "facilities"
MOVED_MODELS = ("facilitylist", "facilitylistpreference")


def _is_assigned(Permission, content_type):
    """このコンテントタイプの権限が、グループかユーザーに付いているか。"""
    return Permission.objects.filter(
        Q(group__isnull=False) | Q(user__isnull=False), content_type=content_type
    ).exists()


def _merge_content_type(apps, drop, keep):
    """drop の権限の付け先とログの参照を keep へ寄せて、drop を消す。"""
    Permission = apps.get_model("auth", "Permission")
    for permission in Permission.objects.filter(content_type=drop):
        target = Permission.objects.filter(
            content_type=keep, codename=permission.codename
        ).first()
        if target is None:
            permission.content_type = keep
            permission.save(update_fields=["content_type"])
            continue
        target.group_set.add(*permission.group_set.all())
        target.user_set.add(*permission.user_set.all())
    # ActionLog は CASCADE なので、消す前に付け替える
    apps.get_model("actionlogs", "ActionLog").objects.filter(content_type=drop).update(
        content_type=keep
    )
    apps.get_model("admin", "LogEntry").objects.filter(content_type=drop).update(
        content_type=keep
    )
    drop.delete()


def _move_content_types(apps, source, target):
    ContentType = apps.get_model("contenttypes", "ContentType")
    Permission = apps.get_model("auth", "Permission")

    for model in MOVED_MODELS:
        old = ContentType.objects.filter(app_label=source, model=model).first()
        if old is None:
            continue
        keep = old
        new = ContentType.objects.filter(app_label=target, model=model).first()
        if new is not None:
            # 移行を途中で止めた環境など。権限の付いた方を残す
            if _is_assigned(Permission, new) and not _is_assigned(Permission, old):
                keep, drop = new, old
            else:
                keep, drop = old, new
            _merge_content_type(apps, drop, keep)
        if keep.app_label != target:
            keep.app_label = target
            keep.save(update_fields=["app_label"])

    # app_label を書き換えたので、古いキャッシュを捨てる
    from django.contrib.contenttypes.models import ContentType as CurrentContentType

    CurrentContentType.objects.clear_cache()


def move_content_types(apps, schema_editor):
    _move_content_types(apps, SOURCE_APP, TARGET_APP)


def restore_content_types(apps, schema_editor):
    _move_content_types(apps, TARGET_APP, SOURCE_APP)


def _list_fields():
    return [
        ("id", models.UUIDField(default=uuid.uuid4, editable=False, primary_key=True, serialize=False)),
        ("name", models.CharField(max_length=100, verbose_name="名前")),
        ("description", models.TextField(blank=True, default="", verbose_name="説明")),
        ("is_disabled", models.BooleanField(default=False, verbose_name="無効")),
        ("is_default", models.BooleanField(default=False, verbose_name="デフォルト")),
        ("created_at", models.DateTimeField(auto_now_add=True, verbose_name="作成日時")),
        ("updated_at", models.DateTimeField(auto_now=True, verbose_name="更新日時")),
        ("access_list", models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name="facility_lists", to="permissions.accesslist", verbose_name="アクセスリスト")),
        ("created_by", models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name="+", to=settings.AUTH_USER_MODEL, verbose_name="作成者")),
    ]


def _preference_fields():
    return [
        ("id", models.UUIDField(default=uuid.uuid4, editable=False, primary_key=True, serialize=False)),
        ("background_color", models.CharField(blank=True, default="", max_length=7, validators=[permissions.models.validate_hex_color], verbose_name="背景色")),
        ("text_color", models.CharField(blank=True, default="", max_length=7, validators=[permissions.models.validate_hex_color], verbose_name="文字色")),
        ("is_hidden", models.BooleanField(default=False, verbose_name="非表示")),
        ("created_at", models.DateTimeField(auto_now_add=True, verbose_name="作成日時")),
        ("updated_at", models.DateTimeField(auto_now=True, verbose_name="更新日時")),
        ("facility_list", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="user_prefs", to="facilities.facilitylist", verbose_name="施設リスト")),
        ("user", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="facility_list_prefs", to=settings.AUTH_USER_MODEL, verbose_name="ユーザー")),
    ]


class Migration(migrations.Migration):

    initial = True

    dependencies = [
        ("actionlogs", "0001_initial"),
        ("admin", "0001_initial"),
        ("auth", "0012_alter_user_first_name_max_length"),
        ("contenttypes", "0002_remove_content_type_name"),
        ("permissions", "0002_grant_accesslist_perms_to_user_admin"),
        ("schedules", "0004_move_facility_lists_to_facilities"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        # ① 状態だけでモデルを作る（表は schedules_* のまま）
        migrations.SeparateDatabaseAndState(
            state_operations=[
                migrations.CreateModel(
                    name="FacilityList",
                    fields=_list_fields(),
                    options={
                        "verbose_name": "施設リスト",
                        "verbose_name_plural": "施設リスト",
                        "ordering": ["name"],
                        "db_table": "schedules_facilitylist",
                        "constraints": [
                            models.UniqueConstraint(condition=Q(is_default=True), fields=("is_default",), name="schedules_facilitylist_single_default"),
                            models.CheckConstraint(condition=Q(is_default=False) | Q(is_disabled=False), name="schedules_facilitylist_default_not_disabled"),
                        ],
                    },
                ),
                migrations.CreateModel(
                    name="FacilityListPreference",
                    fields=_preference_fields(),
                    options={
                        "verbose_name": "施設リスト表示設定",
                        "verbose_name_plural": "施設リスト表示設定",
                        "db_table": "schedules_facilitylistpreference",
                        "constraints": [
                            models.UniqueConstraint(fields=("user", "facility_list"), name="schedules_facilitylistpref_unique_user_list"),
                        ],
                    },
                ),
            ],
            database_operations=[],
        ),
        # ② 表の名前を facilities_* に付け替える（行はそのまま）
        migrations.AlterModelTable(name="facilitylist", table=None),
        migrations.AlterModelTable(name="facilitylistpreference", table=None),
        # ③ 制約の名前も付け替える
        migrations.RemoveConstraint(model_name="facilitylist", name="schedules_facilitylist_single_default"),
        migrations.AddConstraint(
            model_name="facilitylist",
            constraint=models.UniqueConstraint(condition=Q(is_default=True), fields=("is_default",), name="facilities_facilitylist_single_default"),
        ),
        migrations.RemoveConstraint(model_name="facilitylist", name="schedules_facilitylist_default_not_disabled"),
        migrations.AddConstraint(
            model_name="facilitylist",
            constraint=models.CheckConstraint(condition=Q(is_default=False) | Q(is_disabled=False), name="facilities_facilitylist_default_not_disabled"),
        ),
        migrations.RemoveConstraint(model_name="facilitylistpreference", name="schedules_facilitylistpref_unique_user_list"),
        migrations.AddConstraint(
            model_name="facilitylistpreference",
            constraint=models.UniqueConstraint(fields=("user", "facility_list"), name="facilities_facilitylistpref_unique_user_list"),
        ),
        # ④ 権限（コンテントタイプ）の付け替え
        migrations.RunPython(move_content_types, restore_content_types),
    ]
