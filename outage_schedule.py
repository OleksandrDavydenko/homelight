"""Графік відключень ДТЕК для черги будинку: отримання, розбір і тексти.

Офіційного відкритого API в ДТЕК немає, а сайт dtek-krem.com.ua закритий захистом
від ботів: простий запит отримує заглушку. Тому дані беремо з відкритого проєкту
outage-data-ua (MIT) — він кожні кілька хвилин читає графік із сайту ДТЕК Київських
регіональних електромереж і публікує JSON:

    fact.data["<північ за Києвом, unix>"]["GPV2.1"]["1".."24"] = "yes" | "no" | ...

Година «1» — це 00:00–01:00. Значення: yes — світло є, no — світла немає,
first/second — немає перші/другі 30 хв, maybe — можливе відключення,
mfirst/msecond — можливе в перші/другі 30 хв.

Тут немає нічого про Telegram: розсилка — у broadcaster.ScheduleWatch, кнопки — в app.py.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone

import requests

from light_checker import _tz

FETCH_TIMEOUT = 15  # с

ON, OFF, MAYBE = "on", "off", "maybe"
# Значення години → (перші 30 хв, другі 30 хв). Невідоме значення — «можливо»:
# краще попередити зайвий раз, ніж пропустити відключення
_HALVES = {
    "yes": (ON, ON), "no": (OFF, OFF), "first": (OFF, ON), "second": (ON, OFF),
    "maybe": (MAYBE, MAYBE), "mfirst": (MAYBE, ON), "msecond": (ON, MAYBE),
}
_HOUR_ICON = {"yes": "🟩", "no": "🟥", "first": "🟧", "second": "🟧"}
_MAYBE_ICON = "🟨"
LEGEND = "🟩 світло є · 🟥 немає · 🟧 пів години · 🟨 можливо"

WEEKDAYS = ("пн", "вт", "ср", "чт", "пт", "сб", "нд")
MONTHS = ("січня", "лютого", "березня", "квітня", "травня", "червня", "липня",
          "серпня", "вересня", "жовтня", "листопада", "грудня")

NEW, CHANGED = "new", "changed"
ATTENTION_MAX_LENGTH = 500


class ScheduleError(Exception):
    """Не вдалося отримати або розібрати графік."""


@dataclass(frozen=True)
class Schedule:
    group: str                          # «2.1»
    days: dict                          # date → 24 значення (кортеж рядків)
    updated: str | None = None          # коли ДТЕК оновив графік, «07.12.2026 22:16»
    source_updated: int | None = None   # коли джерело востаннє прочитало сайт ДТЕК (unix)
    source_ok: bool = True              # чи вдалося джерелу останнє читання
    attention: str | None = None        # оголошення ДТЕК


@dataclass(frozen=True)
class Span:
    """Відключення в межах доби: хвилини від 00:00 (кінець — до 1440)."""
    start: int
    end: int
    kind: str  # OFF | MAYBE


@dataclass(frozen=True)
class Outage:
    """Відключення з датою й часом; може переходити через північ."""
    start: datetime
    end: datetime
    kind: str  # OFF | MAYBE

    @property
    def key(self) -> str:
        """Ключ для запам'ятовування надісланих нагадувань."""
        return self.start.isoformat(timespec="minutes")


# ---------- Отримання й розбір ----------

def fetch_schedule(url: str, timeout: float = FETCH_TIMEOUT, session=None) -> dict:
    """Завантажує JSON графіка. Кидає ScheduleError."""
    http = session or requests
    try:
        response = http.get(url, timeout=timeout, headers={"Accept": "application/json"})
    except requests.RequestException as e:
        raise ScheduleError(f"{type(e).__name__}: {e}") from e
    if response.status_code != 200:
        raise ScheduleError(f"HTTP {response.status_code}")
    try:
        data = response.json()
    except ValueError as e:
        raise ScheduleError("відповідь не у форматі JSON") from e
    if not isinstance(data, dict):
        raise ScheduleError("неочікуваний формат відповіді")
    return data


def _parse_iso(value) -> int | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return int(dt.timestamp())


def _group_order(group: str) -> tuple:
    return tuple(int(part) if part.isdigit() else 0 for part in group.split("."))


def available_groups(data: dict) -> list[str]:
    """Черги, що є в графіку джерела: [«1.1», «1.2», …, «6.2»]."""
    fact = data.get("fact") if isinstance(data, dict) else None
    days = fact.get("data") if isinstance(fact, dict) else None
    groups = set()
    for value in (days or {}).values():
        if isinstance(value, dict):
            groups.update(key[3:] for key in value
                          if isinstance(key, str) and key.startswith("GPV") and len(key) > 3)
    return sorted(groups, key=_group_order)


def parse_schedule(data: dict, group: str, tz=None) -> Schedule:
    """Графік однієї черги («2.1») з відповіді джерела. Кидає ScheduleError."""
    tz = tz or _tz()
    fact = data.get("fact")
    if not isinstance(fact, dict) or not isinstance(fact.get("data"), dict):
        raise ScheduleError("у відповіді немає графіка (fact.data)")
    key = f"GPV{group}"
    days = {}
    for stamp, groups in fact["data"].items():
        try:
            day = datetime.fromtimestamp(int(stamp), tz).date()
        except (TypeError, ValueError, OverflowError, OSError):
            continue
        slots = groups.get(key) if isinstance(groups, dict) else None
        if isinstance(slots, dict):
            days[day] = tuple(str(slots.get(str(hour), "yes")) for hour in range(1, 25))
    if fact["data"] and not days:
        raise ScheduleError(f"у графіку немає черги {group}")

    status = data.get("lastUpdateStatus")
    attention = data.get("attention")
    attention = attention.get("text") if isinstance(attention, dict) else None
    updated = fact.get("update")
    return Schedule(
        group=group,
        days=days,
        updated=updated if isinstance(updated, str) and updated else None,
        source_updated=_parse_iso(data.get("lastUpdated")),
        source_ok=not (isinstance(status, dict) and status.get("ok") is False),
        attention=attention.strip() if isinstance(attention, str) and attention.strip() else None,
    )


# ---------- Інтервали ----------

def day_spans(values) -> list[Span]:
    """24 значення доби → злиті відключення (певні й можливі) з точністю до 30 хв."""
    halves = []
    for value in values:
        halves.extend(_HALVES.get(value, (MAYBE, MAYBE)))
    spans, start, kind = [], 0, None
    for index, half in enumerate(halves + [ON]):  # ON у кінці закриває останній інтервал
        if half != kind:
            if kind in (OFF, MAYBE):
                spans.append(Span(start * 30, index * 30, kind))
            start, kind = index, half
    return spans


def outages(schedule: Schedule, tz=None) -> list[Outage]:
    """Усі відключення графіка за часом; через північ — одним інтервалом."""
    tz = tz or _tz()
    result: list[Outage] = []
    for day in sorted(schedule.days):
        midnight = datetime.combine(day, time(0), tz)
        for span in day_spans(schedule.days[day]):
            start = midnight + timedelta(minutes=span.start)
            end = midnight + timedelta(minutes=span.end)
            if result and result[-1].kind == span.kind and result[-1].end == start:
                result[-1] = Outage(result[-1].start, end, span.kind)
            else:
                result.append(Outage(start, end, span.kind))
    return result


# ---------- Тексти ----------

def _hhmm(minutes: int) -> str:
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def _duration(minutes: int) -> str:
    hours, minutes = divmod(minutes, 60)
    if hours and minutes:
        return f"{hours} год {minutes} хв"
    return f"{hours} год" if hours else f"{minutes} хв"


def _day_name(day: date) -> str:
    return f"{WEEKDAYS[day.weekday()]} {day.day} {MONTHS[day.month - 1]}"


def day_title(day: date, today: date) -> str:
    """«Сьогодні, нд 7 грудня», «Завтра, пн 8 грудня» або «ср 9 грудня»."""
    if day == today:
        return f"Сьогодні, {_day_name(day)}"
    if day == today + timedelta(days=1):
        return f"Завтра, {_day_name(day)}"
    return _day_name(day)


def _for_day(day: date, today: date) -> str:
    """«на сьогодні, нд 7 грудня» / «на завтра, пн 8 грудня»."""
    if day == today:
        return f"на сьогодні, {_day_name(day)}"
    if day == today + timedelta(days=1):
        return f"на завтра, {_day_name(day)}"
    return f"на {_day_name(day)}"


def _clock(moment: datetime, day: date) -> str:
    """Час відносно доби day: «16:00», «24:00» (північ наприкінці доби), «01:00 (завтра)»."""
    if moment.date() == day:
        return moment.strftime("%H:%M")
    if moment.date() == day + timedelta(days=1):
        if moment.time() == time(0):
            return "24:00"
        return moment.strftime("%H:%M") + " (завтра)"
    return moment.strftime("%d.%m %H:%M")


def _interval(span: Span) -> str:
    return f"{_hhmm(span.start)}–{_hhmm(span.end)}"


def _total(spans) -> int:
    return sum(s.end - s.start for s in spans)


def _scale(values) -> list[str]:
    """Шкала по годинах: два рядки по 12 годин."""
    icons = [_HOUR_ICON.get(value, _MAYBE_ICON) for value in values]
    return ["00 " + "".join(icons[:12]), "12 " + "".join(icons[12:])]


def format_day(values, title: str | None = None) -> str:
    """Блок однієї доби: інтервали, скільки без світла і шкала по годинах."""
    spans = day_spans(values)
    lines = [title] if title else []
    if not spans:
        lines.append("✅ Відключень не заплановано")
        return "\n".join(lines)
    off = [s for s in spans if s.kind == OFF]
    maybe = [s for s in spans if s.kind == MAYBE]
    if off:
        lines.append("🔴 " + " · ".join(_interval(s) for s in off))
    if maybe:
        lines.append("🟡 можливо: " + " · ".join(_interval(s) for s in maybe))
    if off:
        lines.append(f"Без світла: {_duration(_total(off))}")
    lines.extend(_scale(values))
    return "\n".join(lines)


# ---------- Що саме змінилося в графіку доби ----------
# Зміни пишемо словами, а не знаками: «+2 год» легко прочитати як «на 2 год більше світла»

def _longer(delta: int) -> str:
    """Як змінилася тривалість відключення: «довше на 2 год», «коротше на 30 хв», «зсунуто»."""
    if delta > 0:
        return f"довше на {_duration(delta)}"
    if delta < 0:
        return f"коротше на {_duration(-delta)}"
    return "зсунуто"


def _more(delta: int) -> str:
    """Як змінився загальний час без світла: «на 1 год більше», «на 30 хв менше»."""
    return f"на {_duration(abs(delta))} {'більше' if delta > 0 else 'менше'}"


def _clusters(old: list[Span], new: list[Span]) -> list[tuple[list[Span], list[Span]]]:
    """Групи інтервалів, що перетинаються: [(старі, нові), …] за часом.

    Інтервали, що лише торкаються (16:00–18:00 і 18:00–20:00), — різні групи.
    """
    items = sorted([(s, False) for s in old] + [(s, True) for s in new],
                   key=lambda item: (item[0].start, item[0].end))
    groups: list[tuple[list[Span], list[Span]]] = []
    end = None
    for span, is_new in items:
        if end is None or span.start >= end:
            groups.append(([], []))
            end = span.end
        else:
            end = max(end, span.end)
        groups[-1][1 if is_new else 0].append(span)
    return groups


def _change_lines(old: list[Span], new: list[Span], prefix: str,
                  cancelled: str) -> list[tuple[int, str]]:
    """Рядки змін для інтервалів одного типу: [(початок, рядок), …]."""
    lines = []
    for before, after in _clusters(old, new):
        start = min(s.start for s in before + after)
        if not after:
            lines.extend((s.start, f"{cancelled}: {_interval(s)}") for s in before)
        elif not before:
            lines.extend((s.start, f"{prefix}{_interval(s)} (нове)") for s in after)
        elif before == after:
            lines.extend((s.start, prefix + _interval(s)) for s in after)
        else:
            was = " · ".join(_interval(s) for s in before)
            change = _longer(_total(after) - _total(before))
            lines.append((start, f"{prefix}{' · '.join(_interval(s) for s in after)} "
                                 f"({change}, було {was})"))
    return lines


def format_day_changes(old_values, new_values, title: str | None = None) -> str:
    """Блок зміненої доби: що додали, подовжили, скоротили, скасували, і шкала по годинах."""
    old_spans, new_spans = day_spans(old_values), day_spans(new_values)
    old_off = [s for s in old_spans if s.kind == OFF]
    new_off = [s for s in new_spans if s.kind == OFF]
    changes = (
        _change_lines(old_off, new_off, "🔴 ", "✅ Скасовано")
        + _change_lines([s for s in old_spans if s.kind == MAYBE],
                        [s for s in new_spans if s.kind == MAYBE],
                        "🟡 можливо ", "✅ Скасовано можливе")
    )
    lines = [title] if title else []
    lines.extend(line for _, line in sorted(changes, key=lambda item: item[0]))
    if not new_spans:
        lines.append("✅ Відключень не заплановано")
        return "\n".join(lines)
    if new_off:
        total = f"Без світла: {_duration(_total(new_off))}"
        delta = _total(new_off) - _total(old_off)
        lines.append(f"{total} ({_more(delta)})" if delta else total)
    lines.extend(_scale(new_values))
    return "\n".join(lines)


def _format_updated(value: str | None) -> str | None:
    if not value:
        return None
    try:
        return datetime.strptime(value.strip(), "%d.%m.%Y %H:%M").strftime("%d.%m о %H:%M")
    except ValueError:
        return value


def source_line(schedule: Schedule, with_group: bool = False) -> str:
    updated = _format_updated(schedule.updated)
    text = "дані ДТЕК" + (f", оновлено {updated}" if updated else "")
    if with_group:
        return f"🕒 Черга {schedule.group} · {text}"
    return f"🕒 {text[0].upper()}{text[1:]}"


def now_status(schedule: Schedule, now: float, tz=None) -> str | None:
    """«Зараз за графіком…»; None — графіка на сьогодні немає."""
    tz = tz or _tz()
    current = datetime.fromtimestamp(now, tz)
    today = current.date()
    if today not in schedule.days:
        return None
    items = outages(schedule, tz)
    for item in items:
        if item.start <= current < item.end:
            if item.kind == OFF:
                return f"🔴 Зараз за графіком світла немає — до {_clock(item.end, today)}"
            return f"🟡 Зараз за графіком можливе відключення — до {_clock(item.end, today)}"
    upcoming = [item for item in items if item.kind == OFF and item.start > current]
    if upcoming:
        start = upcoming[0].start
        when = (start.strftime("о %H:%M") if start.date() == today
                else start.strftime("завтра о %H:%M") if start.date() == today + timedelta(days=1)
                else start.strftime("%d.%m о %H:%M"))
        return f"🟢 Зараз за графіком світло є — відключення {when}"
    if today + timedelta(days=1) in schedule.days:
        return "🟢 Зараз за графіком світло є, до кінця завтра відключень немає"
    return "🟢 Зараз за графіком світло є, сьогодні відключень більше немає"


def _shorten(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit - 1].rstrip() + "…"


def format_view(schedule: Schedule, now: float, tz=None) -> str:
    """Розділ «Графік відключень»: зараз, сьогодні, завтра, оголошення ДТЕК."""
    tz = tz or _tz()
    today = datetime.fromtimestamp(now, tz).date()
    parts = [f"📅 Графік відключень · черга {schedule.group}"]
    status = now_status(schedule, now, tz)
    if status:
        parts.append(status)
    has_scale = False
    for day in (today, today + timedelta(days=1)):
        title = day_title(day, today)
        if day in schedule.days:
            parts.append(format_day(schedule.days[day], title))
            has_scale = has_scale or bool(day_spans(schedule.days[day]))
        elif day == today:
            parts.append(f"{title}\nГрафіка на сьогодні немає.")
        else:
            parts.append(f"{title}\nГрафік ще не опубліковано.")
    if schedule.attention:
        parts.append("ℹ️ " + _shorten(schedule.attention, ATTENTION_MAX_LENGTH))
    footer = ([LEGEND] if has_scale else []) + [source_line(schedule)]
    parts.append("\n".join(footer))
    return "\n\n".join(parts)


def format_update(changes: list[tuple[date, str]], schedule: Schedule, now: float,
                  tz=None, previous: dict | None = None) -> str:
    """Сповіщення про новий або змінений графік (changes — з diff_days).

    previous — збережений стан (з diff_days) до цієї зміни: для змінених днів із ним
    видно, що саме змінилося. Без нього змінений день показується як новий.
    """
    tz = tz or _tz()
    today = datetime.fromtimestamp(now, tz).date()

    def block(day: date, kind: str, title: str | None = None) -> str:
        old = saved_values(previous, day) if kind == CHANGED else None
        if old is None:
            return format_day(schedule.days[day], title)
        return format_day_changes(old, schedule.days[day], title)

    if len(changes) == 1:
        day, kind = changes[0]
        header = (f"📅 Опубліковано графік {_for_day(day, today)}" if kind == NEW
                  else f"🔄 Змінено графік {_for_day(day, today)}")
        parts = [header, block(day, kind)]
    else:
        parts = ["📅 Оновлено графік відключень"]
        for day, kind in changes:
            mark = "новий" if kind == NEW else "змінено"
            parts.append(block(day, kind, f"{day_title(day, today)} — {mark}"))
    has_scale = any(day_spans(schedule.days[day]) for day, _ in changes)
    footer = ([LEGEND] if has_scale else []) + [source_line(schedule, with_group=True)]
    parts.append("\n".join(footer))
    return "\n\n".join(parts)


def format_reminder(outage: Outage, now: float, group: str | None = None) -> str:
    """«⏰ Через 30 хв відключення світла за графіком · черга 6.1» + інтервал і його тривалість.

    «🔴 14:00–21:00 (7 год)»; через північ — «🔴 19:00–01:00 (6 год, закінчиться завтра)».
    """
    minutes = max(1, math.ceil((outage.start.timestamp() - now) / 60))
    day = outage.start.date()
    length = _duration(round((outage.end.timestamp() - outage.start.timestamp()) / 60))
    end = _clock(outage.end, day)
    tomorrow = " (завтра)"
    if end.endswith(tomorrow):
        end, note = end[:-len(tomorrow)], f"{length}, закінчиться завтра"
    else:
        note = length
    queue = f" · черга {group}" if group else ""
    return (f"⏰ Через {minutes} хв відключення світла за графіком{queue}\n"
            f"🔴 {outage.start.strftime('%H:%M')}–{end} ({note})")


# ---------- Що змінилося й про що нагадати ----------

def day_signatures(schedule: Schedule, today: date) -> dict[str, str]:
    """{«2026-12-07»: «no,no,yes,…»} для сьогодні й наступних днів."""
    return {day.isoformat(): ",".join(values)
            for day, values in schedule.days.items() if day >= today}


def saved_values(saved: dict | None, day: date) -> tuple | None:
    """24 значення доби з підпису в збереженому стані; None — підпису немає або він зіпсований."""
    signature = (saved or {}).get(day.isoformat())
    if not isinstance(signature, str):
        return None
    values = tuple(signature.split(","))
    return values if len(values) == 24 else None


def _not_past(key: str, today: date) -> bool:
    try:
        return date.fromisoformat(key) >= today
    except ValueError:
        return False


def diff_days(saved: dict, schedule: Schedule, today: date) -> tuple[list[tuple[date, str]], dict]:
    """Нові та змінені дні порівняно зі збереженим станом і новий стан для збереження.

    Минулі дні відкидаються, тож настання нової доби сповіщень не дає. День, що зник
    із джерела, лишається в стані: якщо його опублікують знову таким самим — не сповіщаємо.
    """
    current = day_signatures(schedule, today)
    changes = []
    for key in sorted(current):
        if key not in saved:
            changes.append((date.fromisoformat(key), NEW))
        elif saved[key] != current[key]:
            changes.append((date.fromisoformat(key), CHANGED))
    state = {key: value for key, value in {**saved, **current}.items() if _not_past(key, today)}
    return changes, state


def due_reminders(items: list[Outage], now: float, lead_minutes: int, reminded) -> list[Outage]:
    """Певні відключення, що почнуться протягом lead_minutes і про які ще не нагадували."""
    due = []
    for item in items:
        if item.kind != OFF or item.key in reminded:
            continue
        left = item.start.timestamp() - now
        if 0 < left <= lead_minutes * 60:
            due.append(item)
    return due
