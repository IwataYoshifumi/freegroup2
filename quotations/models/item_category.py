"""品目カテゴリーモデル（仕様書 §5.10 / 付録A.2-2）。"""

import uuid

from django.db import models


class ItemCategory(models.Model):
    """品目の分類（階層なし 1 段、初期データなし）。"""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    name = models.CharField("名称", max_length=100, unique=True)
    sort_order = models.IntegerField("並び順", default=0)
    is_active = models.BooleanField("有効", default=True)

    class Meta:
        ordering = ["sort_order", "id"]
        verbose_name = "品目カテゴリー"
        verbose_name_plural = "品目カテゴリー"

    def __str__(self):
        return self.name
