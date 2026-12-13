"""マスタ系（自社設定・品目・カテゴリー）の画面ビュー（仕様書 §5.1 / §5.9 / §5.10 / §16.1）。"""

from django.contrib import messages
from django.contrib.auth.mixins import (
    LoginRequiredMixin,
    PermissionRequiredMixin,
    UserPassesTestMixin,
)
from django.db.models import Q
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views import View
from django.views.generic import DetailView, ListView

from back_navigator.back_navigator import BackNavigator
from quotations.forms import CompanyProfileForm, ItemCategoryForm, ItemForm
from quotations.models import CompanyProfile, Item, ItemCategory
from quotations.permissions import (
    can_manage_item,
    can_view_item_cost,
    can_view_item_list,
)
from quotations.services import save_company_profile, save_item, save_item_category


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
