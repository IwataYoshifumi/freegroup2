"""テンプレートの項目の木（仕様書 §11.5）。読み込んだ項目に対して判定する。DB は読まない。"""

from tasks.models import Task

DEPTH_MESSAGE = f"項目は{Task.MAX_DEPTH}段までです"


def _order_key(item):
    return (item.sort_order, item.created_at, str(item.pk))


class ItemTree:
    """1つのテンプレートの項目の全部。最上位の項目は、いくつあってもよい。

    [性質] 純関数（DB操作なし・副作用なし）
    """

    def __init__(self, items):
        self.by_id = {item.pk: item for item in items}
        self._children = {}
        for item in sorted(self.by_id.values(), key=_order_key):
            self._children.setdefault(item.parent_id, []).append(item)

    def __len__(self):
        return len(self.by_id)

    def roots(self) -> list:
        return self._children.get(None, [])

    def children(self, item) -> list:
        return self._children.get(item.pk, [])

    def siblings(self, item) -> list:
        """同じ親の項目（自分を含む）。"""
        return self._children.get(item.parent_id, [])

    def parent(self, item):
        return self.by_id.get(item.parent_id)

    def depth(self, item) -> int:
        """最上位を1段目とした段。"""
        depth, node = 1, self.parent(item)
        while node is not None:
            depth, node = depth + 1, self.parent(node)
        return depth

    def height(self, item) -> int:
        """その項目から下の段数（下がなければ 1）。"""
        return 1 + max((self.height(child) for child in self.children(item)), default=0)

    def descendants(self, item) -> list:
        result = []
        for child in self.children(item):
            result.append(child)
            result.extend(self.descendants(child))
        return result

    def walk(self):
        """(項目, 段) を、表に並べる順に返す。親は、いつも子より先。"""

        def visit(item, depth):
            yield item, depth
            for child in self.children(item):
                yield from visit(child, depth + 1)

        for root in self.roots():
            yield from visit(root, 1)

    def number(self, item):
        """順番どおりの親の子に出す番号（1から）。順番どおりでなければ None。"""
        parent = self.parent(item)
        if parent is None or not parent.is_sequential:
            return None
        return self.children(parent).index(item) + 1

    def add_child_block(self, parent) -> str:
        """下に項目を足せない理由（足せるときは空）。"""
        return DEPTH_MESSAGE if self.depth(parent) >= Task.MAX_DEPTH else ""

    def parent_block(self, item, new_parent) -> str:
        """item の親を new_parent にできない理由（できるときは空）。item は None（新しい項目）でもよい。"""
        if item is None:
            return self.add_child_block(new_parent)
        if new_parent.pk == item.parent_id:
            return ""
        if new_parent.pk == item.pk or new_parent in self.descendants(item):
            return "自分自身と自分の下の項目は、親にできません"
        if self.depth(new_parent) + self.height(item) > Task.MAX_DEPTH:
            return DEPTH_MESSAGE
        return ""

    def parent_candidates(self, item=None) -> list:
        """親の選択の一覧 (項目, 段, 選べない理由)。自分と下の項目は出さない。"""
        excluded = set()
        if item is not None:
            excluded = {item.pk} | {node.pk for node in self.descendants(item)}
        return [
            (node, depth, self.parent_block(item, node))
            for node, depth in self.walk()
            if node.pk not in excluded
        ]
