"""品目カテゴリーモデル（仕様書 §5.10 / 付録A.2-2）。"""

import uuid

from django.core.exceptions import ValidationError
from django.db import models


class ItemCategory(models.Model):
    """品目の分類（親子 2 段まで）。"""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    parent = models.ForeignKey(
        "self",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="children",
        verbose_name="親カテゴリー",
    )
    name = models.CharField("名称", max_length=100, unique=True)
    sort_order = models.IntegerField("並び順", default=0)
    is_active = models.BooleanField("有効", default=True)

    class Meta:
        ordering = ["sort_order", "id"]
        verbose_name = "品目カテゴリー"
        verbose_name_plural = "品目カテゴリー"

    @property
    def display_hierarchy_name(self) -> str:
        if self.parent_id and self.parent is not None:
            return f"{self.parent.name} / {self.name}"
        return self.name

    def clean(self):
        super().clean()
        if self.parent_id is not None:
            if self.pk and self.parent_id == self.pk:
                raise ValidationError({"parent": "自分自身を親カテゴリにはできません。"})
            if self.parent.parent_id is not None:
                raise ValidationError(
                    {"parent": "カテゴリは2段までです。"}
                )
            if not self.parent.is_active:
                raise ValidationError(
                    {"parent": "無効なカテゴリは親にできません。"}
                )
            if self.pk and ItemCategory.objects.filter(parent_id=self.pk).exists():
                raise ValidationError(
                    {"parent": "子があるカテゴリは、別のカテゴリの子にできません。"}
                )

    def __str__(self):
        return self.name
