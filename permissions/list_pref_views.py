"""ユーザー別リスト表示設定（色モーダル・非表示切替）のビュー（ACL 設計方針 v1.29 §2.3.6 / §4.11）。"""

from __future__ import annotations

import uuid

from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin
from django.core.exceptions import PermissionDenied, ValidationError
from django.http import Http404, HttpRequest, HttpResponse, JsonResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from django.views import View

from back_navigator.back_navigator import BackNavigator
from common.list_colors import calc_effective_list_colors

from .list_pref_services import (
    LIST_PREF_SPECS,
    LIST_PREF_SPEC_BY_KIND,
    ListPrefColorForm,
    ListPrefColorNameForm,
    accessible_list_ids_for_kind,
    build_all_editable_hidden_warning,
    editable_list_ids_for_kind,
    get_list_pref_map,
    has_display_name,
    sanitize_hex_color,
    save_list_colors,
    set_list_visibility,
    toggle_list_visibility,
    will_hiding_list_hide_all_editable,
)
from .list_registry import LIST_SPEC_BY_KEY


def _has_default_color(kind: str) -> bool:
    spec = LIST_SPEC_BY_KEY.get(kind)
    return spec is not None and spec.has_default_color


def _default_colors(list_obj) -> tuple[str, str]:
    """利用者の色がないときに効く色（リストの既定の色、なければ灰色）。"""
    return calc_effective_list_colors(
        "",
        "",
        sanitize_hex_color(list_obj.default_background_color),
        sanitize_hex_color(list_obj.default_text_color),
    )


def _effective_label(list_obj, pref) -> str:
    """利用者の画面で呼ぶ名前（表示名が空なら元の名前）。"""
    return (pref or {}).get("display_name") or list_obj.name


class ListPrefIndexView(LoginRequiredMixin, View):
    """自分用の表示設定一覧画面（§2.3.6 No.31：閲覧できる案件・パーソンリストのみ、非表示含む）。"""

    template_name = "permissions/list_pref_index.html"

    def get(self, request: HttpRequest) -> HttpResponse:
        back = BackNavigator(request)
        back.push_current("リスト表示設定", ["page"])

        sections = []
        any_display_name = False
        any_default_color = False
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
            with_name = has_display_name(spec.kind)
            with_default_color = _has_default_color(spec.kind)
            any_display_name = any_display_name or with_name
            any_default_color = any_default_color or with_default_color
            rows = []
            for obj in lists:
                pref = pref_map.get(obj.pk, {})
                is_hidden = bool(pref.get("is_hidden", False))
                default_bg, default_fg = (
                    _default_colors(obj) if with_default_color else ("", "")
                )
                rows.append(
                    {
                        "obj": obj,
                        "label": _effective_label(obj, pref),
                        "display_name": pref.get("display_name", ""),
                        "default_background_color": default_bg,
                        "default_text_color": default_fg,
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
                    "has_display_name": with_name,
                    "has_default_color": with_default_color,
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
                "any_display_name": any_display_name,
                "any_default_color": any_default_color,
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
        with_name = has_display_name(spec.kind)
        form_class = ListPrefColorNameForm if with_name else ListPrefColorForm
        form = form_class(request.POST)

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
                # 項目が送られてこないときは、今の表示名を変えない
                display_name=(
                    form.cleaned_data["display_name"]
                    if with_name and "display_name" in request.POST
                    else None
                ),
            )
        except (PermissionDenied, ValidationError) as exc:
            msg = "; ".join(exc.messages) if hasattr(exc, "messages") else str(exc)
            if self._wants_json(request):
                return JsonResponse({"ok": False, "error": msg}, status=400)
            return HttpResponse(msg, status=400)

        extra = {}
        if with_name:
            label = pref.display_name or target_list.name
            success_msg = f"「{label}」の色・表示名の設定を保存しました。"
            extra["display_name"] = pref.display_name
            extra["label"] = label
        else:
            success_msg = f"「{target_list.name}」の色設定を保存しました。"
        if self._wants_json(request):
            return JsonResponse(
                {
                    "ok": True,
                    "background_color": pref.background_color,
                    "text_color": pref.text_color,
                    "message": success_msg,
                    **extra,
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
        label = target_list.name
        if has_display_name(spec.kind):
            label = pref.display_name or target_list.name
        if pref.is_hidden:
            messages.success(request, f"「{label}」を非表示にしました。")
        else:
            messages.success(request, f"「{label}」を表示中に戻しました。")
        if should_warn:
            messages.warning(request, build_all_editable_hidden_warning(spec.kind))

        back = BackNavigator(request)
        return redirect(back.append_url(reverse("permissions:list_pref_index")))


class ListPrefSetVisibilityView(LoginRequiredMixin, View):
    """一覧画面のサイドバーのチェックの保存（「リスト表示設定」の表示・非表示と同じ設定を書く）。

    切り替え（反転）ではなく、画面のチェックの状態を受け取る。閲覧できないリストは 404。
    """

    def post(self, request: HttpRequest, kind: str) -> HttpResponse:
        spec = LIST_PREF_SPEC_BY_KIND.get(kind)
        if spec is None:
            raise Http404("指定されたリストは見つかりません。")
        shown = request.POST.get("shown")
        if shown not in ("0", "1"):
            return JsonResponse({"ok": False}, status=400)
        try:
            list_id = uuid.UUID(request.POST.get("list", ""))
        except ValueError:
            list_id = None
        target_list = None
        if list_id:
            target_list = spec.get_list_model().objects.filter(
                pk=list_id,
                pk__in=accessible_list_ids_for_kind(request.user, kind),
            ).first()
        if target_list is None:
            return JsonResponse({"ok": False}, status=404)
        set_list_visibility(
            user=request.user, kind=kind, target_list=target_list, is_hidden=shown == "0"
        )
        return JsonResponse({"ok": True})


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


class CalendarPreferenceColorUpdateView(_BaseListPrefColorUpdateView):
    """カレンダー表示色の保存。"""

    pref_kind = "calendar_list"


class CalendarPreferenceToggleVisibilityView(_BaseListPrefToggleVisibilityView):
    """カレンダーの表示・非表示切替。"""

    pref_kind = "calendar_list"


class FacilityListPreferenceColorUpdateView(_BaseListPrefColorUpdateView):
    """施設リスト表示色の保存。"""

    pref_kind = "facility_list"


class FacilityListPreferenceToggleVisibilityView(_BaseListPrefToggleVisibilityView):
    """施設リストの表示・非表示切替。"""

    pref_kind = "facility_list"


class TaskListPreferenceColorUpdateView(_BaseListPrefColorUpdateView):
    """タスクリスト表示色の保存。"""

    pref_kind = "task_list"


class TaskListPreferenceToggleVisibilityView(_BaseListPrefToggleVisibilityView):
    """タスクリストの表示・非表示切替。"""

    pref_kind = "task_list"
