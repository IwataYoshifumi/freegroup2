from django.db import migrations
from django.db.models import F


def populate_originalimage_owner(apps, schema_editor):
    OriginalImage = apps.get_model("cards", "OriginalImage")
    OriginalImage.objects.filter(owner__isnull=True).update(owner_id=F("user_id"))


class Migration(migrations.Migration):

    dependencies = [
        ("cards", "0006_originalimage_owner_nullable"),
    ]

    operations = [
        migrations.RunPython(
            populate_originalimage_owner,
            reverse_code=migrations.RunPython.noop,
        ),
    ]
