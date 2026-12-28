"""採番管理モデル（仕様書 §5.4 / 付録A.2）。"""

import uuid

from django.db import models

from quotations.models.choices import DocumentType


class DocumentNumberSequence(models.Model):
    """帳票番号（見積番号・請求番号）の年別連番管理。"""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    doc_type = models.CharField("帳票種別", max_length=20, choices=DocumentType.choices)
    year = models.IntegerField("年")
    last_number = models.PositiveIntegerField("最終番号", default=0)

    class Meta:
        ordering = ["doc_type", "-year"]
        verbose_name = "採番管理"
        verbose_name_plural = "採番管理"
        constraints = [
            models.UniqueConstraint(
                fields=["doc_type", "year"],
                name="unique_document_number_sequence",
            ),
        ]

    def __str__(self):
        return f"{self.get_doc_type_display()} {self.year}: {self.last_number}"
