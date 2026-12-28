"""Activity に quotation（関連見積書）を追加（§12.1）。"""

import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("activities", "0004_remove_activityperson_unique_activity_person_and_more"),
        ("quotations", "0001_initial"),
    ]

    operations = [
        migrations.AddField(
            model_name="activity",
            name="quotation",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name="activities",
                to="quotations.quotation",
                verbose_name="関連見積書",
            ),
        ),
    ]
