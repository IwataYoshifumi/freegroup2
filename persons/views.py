"""persons アプリの View 層（仕様書 v1.4.2 §11.4 / §11.5）。

PersonListView：人物一覧画面（URL 7 番）。検索フォーム + status フィルタ + ページネーション。
PersonDetailView：人物詳細画面（URL 8 番）。Person.status で 4 分岐。
  - active + primary_contact あり → ContactDetailView へリダイレクト
  - active + primary_contact NULL → orphan 専用画面（Django Admin 誘導）
  - merged → merged 専用画面（merged_into / マージ履歴 / 残存 Contact）
  - archived → archived 専用画面（マージ履歴 / inactive 履歴）
PersonAddAdditionalRoleView：別肩書追加画面（URL 9 番、D-Form ステップ2）。
  active Person 配下に新規 active Contact を作成。CFC は作らない（§10.12）。

認証・認可：全 View が LoginRequiredMixin（Phase 7 段1 で付与）。さらに
PersonListView / PersonDetailView は PermissionRequiredMixin で persons.view_person
を要求する（URL一覧表 rev20 No.7 / No.8 ★1、Phase 7 段3-1）。owner / 閲覧スコープ
判定は持たない（Person は user FK を持たず全 Person 対象、owner スコープは v1.7+ 先送り）。
PersonAddAdditionalRoleView は書込系で LoginRequiredMixin のみ（権限は★2未確定）。
"""

from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin, PermissionRequiredMixin
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.http import Http404, HttpResponseRedirect
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views import View
from django.views.generic import DetailView, ListView
from django.views.generic.edit import FormView

from accounts.services import is_self_link_email_match
from back_navigator.back_navigator import BackNavigator
from common.archive import format_validation_error
from contacts.forms import ContactAddAdditionalRoleForm, build_contact_sns_formset
from contacts.models import Contact, ContactFieldConfidence
from contacts.services.detail_context import build_contact_detail_context
from contacts.services.permissions import (
    can_view_person,
    can_view_person_via_acl,
)
from contacts.views import _create_sns_from_formset
from duplicates.models import PersonMergeLog
from permissions.list_pref_services import build_sidebar_list_filter
from permissions.services import AccessListService
from persons.permissions import (
    can_add_additional_role,
    can_archive_person,
    can_assign_tag_to_person,
    can_edit_person,
    can_reassign_person_list,
)

from .forms import PersonReassignListForm
from .models import Person
from .services.person_list_reassign import reassign_person_list
from .services.person_search import SEARCH_PARAMS, search_persons


# ----------------------------------------------------------------------
# 人物一覧の多段ソート（HIG 第6章。検索フォーム内のソートコントロール一本化）。
# 共通化はしない＝persons 内で完結。許可リストは person_list.html に実在する
# ソート可能ヘッダ 4 列だけ：氏名 / 会社 / 役職 / 連絡先(メール)。
# 「画面に出ている列＝ソートできる列＝許可リストにあるキー」を一致させ、部署・住所等の
# 使わない経路は残さない（不正キーは無視＝既定の並びに戻す）。
#
# クエリは単一パラメータ sort に優先順つきでカンマ区切り、降順は先頭 "-"。
#   例 ?sort=company,-title,name （第1=会社昇順 / 第2=役職降順 / 第3=氏名昇順）
# dir パラメータは廃止。並びは primary_contact 経由。
# ----------------------------------------------------------------------

PERSON_LIST_SORT_FIELD_MAP = {
    # 氏名・ヨミカナは読み（phonetic_name＝カタカナ）の五十音順で並べる（漢字コード順ではなく）。
    "name": "primary_contact__phonetic_name",
    "phonetic_name": "primary_contact__phonetic_name",
    "status": "status",
    "company": "primary_contact__organization",
    "title": "primary_contact__title",
    "email": "primary_contact__email",
    "mobile_phone": "primary_contact__mobile_phone",
    "personal_contact": "primary_contact__personal_phone",
    "org_contact": "primary_contact__org_phone",
    "address": "primary_contact__address",
    "lang": "primary_contact__lang",
    "updated_at": "updated_at",
}
# 多段ソートの最大段数（ソートコントロールの行数と一致）。
PERSON_LIST_SORT_MAX_KEYS = 3


def _parse_person_sort(params):
    """単一 sort パラメータ（例 "company,-title,name"）を [(key, direction), ...] に解決する。

    [性質] 純関数（DB 操作なし・副作用なし）
    [入力] params: QueryDict 様（request.GET）
    [出力] list[tuple[str, str]]（key は許可リスト内、direction は "asc" / "desc"）
        - 先頭 "-" は降順、無印は昇順。
        - 許可リスト外キー・空トークンは無視（不正値は黙って捨てる＝既定の並びに戻す）。
        - 同一キーの二重指定は先勝ちで除外。最大 PERSON_LIST_SORT_MAX_KEYS 段まで。
    """
    raw = params.get("sort") or ""
    tokens = []
    seen = set()
    for chunk in raw.split(","):
        chunk = chunk.strip()
        if not chunk:
            continue
        if chunk.startswith("-"):
            direction = "desc"
            key = chunk[1:]
        else:
            direction = "asc"
            key = chunk
        if key not in PERSON_LIST_SORT_FIELD_MAP or key in seen:
            continue
        seen.add(key)
        tokens.append((key, direction))
        if len(tokens) >= PERSON_LIST_SORT_MAX_KEYS:
            break
    return tokens


def _apply_person_list_sort(qs, params):
    """Person QuerySet に多段ソート（?sort=key,-key,...）を適用する（純関数）。

    [性質] 純関数（QuerySet を加工して返すのみ・DB 操作なし）
    有効トークンが無ければ qs をそのまま返す（search_persons() の既定並びを温存）。
    指定有りのときだけ許可リスト経由で order_by を多段で差し替える。
    タイブレークとして primary_contact__full_name（ヨミカナ未入力/同値レコードの
    漢字表記グルーピング）、末尾に pk で安定化する。
    """
    tokens = _parse_person_sort(params)
    if not tokens:
        return qs
    order = []
    for key, direction in tokens:
        prefix = "-" if direction == "desc" else ""
        order.append(prefix + PERSON_LIST_SORT_FIELD_MAP[key])
    order.append("primary_contact__full_name")
    order.append("pk")
    return qs.order_by(*order)


def _person_sort_context(params):
    """ソート UI（検索フォーム内の折りたたみ）の描画用 context を作る（純関数）。

    [出力] dict:
        sort_rows: PERSON_LIST_SORT_MAX_KEYS 行分の [{"key", "dir"}]
                   （未指定行は key="" / dir="asc"）。各行が列ドロップダウン＋方向トグルに対応。
        sort_is_active: bool（有効トークンが 1 つでもあるか＝折りたたみの開閉初期状態の判定）。
        sort_value: 正規化済み sort 文字列（hidden の初期値・no-JS 再送信用）。
    """
    tokens = _parse_person_sort(params)
    rows = [{"key": k, "dir": d} for (k, d) in tokens]
    while len(rows) < PERSON_LIST_SORT_MAX_KEYS:
        rows.append({"key": "", "dir": "asc"})
    return {
        "sort_rows": rows,
        "sort_is_active": bool(tokens),
        "sort_value": ",".join(
            ("-" + k if d == "desc" else k) for k, d in tokens
        ),
    }


class PersonListView(LoginRequiredMixin, PermissionRequiredMixin, ListView):
    """人物一覧画面（仕様書 §11.4 7 番）。

    GET 専用。デフォルトは status='active' のみ表示。検索フォームに 7 フィールド
    （CardListView / ContactListView と同形、primary_contact 経由）と status 3
    チェックボックス（active / merged / archived）。primary_contact NULL の Person
    もリストに含まれる（氏名検索すると自動除外）。
    """

    # 認可（Phase 7 段3-1、URL一覧表 rev20 No.7 ★1）：persons.view_person。
    permission_required = "persons.view_person"

    model = Person
    template_name = "persons/person_list.html"
    context_object_name = "persons"
    paginate_by = 20
    _PER_PAGE_CHOICES = (20, 50, 100)

    def _resolve_per_page(self):
        """[性質] 純関数 / per_page を 20/50/100 に解決。無指定・不正値・範囲外は 20。"""
        try:
            n = int(self.request.GET.get("per_page", 20))
        except (TypeError, ValueError):
            return 20
        return n if n in self._PER_PAGE_CHOICES else 20

    def get_paginate_by(self, queryset):
        return self._resolve_per_page()

    def get_queryset(self):
        # v1.6 Phase 1b: 検索ロジックを persons.services.person_search に切り出し（論点 A-1）。
        # ACL §3-2a：PersonList の可視判定で絞り込む（created_by 特例は含めない）。
        # HIG 第6章：?sort=key,-key,... があればサーバー側で全件多段ソート、無ければ既定並びを維持。
        qs = search_persons(self.request.GET, user=self.request.user).select_related(
            "person_list"
        )
        if self.request.GET.get("include_hidden") != "1":
            hidden_ids = AccessListService.hidden_person_list_ids(self.request.user)
            if hidden_ids:
                qs = qs.exclude(person_list_id__in=hidden_ids)
        # 氏名セルの「要確認」バッジ用（primary_contact の未確認 low/mid が 1 件でもあれば True）。
        # primary_contact NULL の Person は OuterRef が NULL となり False（バッジ非表示）。
        qs = qs.annotate(
            has_unconfirmed_low_mid=ContactFieldConfidence.unconfirmed_low_mid_exists(
                "primary_contact_id"
            )
        )
        return _apply_person_list_sort(qs, self.request.GET)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)

        back = BackNavigator(self.request)
        back.push_current(
            "",
            [
                "q",
                "name",
                "organization",
                "department",
                "title",
                "email",
                "tel",
                "address",
                "status",
                "include_hidden",
                "searched",
                # HIG 6.1：並び替え・ページ状態を戻るで復元するため sort を追加（単一パラメータ）。
                "sort",
                "per_page",
                "page",
            ],
        )
        context["back"] = back
        context["include_hidden"] = self.request.GET.get("include_hidden") == "1"
        context["person_list_pref_map"] = AccessListService.get_person_list_pref_map(
            self.request.user
        )
        context["sidebar_list_filter"] = build_sidebar_list_filter(
            self.request.user, "person_list"
        )

        # 検索フォーム内ソートコントロール用（sort_rows / sort_is_active / sort_value）。
        context.update(_person_sort_context(self.request.GET))
        context["per_page"] = self._resolve_per_page()
        context["per_page_choices"] = self._PER_PAGE_CHOICES

        context["active_app"] = "persons"
        context["active_menu"] = "persons:person_list"
        context["q"] = self.request.GET.get("q", "")
        for key in SEARCH_PARAMS:
            context[key] = self.request.GET.get(key, "")
        # _search_form.html partial と既存テンプレ両方で利用するチェック状態。
        if self.request.GET.get("searched") != "1":
            context["selected_statuses"] = ["active"]
        else:
            context["selected_statuses"] = [
                s
                for s in self.request.GET.getlist("status")
                if s in ("active", "merged", "archived")
            ]
        context["searched"] = self.request.GET.get("searched") == "1"
        return context


class PersonDetailView(LoginRequiredMixin, PermissionRequiredMixin, DetailView):
    """人物詳細画面（仕様書 §11.5 8 番）。

    Person.status で 4 分岐：
      - active + primary_contact → ContactDetailView へリダイレクト（業務メイン画面）
      - active + primary_contact NULL → orphan 画面（Django Admin 誘導）
      - merged → merged 画面（merged_into リンク + マージ履歴）
      - archived → archived 画面（マージ履歴 + inactive 履歴）
    """

    # 認可（Phase 7 段3-1、URL一覧表 rev20 No.8 ★1）：persons.view_person。
    permission_required = "persons.view_person"

    model = Person
    pk_url_kwarg = "pk"
    context_object_name = "person"

    def get_queryset(self):
        return Person.objects.select_related(
            "person_list", "primary_contact", "merged_into__primary_contact"
        )

    def get_object(self, queryset=None):
        obj = super().get_object(queryset=queryset)
        if not can_view_person(self.request.user, obj):
            raise PermissionDenied
        return obj

    def get(self, request, *args, **kwargs):
        self.object = self.get_object()
        person = self.object

        if not can_view_person_via_acl(request.user, person):
            return self._render_created_by_only_person_detail(request, person)

        if person.status == Person.Status.ACTIVE:
            if person.primary_contact_id is not None:
                # active + primary_contact あり → 独立した人物詳細画面を render する
                # （旧：ContactDetailView へ 302 リダイレクト。v1.7 でリダイレクト廃止）。
                return self._render_active_person_detail(request, person)
            template_name = "persons/person_detail_orphan.html"
        elif person.status == Person.Status.MERGED:
            template_name = "persons/person_detail_merged.html"
        else:
            template_name = "persons/person_detail_archived.html"

        context = self.get_context_data(**kwargs)
        return render(request, template_name, context)

    def _render_active_person_detail(self, request, person):
        """active かつ primary_contact ありの人物詳細を render する（リダイレクト廃止）。

        主役 Contact は primary_contact に固定し、コンタクト詳細と同じ共通部品
        （build_contact_detail_context）で context を組み立てて contact_detail.html を流用する。
        画面メタ（back / active_app / active_menu / page_title）は人物詳細として設定する
        （別肩書リスト等のパーソン単位データは次段スコープのため、ここでは積まない）。
        """
        # ContactDetailView.get_queryset と同じ select_related で主役 Contact を取得。
        contact = (
            Contact.objects.select_related(
                "person", "person__person_list", "business_card", "previous_person"
            ).get(pk=person.primary_contact_id)
        )
        context = build_contact_detail_context(contact, request.user)
        context["person"] = person

        # 別肩書セクション（パーソン単位データ＝共通部品には入れず人物詳細 View 側で組み立てる）。
        # primary を除く active コンタクト（get_active_contacts は status='active' のみ＝primary を含まない）を
        # created_at 昇順（追加順）で並べ、テンプレの「同じ人物の他のコンタクト」セクションを
        # additional_roles_mode フラグで「別肩書」表示に切り替える。0 件なら既存の {% if %} で非表示。
        # ※ コンタクト詳細側の other_active_contacts（共通部品の生成）は触らない＝挙動不変。
        context["other_active_contacts"] = (
            person.get_active_contacts().order_by("created_at")
        )
        context["additional_roles_mode"] = True

        # 本人紐付けボタン（アクション帯・黄）の表示可否：email 一致 ∧ active Person ∧ 対象未紐付け
        # ∧ ログインユーザ自身が未紐付け（既に別 Person に紐付け済みなら出さない／ホーム・プロフィール
        # accounts/views.py:44 の self_link_alert と同じ整合。OneToOne なので二重紐付けは
        # services.link_user_to_person:423-427 でも弾かれるが、死にボタンを出さない＝表示側でも揃える）。
        # 紐付けは Person↔User の操作なので人物詳細にのみ出す（コンタクト詳細には出さない）。
        # email_match / person_active は build_contact_detail_context 由来（primary_contact の email 基準
        # ＝コンタクト詳細と同一判定）。共有ヘルパーには入れない＝コンタクト詳細へ伝播させない。
        context["can_self_link"] = (
            context["email_match"]
            and context["person_active"]
            and person.linked_user is None
            and request.user.is_authenticated
            and request.user.person is None
        )

        # BackNavigator：人物詳細画面として自身を push_current（コンタクト詳細と同じ起点ハブ運用）。
        back = BackNavigator(request)
        back.push_current("パーソン詳細", ["page"])

        # アクション帯「コンタクト一覧」導線：この Person の active コンタクトを primary 含め全件表示する。
        # ContactListView の status は Contact.status 値そのもの（active=副コンタクト＝primary 除外）なので、
        # primary を含む active 全件には status=primary と status=active の 2 値が必要。
        # BackNavigator.append_url は多値クエリを先頭 1 個に潰すため、back を適用した後に status 2 値を付与する
        # （テンプレ側はこの URL をそのまま href に出す＝append_back_url で二重適用しない）。
        list_base = f"{reverse('contacts:contact_list')}?person={person.id}&searched=1"
        context["contact_list_url"] = (
            f"{back.append_url(list_base)}&status=primary&status=active"
        )

        # v1.6 Phase 1b-β：タグ付与・解除 UI 用 context
        from tags.models import TagAssignment, TagCategory

        context["person_tag_assignments"] = (
            TagAssignment.objects.filter(person=person)
            .select_related("tag", "tag__category")
            .order_by("tag__category__sort_order", "tag__name")
        )
        categories = (
            TagCategory.objects.filter(is_archived=False)
            .prefetch_related("tags")
            .order_by("sort_order", "name")
        )
        context["tags_by_category"] = [
            (cat, list(cat.tags.filter(is_archived=False).order_by("name")))
            for cat in categories
        ]

        from mailings.models import MailingListMember

        context["person_mailing_list_memberships"] = (
            MailingListMember.objects.filter(person=person)
            .select_related("mailing_list")
            .order_by("-mailing_list__members_frozen_at", "mailing_list__name")
        )

        deals, activities = self._get_person_deals_and_activities(person, request.user)
        context["deals"] = deals
        context["activities"] = activities
        editable_person = can_edit_person(request.user, person)
        context["can_edit_person"] = editable_person
        context["can_archive_person"] = can_archive_person(request.user, person)
        context["can_add_additional_role"] = can_add_additional_role(
            request.user, person
        )
        context["tag_readonly"] = not can_assign_tag_to_person(request.user, person)
        context["can_reassign_person_list"] = can_reassign_person_list(
            request.user, person
        )
        context["person_list_pref_map"] = AccessListService.get_person_list_pref_map(
            request.user
        )

        context.update(
            {
                "back": back,
                "page_title": "パーソン詳細",
                "active_app": "persons",
                "active_menu": "persons:person_list",
            }
        )
        return render(request, "persons/person_detail_active.html", context)

    def _render_created_by_only_person_detail(self, request, person):
        """Contact.created_by 特例のみで閲覧するパーソン詳細を描画する（§8.3.4）。

        他人が作成した Contact・重複候補・マージ履歴・元画像・タグ等は非表示とし、
        Person の基本情報・自作 Contact（＋切り抜き名刺画像）・閲覧可能な関連案件と活動のみ表示する。
        """
        own_contact_rows = [
            {
                "contact": c,
                "business_card": getattr(c, "business_card", None),
            }
            for c in person.contact_set.filter(created_by=request.user)
            .select_related("business_card")
            .order_by("-created_at")
        ]
        deals, activities = self._get_person_deals_and_activities(person, request.user)
        back = BackNavigator(request)
        back.push_current("パーソン詳細", ["page"])
        return render(
            request,
            "persons/person_detail_created_by_only.html",
            {
                "person": person,
                "own_contacts": own_contact_rows,
                "deals": deals,
                "activities": activities,
                "back": back,
                "page_title": "パーソン詳細",
                "active_app": "persons",
                "active_menu": "persons:person_list",
            },
        )

    @staticmethod
    def _get_person_deals_and_activities(person, user):
        from activities.permissions import visible_activities_for
        from deals.models import Deal

        deals = (
            Deal.objects.visible_for(user)
            .filter(
                deal_persons__person=person,
                is_archived=False,
            )
            .select_related("owner", "company")
            .prefetch_related(Deal.primary_partner_prefetch())
            .distinct()
            .order_by("-updated_at")
        )
        activities = list(
            visible_activities_for(user)
            .filter(
                activity_persons__person=person,
                is_archived=False,
            )
            .select_related("deal", "user")
            .distinct()
            .order_by("-occurred_at")
        )
        act_deal_ids = [a.deal_id for a in activities if a.deal_id is not None]
        visible_act_deal_ids = (
            set(
                Deal.objects.visible_for(user)
                .filter(pk__in=act_deal_ids)
                .values_list("pk", flat=True)
            )
            if act_deal_ids
            else set()
        )
        for act in activities:
            act.can_view_related_deal = bool(
                act.deal_id and act.deal_id in visible_act_deal_ids
            )
        return deals, activities

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        person = self.object

        context["active_contacts_remaining"] = person.get_active_contacts()
        context["inactive_contacts"] = person.get_inactive_contacts()
        merge_logs = list(
            PersonMergeLog.get_for_person(person).select_related(
                "surviving_person__primary_contact",
                "merged_person__primary_contact",
            )
        )
        PersonMergeLog.attach_display_names(merge_logs)
        context["merge_logs"] = merge_logs
        context["admin_url"] = reverse(
            "admin:persons_person_change", args=[person.id]
        )

        context["back"] = BackNavigator(self.request)
        context["active_app"] = "persons"
        context["active_menu"] = "persons:person_list"

        # 本人紐付けボタン（orphan 画面の self-link 専用）の表示条件を出口ガードに揃える。
        # 既存の本人同定基準 is_self_link_email_match を再利用（新規判定は作らない）。
        context["email_match"] = is_self_link_email_match(self.request.user, person)
        context["person_active"] = person.status == Person.Status.ACTIVE

        # v1.6 Phase 1b-β：タグ付与・解除 UI 用 context（仕様書 §5.2.3）。
        # 遅延 import で循環回避（tags は persons より後の INSTALLED_APPS）。
        from tags.models import TagAssignment, TagCategory

        context["person_tag_assignments"] = (
            TagAssignment.objects.filter(person=person)
            .select_related("tag", "tag__category")
            .order_by("tag__category__sort_order", "tag__name")
        )
        categories = (
            TagCategory.objects.filter(is_archived=False)
            .prefetch_related("tags")
            .order_by("sort_order", "name")
        )
        context["tags_by_category"] = [
            (cat, list(cat.tags.filter(is_archived=False).order_by("name")))
            for cat in categories
        ]

        from mailings.models import MailingListMember

        context["person_mailing_list_memberships"] = (
            MailingListMember.objects.filter(person=person)
            .select_related("mailing_list")
            .order_by("-mailing_list__members_frozen_at", "mailing_list__name")
        )
        editable_person = can_edit_person(self.request.user, person)
        context["can_edit_person"] = editable_person
        context["can_archive_person"] = can_archive_person(self.request.user, person)
        context["can_add_additional_role"] = can_add_additional_role(
            self.request.user, person
        )
        context["tag_readonly"] = not can_assign_tag_to_person(
            self.request.user, person
        )
        context["can_reassign_person_list"] = can_reassign_person_list(
            self.request.user, person
        )
        context["person_list_pref_map"] = AccessListService.get_person_list_pref_map(
            self.request.user
        )

        return context


class PersonAddAdditionalRoleView(LoginRequiredMixin, PermissionRequiredMixin, FormView):
    """別肩書追加画面（9 番、仕様書 §3.6 / §10.12 / §11.4.5）。

    既存 active Person 配下に新規 active Contact を追加する。OCR を経由しない
    ユーザー直接入力のため、ContactFieldConfidence は作らない（全フィールド high
    扱い、§10.12 / §10.6.4）。

    Person.status='active' のみ受け付け、archived / merged / 未存在は Http404
    （論点3 案A）。orphan（active かつ primary_contact NULL）も受け付ける。

    POST 成功時は作成した別肩書 Contact の詳細画面（11 番）へリダイレクト。

    実装は FormView ベース（論点2 案B）。Contact 作成処理は form_valid に View
    直書き（§10.12 通り）、save 系の services 関数は作らない。
    """

    # 認可（Phase 7 段3-2、rev20 No.9 ★2）：操作の実体は active Person 配下への
    # 新規 Contact 作成（form_valid で Contact を作り contact_detail へ遷移、Person は
    # 変更しない）ため、Contact 作成権限 contacts.add_contact を付与（ContactCreateView と対称）。
    permission_required = "contacts.add_contact"
    form_class = ContactAddAdditionalRoleForm
    template_name = "persons/person_add_additional_role.html"

    def dispatch(self, request, *args, **kwargs):
        person = get_object_or_404(Person, pk=kwargs["pk"])
        if person.status != Person.Status.ACTIVE:
            raise Http404(
                "PersonAddAdditionalRoleView is only for active Persons."
            )
        if request.user.is_authenticated and not can_add_additional_role(
            request.user, person
        ):
            raise PermissionDenied
        self.person = person
        return super().dispatch(request, *args, **kwargs)

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs["person"] = self.person
        return kwargs

    def _primary_sns_initial(self):
        """所属 Person の primary_contact の ContactSns を初期表示用 initial に変換する（§11.6.7）。

        [性質] 準関数（DB 読み取りのみ）。primary_contact が無ければ空リスト。
        別肩書は同一人物の別名刺なので、primary の SNS を初期表示として引き継ぎ、
        ユーザーが不要なものを削除・追加できるようにする（仕様書 §11.6.7 / §11.4.2.1）。
        """
        primary = self.person.primary_contact
        if primary is None:
            return []
        return [
            {"sns_type": sns.sns_type, "sns_id": sns.sns_id}
            for sns in primary.sns_accounts.all()
        ]

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        back = BackNavigator(self.request)
        context.update(
            {
                "back": back,
                "person": self.person,
                "active_app": "persons",
                "active_menu": "persons:person_list",
            }
        )
        # GET：primary の SNS を初期表示として引き継ぐ。POST 再描画時は form_invalid が
        # bound formset を渡すため、未指定のときだけ initial バインドで生成。
        if "sns_formset" not in context:
            context["sns_formset"] = build_contact_sns_formset(
                instance=None, initial=self._primary_sns_initial(), prefix="sns"
            )
        return context

    def post(self, request, *args, **kwargs):
        form = self.get_form()
        sns_formset = build_contact_sns_formset(
            data=request.POST, instance=None, prefix="sns"
        )
        if form.is_valid() and sns_formset.is_valid():
            return self.form_valid(form, sns_formset)
        return self.form_invalid(form, sns_formset)

    def form_valid(self, form, sns_formset):
        with transaction.atomic():
            new_contact = form.get_update_contact()
            new_contact.person = self.person
            new_contact.status = Contact.Status.ACTIVE
            # v1.7：派生フィールド（氏名/表示名/宛名）の手動フラグを hidden から明示反映
            # （save 前に立てて自動再計算を抑止）。新規 Contact の full save で永続化される。
            for flag_attr in form._MANUAL_FLAG_FIELDS:
                if flag_attr in form.cleaned_data:
                    setattr(new_contact, flag_attr, bool(form.cleaned_data[flag_attr]))
            new_contact.save()
            # submit された SNS 行を新規 Contact 配下に作成（§11.6.7）。
            _create_sns_from_formset(new_contact, sns_formset)
        self.created_contact = new_contact
        back = BackNavigator(self.request)
        return HttpResponseRedirect(back.append_url(self.get_success_url()))

    def form_invalid(self, form, sns_formset):
        return self.render_to_response(
            self.get_context_data(form=form, sns_formset=sns_formset)
        )

    def get_success_url(self):
        return reverse(
            "contacts:contact_detail",
            kwargs={"pk": self.created_contact.pk},
        )


class PersonArchiveView(LoginRequiredMixin, PermissionRequiredMixin, View):
    """Person アーカイブ化（status='archived'）。POST 専用。

    認可：persons.change_person（状態変更）
    """

    permission_required = "persons.change_person"

    def post(self, request, pk):
        person = get_object_or_404(Person, pk=pk)
        if not can_archive_person(request.user, person):
            raise PermissionDenied
        person.mark_as_archived()
        back = BackNavigator(request)
        if back.back_exist:
            return redirect(back.back_url)
        return redirect("persons:person_detail", pk=person.pk)


class PersonUnarchiveView(LoginRequiredMixin, PermissionRequiredMixin, View):
    """Person 非アーカイブ化（status='active'）。POST 専用。

    認可：persons.change_person（状態変更）
    """

    permission_required = "persons.change_person"

    def post(self, request, pk):
        person = get_object_or_404(Person, pk=pk)
        if not can_archive_person(request.user, person):
            raise PermissionDenied
        person.mark_as_active()
        back = BackNavigator(request)
        if back.back_exist:
            return redirect(back.back_url)
        return redirect("persons:person_detail", pk=person.pk)


class PersonReassignListView(LoginRequiredMixin, FormView):
    """パーソンの所属パーソンリスト付け替え画面（ACL §4.6 / §4.10）。"""

    form_class = PersonReassignListForm
    template_name = "persons/person_reassign_list.html"

    def dispatch(self, request, *args, **kwargs):
        self.person = get_object_or_404(
            Person.objects.select_related("person_list", "person_list__access_list", "primary_contact"),
            pk=kwargs["pk"],
        )
        if not can_reassign_person_list(request.user, self.person):
            raise PermissionDenied
        return super().dispatch(request, *args, **kwargs)

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs["user"] = self.request.user
        kwargs["person"] = self.person
        return kwargs

    def form_valid(self, form):
        new_person_list = form.cleaned_data["new_person_list"]
        try:
            reassign_person_list(
                person=self.person,
                new_person_list=new_person_list,
                user=self.request.user,
            )
        except ValidationError as exc:
            messages.error(self.request, format_validation_error(exc))
            return redirect("persons:person_detail", pk=self.person.pk)
        messages.success(
            self.request,
            f"「{self.person}」のパーソンリストを「{new_person_list.name}」に変更しました。",
        )
        url = reverse("persons:person_detail", kwargs={"pk": self.person.pk})
        back = BackNavigator(self.request)
        return redirect(back.append_url(url))

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["person"] = self.person
        context["person_list_pref_map"] = AccessListService.get_person_list_pref_map(
            self.request.user
        )
        context["back"] = BackNavigator(self.request)
        context["fallback_detail_url"] = reverse(
            "persons:person_detail", kwargs={"pk": self.person.pk}
        )
        context["active_app"] = "persons"
        context["active_menu"] = "persons:person_list"
        return context
