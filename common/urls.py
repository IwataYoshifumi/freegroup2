from django.utils.http import url_has_allowed_host_and_scheme


def resolve_safe_next_url(
    request, fallback_url: str, *, raw_next: str | None = None
) -> str:
    """next パラメータが同一ホストかつ安全なスキームの場合のみ返し、それ以外は fallback_url を返す。"""
    candidate = (
        raw_next
        if raw_next is not None
        else (request.POST.get("next") or request.GET.get("next") or "")
    ).strip()
    if candidate and url_has_allowed_host_and_scheme(
        candidate,
        allowed_hosts={request.get_host()},
        require_https=request.is_secure(),
    ):
        return candidate
    return fallback_url
