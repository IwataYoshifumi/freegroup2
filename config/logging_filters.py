"""ログに残してはいけない文字を伏せる。"""

import logging
import re

# 購読URL（/cal/<トークン>.ics）はトークンが URL に入るので、パスごと伏せる
_FEED_PATH = re.compile(r"/cal/[^\s\"'?#]+", re.IGNORECASE)
_MASK = "/cal/[非表示]"


class FeedTokenFilter(logging.Filter):
    """ログの文と例外の文から、購読URLのトークンを伏せる（記録は残す）。"""

    def filter(self, record):
        try:
            message = record.getMessage()
        except Exception:  # 書式の誤りなどは、そのまま出力側に任せる
            return True
        if _FEED_PATH.search(message):
            record.msg = _FEED_PATH.sub(_MASK, message)
            record.args = None
        if record.exc_info and not record.exc_text:
            record.exc_text = logging.Formatter().formatException(record.exc_info)
        if record.exc_text:
            record.exc_text = _FEED_PATH.sub(_MASK, record.exc_text)
        return True
