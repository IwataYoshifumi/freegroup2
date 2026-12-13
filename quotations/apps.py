from django.apps import AppConfig


class QuotationsConfig(AppConfig):
    """見積書・請求書機能（quotations アプリ）の設定。"""

    default_auto_field = "django.db.models.BigAutoField"
    name = "quotations"
    verbose_name = "見積・請求"

    def ready(self):
        from . import checks  # noqa: F401
