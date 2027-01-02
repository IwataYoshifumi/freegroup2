"""予定の通知メール（スケジュール・タスク仕様書 §8）。

呼び出し側は、「参加者にメールで知らせる」がチェックされたときだけ、**保存が確定したあとで**呼ぶ。
宛先は社内の参加者だけで、1人に1通。操作した本人・無効な人・メールアドレスのない人には送らない。
送れなくても例外は出さず、保存は取り消さない。ログには人数だけを残す（アドレスは書かない）。
"""

from __future__ import annotations

import os
from typing import NamedTuple

from django.conf import settings
from django.contrib.auth import get_user_model
from django.urls import reverse
from django.utils import timezone

from actionlogs.models import ActionLog
from common.mail import send_mail_safely
from config.constants import MAILING_SITE_URL
from schedules.templatetags.event_tags import event_period


class MailResult(NamedTuple):
    sent: int = 0
    failed: int = 0


def _mailable_users(operator):
    return (
        get_user_model()
        .objects.filter(is_active=True)
        .exclude(pk=operator.pk)
        .exclude(email="")
    )


def calc_mail_report(result) -> list:
    """通知メールの結果を、画面に出す知らせの (種類, 文) にする。result が None は、変更がなく送らなかった。

    [性質] 純関数（DB操作なし・副作用なし）
    [出力] list[tuple[str, str]]。種類は "info"・"success"・"warning"
    """
    if result is None:
        return [("info", "変更がないので、メールは送りませんでした。")]
    lines = []
    if result.sent:
        lines.append(("success", f"{result.sent}人にメールを送りました。"))
    if result.failed:
        lines.append(("warning", f"メールを送れませんでした（{result.failed}人）。"))
    if not lines:
        lines.append(("info", "メールを送る相手はいませんでした。"))
    return lines


def get_mailable_user_ids(operator) -> set:
    """operator がメールを送れる相手の ID（画面に「N人に送ります」を出すのに使う）。

    [性質] 準関数（DB読み取り）
    """
    return set(_mailable_users(operator).values_list("pk", flat=True))


def find_recipients(operator, participant_ids) -> list:
    """参加者のうち、実際に送る相手。

    [性質] 準関数（DB読み取り）
    """
    return list(_mailable_users(operator).filter(pk__in=list(participant_ids)).order_by("pk"))


def calc_event_url(event_id) -> str:
    """予定の詳細画面の URL（開くにはログインが要る）。

    [性質] 純関数（DB操作なし・副作用なし）
    """
    base = (
        getattr(settings, "SITE_URL", "") or os.getenv("SITE_URL", "") or MAILING_SITE_URL
    ).strip().rstrip("/")
    return base + reverse("schedules:event_detail", kwargs={"pk": event_id})


def _name(user) -> str:
    return user.display_name or user.username


def _line(text) -> str:
    """件名・場所に改行が混ざっていても、1行にする（メールの件名に改行は入れられない）。"""
    return " ".join(str(text or "").split()) or "-"


def _same_text(before, after) -> bool:
    return str(before).replace("\r\n", "\n") == str(after).replace("\r\n", "\n")


def calc_change_lines(before, after) -> list:
    """変更した項目の「変更前 → 変更後」。before・after は services.EventSnapshot。

    相手（社外）と案件は、見られない人がいるので、内容を書かない。メモは本文が長くなり、
    メールで外へ持ち出さないように、変わったことだけを書く。

    [性質] 純関数（DB操作なし・副作用なし）
    """
    lines = []
    if before.title != after.title:
        lines.append(f"・件名：{_line(before.title)} → {_line(after.title)}")
    if (before.start_at, before.end_at, before.is_all_day) != (
        after.start_at,
        after.end_at,
        after.is_all_day,
    ):
        lines.append(f"・日時：{event_period(before)} → {event_period(after)}")
    if before.place != after.place:
        lines.append(f"・場所：{_line(before.place)} → {_line(after.place)}")
    if not _same_text(before.memo, after.memo):
        lines.append("・メモが変わりました（内容は FG2 で確認してください）")
    if before.participant_ids != after.participant_ids:
        lines.append("・参加者が変わりました")
    if before.calendar_id != after.calendar_id:
        lines.append("・カレンダーが変わりました")
    if (before.deal_id, before.person_ids) != (after.deal_id, after.person_ids):
        lines.append("・そのほかの項目が変わりました")
    return lines


def _send(operator, participant_ids, *, kind, subject, body, event_id) -> MailResult:
    """同じ内容を1人に1通ずつ送り、人数を操作ログに残す。

    [性質] 副作用あり（メール送信・ActionLog）
    """
    return _send_each(
        operator, participant_ids, kind=kind, build=lambda user: (subject, body), event_id=event_id
    )


def _send_each(operator, participant_ids, *, kind, build, event_id) -> MailResult:
    """1人に1通ずつ送る。build(user) は、その人に送る (件名, 本文) を返す。

    [性質] 副作用あり（メール送信・ActionLog）
    """
    sent = failed = 0
    for user in find_recipients(operator, participant_ids):
        subject, body = build(user)
        if send_mail_safely(to=user.email, subject=subject, body=body):
            sent += 1
        else:
            failed += 1
    if sent or failed:
        ActionLog.record(
            user=operator,
            action="event_mail_sent",
            data={"kind": kind, "event_id": str(event_id), "sent": sent, "failed": failed},
        )
    return MailResult(sent, failed)


def _summary(snapshot) -> list:
    return [
        f"件名：{_line(snapshot.title)}",
        f"日時：{event_period(snapshot)}",
        f"場所：{_line(snapshot.place)}",
    ]


def _link(event_id) -> list:
    return ["", "予定を開く（ログインが必要です）：", calc_event_url(event_id)]


def send_event_created(operator, snapshot) -> MailResult:
    """[性質] 副作用あり（メール送信・ActionLog）"""
    body = "\n".join(
        [f"{_name(operator)}さんが予定を登録しました。", ""]
        + _summary(snapshot)
        + [f"登録者：{_name(operator)}"]
        + _link(snapshot.pk)
    )
    return _send(
        operator,
        snapshot.participant_ids,
        kind="created",
        subject=f"【予定の登録】{_line(snapshot.title)}",
        body=body,
        event_id=snapshot.pk,
    )


def send_event_updated(operator, before, after) -> MailResult | None:
    """変更の通知。変わった項目がなければ、送らずに None を返す。

    [性質] 副作用あり（メール送信・ActionLog）
    """
    changes = calc_change_lines(before, after)
    if not changes:
        return None
    body = "\n".join(
        [f"{_name(operator)}さんが予定を変更しました。", ""]
        + _summary(after)
        + ["", "変わったところ："]
        + changes
        + _link(after.pk)
    )
    return _send(
        operator,
        after.participant_ids,
        kind="updated",
        subject=f"【予定の変更】{_line(after.title)}",
        body=body,
        event_id=after.pk,
    )


def send_event_deleted(operator, snapshot) -> MailResult:
    """[性質] 副作用あり（メール送信・ActionLog）"""
    body = "\n".join(
        [f"{_name(operator)}さんが予定を削除しました。", ""]
        + _summary(snapshot)
        + [f"削除した人：{_name(operator)}"]
    )
    return _send(
        operator,
        snapshot.participant_ids,
        kind="deleted",
        subject=f"【予定の削除】{_line(snapshot.title)}",
        body=body,
        event_id=snapshot.pk,
    )


def _all_participant_ids(snapshots) -> set:
    return {pk for snapshot in snapshots for pk in snapshot.participant_ids}


def send_series_created(operator, first, last, count, repeat_text) -> MailResult:
    """繰り返しでまとめて作ったときの、1通だけの通知（全部の日付は載せない）。

    参加者はどの予定も同じなので、先頭の予定の内容を使う。

    [性質] 副作用あり（メール送信・ActionLog）
    [入力] first, last: 作った予定の最初と最後（EventSnapshot）, count: 件数
    """
    body = "\n".join(
        [f"{_name(operator)}さんが繰り返しの予定を登録しました。", ""]
        + [
            f"件名：{_line(first.title)}",
            f"繰り返し：{repeat_text}（{count}件）",
            f"初日：{event_period(first)}",
            f"最終日：{event_period(last)}",
            f"登録者：{_name(operator)}",
        ]
        + _link(first.pk)
    )
    return _send(
        operator,
        first.participant_ids,
        kind="series_created",
        subject=f"【繰り返しの予定の登録】{_line(first.title)}",
        body=body,
        event_id=first.pk,
    )


def _series_change_lines(snapshot, changed) -> list:
    """まとめて変更で変えた項目の、変更後の内容。回ごとに前の内容が違うので、変更後だけを書く。"""
    lines = []
    if "title" in changed:
        lines.append(f"・件名：{_line(snapshot.title)}")
    if "time" in changed:
        if snapshot.is_all_day:
            lines.append("・時刻：終日（日付は各回のままです）")
        else:
            start = timezone.localtime(snapshot.start_at).strftime("%H:%M")
            end = timezone.localtime(snapshot.end_at).strftime("%H:%M")
            lines.append(f"・時刻：{start}〜{end}（日付は各回のままです）")
    if "place" in changed:
        lines.append(f"・場所：{_line(snapshot.place)}")
    if "memo" in changed:
        lines.append("・メモが変わりました（内容は FG2 で確認してください）")
    if "facilities" in changed:
        lines.append("・施設が変わりました")
    if "participants" in changed:
        lines.append("・参加者が変わりました")
    if "calendar" in changed:
        lines.append("・カレンダーが変わりました")
    if "persons" in changed or "deal" in changed:
        lines.append("・そのほかの項目が変わりました")
    return lines


def send_series_updated(operator, snapshots, changed) -> MailResult:
    """「これ以降の予定もまとめて変更」の通知。1人に1通。

    件数と日付は、その人が参加者の回だけを数える（参加していない回の日付は知らせない）。

    [性質] 副作用あり（メール送信・ActionLog）
    [入力] snapshots: 変更後の予定（開始の順）, changed: 変えた項目のキー
    """

    def build(user):
        mine = [s for s in snapshots if user.pk in s.participant_ids]
        first, last = mine[0], mine[-1]
        body = "\n".join(
            [f"{_name(operator)}さんが繰り返しの予定をまとめて変更しました。", ""]
            + [
                f"件名：{_line(first.title)}",
                f"変更した件数：{len(mine)}件",
                f"初日：{event_period(first)}",
                f"最終日：{event_period(last)}",
                f"変更した人：{_name(operator)}",
                "",
                "変わったところ：",
            ]
            + _series_change_lines(first, changed)
            + _link(first.pk)
        )
        return f"【繰り返しの予定の変更】{_line(first.title)}", body

    return _send_each(
        operator,
        _all_participant_ids(snapshots),
        kind="series_updated",
        build=build,
        event_id=snapshots[0].pk,
    )


def send_series_deleted(operator, snapshots) -> MailResult:
    """「これ以降をまとめて削除」の、1通だけの通知。

    [性質] 副作用あり（メール送信・ActionLog）
    [入力] snapshots: 削除した予定（開始の順）
    """
    first, last = snapshots[0], snapshots[-1]
    body = "\n".join(
        [f"{_name(operator)}さんが繰り返しの予定をまとめて削除しました。", ""]
        + [
            f"件名：{_line(first.title)}",
            f"削除した件数：{len(snapshots)}件",
            f"最初に削除した予定：{event_period(first)}",
            f"最後に削除した予定：{event_period(last)}",
            f"削除した人：{_name(operator)}",
        ]
    )
    return _send(
        operator,
        _all_participant_ids(snapshots),
        kind="series_deleted",
        subject=f"【繰り返しの予定の削除】{_line(first.title)}",
        body=body,
        event_id=first.pk,
    )
