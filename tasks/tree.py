"""タスクの木の形と、完了・付け替え・並べ替えのきまり（仕様書 §11）。

読み込んだ木に対して判定する。画面（ボタンを押せなくして理由を出す）と、
サービス層（ロックのあとに読み直して拒否する）の両方が、同じ関数を使う。
"""

from tasks.models import Task

PARENT_COMPLETED_MESSAGE = "このタスクは完了しています。先に完了を取り消してください"
PREVIOUS_INCOMPLETE_MESSAGE = "前のタスクが未完です"
PARENT_DONE_REOPEN_MESSAGE = "親が完了しています。先に親の完了を取り消してください"
LATER_DONE_REOPEN_MESSAGE = "あとのタスクが完了しています。先にあとのタスクの完了を取り消してください"
REORDER_BLOCKED_MESSAGE = "順番どおりの親は、完了した子がある間は並べ替えできません"
SEQUENTIAL_BLOCKED_MESSAGE = (
    "未完の子より後ろに完了した子があるため、「順番どおりに行う」をオンにできません"
)
DEPTH_MESSAGE = f"タスクは{Task.MAX_DEPTH}段までです"


def _order_key(task):
    return (task.sort_order, task.created_at, str(task.pk))


class TaskTree:
    """1本の木（同じルートのタスクの全部）。DB は読まない。

    [性質] 純関数（DB操作なし・副作用なし）
    """

    def __init__(self, tasks):
        self.by_id = {task.pk: task for task in tasks}
        self._children = {}
        self.root = None
        for task in sorted(self.by_id.values(), key=_order_key):
            if task.parent_id is None:
                self.root = task
            else:
                self._children.setdefault(task.parent_id, []).append(task)

    def children(self, task) -> list:
        return self._children.get(task.pk, [])

    def parent(self, task):
        return self.by_id.get(task.parent_id)

    def ancestors(self, task) -> list:
        """最上位から親までの並び。"""
        result = []
        node = self.parent(task)
        while node is not None:
            result.append(node)
            node = self.parent(node)
        return result[::-1]

    def depth(self, task) -> int:
        """最上位を1段目とした段。"""
        return len(self.ancestors(task)) + 1

    def height(self, task) -> int:
        """そのタスクから下の段数（子がなければ 1）。"""
        return 1 + max((self.height(child) for child in self.children(task)), default=0)

    def descendants(self, task) -> list:
        result = []
        for child in self.children(task):
            result.append(child)
            result.extend(self.descendants(child))
        return result

    def walk(self, task=None):
        """(タスク, 段) を、表に並べる順に返す。"""
        node = task or self.root
        if node is None:
            return
        yield node, self.depth(node)
        for child in self.children(node):
            yield from self.walk(child)

    def number(self, task):
        """順番どおりの親の子に出す番号（1から）。順番どおりでなければ None。"""
        parent = self.parent(task)
        if parent is None or not parent.is_sequential:
            return None
        return self.children(parent).index(task) + 1

    # ---- 完了（§11.2） ----

    def complete_block(self, task) -> str:
        """完了にできない理由（できるときは空）。"""
        incomplete = [child for child in self.children(task) if not child.is_completed]
        if incomplete:
            return f"子のタスク{len(incomplete)}件が未完です"
        parent = self.parent(task)
        if parent is not None and parent.is_sequential:
            siblings = self.children(parent)
            if any(not s.is_completed for s in siblings[: siblings.index(task)]):
                return PREVIOUS_INCOMPLETE_MESSAGE
        return ""

    def reopen_block(self, task) -> str:
        """完了を取り消せない理由（できるときは空）。"""
        parent = self.parent(task)
        if parent is None:
            return ""
        if parent.is_completed:
            return PARENT_DONE_REOPEN_MESSAGE
        if parent.is_sequential:
            siblings = self.children(parent)
            if any(s.is_completed for s in siblings[siblings.index(task) + 1 :]):
                return LATER_DONE_REOPEN_MESSAGE
        return ""

    # ---- 子を足す・付け替える・並べ替える（§11.1・§11.3） ----

    def add_child_block(self, parent) -> str:
        """子を足せない理由（足せるときは空）。"""
        if parent.is_completed:
            return PARENT_COMPLETED_MESSAGE
        if self.depth(parent) >= Task.MAX_DEPTH:
            return DEPTH_MESSAGE
        return ""

    def parent_block(self, task, new_parent) -> str:
        """task の親を new_parent にできない理由（できるときは空）。今の親は、いつでもよい。"""
        if new_parent.pk == task.parent_id:
            return ""
        if new_parent.pk == task.pk or new_parent in self.descendants(task):
            return "自分自身と自分の子孫は、親にできません"
        if self.depth(new_parent) + self.height(task) > Task.MAX_DEPTH:
            return DEPTH_MESSAGE
        if new_parent.is_completed:
            return "完了しているタスクには、付け替えできません"
        if (
            task.is_completed
            and new_parent.is_sequential
            and any(not child.is_completed for child in self.children(new_parent))
        ):
            return "順番どおりの親に未完の子があるため、完了したタスクは付け替えできません"
        return ""

    def parent_candidates(self, task) -> list:
        """親の選択の一覧 (タスク, 段, 選べない理由)。自分と子孫は出さない。"""
        excluded = {task.pk} | {node.pk for node in self.descendants(task)}
        return [
            (node, depth, self.parent_block(task, node))
            for node, depth in self.walk()
            if node.pk not in excluded
        ]

    def reorder_block(self, parent) -> str:
        """子を並べ替えられない理由（できるときは空）。"""
        if parent.is_sequential and any(c.is_completed for c in self.children(parent)):
            return REORDER_BLOCKED_MESSAGE
        return ""

    def sequential_block(self, parent) -> str:
        """「順番どおりに行う」を、あとからオンにできない理由（できるときは空）。"""
        seen_incomplete = False
        for child in self.children(parent):
            if not child.is_completed:
                seen_incomplete = True
            elif seen_incomplete:
                return SEQUENTIAL_BLOCKED_MESSAGE
        return ""
