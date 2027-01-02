"""タスクの通知メール（仕様書 §8）。

呼び出し側は、「参加者にメールで知らせる」がチェックされたときだけ、**保存が確定したあとで**呼ぶ。
宛先・送り方は予定と同じ（社内の参加者に1通ずつ。操作した本人・無効な人・アドレスのない人は除く）。
"""

from __future__ import annotations

import os

from django.conf import settings
from django.urls import reverse

from actionlogs.models import ActionLog
from common.mail import send_mail_safely
from config.constants import MAILING_SITE_URL
from schedules.notifications import MailResult, find_recipients


def calc_task_url(task_id) -> str:
    """タスクの詳細画面の URL（開くにはログインが要る）。

    [性質] 純関数（DB操作なし・副作用なし）
    """
    base = (
        getattr(settings, "SITE_URL", "") or os.getenv("SITE_URL", "") or MAILING_SITE_URL
    ).strip().rstrip("/")
    return base + reverse("tasks:task_detail", kwargs={"pk": task_id})


def _name(user) -> str:
    return user.display_name or user.username


def _line(text) -> str:
    """件名に改行が混ざっていても、1行にする。"""
    return " ".join(str(text or "").split()) or "-"


def _due(value) -> str:
    return value.strftime("%Y-%m-%d") if value else "なし"


def _summary(snapshot) -> list:
    return [
        f"件名：{_line(snapshot.title)}",
        f"期限：{_due(snapshot.due_date)}",
        f"親タスク：{_line(snapshot.parent_title) if snapshot.parent_id else 'なし（最上位）'}",
    ]


def _link(task_id) -> list:
    return ["", "タスクを開く（ログインが必要です）：", calc_task_url(task_id)]


def calc_change_lines(before, after) -> list:
    """変更した項目の「変更前 → 変更後」。before・after は services.TaskSnapshot。

    相手（社外）は見られない人がいるので、内容を書かない。メモは変わったことだけを書く。

    [性質] 純関数（DB操作なし・副作用なし）
    """
    lines = []
    if before.title != after.title:
        lines.append(f"・件名：{_line(before.title)} → {_line(after.title)}")
    if before.due_date != after.due_date:
        lines.append(f"・期限：{_due(before.due_date)} → {_due(after.due_date)}")
    if before.parent_id != after.parent_id:
        lines.append(
            f"・親タスク：{_line(before.parent_title)} → {_line(after.parent_title)}"
        )
    if before.memo.replace("\r\n", "\n") != after.memo.replace("\r\n", "\n"):
        lines.append("・メモが変わりました（内容は FG2 で確認してください）")
    if before.participant_ids != after.participant_ids:
        lines.append("・参加者が変わりました")
    # 案件名は、見られない人がいるので書かない
    if (before.is_sequential, before.person_ids, before.deal_id) != (
        after.is_sequential,
        after.person_ids,
        after.deal_id,
    ):
        lines.append("・そのほかの項目が変わりました")
    return lines


def _send(operator, participant_ids, *, kind, subject, body, task_id) -> MailResult:
    """同じ内容を1人に1通ずつ送り、人数を操作ログに残す（アドレスは書かない）。

    [性質] 副作用あり（メール送信・ActionLog）
    """
    sent = failed = 0
    for user in find_recipients(operator, participant_ids):
        if send_mail_safely(to=user.email, subject=subject, body=body):
            sent += 1
        else:
            failed += 1
    if sent or failed:
        ActionLog.record(
            user=operator,
            action="task_mail_sent",
            data={"kind": kind, "task_id": str(task_id), "sent": sent, "failed": failed},
        )
    return MailResult(sent, failed)


def send_task_created(operator, snapshot) -> MailResult:
    """[性質] 副作用あり（メール送信・ActionLog）"""
    body = "\n".join(
        [f"{_name(operator)}さんがタスクを登録しました。", ""]
        + _summary(snapshot)
        + [f"登録者：{_name(operator)}"]
        + _link(snapshot.pk)
    )
    return _send(
        operator,
        snapshot.participant_ids,
        kind="created",
        subject=f"【タスクの登録】{_line(snapshot.title)}",
        body=body,
        task_id=snapshot.pk,
    )


def send_task_updated(operator, before, after) -> MailResult | None:
    """変更の通知。変わった項目がなければ、送らずに None を返す。

    [性質] 副作用あり（メール送信・ActionLog）
    """
    changes = calc_change_lines(before, after)
    if not changes:
        return None
    body = "\n".join(
        [f"{_name(operator)}さんがタスクを変更しました。", ""]
        + _summary(after)
        + ["", "変わったところ："]
        + changes
        + _link(after.pk)
    )
    return _send(
        operator,
        after.participant_ids,
        kind="updated",
        subject=f"【タスクの変更】{_line(after.title)}",
        body=body,
        task_id=after.pk,
    )


def send_task_deleted(operator, snapshot, descendant_count: int) -> MailResult:
    """[性質] 副作用あり（メール送信・ActionLog）"""
    lines = [f"{_name(operator)}さんがタスクを削除しました。", ""] + _summary(snapshot)
    if descendant_count:
        lines.append(f"下のタスク{descendant_count}件も一緒に削除されました。")
    lines.append(f"削除した人：{_name(operator)}")
    return _send(
        operator,
        snapshot.participant_ids,
        kind="deleted",
        subject=f"【タスクの削除】{_line(snapshot.title)}",
        body="\n".join(lines),
        task_id=snapshot.pk,
    )


def send_template_used(operator, template_name: str, entries) -> MailResult:
    """テンプレートから作ったときの通知。参加者ごとに1通（その人のタスクの一覧。§8）。

    entries は [(参加者の ID, タスクの ID, 件名, 期限)]。

    [性質] 副作用あり（メール送信・ActionLog）
    """
    by_user = {}
    for user_id, task_id, title, due_date in entries:
        by_user.setdefault(user_id, []).append((task_id, title, due_date))
    sent = failed = 0
    for user in find_recipients(operator, by_user):
        items = by_user[user.pk]
        lines = [
            f"{_name(operator)}さんが、テンプレート「{_line(template_name)}」からタスクを登録しました。",
            "",
            f"あなたが参加者のタスク（{len(items)}件）：",
        ]
        for task_id, title, due_date in items:
            lines += ["", f"・{_line(title)}（期限：{_due(due_date)}）", calc_task_url(task_id)]
        lines += ["", "タスクを開くには、ログインが必要です。"]
        subject = f"【タスクの登録】{_line(template_name)}（{len(items)}件）"
        if send_mail_safely(to=user.email, subject=subject, body="\n".join(lines)):
            sent += 1
        else:
            failed += 1
    if sent or failed:
        ActionLog.record(
            user=operator,
            action="task_mail_sent",
            data={"kind": "template", "sent": sent, "failed": failed},
        )
    return MailResult(sent, failed)
