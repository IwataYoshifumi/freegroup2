"""表示の順番と非表示を決める画面と、その保存（スケジュール・タスク仕様書 §13.6）。"""

from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin, PermissionRequiredMixin
from django.core.exceptions import ValidationError
from django.http import JsonResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from django.views import View

from back_navigator.back_navigator import BackNavigator
from schedules import board, display_services, ordering


class CalendarOrderView(LoginRequiredMixin, PermissionRequiredMixin, View):
    """サイドバーのカレンダーの順番の保存（ドラッグ・Alt+上下キー。画面の JavaScript から呼ぶ）。"""

    permission_required = "schedules.view_event"

    def post(self, request):
        display_services.update_calendar_order(request.user, request.POST.getlist("order"))
        return JsonResponse({"ok": True})


class CalendarVisibilityView(LoginRequiredMixin, PermissionRequiredMixin, View):
    """サイドバーのチェックの保存。「リスト表示設定」の表示・非表示と同じ設定を書く。

    切り替え（反転）ではなく、画面のチェックの状態を受け取る（押し直しや別のタブで食い違わない）。
    """

    permission_required = "schedules.view_event"

    def post(self, request):
        shown = request.POST.get("shown")
        if shown not in ("0", "1"):
            return JsonResponse({"ok": False}, status=400)
        if not display_services.update_calendar_visibility(
            request.user, request.POST.get("calendar", ""), is_hidden=shown == "0"
        ):
            return JsonResponse({"ok": False}, status=404)
        return JsonResponse({"ok": True})


class DisplaySettingsView(LoginRequiredMixin, PermissionRequiredMixin, View):
    """部署・社員の順番と非表示（自分の設定だけ）。"""

    permission_required = "schedules.view_event"
    template_name = "schedules/display_settings.html"

    def get(self, request):
        user = request.user
        prefs = display_services.get_display_preferences(user)
        departments = [
            {
                "department": department,
                "is_own": ordering.is_own_department(department.pk, user),
                "is_hidden": (
                    not ordering.is_own_department(department.pk, user)
                    and prefs.departments.get(department.pk, (0, False))[1]
                ),
            }
            for department in display_services.find_setting_departments(prefs)
        ]
        hidden_department_ids = {
            row["department"].pk for row in departments if row["is_hidden"]
        }
        groups = [
            {
                "department": department,
                "is_department_hidden": (
                    department is not None and department.pk in hidden_department_ids
                ),
                "rows": [
                    {
                        "user": member,
                        "is_own": member.pk == user.pk,
                        "is_hidden": (
                            member.pk != user.pk and prefs.users.get(member.pk, (0, False))[1]
                        ),
                    }
                    for member in members
                ],
            }
            for department, members in ordering.calc_grouped_users(
                board.find_staff_users(), prefs
            )
        ]
        return render(
            request,
            self.template_name,
            {
                "back": BackNavigator(request),
                "departments": departments,
                "groups": groups,
                "active_menu": "schedules:display_settings",
            },
        )

    def post(self, request):
        here = BackNavigator(request).append_url(reverse("schedules:display_settings"))
        if request.POST.get("action") == "reset":
            display_services.delete_display_settings(request.user)
            messages.success(request, "部署・社員の順番と非表示を、既定に戻しました。")
            return redirect(here)
        try:
            display_services.update_display_settings(
                request.user,
                request.POST.getlist("department_order"),
                request.POST.getlist("department_hidden"),
                request.POST.getlist("user_order"),
                request.POST.getlist("user_hidden"),
            )
        except ValidationError as exc:
            messages.error(request, exc.messages[0])
        else:
            messages.success(request, "部署・社員の順番と非表示を保存しました。")
        return redirect(here)
