"""施設リストのモデルを schedules の状態から外す（仕様書 §3.3・§17 段階1d）。

表は消さない。facilities の 0001 が、表の名前を付け替えて引き継ぐ。
accounts の 0031 は `schedules.*_facilitylist` を探すので、必ずそのあとに走らせる。
"""

from django.db import migrations


class Migration(migrations.Migration):

    dependencies = [
        ("schedules", "0003_grant_event_permissions"),
        ("accounts", "0031_add_schedule_task_groups"),
    ]

    operations = [
        migrations.SeparateDatabaseAndState(
            state_operations=[
                migrations.DeleteModel(name="FacilityListPreference"),
                migrations.DeleteModel(name="FacilityList"),
            ],
            database_operations=[],
        ),
    ]
