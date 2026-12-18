"""マスタ系（自社設定・品目・カテゴリー）の画面ビュー（仕様書 §5.1 / §5.9 / §5.10 / §16.1）。"""

import json
import mimetypes

from django.contrib import messages
from django.contrib.auth.mixins import (
    LoginRequiredMixin,
    PermissionRequiredMixin,
    UserPassesTestMixin,
)
from django.core.exceptions import PermissionDenied, ValidationError
from django.db.models import Q
from django.http import FileResponse, Http404, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.template.loader import render_to_string
from django.urls import reverse
from django.views import View
from django.views.generic import DetailView, ListView

from back_navigator.back_navigator import BackNavigator
from quotations.currencies import (
    CURRENCIES,
    format_currency_amount,
    get_currency_decimal_places,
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
        ordered_ids = payload.get("ordered_ids")
        if not isinstance(ordered_ids, list):
            return JsonResponse({"ok": False, "error": "ordered_ids が不正です。"}, status=400)
        try:
            reorder_item_categories(request.user, parent_id=parent_id, ordered_ids=ordered_ids)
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


class ItemListView(ItemViewPermissionMixin, ListView):
    """品目一覧画面（§5.9 / §16.1 #19-2）。"""

    model = Item
    template_name = "quotations/masters/item_list.html"
    context_object_name = "items"
    paginate_by = 50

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

        return qs

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        back = BackNavigator(self.request)
        back.push_current(title="品目一覧", keys=["q", "category", "maker", "active", "page"])
        context["back"] = back
        context["active_menu"] = "quotations:item_list"
        context["can_manage_item"] = can_manage_item(self.request.user)
        context["can_view_cost"] = can_view_item_cost(self.request.user)
        context["categories"] = [
            r["category"] for r in build_item_category_tree_rows(active_only=True)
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
        return context


class ItemDetailView(ItemViewPermissionMixin, DetailView):
    """品目詳細画面（§5.9）。"""

    model = Item
    template_name = "quotations/masters/item_detail.html"
    context_object_name = "item"

    def get_queryset(self):
        return Item.objects.select_related(
            "category", "default_tax_category", "created_by", "updated_by"
        )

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
