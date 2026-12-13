"""自社口座モデル（仕様書 §5.2 / 付録A.2）。"""

import uuid

from django.db import models

from quotations.models.choices import BankAccountType


class BankAccount(models.Model):
    """自社口座（請求書作成時の選択候補。確定時に文字として写す）。"""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    bank_name = models.CharField("銀行名", max_length=100)
    branch_name = models.CharField("支店名", max_length=100)
    account_type = models.CharField(
        "口座種別",
        max_length=20,
        choices=BankAccountType.choices,
        default=BankAccountType.ORDINARY,
    )
    account_number = models.CharField("口座番号", max_length=20)
    account_holder = models.CharField("口座名義", max_length=100)
    is_default = models.BooleanField("既定", default=False)
    sort_order = models.IntegerField("並び順", default=0)
    is_active = models.BooleanField("有効", default=True)

    class Meta:
        ordering = ["sort_order", "id"]
        verbose_name = "自社口座"
        verbose_name_plural = "自社口座"
        constraints = [
            models.UniqueConstraint(
                fields=["is_default"],
                condition=models.Q(is_default=True, is_active=True),
                name="unique_active_default_bank_account",
            ),
        ]

    def format_transfer_text(self) -> str:
        """請求書確定時に書き写す振込先文字列を組み立てる。"""
        return (
            f"{self.bank_name} {self.branch_name} "
            f"{self.get_account_type_display()} {self.account_number} {self.account_holder}"
        ).strip()

    def __str__(self):
        return f"{self.bank_name} {self.branch_name} ({self.get_account_type_display()} {self.account_number})"
