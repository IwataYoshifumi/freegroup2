"""マスタ系（自社設定・品目・カテゴリー）の画面ビュー（仕様書 §5.1 / §5.9 / §5.10 / §16.1）。"""

from decimal import Decimal, InvalidOperation
import json
import mimetypes

from django.contrib import messages
from django.contrib.auth.mixins import (
    LoginRequiredMixin,
    PermissionRequiredMixin,
    UserPassesTestMixin,
)
from django.core.exceptions import PermissionDenied, ValidationError
from django.db.models import Case, CharField, F, IntegerField, Q, UUIDField, Value, When
from django.http import FileResponse, Http404, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils.http import urlencode
from django.views import View
from django.views.generic import DetailView, ListView

from back_navigator.back_navigator import BackNavigator
from quotations.currencies import (
    CURRENCIES,
    format_currency_amount,
    get_currency_decimal_places,
    get_enabled_currency_choices,
    get_enabled_currency_codes,
)
from quotations.forms.quotation_items import format_decimal_for_input
from quotations.models.choices import BankAccountType
from quotations.forms import (
    CompanyProfileForm,
    ItemForm,
)
from quotations.models import (
    BankAccount,
    CompanyProfile,
    DocumentItemType,
    Invoice,
    InvoiceStatus,
    Item,
    ItemCategory,
    Quotation,
    QuotationStatus,
)
from quotations.permissions import (
    can_edit_invoice,
    can_edit_quotation,
    can_manage_item,
    can_view_cost,
    can_view_invoice,
    can_view_item_cost,
    can_view_item_list,
    can_view_quotation,
)
from quotations.services import (
    build_item_category_tree_rows,
    delete_item_category,
    reorder_bank_accounts,
    reorder_item_categories,
    save_bank_account,
    save_company_profile,
    save_item,
    save_item_category,
    serialize_item_master_detail,
    switch_default_bank_account,
    toggle_bank_account_active,
)


class CompanyProfileEditView(LoginRequiredMixin, PermissionRequiredMixin, View):
    """自社設定の編集画面（シングルトン id=1、§5.1 / §16.1 #17）。"""

    permission_required = "quotations.manage_company_profile"
    template_name = "quotations/masters/company_profile_form.html"

    def get(self, request):
        profile = CompanyProfile.load()
        form = CompanyProfileForm(instance=profile)
        return self._render(request, form, profile)

    def post(self, request):
        profile = CompanyProfile.load()
        form = CompanyProfileForm(request.POST, request.FILES, instance=profile)
        if form.is_valid():
            updated = form.save(commit=False)
            save_company_profile(updated, request.user)
            messages.success(request, "自社設定を保存しました。")
            return redirect("quotations:company_profile")
        return self._render(request, form, profile)

    def _render(self, request, form, profile):
        back = BackNavigator(request)
        return render(
            request,
            self.template_name,
            {
                "form": form,
                "profile": profile,
                "back": back,
                "active_menu": "quotations:company_profile",
                "email_missing_warning": not bool((profile.email or "").strip()),
            },
        )


class CompanyProfileImageView(LoginRequiredMixin, PermissionRequiredMixin, View):
    """自社設定のロゴ・角印画像を配信する（保護ストレージ対応）。"""

    permission_required = "quotations.manage_company_profile"

    def get(self, request, kind):
        if kind not in ("logo", "seal"):
            raise Http404("画像種別が不正です。")
        profile = CompanyProfile.load()
        field_file = profile.logo if kind == "logo" else profile.seal_image
        if (
            not field_file
            or not getattr(field_file, "name", "")
            or not field_file.storage.exists(field_file.name)
        ):
            raise Http404("画像が登録されていません。")
        content_type, _ = mimetypes.guess_type(field_file.name)
        return FileResponse(
            field_file.open("rb"),
            content_type=content_type or "image/png",
        )


class ItemCategoryListView(LoginRequiredMixin, PermissionRequiredMixin, ListView):
    """品目カテゴリー一覧画面（§5.10 / §16.1 #19-3）。"""

    model = ItemCategory
    permission_required = "quotations.manage_item"
    template_name = "quotations/masters/item_category_list.html"
    context_object_name = "categories"

    def get_queryset(self):
        return ItemCategory.objects.select_related("parent").all()

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        show_inactive = (self.request.GET.get("show_inactive") or "").strip() == "1"
        back = BackNavigator(self.request)
        back.push_current(title="品目カテゴリー一覧", keys=["page", "show_inactive"])
        context["back"] = back
        context["active_menu"] = "quotations:item_category_list"
        context["show_inactive"] = show_inactive
        context["category_rows"] = build_item_category_tree_rows(
            active_only=not show_inactive
        )
        context["top_parent_choices"] = ItemCategory.objects.filter(
            parent__isnull=True, is_active=True
        ).order_by("sort_order", "id")
        return context


def _is_show_inactive(request, payload=None) -> bool:
    if isinstance(payload, dict) and "show_inactive" in payload:
        return bool(payload.get("show_inactive"))
    return (
        request.POST.get("show_inactive") or request.GET.get("show_inactive") or ""
    ).strip() == "1"


def _item_category_rows_html(request, *, show_inactive: bool) -> str:
    back = BackNavigator(request)
    back.push_current(title="品目カテゴリー一覧", keys=["page", "show_inactive"])
    return render_to_string(
        "quotations/masters/_item_category_rows.html",
        {
            "category_rows": build_item_category_tree_rows(
                active_only=not show_inactive
            ),
            "top_parent_choices": ItemCategory.objects.filter(
                parent__isnull=True, is_active=True
            ).order_by("sort_order", "id"),
            "show_inactive": show_inactive,
            "back": back,
        },
        request=request,
    )


def _format_category_validation_error(exc: ValidationError) -> str:
    raw_msgs = []
    if getattr(exc, "message_dict", None):
        for errs in exc.message_dict.values():
            raw_msgs.extend(errs)
    if not raw_msgs:
        raw_msgs = list(exc.messages)
    formatted = []
    for msg in raw_msgs:
        if "既に存在します" in msg:
            formatted.append("同じ名前のカテゴリがあります。")
        elif "空ではいけません" in msg or "空にできません" in msg or "必須です" in msg:
            formatted.append("カテゴリ名を入力してください。")
        else:
            formatted.append(msg)
    return " / ".join(formatted)


class ItemCategoryReorderView(LoginRequiredMixin, PermissionRequiredMixin, View):
    """品目カテゴリーのドラッグ並び替えを同じ親の中で一括保存する。"""

    permission_required = "quotations.manage_item"

    def post(self, request):
        try:
            payload = json.loads(request.body.decode("utf-8") or "{}")
        except (ValueError, UnicodeDecodeError):
            return JsonResponse({"ok": False, "error": "不正なリクエストです。"}, status=400)
        parent_id = (payload.get("parent_id") or "").strip() or None
        moved_category_id = (payload.get("moved_category_id") or "").strip() or None
        ordered_ids = payload.get("ordered_ids")
        if not isinstance(ordered_ids, list):
            return JsonResponse({"ok": False, "error": "ordered_ids が不正です。"}, status=400)
        try:
            reorder_item_categories(
                request.user,
                parent_id=parent_id,
                ordered_ids=ordered_ids,
                moved_category_id=moved_category_id,
            )
        except ValidationError as exc:
            return JsonResponse({"ok": False, "error": _format_category_validation_error(exc)}, status=400)
        except PermissionDenied as exc:
            return JsonResponse({"ok": False, "error": str(exc)}, status=403)
        show_inactive = _is_show_inactive(request, payload)
        return JsonResponse(
            {"ok": True, "rows_html": _item_category_rows_html(request, show_inactive=show_inactive)}
        )


class ItemCategoryInlineCreateView(LoginRequiredMixin, PermissionRequiredMixin, View):
    """品目カテゴリーを一覧画面からインラインで追加する。"""

    permission_required = "quotations.manage_item"

    def post(self, request):
        try:
            payload = json.loads(request.body.decode("utf-8") or "{}")
        except (ValueError, UnicodeDecodeError):
            return JsonResponse({"ok": False, "error": "不正なリクエストです。"}, status=400)
        name = (payload.get("name") or "").strip()
        parent_id = (payload.get("parent_id") or "").strip() or None
        parent = None
        if parent_id:
            parent = ItemCategory.objects.filter(pk=parent_id).first()
            if parent is None:
                return JsonResponse({"ok": False, "error": "指定された親カテゴリが見つかりません。"}, status=400)
        cat = ItemCategory(parent=parent, name=name, is_active=True)
        try:
            save_item_category(cat, request.user)
        except ValidationError as exc:
            return JsonResponse({"ok": False, "error": _format_category_validation_error(exc)}, status=400)
        show_inactive = _is_show_inactive(request, payload)
        return JsonResponse(
            {
                "ok": True,
                "category_id": str(cat.pk),
                "rows_html": _item_category_rows_html(request, show_inactive=show_inactive),
            }
        )


class ItemCategoryInlineRenameView(LoginRequiredMixin, PermissionRequiredMixin, View):
    """品目カテゴリーの名称・親カテゴリーを一覧画面からインラインで変更する。"""

    permission_required = "quotations.manage_item"

    def post(self, request, pk):
        try:
            payload = json.loads(request.body.decode("utf-8") or "{}")
        except (ValueError, UnicodeDecodeError):
            return JsonResponse({"ok": False, "error": "不正なリクエストです。"}, status=400)
        cat = get_object_or_404(ItemCategory, pk=pk)
        cat.name = (payload.get("name") or "").strip()
        if "parent_id" in payload:
            parent_id = (payload.get("parent_id") or "").strip() or None
            if parent_id:
                parent = ItemCategory.objects.filter(pk=parent_id).first()
                if parent is None:
                    return JsonResponse(
                        {"ok": False, "error": "指定された親カテゴリが見つかりません。"},
                        status=400,
                    )
                cat.parent = parent
            else:
                cat.parent = None
        try:
            save_item_category(cat, request.user)
        except ValidationError as exc:
            return JsonResponse({"ok": False, "error": _format_category_validation_error(exc)}, status=400)
        show_inactive = _is_show_inactive(request, payload)
        return JsonResponse(
            {
                "ok": True,
                "category_id": str(cat.pk),
                "rows_html": _item_category_rows_html(request, show_inactive=show_inactive),
            }
        )


class ItemCategoryToggleActiveView(LoginRequiredMixin, PermissionRequiredMixin, View):
    """品目カテゴリーの有効/無効を切り替える（親無効化時は子も無効化）。"""

    permission_required = "quotations.manage_item"

    def _redirect_list(self, show_inactive: bool):
        url = reverse("quotations:item_category_list")
        if show_inactive:
            return redirect(f"{url}?show_inactive=1")
        return redirect(url)

    def post(self, request, pk):
        is_ajax = request.headers.get("X-Requested-With") == "XMLHttpRequest"
        show_inactive = _is_show_inactive(request)
        cat = get_object_or_404(ItemCategory.objects.select_related("parent"), pk=pk)
        if not cat.is_active and cat.parent_id and not cat.parent.is_active:
            err = "親カテゴリを有効にしてから有効にできます。"
            if is_ajax:
                return JsonResponse({"ok": False, "error": err}, status=400)
            messages.error(request, err)
            return self._redirect_list(show_inactive)
        cat.is_active = not cat.is_active
        try:
            save_item_category(cat, request.user)
        except ValidationError as exc:
            err = _format_category_validation_error(exc)
            if is_ajax:
                return JsonResponse({"ok": False, "error": err}, status=400)
            messages.error(request, err)
            return self._redirect_list(show_inactive)
        if is_ajax:
            return JsonResponse(
                {
                    "ok": True,
                    "category_id": str(cat.pk),
                    "is_active": cat.is_active,
                    "rows_html": _item_category_rows_html(request, show_inactive=show_inactive),
                }
            )
        return self._redirect_list(show_inactive)


class ItemCategoryDeleteView(LoginRequiredMixin, PermissionRequiredMixin, View):
    """未使用の品目カテゴリーを削除する確認画面と実行処理。"""

    permission_required = "quotations.manage_item"
    template_name = "quotations/masters/item_category_confirm_delete.html"

    def _precheck_error(self, category) -> str:
        if Item.objects.filter(category_id=category.pk).exists():
            return "品目が登録されているカテゴリは削除できません。"
        if ItemCategory.objects.filter(parent_id=category.pk).exists():
            return "子があるカテゴリは削除できません。"
        return ""

    def get(self, request, pk):
        category = get_object_or_404(ItemCategory, pk=pk)
        back = BackNavigator(request)
        return render(
            request,
            self.template_name,
            {
                "category": category,
                "error_message": self._precheck_error(category),
                "back": back,
                "active_menu": "quotations:item_category_list",
            },
        )

    def post(self, request, pk):
        category = get_object_or_404(ItemCategory, pk=pk)
        back = BackNavigator(request)
        try:
            deleted_name = delete_item_category(category.pk, request.user)
        except ValidationError as exc:
            return render(
                request,
                self.template_name,
                {
                    "category": category,
                    "error_message": _format_category_validation_error(exc),
                    "back": back,
                    "active_menu": "quotations:item_category_list",
                },
                status=400,
            )
        messages.success(request, f"カテゴリー「{deleted_name}」を削除しました。")
        return redirect(back.back_url or reverse("quotations:item_category_list"))


class ItemViewPermissionMixin(LoginRequiredMixin, UserPassesTestMixin):
    """品目一覧・詳細の閲覧権限（見積または請求の閲覧、または品目管理）。"""

    def test_func(self):
        return can_view_item_list(self.request.user)


ITEM_DEFAULT_SORT: list[tuple[str, str]] = [("category", "asc"), ("name", "asc")]
ITEM_CATEGORY_SORT_ANNOTATIONS: tuple[str, ...] = (
    "_sort_cat_top_order",
    "_sort_cat_top_name",
    "_sort_cat_top_id",
    "_sort_cat_is_child",
    "_sort_cat_child_order",
    "_sort_cat_child_name",
    "_sort_cat_child_id",
)
ITEM_SORT_FIELDS: dict[str, str | tuple[str, ...]] = {
    "category": ITEM_CATEGORY_SORT_ANNOTATIONS,
    "name": "name",
    "model_number": "model_number",
    "maker_name": "maker_name",
    "unit": "unit",
    "currency": "currency",
    "standard_unit_price": "standard_unit_price",
    "standard_cost_unit_price": "standard_cost_unit_price",
    "is_active": "is_active",
}
ITEM_NULLABLE_SORT_KEYS = {"category", "standard_unit_price", "standard_cost_unit_price"}
ITEM_SORT_LABELS: list[tuple[str, str]] = [
    ("category", "カテゴリー"),
    ("name", "品名"),
    ("model_number", "型番"),
    ("maker_name", "メーカー"),
    ("unit", "単位"),
    ("currency", "通貨"),
    ("standard_unit_price", "標準単価"),
    ("standard_cost_unit_price", "標準仕入れ単価"),
    ("is_active", "状態"),
]


def _allowed_item_sort_columns(*, can_view_cost: bool) -> list[dict[str, str]]:
    return [
        {"key": k, "label": label}
        for k, label in ITEM_SORT_LABELS
        if can_view_cost or k != "standard_cost_unit_price"
    ]


def _parse_item_sort(params, *, can_view_cost: bool) -> tuple[list[tuple[str, str]], bool]:
    """品目一覧のソート指定を解釈する。未指定時はカテゴリー昇順→品名昇順を既定とする。"""
    allowed_keys = {c["key"] for c in _allowed_item_sort_columns(can_view_cost=can_view_cost)}
    tokens: list[tuple[str, str]] = []
    seen: set[str] = set()

    raw_sort = (params.get("sort") or "").strip()
    raw_dir = (params.get("dir") or "").strip().lower()
    chunks = [c.strip() for c in raw_sort.split(",") if c.strip()] if raw_sort else []

    if chunks:
        for idx, chunk in enumerate(chunks):
            if chunk.startswith("-"):
                direction = "desc"
                key = chunk[1:].strip()
            else:
                direction = "desc" if (idx == 0 and len(chunks) == 1 and raw_dir == "desc") else "asc"
                key = chunk
            if key in allowed_keys and key not in seen:
                seen.add(key)
                tokens.append((key, direction))
                if len(tokens) >= 2:
                    break
    else:
        for k_param, d_param in (("sort1", "dir1"), ("sort2", "dir2")):
            key = (params.get(k_param) or "").strip()
            direction = "desc" if (params.get(d_param) or "").strip().lower() == "desc" else "asc"
            if key in allowed_keys and key not in seen:
                seen.add(key)
                tokens.append((key, direction))

    if not tokens:
        return list(ITEM_DEFAULT_SORT), False
    return tokens, True


def _apply_item_list_sort(qs, tokens: list[tuple[str, str]]):
    """カテゴリーの階層順序（親 sort_order → 親内子 sort_order）を含めた安定した DB ソートを適用する。"""
    qs = qs.annotate(
        _sort_cat_top_order=Case(
            When(category__parent__isnull=False, then=F("category__parent__sort_order")),
            When(category__isnull=False, then=F("category__sort_order")),
            default=Value(None),
            output_field=IntegerField(),
        ),
        _sort_cat_top_name=Case(
            When(category__parent__isnull=False, then=F("category__parent__name")),
            When(category__isnull=False, then=F("category__name")),
            default=Value(None),
            output_field=CharField(),
        ),
        _sort_cat_top_id=Case(
            When(category__parent__isnull=False, then=F("category__parent_id")),
            When(category__isnull=False, then=F("category_id")),
            default=Value(None),
            output_field=UUIDField(),
        ),
        _sort_cat_is_child=Case(
            When(category__parent__isnull=False, then=Value(1)),
            When(category__isnull=False, then=Value(0)),
            default=Value(None),
            output_field=IntegerField(),
        ),
        _sort_cat_child_order=Case(
            When(category__parent__isnull=False, then=F("category__sort_order")),
            When(category__isnull=False, then=Value(0)),
            default=Value(None),
            output_field=IntegerField(),
        ),
        _sort_cat_child_name=Case(
            When(category__isnull=False, then=F("category__name")),
            default=Value(None),
            output_field=CharField(),
        ),
        _sort_cat_child_id=Case(
            When(category__isnull=False, then=F("category_id")),
            default=Value(None),
            output_field=UUIDField(),
        ),
    )

    order_exprs = []
    seen_keys: set[str] = set()
    for key, direction in tokens:
        field_spec = ITEM_SORT_FIELDS[key]
        field_names = field_spec if isinstance(field_spec, tuple) else (field_spec,)
        seen_keys.add(key)
        for field_name in field_names:
            if key in ITEM_NULLABLE_SORT_KEYS:
                expr = (
                    F(field_name).desc(nulls_last=True)
                    if direction == "desc"
                    else F(field_name).asc(nulls_last=True)
                )
            else:
                expr = F(field_name).desc() if direction == "desc" else F(field_name).asc()
            order_exprs.append(expr)

    if "name" not in seen_keys:
        order_exprs.append(F("name").asc())
    order_exprs.append(F("id").asc())
    return qs.order_by(*order_exprs)


def _build_item_sort_context(
    params,
    tokens: list[tuple[str, str]],
    *,
    is_custom: bool,
    can_view_cost: bool,
    per_page: int = 50,
) -> dict:
    columns = _allowed_item_sort_columns(can_view_cost=can_view_cost)
    label_map = {c["key"]: c["label"] for c in columns}

    base_query_items: list[tuple[str, str]] = []
    for k in ("q", "category", "maker", "active"):
        v = params.get(k)
        if v is not None and v != "":
            base_query_items.append((k, v))
    if per_page != ITEM_DEFAULT_PER_PAGE:
        base_query_items.append(("per_page", str(per_page)))

    primary_key, primary_dir = tokens[0]
    header_columns: dict[str, dict[str, str]] = {}
    for col in columns:
        ckey = col["key"]
        if ckey == primary_key:
            next_dir = "desc" if primary_dir == "asc" else "asc"
            indicator = "▴" if primary_dir == "asc" else "▾"
        else:
            next_dir = "asc"
            indicator = ""
        sort_param = ckey if next_dir == "asc" else f"-{ckey}"
        q_str = urlencode([*base_query_items, ("sort", sort_param)])
        header_columns[ckey] = {
            "url": f"?{q_str}",
            "indicator": indicator,
        }

    desc_parts = [
        f"{label_map[k]}（{'降順' if d == 'desc' else '昇順'}）"
        for k, d in tokens
        if k in label_map
    ]
    sort_summary_text = " → ".join(desc_parts)

    sort_rows = [{"key": k, "dir": d} for k, d in tokens[:2]]
    while len(sort_rows) < 2:
        sort_rows.append({"key": "", "dir": "asc"})

    sort_value = (
        ",".join(("-" if d == "desc" else "") + k for k, d in tokens)
        if is_custom
        else ""
    )
    reset_q = urlencode(base_query_items)
    reset_sort_url = f"?{reset_q}" if reset_q else "?"

    return {
        "sort_columns": columns,
        "sort_headers": header_columns,
        "sort_rows": sort_rows,
        "sort_is_custom": is_custom,
        "sort_value": sort_value,
        "sort_summary_text": sort_summary_text,
        "reset_sort_url": reset_sort_url,
    }


ITEM_PER_PAGE_CHOICES: tuple[int, ...] = (20, 50, 100)
ITEM_DEFAULT_PER_PAGE: int = 50


class ItemListView(ItemViewPermissionMixin, ListView):
    """品目一覧画面（§5.9 / §16.1 #19-2）。"""

    model = Item
    template_name = "quotations/masters/item_list.html"
    context_object_name = "items"
    paginate_by = ITEM_DEFAULT_PER_PAGE

    def _resolve_per_page(self) -> int:
        raw = (self.request.GET.get("per_page") or "").strip()
        try:
            n = int(raw)
        except (TypeError, ValueError):
            return ITEM_DEFAULT_PER_PAGE
        return n if n in ITEM_PER_PAGE_CHOICES else ITEM_DEFAULT_PER_PAGE

    def get_paginate_by(self, queryset):
        return self._resolve_per_page()

    def get_queryset(self):
        qs = Item.objects.select_related("category", "category__parent", "default_tax_category")

        q = (self.request.GET.get("q") or "").strip()
        if q:
            qs = qs.filter(
                Q(name__icontains=q)
                | Q(maker_name__icontains=q)
                | Q(model_number__icontains=q)
            )

        category_id = (self.request.GET.get("category") or "").strip()
        if category_id:
            qs = qs.filter(Q(category_id=category_id) | Q(category__parent_id=category_id))

        maker = (self.request.GET.get("maker") or "").strip()
        if maker:
            qs = qs.filter(maker_name=maker)

        active_filter = self.request.GET.get("active", "active")
        if active_filter == "active":
            qs = qs.filter(is_active=True)
        elif active_filter == "inactive":
            qs = qs.filter(is_active=False)

        can_view_cost = can_view_item_cost(self.request.user)
        tokens, _ = _parse_item_sort(self.request.GET, can_view_cost=can_view_cost)
        return _apply_item_list_sort(qs, tokens)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        back = BackNavigator(self.request)
        back.push_current(
            title="品目一覧",
            keys=["q", "category", "maker", "active", "sort", "dir", "per_page", "page"],
        )
        context["back"] = back
        context["active_menu"] = "quotations:item_list"
        context["can_manage_item"] = can_manage_item(self.request.user)
        can_view_cost = can_view_item_cost(self.request.user)
        context["can_view_cost"] = can_view_cost
        for item in context["items"]:
            dec_places = get_currency_decimal_places(item.currency)
            item.unit_price_display = (
                format_currency_amount(item.standard_unit_price, item.currency)
                if item.standard_unit_price is not None
                else "-"
            )
            item.unit_price_input = format_decimal_for_input(
                item.standard_unit_price, dec_places
            )
            if can_view_cost:
                item.cost_unit_price_display = (
                    format_currency_amount(item.standard_cost_unit_price, item.currency)
                    if item.standard_cost_unit_price is not None
                    else "-"
                )
                item.cost_unit_price_input = format_decimal_for_input(
                    item.standard_cost_unit_price, dec_places
                )
            else:
                item.cost_unit_price_display = "-"
                item.cost_unit_price_input = ""
        active_categories = [
            r["category"] for r in build_item_category_tree_rows(active_only=True)
        ]
        all_categories = [
            r["category"] for r in build_item_category_tree_rows(active_only=False)
        ]
        context["categories"] = active_categories
        context["inline_categories_data"] = [
            {
                "id": str(c.pk),
                "label": c.display_hierarchy_name,
                "is_active": c.is_active,
            }
            for c in all_categories
        ]
        context["inline_currencies_data"] = [
            {"code": code, "label": label}
            for code, label in get_enabled_currency_choices()
        ]
        context["makers"] = list(
            Item.objects.exclude(maker_name="")
            .values_list("maker_name", flat=True)
            .distinct()
            .order_by("maker_name")
        )
        context["current_q"] = self.request.GET.get("q", "")
        context["current_category"] = self.request.GET.get("category", "")
        context["current_maker"] = self.request.GET.get("maker", "")
        context["current_active"] = self.request.GET.get("active", "active")
        per_page = self._resolve_per_page()
        context["per_page"] = per_page
        context["default_per_page"] = ITEM_DEFAULT_PER_PAGE
        context["per_page_choices"] = list(ITEM_PER_PAGE_CHOICES)
        tokens, is_custom = _parse_item_sort(
            self.request.GET, can_view_cost=can_view_cost
        )
        context.update(
            _build_item_sort_context(
                self.request.GET,
                tokens,
                is_custom=is_custom,
                can_view_cost=can_view_cost,
                per_page=per_page,
            )
        )
        return context


class ItemDetailView(ItemViewPermissionMixin, DetailView):
    """品目詳細画面（通常HTMLおよびモーダル用JSON応答、§5.9）。"""

    model = Item
    template_name = "quotations/masters/item_detail.html"
    context_object_name = "item"

    def get_queryset(self):
        return Item.objects.select_related(
            "category", "default_tax_category", "created_by", "updated_by"
        )

    def get(self, request, *args, **kwargs):
        accept = request.headers.get("Accept", "")
        is_ajax = (
            request.headers.get("x-requested-with") == "XMLHttpRequest"
            or "application/json" in accept
        )
        if is_ajax:
            self.object = self.get_object()
            target_quotation, target_invoice = _resolve_item_search_target(request)
            show_cost = (
                can_view_item_cost(request.user)
                and target_invoice is None
                and (
                    target_quotation is None
                    or can_view_cost(request.user, target_quotation)
                )
            )
            payload = serialize_item_master_detail(
                self.object,
                show_cost=show_cost,
                can_manage=can_manage_item(request.user),
            )
            return JsonResponse({"ok": True, "item": payload})
        return super().get(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        back = BackNavigator(self.request)
        back.push_current(title=f"品目: {self.object.name}", keys=["page"])
        context["back"] = back
        context["active_menu"] = "quotations:item_list"
        context["can_manage_item"] = can_manage_item(self.request.user)
        context["can_view_cost"] = can_view_item_cost(self.request.user)
        return context


class ItemCreateView(LoginRequiredMixin, PermissionRequiredMixin, View):
    """品目登録画面（§5.9 / §16.1 #19-2）。"""

    permission_required = "quotations.manage_item"
    template_name = "quotations/masters/item_form.html"

    def get(self, request):
        form = ItemForm()
        return render(
            request,
            self.template_name,
            {
                "form": form,
                "is_create": True,
                "back": BackNavigator(request),
                "active_menu": "quotations:item_list",
            },
        )

    def post(self, request):
        form = ItemForm(request.POST)
        if form.is_valid():
            item = form.save(commit=False)
            save_item(item, request.user)
            messages.success(request, f"品目「{item.name}」を登録しました。")
            return redirect(reverse("quotations:item_detail", kwargs={"pk": item.pk}))
        return render(
            request,
            self.template_name,
            {
                "form": form,
                "is_create": True,
                "back": BackNavigator(request),
                "active_menu": "quotations:item_list",
            },
        )


class ItemUpdateView(LoginRequiredMixin, PermissionRequiredMixin, View):
    """品目編集画面（§5.9 / §16.1 #19-2）。"""

    permission_required = "quotations.manage_item"
    template_name = "quotations/masters/item_form.html"

    def get(self, request, pk):
        item = get_object_or_404(Item, pk=pk)
        form = ItemForm(instance=item)
        return render(
            request,
            self.template_name,
            {
                "form": form,
                "is_create": False,
                "item": item,
                "back": BackNavigator(request),
                "active_menu": "quotations:item_list",
            },
        )

    def post(self, request, pk):
        item = get_object_or_404(Item, pk=pk)
        form = ItemForm(request.POST, instance=item)
        if form.is_valid():
            updated = form.save(commit=False)
            save_item(updated, request.user)
            messages.success(request, f"品目「{updated.name}」を更新しました。")
            return redirect(reverse("quotations:item_detail", kwargs={"pk": updated.pk}))
        return render(
            request,
            self.template_name,
            {
                "form": form,
                "is_create": False,
                "item": item,
                "back": BackNavigator(request),
                "active_menu": "quotations:item_list",
            },
        )


class ItemActivateView(LoginRequiredMixin, PermissionRequiredMixin, View):
    """無効な品目を詳細画面から有効化する POST エンドポイント。"""

    permission_required = "quotations.manage_item"

    def post(self, request, pk):
        item = get_object_or_404(Item, pk=pk)
        if not item.is_active:
            item.is_active = True
            save_item(item, request.user)
            messages.success(request, f"品目「{item.name}」を有効にしました。")
        detail_url = reverse("quotations:item_detail", kwargs={"pk": item.pk})
        back_param = (request.POST.get("back_stack") or "").strip()
        if back_param:
            return redirect(f"{detail_url}?back_stack={back_param}")
        return redirect(detail_url)


def _format_item_validation_error(exc: ValidationError) -> str:
    raw_msgs: list[str] = []
    if hasattr(exc, "message_dict"):
        for errs in exc.message_dict.values():
            raw_msgs.extend(errs)
    if not raw_msgs:
        raw_msgs = list(exc.messages)
    return " / ".join(raw_msgs) or "入力内容をご確認ください。"


class ItemInlineEditView(LoginRequiredMixin, PermissionRequiredMixin, View):
    """品目一覧画面から 1 行をインライン編集で保存する POST 専用エンドポイント。"""

    permission_required = "quotations.manage_item"

    def post(self, request, pk):
        item = get_object_or_404(Item.objects.select_related("category__parent"), pk=pk)
        if request.content_type and "application/json" in request.content_type:
            try:
                payload = json.loads(request.body.decode("utf-8") or "{}")
            except (ValueError, UnicodeDecodeError):
                return JsonResponse(
                    {"ok": False, "error": "不正なリクエストです。"}, status=400
                )
            if not isinstance(payload, dict):
                return JsonResponse(
                    {"ok": False, "error": "不正なリクエストです。"}, status=400
                )
        else:
            payload = request.POST

        name = (payload.get("name") or "").strip()
        if not name:
            return JsonResponse(
                {"ok": False, "error": "品名を入力してください。"}, status=400
            )
        item.name = name

        if "model_number" in payload:
            item.model_number = (payload.get("model_number") or "").strip()
        if "maker_name" in payload:
            item.maker_name = (payload.get("maker_name") or "").strip()
        if "unit" in payload:
            item.unit = (payload.get("unit") or "").strip()

        if "currency" in payload:
            new_currency = (payload.get("currency") or "").strip().upper()
            if new_currency and new_currency not in get_enabled_currency_codes():
                return JsonResponse(
                    {"ok": False, "error": f"使用できない通貨コードです: {new_currency}"},
                    status=400,
                )
            if new_currency:
                item.currency = new_currency

        if "category_id" in payload or "category" in payload:
            raw_cat = payload.get("category_id")
            if raw_cat is None:
                raw_cat = payload.get("category")
            cat_id = (str(raw_cat).strip() if raw_cat is not None else "") or None
            if cat_id:
                try:
                    cat = (
                        ItemCategory.objects.filter(pk=cat_id)
                        .select_related("parent")
                        .first()
                    )
                except (ValueError, ValidationError):
                    cat = None
                if cat is None or (not cat.is_active and cat.pk != item.category_id):
                    return JsonResponse(
                        {"ok": False, "error": "有効なカテゴリーを選択してください。"},
                        status=400,
                    )
                item.category = cat
            else:
                item.category = None

        if "standard_unit_price" in payload:
            raw_price = (str(payload.get("standard_unit_price") or "")).strip().replace(",", "")
            if raw_price == "":
                item.standard_unit_price = None
            else:
                try:
                    item.standard_unit_price = Decimal(raw_price)
                except InvalidOperation:
                    return JsonResponse(
                        {"ok": False, "error": "標準単価は数値で入力してください。"},
                        status=400,
                    )

        can_view_cost = can_view_item_cost(request.user)
        if can_view_cost and "standard_cost_unit_price" in payload:
            raw_cost = (str(payload.get("standard_cost_unit_price") or "")).strip().replace(",", "")
            if raw_cost == "":
                item.standard_cost_unit_price = None
            else:
                try:
                    item.standard_cost_unit_price = Decimal(raw_cost)
                except InvalidOperation:
                    return JsonResponse(
                        {"ok": False, "error": "標準仕入れ単価は数値で入力してください。"},
                        status=400,
                    )
        if can_view_cost and "memo" in payload:
            item.memo = (str(payload.get("memo") or "")).strip()

        if "is_active" in payload:
            raw_active = payload.get("is_active")
            if isinstance(raw_active, bool):
                item.is_active = raw_active
            else:
                item.is_active = str(raw_active).strip().lower() in (
                    "1",
                    "true",
                    "yes",
                    "on",
                    "active",
                )

        try:
            item = save_item(item, request.user)
        except ValidationError as exc:
            return JsonResponse(
                {"ok": False, "error": _format_item_validation_error(exc)}, status=400
            )

        dec_places = get_currency_decimal_places(item.currency)
        resp_item = {
            "id": str(item.pk),
            "name": item.name,
            "detail_url": reverse("quotations:item_detail", kwargs={"pk": item.pk}),
            "model_number": item.model_number,
            "maker_name": item.maker_name,
            "category_id": str(item.category_id) if item.category_id else "",
            "category_display": item.category.display_hierarchy_name if item.category else "-",
            "unit": item.unit,
            "currency": item.currency,
            "currency_display": item.currency_display,
            "unit_price_input": format_decimal_for_input(item.standard_unit_price, dec_places),
            "unit_price_display": (
                format_currency_amount(item.standard_unit_price, item.currency)
                if item.standard_unit_price is not None
                else "-"
            ),
            "is_active": item.is_active,
            "status_display": "有効" if item.is_active else "無効",
        }
        if can_view_cost:
            resp_item["cost_unit_price_input"] = format_decimal_for_input(
                item.standard_cost_unit_price, dec_places
            )
            resp_item["cost_unit_price_display"] = (
                format_currency_amount(item.standard_cost_unit_price, item.currency)
                if item.standard_cost_unit_price is not None
                else "-"
            )
            resp_item["memo"] = item.memo
        return JsonResponse({"ok": True, "item": resp_item})


def _resolve_item_search_target(request):
    """品目検索・候補APIの共通対象帳票解決と閲覧権限チェック。"""
    target_quotation = None
    target_invoice = None
    quotation_id = (request.GET.get("quotation_id") or "").strip()
    invoice_id = (request.GET.get("invoice_id") or "").strip()
    if quotation_id:
        target_quotation = get_object_or_404(Quotation, pk=quotation_id)
        if not can_view_quotation(request.user, target_quotation):
            raise PermissionDenied
    elif invoice_id:
        target_invoice = get_object_or_404(Invoice, pk=invoice_id)
        if not can_view_invoice(request.user, target_invoice):
            raise PermissionDenied
    return target_quotation, target_invoice


def _filter_item_search_queryset(request, target_quotation, target_invoice):
    """品目検索・候補APIの共通クエリセット絞り込み（有効・同通貨・キーワード・カテゴリ）。"""
    qs = Item.objects.filter(is_active=True).select_related(
        "category", "category__parent", "default_tax_category"
    )
    if target_quotation is not None:
        qs = qs.filter(currency=target_quotation.currency)
    elif target_invoice is not None:
        qs = qs.filter(currency=target_invoice.currency)

    q = (request.GET.get("q") or "").strip()
    if q:
        qs = qs.filter(
            Q(name__icontains=q)
            | Q(maker_name__icontains=q)
            | Q(model_number__icontains=q)
            | Q(category__name__icontains=q)
        )

    category_id = (request.GET.get("category") or "").strip()
    if category_id:
        qs = qs.filter(Q(category_id=category_id) | Q(category__parent_id=category_id))

    return qs.order_by("sort_order", "id")


class ItemSearchView(ItemViewPermissionMixin, ListView):
    """明細「品目から選ぶ」用の品目検索画面（有効＋同通貨限定、§7.6 / §16.1 #19-4）。"""

    model = Item
    template_name = "quotations/masters/item_search.html"
    context_object_name = "items"
    paginate_by = 30

    def dispatch(self, request, *args, **kwargs):
        self.target_quotation, self.target_invoice = _resolve_item_search_target(request)
        return super().dispatch(request, *args, **kwargs)

    def get_queryset(self):
        return _filter_item_search_queryset(
            self.request, self.target_quotation, self.target_invoice
        )

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        back = BackNavigator(self.request)
        back.push_current(
            title="品目から選ぶ",
            keys=["q", "category", "quotation_id", "invoice_id", "parent_id", "page"],
        )
        can_view_cost_flag = can_view_item_cost(self.request.user)
        item_rows = [
            {
                "item": it,
                "currency_display": (
                    CURRENCIES[it.currency].name if it.currency in CURRENCIES else it.currency
                ),
                "unit_price_display": format_currency_amount(
                    it.standard_unit_price, it.currency
                ),
                "cost_unit_price_display": (
                    format_currency_amount(it.standard_cost_unit_price, it.currency)
                    if can_view_cost_flag and it.standard_cost_unit_price is not None
                    else "-"
                ),
            }
            for it in context["items"]
        ]
        if self.target_quotation is not None:
            can_pick = bool(
                self.target_quotation.status == QuotationStatus.DRAFT
                and can_edit_quotation(self.request.user, self.target_quotation)
            )
            heading_choices = list(
                self.target_quotation.items.filter(
                    item_type=DocumentItemType.HEADING
                ).order_by("sort_order", "id")
            )
            active_menu = "quotations:quotation_list"
        elif self.target_invoice is not None:
            can_pick = bool(
                self.target_invoice.status == InvoiceStatus.DRAFT
                and can_edit_invoice(self.request.user, self.target_invoice)
            )
            heading_choices = list(
                self.target_invoice.items.filter(
                    item_type=DocumentItemType.HEADING
                ).order_by("sort_order", "id")
            )
            active_menu = "quotations:invoice_list"
        else:
            can_pick = False
            heading_choices = []
            active_menu = "quotations:item_list"

        context["back"] = back
        context["active_menu"] = active_menu
        context["quotation"] = self.target_quotation
        context["invoice"] = self.target_invoice
        context["can_pick"] = can_pick
        context["can_view_cost"] = can_view_cost_flag
        context["item_rows"] = item_rows
        context["categories"] = [
            r["category"] for r in build_item_category_tree_rows(active_only=True)
        ]
        context["heading_choices"] = heading_choices
        context["current_q"] = (self.request.GET.get("q") or "").strip()
        context["current_category"] = (self.request.GET.get("category") or "").strip()
        context["current_parent_id"] = (self.request.GET.get("parent_id") or "").strip()
        return context


class ItemSearchSuggestView(ItemViewPermissionMixin, View):
    """明細編集画面の品名入力サジェスト用 JSON API（有効＋同通貨＋権限配慮、最大10件）。"""

    MAX_RESULTS = 10

    def get(self, request):
        target_quotation, target_invoice = _resolve_item_search_target(request)
        q = (request.GET.get("q") or "").strip()
        category_id = (request.GET.get("category") or "").strip()
        if not q and not category_id:
            return JsonResponse({"ok": True, "items": [], "has_more": False})

        qs = _filter_item_search_queryset(request, target_quotation, target_invoice)
        show_cost = (
            can_view_item_cost(request.user)
            and target_invoice is None
            and (target_quotation is None or can_view_cost(request.user, target_quotation))
        )

        fetched = list(qs[: self.MAX_RESULTS + 1])
        has_more = len(fetched) > self.MAX_RESULTS
        items_payload = []
        for it in fetched[: self.MAX_RESULTS]:
            dec_places = get_currency_decimal_places(it.currency)
            entry = {
                "id": str(it.pk),
                "name": it.name,
                "model_number": it.model_number or "",
                "maker_name": it.maker_name or "",
                "unit": it.unit or "",
                "unit_price": format_decimal_for_input(it.standard_unit_price, dec_places),
                "unit_price_display": format_currency_amount(
                    it.standard_unit_price, it.currency
                ),
                "tax_category": (
                    str(it.default_tax_category_id) if it.default_tax_category_id else ""
                ),
            }
            if show_cost:
                entry["cost_unit_price"] = (
                    format_decimal_for_input(it.standard_cost_unit_price, dec_places)
                    if it.standard_cost_unit_price is not None
                    else ""
                )
                entry["cost_unit_price_display"] = (
                    format_currency_amount(it.standard_cost_unit_price, it.currency)
                    if it.standard_cost_unit_price is not None
                    else ""
                )
            items_payload.append(entry)

        return JsonResponse({"ok": True, "items": items_payload, "has_more": has_more})


class BankAccountListView(LoginRequiredMixin, PermissionRequiredMixin, ListView):
    """自社口座一覧画面（§5.2 / §16.1 #18）。"""

    model = BankAccount
    permission_required = "quotations.manage_company_profile"
    template_name = "quotations/masters/bank_account_list.html"
    context_object_name = "accounts"

    def get_queryset(self):
        show_inactive = (self.request.GET.get("show_inactive") or "").strip() == "1"
        qs = BankAccount.objects.all()
        if not show_inactive:
            qs = qs.filter(is_active=True)
        return qs.order_by("sort_order", "id")

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        show_inactive = (self.request.GET.get("show_inactive") or "").strip() == "1"
        back = BackNavigator(self.request)
        back.push_current(title="自社口座一覧", keys=["page", "show_inactive"])
        context["back"] = back
        context["active_menu"] = "quotations:bank_account_list"
        context["show_inactive"] = show_inactive
        context["account_type_choices"] = BankAccountType.choices
        context["has_active_account"] = BankAccount.objects.filter(is_active=True).exists()
        return context


def _bank_account_rows_html(request, *, show_inactive: bool) -> str:
    qs = BankAccount.objects.all()
    if not show_inactive:
        qs = qs.filter(is_active=True)
    return render_to_string(
        "quotations/masters/_bank_account_rows.html",
        {
            "accounts": qs.order_by("sort_order", "id"),
            "show_inactive": show_inactive,
            "account_type_choices": BankAccountType.choices,
        },
        request=request,
    )


def _format_bank_account_validation_error(exc: ValidationError) -> str:
    field_labels = {
        "bank_name": "銀行名",
        "branch_name": "支店名",
        "account_type": "種別",
        "account_number": "口座番号",
        "account_holder": "口座名義",
    }
    if getattr(exc, "message_dict", None):
        msgs = []
        for field, errs in exc.message_dict.items():
            label = field_labels.get(field)
            for msg in errs:
                if label and ("空ではいけません" in msg or "空にできません" in msg or "必須です" in msg):
                    msgs.append(f"{label}を入力してください。")
                else:
                    msgs.append(msg)
        if msgs:
            return " / ".join(msgs)
    return " / ".join(exc.messages)


class BankAccountInlineCreateView(LoginRequiredMixin, PermissionRequiredMixin, View):
    """自社口座を一覧画面からインラインで追加する。"""

    permission_required = "quotations.manage_company_profile"

    def post(self, request):
        try:
            payload = json.loads(request.body.decode("utf-8") or "{}")
        except (ValueError, UnicodeDecodeError):
            return JsonResponse({"ok": False, "error": "不正なリクエストです。"}, status=400)
        acc = BankAccount(
            bank_name=(payload.get("bank_name") or "").strip(),
            branch_name=(payload.get("branch_name") or "").strip(),
            account_type=(payload.get("account_type") or BankAccountType.ORDINARY).strip(),
            account_number=(payload.get("account_number") or "").strip(),
            account_holder=(payload.get("account_holder") or "").strip(),
            is_active=True,
        )
        try:
            save_bank_account(acc, request.user)
        except ValidationError as exc:
            return JsonResponse({"ok": False, "error": _format_bank_account_validation_error(exc)}, status=400)
        show_inactive = _is_show_inactive(request, payload)
        return JsonResponse(
            {
                "ok": True,
                "account_id": str(acc.pk),
                "has_active_account": BankAccount.objects.filter(is_active=True).exists(),
                "rows_html": _bank_account_rows_html(request, show_inactive=show_inactive),
            }
        )


class BankAccountInlineEditView(LoginRequiredMixin, PermissionRequiredMixin, View):
    """自社口座を一覧画面からインラインで編集する。"""

    permission_required = "quotations.manage_company_profile"

    def post(self, request, pk):
        try:
            payload = json.loads(request.body.decode("utf-8") or "{}")
        except (ValueError, UnicodeDecodeError):
            return JsonResponse({"ok": False, "error": "不正なリクエストです。"}, status=400)
        acc = get_object_or_404(BankAccount, pk=pk)
        acc.bank_name = (payload.get("bank_name") or "").strip()
        acc.branch_name = (payload.get("branch_name") or "").strip()
        acc.account_type = (payload.get("account_type") or acc.account_type).strip()
        acc.account_number = (payload.get("account_number") or "").strip()
        acc.account_holder = (payload.get("account_holder") or "").strip()
        try:
            save_bank_account(acc, request.user)
        except ValidationError as exc:
            return JsonResponse({"ok": False, "error": _format_bank_account_validation_error(exc)}, status=400)
        show_inactive = _is_show_inactive(request, payload)
        return JsonResponse(
            {
                "ok": True,
                "account_id": str(acc.pk),
                "has_active_account": BankAccount.objects.filter(is_active=True).exists(),
                "rows_html": _bank_account_rows_html(request, show_inactive=show_inactive),
            }
        )


class BankAccountReorderView(LoginRequiredMixin, PermissionRequiredMixin, View):
    """自社口座のドラッグ並び替えを一括保存する。"""

    permission_required = "quotations.manage_company_profile"

    def post(self, request):
        try:
            payload = json.loads(request.body.decode("utf-8") or "{}")
        except (ValueError, UnicodeDecodeError):
            return JsonResponse({"ok": False, "error": "不正なリクエストです。"}, status=400)
        ordered_ids = payload.get("ordered_ids")
        if not isinstance(ordered_ids, list):
            return JsonResponse({"ok": False, "error": "ordered_ids が不正です。"}, status=400)
        try:
            reorder_bank_accounts(request.user, ordered_ids=ordered_ids)
        except ValidationError as exc:
            return JsonResponse({"ok": False, "error": _format_bank_account_validation_error(exc)}, status=400)
        except PermissionDenied as exc:
            return JsonResponse({"ok": False, "error": str(exc)}, status=403)
        show_inactive = _is_show_inactive(request, payload)
        return JsonResponse(
            {
                "ok": True,
                "rows_html": _bank_account_rows_html(request, show_inactive=show_inactive),
            }
        )


class BankAccountSetDefaultView(LoginRequiredMixin, PermissionRequiredMixin, View):
    """既定の自社口座を切り替える POST 専用ビュー（§5.2）。"""

    permission_required = "quotations.manage_company_profile"

    def post(self, request, pk):
        is_ajax = request.headers.get("X-Requested-With") == "XMLHttpRequest"
        show_inactive = _is_show_inactive(request)
        account = get_object_or_404(BankAccount, pk=pk)
        try:
            updated = switch_default_bank_account(account, request.user)
        except ValidationError as exc:
            err = _format_bank_account_validation_error(exc)
            if is_ajax:
                return JsonResponse({"ok": False, "error": err}, status=400)
            messages.error(request, err)
            url = reverse("quotations:bank_account_list")
            return redirect(f"{url}?show_inactive=1" if show_inactive else url)
        if is_ajax:
            return JsonResponse(
                {
                    "ok": True,
                    "account_id": str(updated.pk),
                    "rows_html": _bank_account_rows_html(request, show_inactive=show_inactive),
                }
            )
        messages.success(request, f"「{updated}」を既定の振込先口座に設定しました。")
        url = reverse("quotations:bank_account_list")
        return redirect(f"{url}?show_inactive=1" if show_inactive else url)


class BankAccountToggleActiveView(LoginRequiredMixin, PermissionRequiredMixin, View):
    """自社口座の有効／無効を切り替える POST 専用ビュー（削除禁止・既定口座は無効不可、§5.2）。"""

    permission_required = "quotations.manage_company_profile"

    def post(self, request, pk):
        is_ajax = request.headers.get("X-Requested-With") == "XMLHttpRequest"
        show_inactive = _is_show_inactive(request)
        account = get_object_or_404(BankAccount, pk=pk)
        try:
            updated = toggle_bank_account_active(account, request.user)
        except ValidationError as exc:
            err = _format_bank_account_validation_error(exc)
            if is_ajax:
                return JsonResponse({"ok": False, "error": err}, status=400)
            messages.error(request, err)
            url = reverse("quotations:bank_account_list")
            return redirect(f"{url}?show_inactive=1" if show_inactive else url)
        if is_ajax:
            return JsonResponse(
                {
                    "ok": True,
                    "account_id": str(updated.pk),
                    "is_active": updated.is_active,
                    "has_active_account": BankAccount.objects.filter(is_active=True).exists(),
                    "rows_html": _bank_account_rows_html(request, show_inactive=show_inactive),
                }
            )
        if updated.is_active:
            messages.success(request, f"自社口座「{updated}」を有効化しました。")
        else:
            messages.success(request, f"自社口座「{updated}」を無効化しました。")
        url = reverse("quotations:bank_account_list")
        return redirect(f"{url}?show_inactive=1" if show_inactive else url)
