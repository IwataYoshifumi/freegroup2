from django.db import migrations, models


def copy_bank_account_to_m2m(apps, schema_editor):
    Invoice = apps.get_model("quotations", "Invoice")
    for inv in Invoice.objects.exclude(bank_account_id__isnull=True).iterator():
        inv.bank_accounts.add(inv.bank_account_id)


def reverse_copy_bank_account_from_m2m(apps, schema_editor):
    Invoice = apps.get_model("quotations", "Invoice")
    for inv in Invoice.objects.prefetch_related("bank_accounts").iterator():
        first_acc = inv.bank_accounts.order_by("sort_order", "id").first()
        if first_acc is not None:
            inv.bank_account_id = first_acc.id
            inv.save(update_fields=["bank_account"])


class Migration(migrations.Migration):

    dependencies = [
        ("quotations", "0004_itemcategory_parent"),
    ]

    operations = [
        migrations.RemoveConstraint(
            model_name="bankaccount",
            name="unique_active_default_bank_account",
        ),
        migrations.AddField(
            model_name="invoice",
            name="bank_accounts",
            field=models.ManyToManyField(
                blank=True,
                related_name="invoices",
                to="quotations.bankaccount",
                verbose_name="振込先口座",
            ),
        ),
        migrations.RunPython(
            copy_bank_account_to_m2m,
            reverse_copy_bank_account_from_m2m,
        ),
        migrations.RemoveField(
            model_name="invoice",
            name="bank_account",
        ),
    ]
