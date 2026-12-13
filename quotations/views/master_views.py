"""マスタ系（自社設定・品目・カテゴリー）の画面ビュー（仕様書 §5.1 / §5.9 / §5.10 / §16.1）。"""

from django.contrib import messages
from django.contrib.auth.mixins import (
    LoginRequiredMixin,
    PermissionRequiredMixin,
    UserPassesTestMixin,
)
from django.core.exceptions import PermissionDenied, ValidationError
from django.db.models import Q
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views import View
from django.views.generic import DetailView, ListView

from back_navigator.back_navigator import BackNavigator
from quotations.currencies import CURRENCIES, format_currency_amount
from quotations.forms import (
    BankAccountForm,
    CompanyProfileForm,
    ItemCategoryForm,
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
    can_view_invoice,
    can_view_item_cost,
    can_view_item_list,
    can_view_quotation,
)
from quotations.services import (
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


class ItemCategoryListView(LoginRequiredMixin, PermissionRequiredMixin, ListView):
    """品目カテゴリー一覧画面（§5.10 / §16.1 #19-3）。"""

    model = ItemCategory
    permission_required = "quotations.manage_item"
    template_name = "quotations/masters/item_category_list.html"
    context_object_name = "categories"

    def get_queryset(self):
        return ItemCategory.objects.all()

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        back = BackNavigator(self.request)
        back.push_current(title="品目カテゴリー一覧", keys=["page"])
        context["back"] = back
        context["active_menu"] = "quotations:item_category_list"
        return context


class ItemCategoryCreateView(LoginRequiredMixin, PermissionRequiredMixin, View):
    """品目カテゴリー登録画面（§5.10 / §16.1 #19-3）。"""

    permission_required = "quotations.manage_item"
    template_name = "quotations/masters/item_category_form.html"

    def get(self, request):
        form = ItemCategoryForm()
        return self._render(request, form, is_create=True)

    def post(self, request):
        form = ItemCategoryForm(request.POST)
        if form.is_valid():
            cat = form.save(commit=False)
            save_item_category(cat, request.user)
            messages.success(request, f"カテゴリー「{cat.name}」を登録しました。")
            return redirect("quotations:item_category_list")
        return self._render(request, form, is_create=True)

    def _render(self, request, form, *, is_create: bool, category=None):
        return render(
            request,
            self.template_name,
            {
                "form": form,
                "is_create": is_create,
                "category": category,
                "back": BackNavigator(request),
                "active_menu": "quotations:item_category_list",
            },
        )


class ItemCategoryUpdateView(LoginRequiredMixin, PermissionRequiredMixin, View):
    """品目カテゴリー編集画面（§5.10 / §16.1 #19-3）。"""

    permission_required = "quotations.manage_item"
    template_name = "quotations/masters/item_category_form.html"

    def get(self, request, pk):
        category = get_object_or_404(ItemCategory, pk=pk)
        form = ItemCategoryForm(instance=category)
        return render(
            request,
            self.template_name,
            {
                "form": form,
                "is_create": False,
                "category": category,
                "back": BackNavigator(request),
                "active_menu": "quotations:item_category_list",
            },
        )

    def post(self, request, pk):
        category = get_object_or_404(ItemCategory, pk=pk)
        form = ItemCategoryForm(request.POST, instance=category)
        if form.is_valid():
            updated = form.save(commit=False)
            save_item_category(updated, request.user)
            messages.success(request, f"カテゴリー「{updated.name}」を更新しました。")
            return redirect("quotations:item_category_list")
        return render(
            request,
            self.template_name,
            {
                "form": form,
                "is_create": False,
                "category": category,
                "back": BackNavigator(request),
                "active_menu": "quotations:item_category_list",
            },
        )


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
        qs = Item.objects.select_related("category", "default_tax_category")

        q = (self.request.GET.get("q") or "").strip()
        if q:
            qs = qs.filter(
                Q(name__icontains=q)
                | Q(maker_name__icontains=q)
                | Q(model_number__icontains=q)
            )

        category_id = (self.request.GET.get("category") or "").strip()
        if category_id:
            qs = qs.filter(category_id=category_id)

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
        context["categories"] = ItemCategory.objects.filter(is_active=True)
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


class ItemSearchView(ItemViewPermissionMixin, ListView):
    """明細「品目から選ぶ」用の品目検索画面（有効＋同通貨限定、§7.6 / §16.1 #19-4）。"""

    model = Item
    template_name = "quotations/masters/item_search.html"
    context_object_name = "items"
    paginate_by = 30

    def dispatch(self, request, *args, **kwargs):
        self.target_quotation = None
        self.target_invoice = None
        quotation_id = (request.GET.get("quotation_id") or "").strip()
        invoice_id = (request.GET.get("invoice_id") or "").strip()
        if quotation_id:
            self.target_quotation = get_object_or_404(Quotation, pk=quotation_id)
            if not can_view_quotation(request.user, self.target_quotation):
                raise PermissionDenied
        elif invoice_id:
            self.target_invoice = get_object_or_404(Invoice, pk=invoice_id)
            if not can_view_invoice(request.user, self.target_invoice):
                raise PermissionDenied
        return super().dispatch(request, *args, **kwargs)

    def get_queryset(self):
        qs = Item.objects.filter(is_active=True).select_related(
            "category", "default_tax_category"
        )
        if self.target_quotation is not None:
            qs = qs.filter(currency=self.target_quotation.currency)
        elif self.target_invoice is not None:
            qs = qs.filter(currency=self.target_invoice.currency)

        q = (self.request.GET.get("q") or "").strip()
        if q:
            qs = qs.filter(
                Q(name__icontains=q)
                | Q(maker_name__icontains=q)
                | Q(model_number__icontains=q)
                | Q(category__name__icontains=q)
            )

        category_id = (self.request.GET.get("category") or "").strip()
        if category_id:
            qs = qs.filter(category_id=category_id)

        return qs.order_by("sort_order", "id")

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
        context["categories"] = ItemCategory.objects.filter(is_active=True).order_by(
            "sort_order", "id"
        )
        context["heading_choices"] = heading_choices
        context["current_q"] = (self.request.GET.get("q") or "").strip()
        context["current_category"] = (self.request.GET.get("category") or "").strip()
        context["current_parent_id"] = (self.request.GET.get("parent_id") or "").strip()
        return context


class BankAccountListView(LoginRequiredMixin, PermissionRequiredMixin, ListView):
    """自社口座一覧画面（§5.2 / §16.1 #18）。"""

    model = BankAccount
    permission_required = "quotations.manage_company_profile"
    template_name = "quotations/masters/bank_account_list.html"
    context_object_name = "accounts"

    def get_queryset(self):
        return BankAccount.objects.all()

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        back = BackNavigator(self.request)
        back.push_current(title="自社口座一覧", keys=["page"])
        context["back"] = back
        context["active_menu"] = "quotations:bank_account_list"
        context["has_active_account"] = BankAccount.objects.filter(is_active=True).exists()
        return context


class BankAccountCreateView(LoginRequiredMixin, PermissionRequiredMixin, View):
    """自社口座登録画面（§5.2 / §16.1 #18）。"""

    permission_required = "quotations.manage_company_profile"
    template_name = "quotations/masters/bank_account_form.html"

    def get(self, request):
        form = BankAccountForm()
        return self._render(request, form, is_create=True)

    def post(self, request):
        form = BankAccountForm(request.POST)
        if form.is_valid():
            acc = form.save(commit=False)
            acc.is_active = True
            try:
                save_bank_account(acc, request.user)
                messages.success(request, f"自社口座「{acc}」を登録しました。")
                return redirect("quotations:bank_account_list")
            except ValidationError as exc:
                for msg in exc.messages:
                    form.add_error(None, msg)
        return self._render(request, form, is_create=True)

    def _render(self, request, form, *, is_create: bool, account=None):
        return render(
            request,
            self.template_name,
            {
                "form": form,
                "is_create": is_create,
                "account": account,
                "back": BackNavigator(request),
                "active_menu": "quotations:bank_account_list",
            },
        )


class BankAccountUpdateView(LoginRequiredMixin, PermissionRequiredMixin, View):
    """自社口座編集画面（§5.2 / §16.1 #18）。"""

    permission_required = "quotations.manage_company_profile"
    template_name = "quotations/masters/bank_account_form.html"

    def get(self, request, pk):
        account = get_object_or_404(BankAccount, pk=pk)
        form = BankAccountForm(instance=account)
        return render(
            request,
            self.template_name,
            {
                "form": form,
                "is_create": False,
                "account": account,
                "back": BackNavigator(request),
                "active_menu": "quotations:bank_account_list",
            },
        )

    def post(self, request, pk):
        account = get_object_or_404(BankAccount, pk=pk)
        form = BankAccountForm(request.POST, instance=account)
        if form.is_valid():
            updated = form.save(commit=False)
            try:
                save_bank_account(updated, request.user)
                messages.success(request, f"自社口座「{updated}」を更新しました。")
                return redirect("quotations:bank_account_list")
            except ValidationError as exc:
                for msg in exc.messages:
                    form.add_error(None, msg)
        return render(
            request,
            self.template_name,
            {
                "form": form,
                "is_create": False,
                "account": account,
                "back": BackNavigator(request),
                "active_menu": "quotations:bank_account_list",
            },
        )


class BankAccountSetDefaultView(LoginRequiredMixin, PermissionRequiredMixin, View):
    """既定の自社口座を切り替える POST 専用ビュー（§5.2）。"""

    permission_required = "quotations.manage_company_profile"

    def post(self, request, pk):
        account = get_object_or_404(BankAccount, pk=pk)
        try:
            updated = switch_default_bank_account(account, request.user)
            messages.success(request, f"「{updated}」を既定の振込先口座に設定しました。")
        except ValidationError as exc:
            for msg in exc.messages:
                messages.error(request, msg)
        return redirect("quotations:bank_account_list")


class BankAccountToggleActiveView(LoginRequiredMixin, PermissionRequiredMixin, View):
    """自社口座の有効／無効を切り替える POST 専用ビュー（削除禁止のため、§5.2）。"""

    permission_required = "quotations.manage_company_profile"

    def post(self, request, pk):
        account = get_object_or_404(BankAccount, pk=pk)
        updated = toggle_bank_account_active(account, request.user)
        if updated.is_active:
            messages.success(request, f"自社口座「{updated}」を有効化しました。")
        else:
            messages.success(request, f"自社口座「{updated}」を無効化しました。")
        return redirect("quotations:bank_account_list")
