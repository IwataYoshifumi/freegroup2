"""関係者・担当者・参加者を選んで保存する小窓の、共通の土台（HIG 7.17）。

社外（パーソン）は common/person_picker.py、社内（ユーザー）は common/user_picker.py がこの上に作る。
画面ごとの違い（候補の条件、編集できる人、役割・閲覧／編集可・メモの有無、主担当）は、
各アプリの member_views.py で指定する。

開く（部分テンプレート）・探す（JSON）・保存する（JSON）をすべて AJAX で受ける。
画面ではないので、戻るの履歴（BackNavigator.push_current）には積まない。

保存は、開いた時の値（orig_*）と今の値を一緒に受け取り、変えた行と外した行だけを扱う。
開いた時の値と DB の値が違う行があれば、全体を保存しない（別の人の変更を上書き・削除しない）。
"""

from dataclasses import dataclass, field

from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin
from django.core.exceptions import PermissionDenied, ValidationError
from django.http import JsonResponse
from django.shortcuts import render
from django.template.loader import render_to_string
from django.urls import reverse
from django.views import View

from common.archive import format_validation_error

CANDIDATE_LIMIT = 50

CONFLICT_MESSAGE = (
    "ほかの人がこの関係者を変更または解除しました。小窓を閉じて開き直してから、もう一度操作してください。"
    "何も保存していません。"
)


class MemberConflict(ValidationError):
    """開いたあとに、別の人が同じ行を変えていた。"""

    def __init__(self):
        super().__init__(CONFLICT_MESSAGE)


@dataclass
class LineChange:
    """登録済みの 1 行。values は今の値、original は小窓を開いた時の値。"""

    line_id: str
    values: dict
    original: dict


@dataclass
class MemberChanges:
    added: list = field(default_factory=list)  # [(候補の id, {role, memo, ...})]
    updated: list = field(default_factory=list)  # [LineChange]（値を変えた行だけ）
    removed: list = field(default_factory=list)  # [LineChange]
    primary: str | None = None  # 主担当の付け替え先（変えていなければ None）
    original_primary: str = ""


def parse_member_changes(post, fields: tuple[str, ...]) -> MemberChanges:
    """
    小窓の POST を、追加・変更・解除に分ける。

    [性質] 純関数
    [入力] post: request.POST、fields: 行の項目名（"role"・"memo"・"can_edit"）
    [出力] MemberChanges。値はすべて文字列
    """

    def values_of(prefix: str) -> dict:
        values = {}
        for name in fields:
            key = f"{prefix}_{name}"
            if key not in post:
                raise ValidationError("送られた内容が足りません。小窓を開き直してください。")
            values[name] = post[key]
        return values

    changes = MemberChanges(original_primary=post.get("orig_primary", ""))
    primary = post.get("primary", "")
    if primary and primary != changes.original_primary:
        changes.primary = primary

    removed_ids = set(post.getlist("remove"))
    for line_id in dict.fromkeys(post.getlist("row")):
        line = LineChange(line_id, values_of(f"row_{line_id}"), values_of(f"row_{line_id}_orig"))
        if line_id in removed_ids:
            changes.removed.append(line)
        elif line.values != line.original:
            changes.updated.append(line)

    for candidate_id in dict.fromkeys(post.getlist("add")):
        changes.added.append((candidate_id, values_of(f"add_{candidate_id}")))
    return changes


def check_unchanged(rows: dict, lines: list, current_values) -> None:
    """
    変える行・外す行が、小窓を開いた時のままかを確かめる。

    [性質] 副作用あり（MemberConflict を raise）
    [入力] rows: {行の id: 行}、lines: LineChange の並び、current_values: 行 → 今の値の辞書
    """
    for line in lines:
        row = rows.get(line.line_id)
        if row is None or current_values(row) != line.original:
            raise MemberConflict()


def join_affiliation(*parts) -> str:
    """
    会社名・部署などを、1 行の所属にする。

    [性質] 純関数
    """
    return " / ".join(part for part in parts if part)


# ---- 保存の返事（app.js の小窓が受け取る） ----


def error_response(errors: list, status: int = 400) -> JsonResponse:
    """
    小窓の中に出すエラーの返事。

    [性質] 純関数
    """
    return JsonResponse({"ok": False, "errors": errors}, status=status)


def section_response(request, section_id: str, template_name: str, context: dict, message: str) -> JsonResponse:
    """
    画面の section_id の部分だけを書き換える返事。

    [性質] 準関数（テンプレートの描画で DB を読むことがある）
    """
    return JsonResponse(
        {
            "ok": True,
            "section_id": section_id,
            "html": render_to_string(template_name, context, request=request),
            "message": message,
        }
    )


def refresh_response(message: str) -> JsonResponse:
    """
    画面の data-page-body を取り直して差し替える返事。

    [性質] 純関数
    """
    return JsonResponse({"ok": True, "refresh": True, "message": message})


def reload_response(request, message: str) -> JsonResponse:
    """
    画面を読み直す返事（押せるものが大きく変わるとき）。知らせは、読み直した画面に出る。

    [性質] 副作用あり（メッセージの登録）
    """
    messages.success(request, message)
    return JsonResponse({"ok": True, "reload": True})


def redirect_response(url: str) -> JsonResponse:
    """
    ほかの画面へ移る返事（今の画面が見られなくなったとき）。

    [性質] 純関数
    """
    return JsonResponse({"ok": True, "redirect": url})


# ---- 画面の土台 ----


class PickerBaseView(LoginRequiredMixin, View):
    """小窓を開く・探す・保存する入口。使える人は get_target で決める。"""

    def get_target(self, pk):
        """対象（案件・活動報告など）を返す。使えない人は PermissionDenied。"""
        raise NotImplementedError


class PickerModalView(PickerBaseView):
    """GET：小窓の中身。POST：まとめて保存。

    社外は PersonPickerModalView、社内は UserPickerModalView を継いで使う。
    """

    template_name = ""
    title = ""
    saved_message = ""
    save_url_name = ""
    search_url_name = ""
    search_placeholder = ""
    role_choices = ()
    default_role = ""
    has_role = True
    has_memo = True
    has_permission = False  # 閲覧／編集可（社内だけ）

    def line_fields(self) -> tuple:
        flags = (("role", self.has_role), ("memo", self.has_memo), ("can_edit", self.has_permission))
        return tuple(name for name, used in flags if used)

    def get(self, request, pk):
        target = self.get_target(pk)
        return render(request, self.template_name, self.get_picker_context(target))

    def get_picker_context(self, target) -> dict:
        return {
            "picker_title": self.title,
            "save_url": reverse(self.save_url_name, args=[target.pk]),
            "search_url": reverse(self.search_url_name, args=[target.pk]),
            "search_placeholder": self.search_placeholder,
            "role_choices": self.role_choices,
            "default_role": self.default_role,
            "show_role": self.has_role,
            "show_memo": self.has_memo,
            "show_permission": self.has_permission,
        }

    def post(self, request, pk):
        target = self.get_target(pk)
        try:
            self.apply(target, parse_member_changes(request.POST, self.line_fields()))
        except MemberConflict as exc:
            return error_response(exc.messages, status=409)
        except ValidationError as exc:
            return error_response([format_validation_error(exc)])
        except PermissionDenied as exc:
            return error_response([str(exc)], status=403)
        return self.saved_response(target)

    def apply(self, target, changes: MemberChanges) -> None:
        """まとめて保存する。1 件でも不正なら例外を送出し、何も保存しない。"""
        raise NotImplementedError

    def saved_response(self, target) -> JsonResponse:
        """保存できた返事（section_response などで作る）。"""
        raise NotImplementedError


class PickerSearchView(PickerBaseView):
    """GET ?q=：候補の一覧。"""

    def get(self, request, pk):
        target = self.get_target(pk)
        q = request.GET.get("q", "").strip()
        found = list(self.search(target, q)[: CANDIDATE_LIMIT + 1]) if q else []
        return JsonResponse(
            {
                "results": [self.candidate_data(target, item) for item in found[:CANDIDATE_LIMIT]],
                "more": len(found) > CANDIDATE_LIMIT,
            }
        )

    def search(self, target, q: str):
        """候補の QuerySet。"""
        raise NotImplementedError

    def candidate_data(self, target, item) -> dict:
        """候補 1 件。id・name・affiliation（必要なら email・label・disabled_label）。"""
        raise NotImplementedError
