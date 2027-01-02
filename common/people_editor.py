"""関係者の追加・編集の小窓（templates/_people_editor/）から送られる内容の読み取り。

案件のほか、活動報告・予定・タスクでも同じ形を使う。
小窓は、開いた時の値（orig_*）と今の値を一緒に送る。保存する側は、変えた行と外した行だけを扱い、
開いた時の値と DB の値が違う行があれば、全体を保存しない（別の人の変更を上書き・削除しない）。
"""

from dataclasses import dataclass, field

from django.core.exceptions import ValidationError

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
