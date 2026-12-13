"""Attachment に見積書・請求書・見積項目・自動保存の種類を追加し、親の排他制約を5つへ拡張（§12.2）。"""

import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("attachments", "0001_initial"),
        ("quotations", "0001_initial"),
    ]

    operations = [
        migrations.RemoveConstraint(
            model_name="attachment",
            name="attachment_exactly_one_target",
        ),
        migrations.AddField(
            model_name="attachment",
            name="auto_generated_kind",
            field=models.CharField(
                blank=True,
                choices=[
                    ("quotation_finalized", "見積書の確定"),
                    ("invoice_finalized", "請求書の確定"),
                    ("order_receipt", "発注受付記録"),
                ],
                default="",
                max_length=30,
                verbose_name="自動保存の種類",
            ),
        ),
        migrations.AddField(
            model_name="attachment",
            name="invoice",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.CASCADE,
                related_name="attachments",
                to="quotations.invoice",
            ),
        ),
        migrations.AddField(
            model_name="attachment",
            name="quotation",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.CASCADE,
                related_name="attachments",
                to="quotations.quotation",
            ),
        ),
        migrations.AddField(
            model_name="attachment",
            name="quotation_item",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.CASCADE,
                related_name="attachments",
                to="quotations.quotationitem",
            ),
        ),
        migrations.AddConstraint(
            model_name="attachment",
            constraint=models.CheckConstraint(
                condition=(
                    models.Q(
                        activity__isnull=True,
                        deal__isnull=False,
                        invoice__isnull=True,
                        quotation__isnull=True,
                        quotation_item__isnull=True,
                    )
                    | models.Q(
                        activity__isnull=False,
                        deal__isnull=True,
                        invoice__isnull=True,
                        quotation__isnull=True,
                        quotation_item__isnull=True,
                    )
                    | models.Q(
                        activity__isnull=True,
                        deal__isnull=True,
                        invoice__isnull=True,
                        quotation__isnull=False,
                        quotation_item__isnull=True,
                    )
                    | models.Q(
                        activity__isnull=True,
                        deal__isnull=True,
                        invoice__isnull=False,
                        quotation__isnull=True,
                        quotation_item__isnull=True,
                    )
                    | models.Q(
                        activity__isnull=True,
                        deal__isnull=True,
                        invoice__isnull=True,
                        quotation__isnull=True,
                        quotation_item__isnull=False,
                    )
                ),
                name="attachment_exactly_one_target",
            ),
        ),
    ]
