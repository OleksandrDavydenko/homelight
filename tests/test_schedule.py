import unittest
from datetime import date
from unittest import mock
from zoneinfo import ZoneInfo

import requests

import outage_schedule as s

TZ = ZoneInfo("Europe/Kyiv")
DAY1 = 1796594400  # 2026-12-07 00:00 за Києвом (понеділок)
DAY2 = 1796680800  # 2026-12-08 00:00
D1, D2 = date(2026, 12, 7), date(2026, 12, 8)


def hours(*values) -> dict:
    """«no», «no», «yes», … → {"1": "no", …, "24": …}."""
    assert len(values) == 24
    return {str(i + 1): v for i, v in enumerate(values)}


# Справжній графік черги 2.1 з джерела (07.12.2026)
TODAY = hours(*["no"] * 2, *["yes"] * 8, *["no"] * 6, *["yes"] * 3, *["no"] * 5)
TOMORROW = hours("no", *["yes"] * 5, *["no"] * 5, *["yes"] * 5, *["no"] * 6, "yes", "yes")
ALL_YES = hours(*["yes"] * 24)


def payload(days=None, update="07.12.2026 22:16", **extra) -> dict:
    days = {DAY1: TODAY, DAY2: TOMORROW} if days is None else days
    data = {
        "regionId": "kyiv-region",
        "lastUpdated": "2026-12-07T21:05:52.408Z",
        "fact": {
            "data": {str(ts): {"GPV2.1": slots, "GPV1.1": ALL_YES} for ts, slots in days.items()},
            "update": update,
            "today": DAY1,
        },
        "attention": {"text": "За наказом НЕК Укренерго сьогодні 07.12 діють стабілізаційні відключення."},
        "lastUpdateStatus": {"status": "parsed", "ok": True},
    }
    data.update(extra)
    return data


def parsed(days=None, **extra) -> s.Schedule:
    return s.parse_schedule(payload(days, **extra), "2.1", TZ)


def at(day_ts, hh, mm=0) -> int:
    return day_ts + hh * 3600 + mm * 60


class ParseTest(unittest.TestCase):
    def test_real_sample(self):
        schedule = parsed()
        self.assertEqual(sorted(schedule.days), [D1, D2])
        self.assertEqual(schedule.days[D1][:3], ("no", "no", "yes"))
        self.assertEqual(schedule.updated, "07.12.2026 22:16")
        self.assertEqual(schedule.source_updated, 1796677552)
        self.assertTrue(schedule.source_ok)
        self.assertIn("стабілізаційні", schedule.attention)

    def test_bad_payloads(self):
        for data in ({}, {"fact": {}}, {"fact": {"data": []}}):
            with self.subTest(data=data), self.assertRaises(s.ScheduleError):
                s.parse_schedule(data, "2.1", TZ)

    def test_unknown_group_is_an_error(self):
        with self.assertRaisesRegex(s.ScheduleError, "черги 9.9"):
            s.parse_schedule(payload(), "9.9", TZ)

    def test_day_without_group_is_skipped(self):
        data = payload()
        del data["fact"]["data"][str(DAY2)]["GPV2.1"]
        self.assertEqual(sorted(s.parse_schedule(data, "2.1", TZ).days), [D1])

    def test_source_failure_flag(self):
        self.assertFalse(parsed(lastUpdateStatus={"ok": False}).source_ok)

    def test_empty_schedule_is_valid(self):
        self.assertEqual(parsed(days={}).days, {})


class FetchTest(unittest.TestCase):
    def session(self, status=200, json_data=None, error=None):
        response = mock.Mock(status_code=status)
        response.json.side_effect = ValueError("bad") if json_data is None else None
        response.json.return_value = json_data
        session = mock.Mock()
        session.get.side_effect = error
        session.get.return_value = response
        return session

    def test_ok(self):
        self.assertEqual(s.fetch_schedule("u", session=self.session(json_data={"a": 1})), {"a": 1})

    def test_errors(self):
        cases = [self.session(status=503), self.session(json_data=None),
                 self.session(json_data=[1]), self.session(error=requests.ConnectionError("down"))]
        for session in cases:
            with self.assertRaises(s.ScheduleError):
                s.fetch_schedule("u", session=session)


class SpansTest(unittest.TestCase):
    def test_real_day(self):
        spans = s.day_spans(parsed().days[D1])
        self.assertEqual([(sp.start, sp.end, sp.kind) for sp in spans],
                         [(0, 120, s.OFF), (600, 960, s.OFF), (1140, 1440, s.OFF)])

    def test_half_hours_and_possible(self):
        values = ["yes"] * 24
        values[10], values[11], values[20], values[21] = "second", "first", "maybe", "mfirst"
        spans = s.day_spans(values)
        self.assertEqual([(sp.start, sp.end, sp.kind) for sp in spans],
                         [(630, 690, s.OFF), (1200, 1290, s.MAYBE)])

    def test_unknown_value_counts_as_possible(self):
        values = ["yes"] * 24
        values[5] = "emergency"
        self.assertEqual(s.day_spans(values), [s.Span(300, 360, s.MAYBE)])

    def test_no_outages(self):
        self.assertEqual(s.day_spans(["yes"] * 24), [])


class OutagesTest(unittest.TestCase):
    def test_outage_across_midnight_is_one(self):
        items = s.outages(parsed(), TZ)
        evening = items[2]
        self.assertEqual((evening.start.strftime("%d %H:%M"), evening.end.strftime("%d %H:%M")),
                         ("07 19:00", "08 01:00"))
        self.assertEqual(len(items), 5)

    def test_days_with_gap_are_not_joined(self):
        third = DAY2 + 86400
        items = s.outages(parsed(days={DAY1: TODAY, third: TOMORROW}), TZ)
        self.assertEqual(items[2].end.strftime("%d %H:%M"), "08 00:00")


class FormatTest(unittest.TestCase):
    def test_view(self):
        text = s.format_view(parsed(), at(DAY1, 23, 10), TZ)
        self.assertTrue(text.startswith("📅 Графік відключень · черга 2.1\n\n"
                                        "🔴 Зараз за графіком світла немає — до 01:00 (завтра)"))
        self.assertIn("Сьогодні, пн 7 грудня\n"
                      "🔴 00:00–02:00 · 10:00–16:00 · 19:00–24:00\n"
                      "Без світла: 13 год\n"
                      "00 🟥🟥🟩🟩🟩🟩🟩🟩🟩🟩🟥🟥\n"
                      "12 🟥🟥🟥🟥🟩🟩🟩🟥🟥🟥🟥🟥", text)
        self.assertIn("Завтра, вт 8 грудня\n🔴 00:00–01:00 · 06:00–11:00 · 16:00–22:00\n"
                      "Без світла: 12 год", text)
        self.assertIn("ℹ️ За наказом НЕК Укренерго", text)
        self.assertTrue(text.endswith(s.LEGEND + "\n🕒 Дані ДТЕК, оновлено 07.12 о 22:16"))

    def test_no_internal_names(self):
        texts = [s.format_view(parsed(), at(DAY1, 9), TZ),
                 s.format_update([(D2, s.NEW)], parsed(), at(DAY1, 20), TZ),
                 s.format_reminder(s.outages(parsed(), TZ)[1], at(DAY1, 9, 30))]
        for text in texts:
            for word in ("github", "outage", "shelly", "json"):
                self.assertNotIn(word, text.lower())

    def test_now_status(self):
        schedule = parsed()
        cases = [
            (at(DAY1, 9), "🟢 Зараз за графіком світло є — відключення о 10:00"),
            (at(DAY1, 12), "🔴 Зараз за графіком світла немає — до 16:00"),
            (at(DAY1, 17), "🟢 Зараз за графіком світло є — відключення о 19:00"),
        ]
        for now, expected in cases:
            self.assertEqual(s.now_status(schedule, now, TZ), expected)
        only_today = parsed(days={DAY1: TODAY})
        self.assertEqual(s.now_status(only_today, at(DAY1, 23), TZ),
                         "🔴 Зараз за графіком світла немає — до 24:00")
        quiet = parsed(days={DAY1: ALL_YES})
        self.assertEqual(s.now_status(quiet, at(DAY1, 9), TZ),
                         "🟢 Зараз за графіком світло є, сьогодні відключень більше немає")
        self.assertEqual(s.now_status(parsed(days={DAY1: ALL_YES, DAY2: ALL_YES}), at(DAY1, 9), TZ),
                         "🟢 Зараз за графіком світло є, до кінця завтра відключень немає")
        self.assertEqual(s.now_status(parsed(), at(DAY1, 16), TZ),
                         "🟢 Зараз за графіком світло є — відключення о 19:00")
        self.assertTrue(s.now_status(parsed(), at(DAY1, 23), TZ).startswith("🔴"))
        self.assertEqual(s.now_status(parsed(days={DAY1: ALL_YES, DAY2: TOMORROW}), at(DAY1, 9), TZ),
                         "🟢 Зараз за графіком світло є — відключення завтра о 00:00")

    def test_possible_outage_now(self):
        values = ["maybe"] * 2 + ["yes"] * 22
        schedule = parsed(days={DAY1: hours(*values)})
        self.assertEqual(s.now_status(schedule, at(DAY1, 1), TZ),
                         "🟡 Зараз за графіком можливе відключення — до 02:00")
        self.assertIn("🟡 можливо: 00:00–02:00", s.format_view(schedule, at(DAY1, 1), TZ))

    def test_missing_days_and_quiet_day(self):
        text = s.format_view(parsed(days={DAY1: ALL_YES}), at(DAY1, 9), TZ)
        self.assertIn("Сьогодні, пн 7 грудня\n✅ Відключень не заплановано", text)
        self.assertIn("Завтра, вт 8 грудня\nГрафік ще не опубліковано.", text)
        self.assertNotIn(s.LEGEND, text)  # шкали немає — і легенда не потрібна

        text = s.format_view(parsed(days={DAY2: TOMORROW}), at(DAY1, 9), TZ)
        self.assertIn("Сьогодні, пн 7 грудня\nГрафіка на сьогодні немає.", text)
        self.assertNotIn("Зараз за графіком", text)

    def test_half_hour(self):
        values = ["yes"] * 24
        values[10] = "first"
        text = s.format_day(values)
        self.assertEqual(text, "🔴 10:00–10:30\nБез світла: 30 хв\n"
                               "00 🟩🟩🟩🟩🟩🟩🟩🟩🟩🟩🟧🟩\n12 🟩🟩🟩🟩🟩🟩🟩🟩🟩🟩🟩🟩")

    def test_update_texts(self):
        schedule = parsed()
        new = s.format_update([(D2, s.NEW)], schedule, at(DAY1, 20), TZ)
        self.assertTrue(new.startswith("📅 Опубліковано графік на завтра, вт 8 грудня\n\n"
                                       "🔴 00:00–01:00 · 06:00–11:00 · 16:00–22:00"))
        self.assertTrue(new.endswith("🕒 Черга 2.1 · дані ДТЕК, оновлено 07.12 о 22:16"))
        changed = s.format_update([(D1, s.CHANGED)], schedule, at(DAY1, 8), TZ)
        self.assertTrue(changed.startswith("🔄 Змінено графік на сьогодні, пн 7 грудня\n\n"))
        both = s.format_update([(D1, s.CHANGED), (D2, s.NEW)], schedule, at(DAY1, 8), TZ)
        self.assertIn("Сьогодні, пн 7 грудня — змінено\n", both)
        self.assertIn("Завтра, вт 8 грудня — новий\n", both)

    def test_reminder(self):
        evening = s.outages(parsed(), TZ)[2]
        self.assertEqual(s.format_reminder(evening, at(DAY1, 18, 30)),
                         "⏰ Через 30 хв відключення світла за графіком\n"
                         "🔴 19:00–01:00 (6 год, закінчиться завтра)")
        self.assertTrue(s.format_reminder(evening, at(DAY1, 18, 47) + 30).startswith("⏰ Через 13 хв"))
        day = s.outages(parsed(), TZ)[1]
        self.assertTrue(s.format_reminder(day, at(DAY1, 9, 30)).endswith("🔴 10:00–16:00 (6 год)"))

    def test_reminder_names_queue(self):
        day = s.outages(parsed(), TZ)[1]
        self.assertTrue(s.format_reminder(day, at(DAY1, 9, 30), "6.1").startswith(
            "⏰ Через 30 хв відключення світла за графіком · черга 6.1\n🔴 10:00–16:00"))

    def test_available_groups(self):
        data = payload()
        data["fact"]["data"][str(DAY2)]["GPV10.2"] = ALL_YES
        data["fact"]["data"][str(DAY2)]["other"] = ALL_YES
        self.assertEqual(s.available_groups(data), ["1.1", "2.1", "10.2"])
        self.assertEqual(s.available_groups({}), [])
        self.assertEqual(s.available_groups({"fact": {"data": {}}}), [])

    def test_reminder_duration(self):
        def reminder(off):
            schedule = parsed(days={DAY1: hours(*day_values(off=off))})
            return s.format_reminder(s.outages(schedule, TZ)[0], at(DAY1, 0)).split("\n")[1]
        self.assertEqual(reminder([(28, 42)]), "🔴 14:00–21:00 (7 год)")
        self.assertEqual(reminder([(28, 33)]), "🔴 14:00–16:30 (2 год 30 хв)")
        self.assertEqual(reminder([(28, 29)]), "🔴 14:00–14:30 (30 хв)")
        self.assertEqual(reminder([(38, 48)]), "🔴 19:00–24:00 (5 год)")


def day_values(off=(), maybe=()) -> tuple:
    """24 значення доби з інтервалів у півгодинах: off=[(12, 21)] — 06:00–10:30 без світла."""
    halves = ["on"] * 48
    for kind, spans in (("off", off), ("maybe", maybe)):
        for start, end in spans:
            halves[start:end] = [kind] * (end - start)
    names = {("off", "off"): "no", ("on", "on"): "yes", ("off", "on"): "first",
             ("on", "off"): "second", ("maybe", "maybe"): "maybe",
             ("maybe", "on"): "mfirst", ("on", "maybe"): "msecond"}
    return tuple(names[(halves[2 * h], halves[2 * h + 1])] for h in range(24))


class ChangesTest(unittest.TestCase):
    def test_owner_example(self):
        old = day_values(off=[(12, 21), (32, 42), (46, 48)])  # 06:00–10:30, 16:00–21:00, 23:00–24:00
        new = day_values(off=[(12, 21), (28, 42)])            # 06:00–10:30, 14:00–21:00
        self.assertEqual(s.format_day_changes(old, new, "Сьогодні, ср 9 грудня"),
                         "Сьогодні, ср 9 грудня\n"
                         "🔴 06:00–10:30\n"
                         "🔴 14:00–21:00 (довше на 2 год, було 16:00–21:00)\n"
                         "✅ Скасовано: 23:00–24:00\n"
                         "Без світла: 11 год 30 хв (на 1 год більше)\n"
                         "00 🟩🟩🟩🟩🟩🟩🟥🟥🟥🟥🟧🟩\n"
                         "12 🟩🟩🟥🟥🟥🟥🟥🟥🟥🟩🟩🟩")

    def test_new_shifted_and_shorter(self):
        text = s.format_day_changes(day_values(off=[(12, 20), (28, 36)]),
                                    day_values(off=[(16, 20), (30, 38), (40, 44)]))
        lines = text.split("\n")
        self.assertEqual(lines[:4], [
            "🔴 08:00–10:00 (коротше на 2 год, було 06:00–10:00)",
            "🔴 15:00–19:00 (зсунуто, було 14:00–18:00)",
            "🔴 20:00–22:00 (нове)",
            "Без світла: 8 год",  # загальний час не змінився — без уточнення
        ])

    def test_split_and_merge(self):
        split = s.format_day_changes(day_values(off=[(28, 42)]), day_values(off=[(28, 32), (36, 42)]))
        self.assertTrue(split.startswith(
            "🔴 14:00–16:00 · 18:00–21:00 (коротше на 2 год, було 14:00–21:00)\n"
            "Без світла: 5 год (на 2 год менше)\n"))
        merged = s.format_day_changes(day_values(off=[(28, 32), (36, 42)]), day_values(off=[(28, 42)]))
        self.assertTrue(merged.startswith(
            "🔴 14:00–21:00 (довше на 2 год, було 14:00–16:00 · 18:00–21:00)\n"))

    def test_touching_intervals_are_separate(self):
        text = s.format_day_changes(day_values(off=[(32, 36)]), day_values(off=[(36, 40)]))
        self.assertTrue(text.startswith("✅ Скасовано: 16:00–18:00\n🔴 18:00–20:00 (нове)\n"))

    def test_all_cancelled(self):
        text = s.format_day_changes(day_values(off=[(12, 20), (28, 42)]), day_values())
        self.assertEqual(text, "✅ Скасовано: 06:00–10:00\n✅ Скасовано: 14:00–21:00\n"
                               "✅ Відключень не заплановано")

    def test_maybe_changes(self):
        text = s.format_day_changes(day_values(off=[(12, 20)], maybe=[(28, 32)]),
                                    day_values(off=[(12, 20)], maybe=[(36, 40)]))
        self.assertEqual(text.split("\n")[:4], [
            "🔴 06:00–10:00",
            "✅ Скасовано можливе: 14:00–16:00",
            "🟡 можливо 18:00–20:00 (нове)",
            "Без світла: 4 год",
        ])

    def test_half_hour_shorter(self):
        text = s.format_day_changes(day_values(off=[(12, 21)]), day_values(off=[(12, 20)]))
        self.assertTrue(text.startswith("🔴 06:00–10:00 (коротше на 30 хв, було 06:00–10:30)\n"
                                        "Без світла: 4 год (на 30 хв менше)\n"))

    def test_no_signs(self):
        text = s.format_day_changes(day_values(off=[(12, 21), (32, 42)]),
                                    day_values(off=[(10, 21), (34, 40)]))
        self.assertNotIn("+", text)
        self.assertNotIn("−", text)
        self.assertNotIn("-", text)

    def test_saved_values(self):
        values = day_values(off=[(12, 21)])
        self.assertEqual(s.saved_values({"2026-12-07": ",".join(values)}, D1), values)
        self.assertIsNone(s.saved_values({}, D1))
        self.assertIsNone(s.saved_values(None, D1))
        self.assertIsNone(s.saved_values({"2026-12-07": ",".join(values[:23])}, D1))
        self.assertIsNone(s.saved_values({"2026-12-07": 5}, D1))

    def test_update_with_previous(self):
        schedule = parsed()
        _, previous = s.diff_days({}, parsed(days={DAY1: TODAY, DAY2: ALL_YES}), D1)
        changed = s.format_update([(D2, s.CHANGED)], schedule, at(DAY1, 20), TZ, previous=previous)
        self.assertTrue(changed.startswith("🔄 Змінено графік на завтра, вт 8 грудня\n\n"
                                           "🔴 00:00–01:00 (нове)\n🔴 06:00–11:00 (нове)\n"
                                           "🔴 16:00–22:00 (нове)\nБез світла: 12 год (на 12 год більше)\n"))
        both = s.format_update([(D1, s.NEW), (D2, s.CHANGED)], schedule, at(DAY1, 8), TZ,
                               previous=previous)
        self.assertIn("Сьогодні, пн 7 грудня — новий\n🔴 00:00–02:00 · 10:00–16:00 · 19:00–24:00\n", both)
        self.assertIn("Завтра, вт 8 грудня — змінено\n🔴 00:00–01:00 (нове)\n", both)

    def test_update_without_usable_previous_is_unchanged(self):
        schedule = parsed()
        plain = s.format_update([(D2, s.CHANGED)], schedule, at(DAY1, 20), TZ)
        broken = s.format_update([(D2, s.CHANGED)], schedule, at(DAY1, 20), TZ,
                                 previous={D2.isoformat(): "no,yes"})
        self.assertEqual(plain, broken)
        self.assertIn("🔴 00:00–01:00 · 06:00–11:00 · 16:00–22:00\n", plain)
        self.assertNotIn("було", plain)

    def test_new_day_never_shows_changes(self):
        schedule = parsed()
        _, previous = s.diff_days({}, parsed(days={DAY1: TODAY, DAY2: ALL_YES}), D1)
        new = s.format_update([(D2, s.NEW)], schedule, at(DAY1, 20), TZ, previous=previous)
        self.assertNotIn("(нове)", new)
        self.assertIn("🔴 00:00–01:00 · 06:00–11:00 · 16:00–22:00\n", new)


class DiffTest(unittest.TestCase):
    def test_new_changed_and_same(self):
        schedule = parsed()
        changes, state = s.diff_days({}, schedule, D1)
        self.assertEqual(changes, [(D1, s.NEW), (D2, s.NEW)])
        self.assertEqual(s.diff_days(state, schedule, D1)[0], [])

        changed = parsed(days={DAY1: TODAY, DAY2: ALL_YES})
        self.assertEqual(s.diff_days(state, changed, D1)[0], [(D2, s.CHANGED)])

    def test_new_day_does_not_notify_about_past(self):
        _, state = s.diff_days({}, parsed(), D1)
        # Настала нова доба: джерело віддає 8-ме (без змін) і 9-те
        next_day = parsed(days={DAY2: TOMORROW, DAY2 + 86400: TODAY})
        changes, state = s.diff_days(state, next_day, D2)
        self.assertEqual(changes, [(date(2026, 12, 9), s.NEW)])
        self.assertNotIn(D1.isoformat(), state)

    def test_republished_day_is_not_new(self):
        _, state = s.diff_days({}, parsed(), D1)
        changes, state = s.diff_days(state, parsed(days={DAY1: TODAY}), D1)
        self.assertEqual(changes, [])
        self.assertIn(D2.isoformat(), state)  # зниклий день пам'ятаємо
        self.assertEqual(s.diff_days(state, parsed(), D1)[0], [])


class RemindersTest(unittest.TestCase):
    def setUp(self):
        self.items = s.outages(parsed(), TZ)

    def due(self, now, reminded=()):
        return [item.start.strftime("%d %H:%M")
                for item in s.due_reminders(self.items, now, 30, set(reminded))]

    def test_window(self):
        self.assertEqual(self.due(at(DAY1, 9, 29)), [])           # за 31 хв — ще рано
        self.assertEqual(self.due(at(DAY1, 9, 30)), ["07 10:00"])  # рівно за 30 хв
        self.assertEqual(self.due(at(DAY1, 9, 48)), ["07 10:00"])  # пізніше, після перезапуску
        self.assertEqual(self.due(at(DAY1, 10)), [])               # уже почалося

    def test_once(self):
        key = self.items[1].key
        self.assertEqual(self.due(at(DAY1, 9, 31), reminded={key}), [])

    def test_continuation_after_midnight_is_not_reminded(self):
        self.assertEqual(self.due(at(DAY1, 23, 40)), [])

    def test_possible_outages_are_not_reminded(self):
        values = ["yes"] * 10 + ["maybe"] + ["yes"] * 13
        items = s.outages(parsed(days={DAY1: hours(*values)}), TZ)
        self.assertEqual(s.due_reminders(items, at(DAY1, 9, 40), 30, set()), [])


if __name__ == "__main__":
    unittest.main()
