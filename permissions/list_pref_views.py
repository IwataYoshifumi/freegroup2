"""ユーザー別リスト表示設定（色モーダル・非表示切替）のビュー（ACL 設計方針 v1.29 §2.3.6 / §4.11）。"""

from __future__ import annotations

from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin
from django.core.exceptions import PermissionDenied, ValidationError
from django.http import Http404, HttpRequest, HttpResponse, JsonResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from django.views import View

from back_navigator.back_navigator import BackNavigator

from .list_pref_services import (
    LIST_PREF_SPECS,
    LIST_PREF_SPEC_BY_KIND,
    ListPrefColorForm,
    accessible_list_ids_for_kind,
    build_all_editable_hidden_warning,
    editable_list_ids_for_kind,
    get_list_pref_map,
    save_list_colors,
    toggle_list_visibility,
    will_hiding_list_hide_all_editable,
)


class ListPrefIndexView(LoginRequiredMixin, View):
    """自分用の表示設定一覧画面（§2.3.6 No.31：閲覧できる案件・パーソンリストのみ、非表示含む）。"""

    template_name = "permissions/list_pref_index.html"

    def get(self, request: HttpRequest) -> HttpResponse:
        back = BackNavigator(request)
        back.push_current("リスト表示設定", ["page"])

        sections = []
        for spec in LIST_PREF_SPECS:
            list_model = spec.get_list_model()
            accessible_ids = set(accessible_list_ids_for_kind(request.user, spec.kind))
            editable_active_ids = set(
                editable_list_ids_for_kind(request.user, spec.kind)
            )
            pref_map = get_list_pref_map(request.user, spec.kind)
            hidden_ids = {
                lid for lid, pref in pref_map.items() if pref.get("is_hidden")
            }
            lists = list(
                list_model.objects.filter(pk__in=accessible_ids).order_by("name")
            )
            rows = []
            for obj in lists:
                pref = pref_map.get(obj.pk, {})
                is_hidden = bool(pref.get("is_hidden", False))
                rows.append(
                    {
                        "obj": obj,
                        "pref": pref,
                        "background_color": pref.get("background_color", ""),
                        "text_color": pref.get("text_color", ""),
                        "is_hidden": is_hidden,
                        "will_hide_all_editable": will_hiding_list_hide_all_editable(
                            editable_active_ids=editable_active_ids,
                            current_hidden_ids=hidden_ids,
                            target_list_id=obj.pk,
                            currently_hidden=is_hidden,
                        ),
                        "color_save_url": reverse(
                            spec.colors_url_name, kwargs={"list_pk": obj.pk}
                        ),
                        "toggle_visibility_url": reverse(
                            spec.toggle_visibility_url_name, kwargs={"list_pk": obj.pk}
                        ),
                    }
                )
            sections.append(
                {
                    "spec": spec,
                    "pref_map": pref_map,
                    "all_editable_warning": build_all_editable_hidden_warning(spec.kind),
                    "rows": rows,
                }
            )

        return render(
            request,
            self.template_name,
            {
                "active_app": "list_prefs",
                "back": back,
                "sections": sections,
            },
        )


class _BaseListPrefActionView(LoginRequiredMixin, View):
    """案件リスト・パーソンリスト表示設定の POST アクション基底（閲覧不可は 404、本人分のみ）。"""

    pref_kind: str = ""

    def _get_spec(self):
        return LIST_PREF_SPEC_BY_KIND[self.pref_kind]

    def _get_accessible_list(self, request: HttpRequest, list_pk):
        spec = self._get_spec()
        list_model = spec.get_list_model()
        accessible_ids = accessible_list_ids_for_kind(request.user, spec.kind)
        target_list = list_model.objects.filter(
            pk=list_pk, pk__in=accessible_ids
        ).first()
        if target_list is None:
            raise Http404("指定されたリストは見つかりません。")
        return target_list


class _BaseListPrefColorUpdateView(_BaseListPrefActionView):
    """モーダルからの色保存エンドポイント（POST 専用、非表示状態は変えない）。"""

    @staticmethod
    def _wants_json(request: HttpRequest) -> bool:
        return (
            request.headers.get("x-requested-with") == "XMLHttpRequest"
            or "application/json" in (request.headers.get("accept") or "")
        )

    def post(self, request: HttpRequest, list_pk) -> HttpResponse:
        spec = self._get_spec()
        target_list = self._get_accessible_list(request, list_pk)
        form = ListPrefColorForm(request.POST)

        if not form.is_valid():
            errors = {
                field: [str(msg) for msg in msgs]
                for field, msgs in form.errors.items()
            }
            first_error = next(
                (msgs[0] for msgs in errors.values() if msgs),
                "入力内容を確認してください。",
            )
            if self._wants_json(request):
                return JsonResponse(
                    {"ok": False, "error": first_error, "errors": errors},
                    status=400,
                )
            return HttpResponse(first_error, status=400)

        try:
            pref = save_list_colors(
                user=request.user,
                kind=spec.kind,
                target_list=target_list,
                background_color=form.cleaned_data["background_color"],
                text_color=form.cleaned_data["text_color"],
            )
        except (PermissionDenied, ValidationError) as exc:
            msg = "; ".join(exc.messages) if hasattr(exc, "messages") else str(exc)
            if self._wants_json(request):
                return JsonResponse({"ok": False, "error": msg}, status=400)
            return HttpResponse(msg, status=400)

        success_msg = f"「{target_list.name}」の色設定を保存しました。"
        if self._wants_json(request):
            return JsonResponse(
                {
                    "ok": True,
                    "background_color": pref.background_color,
                    "text_color": pref.text_color,
                    "message": success_msg,
                }
            )

        messages.success(request, success_msg)
        back = BackNavigator(request)
        return redirect(back.append_url(reverse("permissions:list_pref_index")))


class _BaseListPrefToggleVisibilityView(_BaseListPrefActionView):
    """目のアイコン確認ダイアログからの表示・非表示切替（POST 専用、色は変えない）。"""

    def post(self, request: HttpRequest, list_pk) -> HttpResponse:
        spec = self._get_spec()
        target_list = self._get_accessible_list(request, list_pk)
        pref, should_warn = toggle_list_visibility(
            user=request.user,
            kind=spec.kind,
            target_list=target_list,
        )
        if pref.is_hidden:
            messages.success(request, f"「{target_list.name}」を非表示にしました。")
        else:
            messages.success(request, f"「{target_list.name}」を表示中に戻しました。")
        if should_warn:
            messages.warning(request, build_all_editable_hidden_warning(spec.kind))

        back = BackNavigator(request)
        return redirect(back.append_url(reverse("permissions:list_pref_index")))


class DealListPreferenceColorUpdateView(_BaseListPrefColorUpdateView):
    """案件リスト表示色の保存（§2.3.6 No.32）。"""

    pref_kind = "deal_list"


class PersonListPreferenceColorUpdateView(_BaseListPrefColorUpdateView):
    """パーソンリスト表示色の保存（§2.3.6 No.33）。"""

    pref_kind = "person_list"


class DealListPreferenceToggleVisibilityView(_BaseListPrefToggleVisibilityView):
    """案件リストの表示・非表示切替。"""

    pref_kind = "deal_list"


class PersonListPreferenceToggleVisibilityView(_BaseListPrefToggleVisibilityView):
    """パーソンリストの表示・非表示切替。"""

    pref_kind = "person_list"


class QuotationListPreferenceColorUpdateView(_BaseListPrefColorUpdateView):
    """見積リスト表示色の保存（§2.3.6）。"""

    pref_kind = "quotation_list"


class QuotationListPreferenceToggleVisibilityView(_BaseListPrefToggleVisibilityView):
    """見積リストの表示・非表示切替。"""

    pref_kind = "quotation_list"


class CampaignListPreferenceColorUpdateView(_BaseListPrefColorUpdateView):
    """キャンペーンリスト表示色の保存（§2.3.6 No.51）。"""

    pref_kind = "campaign_list"


class CampaignListPreferenceToggleVisibilityView(_BaseListPrefToggleVisibilityView):
    """キャンペーンリストの表示・非表示切替。"""

    pref_kind = "campaign_list"


class ActivityListPreferenceColorUpdateView(_BaseListPrefColorUpdateView):
    """活動リスト表示色の保存（§2.3.6 No.52）。"""

    pref_kind = "activity_list"


class ActivityListPreferenceToggleVisibilityView(_BaseListPrefToggleVisibilityView):
    """活動リストの表示・非表示切替。"""

    pref_kind = "activity_list"
