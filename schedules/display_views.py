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
    """サイドバーのカレンダーの順番と非表示の保存（画面の JavaScript から呼ぶ）。

    action: なし=ダイアログの保存 / order=ドラッグ（順番だけ） / reset=順番を既定に戻す。
    """

    permission_required = "schedules.view_event"

    def post(self, request):
        if request.POST.get("action") == "reset":
            display_services.update_calendar_order_to_default(request.user)
            return JsonResponse({"ok": True, "shown_again": []})
        order_only = request.POST.get("action") == "order"
        shown_again = display_services.update_calendar_order(
            request.user,
            request.POST.getlist("order"),
            None if order_only else request.POST.getlist("hidden"),
        )
        return JsonResponse({"ok": True, "shown_again": [str(pk) for pk in shown_again]})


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
