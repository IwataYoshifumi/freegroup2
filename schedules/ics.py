"""iCalendar（.ics）の文字列を組み立てる（仕様書 §9）。DB は使わない。"""

import datetime
import unicodedata

from django.utils import timezone

_LINE_LIMIT = 75  # 1 行のバイト数（改行を含まない）
# 読み取る側が改行とみなすかもしれない文字。本文の改行にそろえる
_EXTRA_BREAKS = ("\x0b", "\x0c", "\x1c", "\x1d", "\x1e", "\x85", "\u2028", "\u2029")


def to_ics_text(value) -> str:
    """文字列を iCalendar の TEXT 型にする。

    改行は「\\n」の2文字にし、ほかの制御文字は落とす（別の項目や予定として入り込まないように）。

    [性質] 純関数（DB操作なし・副作用なし）
    [入力] value: 文字列にできる値（None は空）
    [出力] str（改行を含まない）
    """
    text = str(value or "").replace("\r\n", "\n").replace("\r", "\n")
    for char in _EXTRA_BREAKS:
        text = text.replace(char, "\n")
    text = "".join(c for c in text if c in "\n\t" or unicodedata.category(c) != "Cc")
    return (
        text.replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,").replace("\n", "\\n")
    )


def to_ics_folded(line: str) -> str:
    """1 行を 75 バイトで折り返す（続きの行は、先頭に空白を1つ）。文字の途中では切らない。

    [性質] 純関数（DB操作なし・副作用なし）
    """
    parts, current, size, limit = [], "", 0, _LINE_LIMIT
    for char in line:
        width = len(char.encode("utf-8"))
        if size + width > limit:
            parts.append(current)
            # 続きの行は、先頭の空白の1バイトを引く
            current, size, limit = "", 0, _LINE_LIMIT - 1
        current += char
        size += width
    parts.append(current)
    return "\r\n ".join(parts)


def _utc(value: datetime.datetime) -> str:
    return value.astimezone(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def _date(value: datetime.datetime) -> str:
    return timezone.localtime(value).strftime("%Y%m%d")


def to_ics_calendar(entries, *, name: str) -> str:
    """予定の一覧を、iCalendar の本文にする。

    [性質] 純関数（DB操作なし・副作用なし）
    [入力] entries: dict の一覧（uid, updated_at, start_at, end_at, is_all_day, summary,
           location, description）, name: カレンダーの名前
    [出力] str（行の区切りは CRLF）
    """
    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//FreeGroup2//Schedules//JA",
        "CALSCALE:GREGORIAN",
        "METHOD:PUBLISH",
        f"X-WR-CALNAME:{to_ics_text(name)}",
    ]
    for entry in entries:
        lines += [
            "BEGIN:VEVENT",
            f"UID:{entry['uid']}",
            f"DTSTAMP:{_utc(entry['updated_at'])}",
            f"LAST-MODIFIED:{_utc(entry['updated_at'])}",
        ]
        if entry["is_all_day"]:
            # 終日の終了は「最後の日の翌日」（FG2 の持ち方と同じ）
            lines += [
                f"DTSTART;VALUE=DATE:{_date(entry['start_at'])}",
                f"DTEND;VALUE=DATE:{_date(entry['end_at'])}",
            ]
        else:
            lines += [f"DTSTART:{_utc(entry['start_at'])}", f"DTEND:{_utc(entry['end_at'])}"]
        lines.append(f"SUMMARY:{to_ics_text(entry['summary'])}")
        if entry["location"]:
            lines.append(f"LOCATION:{to_ics_text(entry['location'])}")
        lines.append(f"DESCRIPTION:{to_ics_text(entry['description'])}")
        lines.append("END:VEVENT")
    lines.append("END:VCALENDAR")
    return "".join(to_ics_folded(line) + "\r\n" for line in lines)
