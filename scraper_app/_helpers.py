# -*- coding: utf-8 -*-
"""Мелкие помощники разбора карточки Авито: текст описания и дата публикации."""
import html as H
import re
from datetime import datetime, timedelta, timezone

MSK = timezone(timedelta(hours=3))
MONTHS = {m: i for i, m in enumerate(
    ["января", "февраля", "марта", "апреля", "мая", "июня", "июля",
     "августа", "сентября", "октября", "ноября", "декабря"], 1)}

_BR = re.compile(r"<br\s*/?>")
_PARA = re.compile(r"</p>\s*<p[^>]*>")
_TAG = re.compile(r"<[^>]+>")


def html_to_text(h: str) -> str:
    """HTML описания Авито -> обычный текст с переносами строк."""
    if not h:
        return ""
    s = _BR.sub("\n", h)
    s = _PARA.sub("\n\n", s)
    s = _TAG.sub("", s)
    s = H.unescape(s).replace("\xa0", " ")
    return "".join(ch for ch in s if ch in "\n\t" or ord(ch) >= 32).strip()


def parse_date(raw, finish_ts, fetched_at):
    """«17 ноября в 14:05» / «сегодня в 10:00» / unix finishTime -> (raw, iso, basis)."""
    if not raw:
        return None, None, None
    now = datetime.fromisoformat(fetched_at)
    s = raw.strip().lower()
    m = re.match(r"(\d{1,2})\s+([а-яё]+)\s+в\s+(\d{1,2}):(\d{2})", s)
    if m and m.group(2) in MONTHS:
        try:
            dt = datetime(now.year, MONTHS[m.group(2)], int(m.group(1)),
                          int(m.group(3)), int(m.group(4)), tzinfo=MSK)
            if dt > now + timedelta(days=1):
                dt = dt.replace(year=now.year - 1)
            return raw, dt.isoformat(), "seen_text"
        except ValueError:
            pass
    m = re.match(r"(сегодня|вчера)\s+в\s+(\d{1,2}):(\d{2})", s)
    if m:
        d = now.date() - timedelta(days=1 if m.group(1) == "вчера" else 0)
        try:
            return raw, datetime(d.year, d.month, d.day, int(m.group(2)), int(m.group(3)),
                                 tzinfo=MSK).isoformat(), "relative_to_fetch"
        except ValueError:
            pass
    if finish_ts:
        try:
            return raw, datetime.fromtimestamp(finish_ts, MSK).isoformat(), "finish_time_unix"
        except (ValueError, OSError, OverflowError):
            pass
    return raw, None, None
