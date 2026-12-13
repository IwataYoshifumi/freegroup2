"""初期データ投入マイグレーション（自社設定 id=1・税区分4種、仕様書 §5.1 / §5.3）。"""

from decimal import Decimal

from django.db import migrations


INITIAL_TAX_CATEGORIES = [
    {
        "name": "標準税率10%",
        "kind": "taxable",
        "rate": Decimal("10.00"),
        "print_label": "10%",
        "is_default": True,
        "is_reduced": False,
        "sort_order": 1,
        "is_active": True,
    },
    {
        "name": "軽減税率8%",
        "kind": "taxable",
        "rate": Decimal("8.00"),
        "print_label": "※8%",
        "is_default": False,
        "is_reduced": True,
        "sort_order": 2,
        "is_active": True,
    },
    {
        "name": "非課税",
        "kind": "non_taxable",
        "rate": None,
        "print_label": "非課税",
        "is_default": False,
        "is_reduced": False,
        "sort_order": 3,
        "is_active": True,
    },
    {
        "name": "免税",
        "kind": "exempt",
        "rate": None,
        "print_label": "免税",
        "is_default": False,
        "is_reduced": False,
        "sort_order": 4,
        "is_active": True,
    },
]


def seed_initial_quotation_masters(apps, schema_editor):
    CompanyProfile = apps.get_model("quotations", "CompanyProfile")
    TaxCategory = apps.get_model("quotations", "TaxCategory")

    CompanyProfile.objects.get_or_create(pk=1)

    if not TaxCategory.objects.exists():
        for spec in INITIAL_TAX_CATEGORIES:
            TaxCategory.objects.create(**spec)


def unseed_initial_quotation_masters(apps, schema_editor):
    CompanyProfile = apps.get_model("quotations", "CompanyProfile")
    TaxCategory = apps.get_model("quotations", "TaxCategory")

    TaxCategory.objects.filter(
        name__in=[spec["name"] for spec in INITIAL_TAX_CATEGORIES]
    ).delete()
    CompanyProfile.objects.filter(pk=1).delete()


class Migration(migrations.Migration):

    dependencies = [
        ("quotations", "0001_initial"),
    ]

    operations = [
        migrations.RunPython(
            seed_initial_quotation_masters,
            reverse_code=unseed_initial_quotation_masters,
        ),
    ]
