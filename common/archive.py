from django.core.exceptions import ValidationError

ARCHIVED_OPERATION_ERROR = (
    "アーカイブ済みのため、この操作はできません。先にアーカイブを解除してください。"
)


def ensure_not_archived(obj, message: str = ARCHIVED_OPERATION_ERROR) -> None:
    """対象オブジェクトがアーカイブ済み（is_archived=True）なら ValidationError を送出する。"""
    if obj is not None and getattr(obj, "is_archived", False):
        raise ValidationError(message)


def format_validation_error(exc: Exception) -> str:
    """ValidationError のメッセージ一覧を ['...'] 形式ではなくプレーンな文章に整形する。"""
    if hasattr(exc, "messages"):
        return "; ".join(str(m) for m in exc.messages)
    return str(exc)
