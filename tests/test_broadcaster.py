import copy
import json
import unittest
from unittest import mock

from telegram.error import BadRequest, Forbidden, RetryAfter

import broadcaster
from light_checker import Reading, StateTracker
from tests import test_schedule
from tests.test_schedule import DAY1, DAY2, TODAY, at


NOT_TEST_MODE = mock.Mock(return_value=None)  # тестовий режим вимкнено
ALL_SUBSCRIBED = mock.Mock(side_effect=lambda ids: set(ids))  # усі адміни підписані


class FakeBot:
    def __init__(self, failures=None):
        # user_id -> список винятків, які кидати при наступних спробах
        self.failures = {uid: list(errs) for uid, errs in (failures or {}).items()}
        self.sent = []
        self.markups = []

    async def send_message(self, chat_id, text, reply_markup=None):
        errors = self.failures.get(chat_id)
        if errors:
            raise errors.pop(0)
        self.sent.append((chat_id, text))
        self.markups.append(reply_markup)


class FakeChecker:
    def __init__(self, *values):
        self.values = list(values)

    def get_reading(self):
        return Reading(has_light=self.values.pop(0), fetched_at=0)


@mock.patch.object(broadcaster, "SEND_DELAY", 0)
@mock.patch.object(broadcaster.db, "get_setting", NOT_TEST_MODE)
class NotifyTest(unittest.IsolatedAsyncioTestCase):
    async def test_blocked_user_is_unsubscribed(self):
        bot = FakeBot({2: [Forbidden("bot was blocked by the user")]})
        with mock.patch.object(broadcaster.db, "get_all_subscribed_users", return_value=[1, 2, 3]), \
                mock.patch.object(broadcaster.db, "unsubscribe_all") as unsubscribe_all:
            sent = await broadcaster.notify_subscribers(bot, "msg")
        self.assertEqual(sent, 2)
        self.assertEqual([uid for uid, _ in bot.sent], [1, 3])
        unsubscribe_all.assert_called_once_with(2)

    async def test_alerts_carry_subscriber_keyboard(self):
        bot = FakeBot()
        with mock.patch.object(broadcaster.db, "get_all_subscribed_users", return_value=[1]):
            await broadcaster.notify_subscribers(bot, "msg")
        markup = bot.markups[0]
        self.assertEqual(markup.keyboard[0][0].text, "🔕 Відписатись")
        self.assertTrue(markup.is_persistent)

    async def test_retry_after_is_retried_once(self):
        bot = FakeBot({1: [RetryAfter(0)]})
        with mock.patch.object(broadcaster.db, "get_all_subscribed_users", return_value=[1]):
            sent = await broadcaster.notify_subscribers(bot, "msg")
        self.assertEqual(sent, 1)

    async def test_special_users_get_detailed_text(self):
        bot = FakeBot()
        with mock.patch.object(broadcaster.db, "get_all_subscribed_users", return_value=[1, 2, 3]):
            sent = await broadcaster.notify_subscribers(bot, "simple", "detailed", special_ids=[2, 99])
        self.assertEqual(sent, 3)
        self.assertEqual(bot.sent, [(1, "simple"), (2, "detailed"), (3, "simple")])

    async def test_without_detailed_text_everyone_gets_the_same(self):
        bot = FakeBot()
        with mock.patch.object(broadcaster.db, "get_all_subscribed_users", return_value=[1, 2]):
            await broadcaster.notify_subscribers(bot, "msg", special_ids=[2])
        self.assertEqual(bot.sent, [(1, "msg"), (2, "msg")])

    async def test_other_errors_do_not_stop_broadcast(self):
        bot = FakeBot({1: [BadRequest("Chat not found")]})
        with mock.patch.object(broadcaster.db, "get_all_subscribed_users", return_value=[1, 2]), \
                mock.patch.object(broadcaster.db, "update_subscription") as update:
            sent = await broadcaster.notify_subscribers(bot, "msg")
        self.assertEqual(sent, 1)
        update.assert_not_called()


@mock.patch.object(broadcaster, "SEND_DELAY", 0)
@mock.patch.object(broadcaster.db, "get_setting", NOT_TEST_MODE)
class RunCheckTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        patches = [
            mock.patch.object(broadcaster.db, "get_all_subscribed_users", return_value=[42]),
            mock.patch.object(broadcaster.db, "save_light_state"),
        ]
        self.users, self.save = [p.start() for p in patches]
        for p in patches:
            self.addCleanup(p.stop)

    async def test_initial_state_is_saved_silently(self):
        bot, tracker = FakeBot(), StateTracker()
        delay = await broadcaster.run_check(bot, FakeChecker(True), tracker)
        self.assertEqual(delay, broadcaster.POLL_INTERVAL)
        self.save.assert_called_once()
        self.assertEqual(bot.sent, [])

    async def test_outage_alert_after_confirmation(self):
        bot, tracker = FakeBot(), StateTracker(True, 1000)
        checker = FakeChecker(False, False)

        delay = await broadcaster.run_check(bot, checker, tracker)
        self.assertEqual(delay, broadcaster.CONFIRM_INTERVAL)
        self.assertEqual(bot.sent, [])
        self.save.assert_not_called()

        delay = await broadcaster.run_check(bot, checker, tracker)
        self.assertEqual(delay, broadcaster.POLL_INTERVAL)
        self.assertEqual(bot.sent, [(42, "🔴 СВІТЛО ПРОПАЛО!")])
        self.assertIs(self.save.call_args.args[0]["has_light"], False)

    async def test_unknown_readings_change_nothing(self):
        bot, tracker = FakeBot(), StateTracker(True, 1000)
        for _ in range(3):
            await broadcaster.run_check(bot, FakeChecker(None), tracker)
        self.assertEqual(bot.sent, [])
        self.save.assert_not_called()
        self.assertTrue(tracker.has_light)

    async def test_internet_alert_detailed_only_for_special_users(self):
        self.users.return_value = [42, ADMIN]
        bot = FakeBot()
        # Офлайн-відключення: пристрій не перезавантажувався — пропадав інтернет
        tracker = StateTracker(False, 1000, offline=True, light_since=0)
        back = Reading(has_light=True, fetched_at=0, online=True, boot_time=-5000)
        checker = PlugChecker(back, back)
        internet = broadcaster.InternetWatch([ADMIN])
        with mock.patch.object(broadcaster.config, "ADMIN_CHAT_ID", ADMIN), \
                mock.patch.object(broadcaster.db, "filter_subscribed", ALL_SUBSCRIBED):
            await broadcaster.run_check(bot, checker, tracker, internet_watch=internet)
            await broadcaster.run_check(bot, checker, tracker, internet_watch=internet)
        texts = dict(bot.sent)
        self.assertNotIn("інтернет", texts[42])
        self.assertTrue(texts[42].startswith("ℹ️ Світло не зникало."))
        self.assertIn("у будинку пропадав інтернет", texts[ADMIN])

    async def test_provider_block_gives_correction_instead_of_restored(self):
        # Світла не вимикали: провайдер заблокував інтернет, а роутер з інтернету відповідав
        bot, tracker = FakeBot(), StateTracker(True, 1000)
        gone = Reading(has_light=False, fetched_at=0, online=False, internet=True)
        back = Reading(has_light=True, fetched_at=0, online=True, voltage=230, boot_time=500)
        checker = PlugChecker(gone, gone, back, back)
        with mock.patch.object(broadcaster.db, "filter_subscribed", ALL_SUBSCRIBED):
            for _ in range(4):
                await broadcaster.run_check(bot, checker, tracker)
        texts = [text for _, text in bot.sent]
        self.assertEqual(texts[0], "🔴 СВІТЛО ПРОПАЛО!")
        self.assertEqual(len(texts), 2)
        self.assertTrue(texts[1].startswith("ℹ️ Світло не зникало."))
        self.assertEqual((tracker.has_light, tracker.since), (True, 1000))

    async def test_alert_is_sent_even_if_saving_fails(self):
        self.save.side_effect = RuntimeError("db down")
        bot, tracker = FakeBot(), StateTracker(False, 1000)
        checker = FakeChecker(True, True)
        await broadcaster.run_check(bot, checker, tracker)
        await broadcaster.run_check(bot, checker, tracker)
        self.assertEqual(len(bot.sent), 1)
        self.assertTrue(bot.sent[0][1].startswith("🟢 СВІТЛО ПОВЕРНУЛОСЬ!"))


ADMIN = 777
NO_INTERNET = Reading(has_light=None, fetched_at=0, online=False, internet=False,
                      error="Немає інтернету в будинку")
SHELLY_ERROR = Reading(has_light=None, fetched_at=0, error="Shelly API помилка: wrong_auth_key")
LIGHT = Reading(has_light=True, fetched_at=0, online=True)


class AdminWatchTest(unittest.IsolatedAsyncioTestCase):
    async def feed(self, watch, bot, readings, start=1000, step=90):
        for i, reading in enumerate(readings):
            await watch.observe(bot, reading, start + i * step)

    async def test_short_gap_is_not_reported(self):
        bot, watch = FakeBot(), broadcaster.AdminWatch(ADMIN)
        await self.feed(watch, bot, [SHELLY_ERROR, SHELLY_ERROR, LIGHT])  # 180 с без даних — ще не час
        self.assertEqual(bot.sent, [])

    async def test_long_shelly_outage_is_reported_once_and_recovery_too(self):
        bot, watch = FakeBot(), broadcaster.AdminWatch(ADMIN)
        await self.feed(watch, bot, [SHELLY_ERROR] * 6 + [LIGHT])
        self.assertEqual([chat for chat, _ in bot.sent], [ADMIN, ADMIN])
        self.assertTrue(bot.sent[0][1].startswith("🟠 Немає даних від датчика світла\n"))
        self.assertIn("Подробиці — у логах бота", bot.sent[0][1])
        self.assertNotIn("wrong_auth_key", bot.sent[0][1])  # технічні подробиці лише в логах
        self.assertEqual(bot.sent[1][1], "🟢 Дані від датчика світла знову надходять\n"
                                         "Їх не було 9 хв 0 сек.")
        self.assertFalse(any("Shelly" in text for _, text in bot.sent))

    async def test_internet_outage_is_left_to_internet_watch(self):
        bot, watch = FakeBot(), broadcaster.AdminWatch(ADMIN)
        await self.feed(watch, bot, [NO_INTERNET] * 6)
        self.assertEqual(bot.sent, [])

    async def test_disabled_without_admin_chat_id(self):
        bot, watch = FakeBot(), broadcaster.AdminWatch(None)
        await self.feed(watch, bot, [SHELLY_ERROR] * 6 + [LIGHT])
        self.assertEqual(bot.sent, [])


@mock.patch.object(broadcaster.db, "get_setting", NOT_TEST_MODE)
@mock.patch.object(broadcaster.db, "filter_subscribed", ALL_SUBSCRIBED)
class InternetWatchTest(unittest.IsolatedAsyncioTestCase):
    async def feed(self, watch, bot, states, shelly_online=False, start=1000, step=60):
        for i, internet in enumerate(states):
            await watch.observe(bot, internet, shelly_online, start + i * step)

    async def test_short_outage_is_not_reported(self):
        bot, watch = FakeBot(), broadcaster.InternetWatch([ADMIN])
        await self.feed(watch, bot, [False, False, False, True])  # 120 с — ще не час
        self.assertEqual(bot.sent, [])
        self.assertFalse(watch.pending)

    async def test_long_outage_is_reported_once_and_recovery_too(self):
        bot, watch = FakeBot(), broadcaster.InternetWatch([ADMIN])
        await self.feed(watch, bot, [False] * 3)
        self.assertTrue(watch.pending)
        await self.feed(watch, bot, [False] * 3 + [True], start=1180)
        self.assertEqual([chat for chat, _ in bot.sent], [ADMIN, ADMIN])
        self.assertTrue(bot.sent[0][1].startswith("🔴 Вдома немає інтернету\n"))
        self.assertIn("бот не бачить світла й нічого не надсилає підписникам", bot.sent[0][1])
        self.assertNotIn("датчик світла на зв'язку", bot.sent[0][1])
        self.assertEqual(bot.sent[1][1], "🟢 Інтернет удома відновився\nЙого не було 6 хв 0 сек.")

    async def test_note_when_shelly_is_online(self):
        bot, watch = FakeBot(), broadcaster.InternetWatch([ADMIN])
        await self.feed(watch, bot, [False] * 5, shelly_online=True)
        self.assertEqual(len(bot.sent), 1)
        self.assertIn("датчик світла на зв'язку", bot.sent[0][1])
        self.assertNotIn("Shelly", bot.sent[0][1])

    async def test_two_recipients_get_both_messages(self):
        bot, watch = FakeBot(), broadcaster.InternetWatch([ADMIN, 888])
        await self.feed(watch, bot, [False] * 4 + [True])
        self.assertEqual([chat for chat, _ in bot.sent], [ADMIN, 888, ADMIN, 888])

    async def test_failure_for_one_recipient_does_not_stop_others(self):
        bot = FakeBot({ADMIN: [RuntimeError("boom")]})
        watch = broadcaster.InternetWatch([ADMIN, 888])
        await self.feed(watch, bot, [False] * 4)
        self.assertEqual([chat for chat, _ in bot.sent], [888])

    async def test_only_subscribed_admins_get_messages_owner_too(self):
        bot = FakeBot()
        watch = broadcaster.InternetWatch([ADMIN, 888, 999])
        with mock.patch.object(broadcaster.db, "filter_subscribed", return_value={888}) as subscribed:
            await self.feed(watch, bot, [False] * 4 + [True])
        self.assertEqual([chat for chat, _ in bot.sent], [888, 888])  # «🔴», потім «🟢»
        subscribed.assert_called_with([ADMIN, 888, 999])

    async def test_everyone_gets_messages_if_subscription_check_fails(self):
        bot = FakeBot()
        watch = broadcaster.InternetWatch([ADMIN, 888])
        with mock.patch.object(broadcaster.db, "filter_subscribed", side_effect=RuntimeError("db down")):
            await self.feed(watch, bot, [False] * 4)
        self.assertEqual([chat for chat, _ in bot.sent], [ADMIN, 888])

    async def test_test_mode_only_owner(self):
        bot = FakeBot()
        watch = broadcaster.InternetWatch([ADMIN, 888])
        with mock.patch.object(broadcaster.db, "get_setting", return_value="1"), \
                mock.patch.object(broadcaster.config, "ADMIN_CHAT_ID", ADMIN):
            await self.feed(watch, bot, [False] * 4)
        self.assertEqual([chat for chat, _ in bot.sent], [ADMIN])
        self.assertTrue(bot.sent[0][1].startswith(broadcaster.SPECIAL_TEST_MODE_PREFIX))

    async def test_unknown_is_ignored(self):
        bot, watch = FakeBot(), broadcaster.InternetWatch([ADMIN])
        await self.feed(watch, bot, [None] * 6)
        self.assertEqual(bot.sent, [])
        self.assertFalse(watch.pending)

    async def test_disabled_without_admin_chat_id(self):
        bot, watch = FakeBot(), broadcaster.InternetWatch(None)
        await self.feed(watch, bot, [False] * 6 + [True])
        self.assertEqual(bot.sent, [])
        self.assertFalse(watch.pending)


class RouterChecker:
    """Shelly-читання й перевірка роутера із заданими результатами."""

    def __init__(self, reading, router_online, trusted=True):
        self.reading, self.router_online, self.router_trusted = reading, router_online, trusted
        self.router_host = "home.example"
        self.router_calls = 0

    def check_router(self, max_age=0):
        self.router_calls += 1
        return ("refused" if self.router_online else "silent"), self.router_online

    def get_reading(self):
        return self.reading


@mock.patch.object(broadcaster, "SEND_DELAY", 0)
@mock.patch.object(broadcaster.db, "get_setting", NOT_TEST_MODE)
@mock.patch.object(broadcaster.db, "filter_subscribed", ALL_SUBSCRIBED)
class RunCheckInternetTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        patches = [
            mock.patch.object(broadcaster.db, "get_all_subscribed_users", return_value=[1, 2]),
            mock.patch.object(broadcaster.db, "save_light_state"),
        ]
        self.users, self.save = [p.start() for p in patches]
        for p in patches:
            self.addCleanup(p.stop)

    async def run_checks(self, checker, times, alert_after=0, tracker=None):
        bot, tracker = FakeBot(), tracker or StateTracker(True, 0)
        admin = broadcaster.AdminWatch(ADMIN, alert_after=alert_after)
        internet = broadcaster.InternetWatch([ADMIN], alert_after=alert_after)
        delays = [await broadcaster.run_check(bot, checker, tracker, admin, internet)
                  for _ in range(times)]
        return bot, tracker, delays

    async def test_no_internet_only_admin_gets_one_message(self):
        bot, tracker, _ = await self.run_checks(RouterChecker(NO_INTERNET, False), 5)
        self.assertEqual([chat for chat, _ in bot.sent], [ADMIN])  # лише адміну, один раз
        self.assertIn("🔴 Вдома немає інтернету", bot.sent[0][1])
        self.save.assert_not_called()
        self.assertTrue(tracker.has_light)  # стан світла не змінився

    async def test_router_is_checked_every_time_even_when_shelly_online(self):
        checker = RouterChecker(LIGHT, True)
        bot, _, _ = await self.run_checks(checker, 3)
        self.assertEqual(checker.router_calls, 3)
        self.assertEqual(bot.sent, [])

    async def test_router_silent_while_shelly_online_is_reported_with_note(self):
        bot, _, _ = await self.run_checks(RouterChecker(LIGHT, False), 2)
        self.assertEqual(len(bot.sent), 1)
        self.assertIn("датчик світла на зв'язку", bot.sent[0][1])

    async def test_router_that_never_answered_is_not_reported(self):
        bot, _, _ = await self.run_checks(RouterChecker(LIGHT, False, trusted=False), 3)
        self.assertEqual(bot.sent, [])

    async def test_faster_checks_while_internet_outage_is_pending(self):
        _, _, delays = await self.run_checks(RouterChecker(NO_INTERNET, False), 1, alert_after=180)
        self.assertEqual(delays, [broadcaster.CONFIRM_INTERVAL])


@mock.patch.object(broadcaster, "SEND_DELAY", 0)
class TestModeTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        patches = [
            mock.patch.object(broadcaster.db, "get_setting", return_value="1"),
            mock.patch.object(broadcaster.db, "get_all_subscribed_users", return_value=[1, 2, 3]),
        ]
        self.setting, self.users = [p.start() for p in patches]
        for p in patches:
            self.addCleanup(p.stop)

    async def test_only_admin_gets_alerts(self):
        bot = FakeBot()
        with mock.patch.object(broadcaster.config, "ADMIN_CHAT_ID", ADMIN):
            sent = await broadcaster.notify_subscribers(bot, "🔴 СВІТЛО ПРОПАЛО!")
        self.assertEqual(sent, 1)
        self.assertEqual(bot.sent, [(ADMIN, broadcaster.TEST_MODE_PREFIX + "🔴 СВІТЛО ПРОПАЛО!")])
        self.users.assert_not_called()
        self.setting.assert_called_once_with("test_mode")

    async def test_owner_gets_detailed_text_in_test_mode(self):
        bot = FakeBot()
        with mock.patch.object(broadcaster.config, "ADMIN_CHAT_ID", ADMIN):
            await broadcaster.notify_subscribers(bot, "simple", "detailed", special_ids=[ADMIN])
        self.assertEqual(bot.sent, [(ADMIN, broadcaster.TEST_MODE_PREFIX + "detailed")])

    async def test_nobody_gets_alerts_without_admin(self):
        bot = FakeBot()
        with mock.patch.object(broadcaster.config, "ADMIN_CHAT_ID", None):
            sent = await broadcaster.notify_subscribers(bot, "msg")
        self.assertEqual((sent, bot.sent), (0, []))

    async def test_off_means_everybody(self):
        self.setting.return_value = "0"
        bot = FakeBot()
        with mock.patch.object(broadcaster.config, "ADMIN_CHAT_ID", ADMIN):
            sent = await broadcaster.notify_subscribers(bot, "msg")
        self.assertEqual(sent, 3)
        self.assertEqual([chat for chat, _ in bot.sent], [1, 2, 3])

    def test_set_test_mode(self):
        with mock.patch.object(broadcaster.db, "set_setting") as set_setting:
            broadcaster.set_test_mode(True)
            broadcaster.set_test_mode(False)
        self.assertEqual(set_setting.call_args_list,
                         [mock.call("test_mode", "1"), mock.call("test_mode", "0")])



@mock.patch.object(broadcaster.config, "ADMIN_CHAT_ID", ADMIN)
class NotifySpecialTest(unittest.IsolatedAsyncioTestCase):
    async def test_only_subscribed_get_it(self):
        bot = FakeBot()
        with mock.patch.object(broadcaster.db, "get_setting", NOT_TEST_MODE), \
                mock.patch.object(broadcaster.db, "filter_subscribed", return_value={888}):
            sent = await broadcaster.notify_special(bot, [ADMIN, 888, 888], "text")
        self.assertEqual((sent, bot.sent), (1, [(888, "text")]))

    async def test_everyone_if_subscription_check_fails(self):
        bot = FakeBot()
        with mock.patch.object(broadcaster.db, "get_setting", NOT_TEST_MODE), \
                mock.patch.object(broadcaster.db, "filter_subscribed", side_effect=RuntimeError("db down")):
            await broadcaster.notify_special(bot, [ADMIN, 888], "text")
        self.assertEqual([chat for chat, _ in bot.sent], [ADMIN, 888])

    async def test_test_mode_only_owner_with_mark(self):
        bot = FakeBot()
        with mock.patch.object(broadcaster.db, "get_setting", return_value="1"), \
                mock.patch.object(broadcaster.db, "filter_subscribed") as subscribed:
            sent = await broadcaster.notify_special(bot, [ADMIN, 888], "text")
        self.assertEqual(sent, 1)
        self.assertEqual(bot.sent, [(ADMIN, broadcaster.SPECIAL_TEST_MODE_PREFIX + "text")])
        subscribed.assert_not_called()

    async def test_test_mode_without_owner_sends_nothing(self):
        bot = FakeBot()
        with mock.patch.object(broadcaster.db, "get_setting", return_value="1"), \
                mock.patch.object(broadcaster.config, "ADMIN_CHAT_ID", None):
            self.assertEqual(await broadcaster.notify_special(bot, [888], "text"), 0)
        self.assertEqual(bot.sent, [])

    async def test_test_mode_check_failure_means_normal_mode(self):
        bot = FakeBot()
        with mock.patch.object(broadcaster.db, "get_setting", side_effect=RuntimeError("db down")), \
                mock.patch.object(broadcaster.db, "filter_subscribed", ALL_SUBSCRIBED):
            await broadcaster.notify_special(bot, [ADMIN, 888], "text")
        self.assertEqual([chat for chat, _ in bot.sent], [ADMIN, 888])

    def test_special_recipients(self):
        self.assertEqual(broadcaster.special_recipients(broadcaster.InternetWatch([ADMIN, 888])),
                         [ADMIN, 888])
        self.assertEqual(broadcaster.special_recipients(None), [ADMIN])
        with mock.patch.object(broadcaster.config, "ADMIN_CHAT_ID", None):
            self.assertEqual(broadcaster.special_recipients(None), [])


T0 = 1_700_000_000


def plug_on(boot, output=False):
    return Reading(has_light=True, fetched_at=0, voltage=229.0, online=True, boot_time=boot,
                   output=output)


@mock.patch.object(broadcaster.db, "get_setting", NOT_TEST_MODE)
@mock.patch.object(broadcaster.config, "ADMIN_CHAT_ID", ADMIN)
class ReserveWatchTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        patches = [mock.patch.object(broadcaster.db, "set_setting"),
                   mock.patch.object(broadcaster.db, "filter_subscribed", return_value={ADMIN, 888})]
        self.set_setting, self.subscribed = [p.start() for p in patches]
        for p in patches:
            self.addCleanup(p.stop)

    async def test_subscribed_special_users_get_reserve_messages_and_state_is_saved(self):
        bot, watch = FakeBot(), broadcaster.ReserveWatch([ADMIN, 888, 999])
        city = StateTracker(False, T0)
        await watch.observe(bot, plug_on(T0 + 600), city, True, T0 + 800)
        self.assertEqual([chat for chat, _ in bot.sent], [ADMIN, 888])  # 999 не підписаний
        self.assertTrue(bot.sent[0][1].startswith("🔋 Вдома увімкнено резерв"))
        key, value = self.set_setting.call_args.args
        self.assertEqual(key, broadcaster.RESERVE_STATE_KEY)
        self.assertTrue(broadcaster.json.loads(value)["on"])

    async def test_boiler_warning_only_for_owner(self):
        bot, watch = FakeBot(), broadcaster.ReserveWatch([ADMIN, 888])
        city = StateTracker(False, T0)
        await watch.observe(bot, plug_on(T0 + 600), city, True, T0 + 800)
        bot.sent.clear()
        await watch.observe(bot, plug_on(T0 + 600, output=True), city, True, T0 + 900)
        self.assertEqual([chat for chat, _ in bot.sent], [ADMIN])
        self.assertIn("Бойлер увімкнувся", bot.sent[0][1])

    async def test_start_with_boiler_on_warns_only_owner(self):
        bot, watch = FakeBot(), broadcaster.ReserveWatch([ADMIN, 888])
        await watch.observe(bot, plug_on(T0 + 600, output=True), StateTracker(False, T0), True,
                            T0 + 800)
        self.assertEqual([chat for chat, _ in bot.sent], [ADMIN, 888, ADMIN])
        self.assertTrue(all(text.startswith("🔋 Вдома увімкнено резерв") for _, text in bot.sent[:2]))
        self.assertNotIn("Бойлер", bot.sent[1][1])
        self.assertIn("Бойлер увімкнувся", bot.sent[2][1])

    async def test_test_mode_only_owner(self):
        bot, watch = FakeBot(), broadcaster.ReserveWatch([ADMIN, 888])
        with mock.patch.object(broadcaster.db, "get_setting", return_value="1"):
            await watch.observe(bot, plug_on(T0 + 600), StateTracker(False, T0), True, T0 + 800)
        self.assertEqual([chat for chat, _ in bot.sent], [ADMIN])
        self.assertTrue(bot.sent[0][1].startswith(broadcaster.SPECIAL_TEST_MODE_PREFIX))

    async def test_state_saved_only_when_changed(self):
        bot = FakeBot()
        watch = broadcaster.ReserveWatch([ADMIN])
        city = StateTracker(True, T0)
        for now in (T0 + 100, T0 + 200):
            await watch.observe(bot, plug_on(T0 - 3600), city, True, now)
        self.set_setting.assert_not_called()
        self.assertEqual(bot.sent, [])

    async def test_saving_failure_does_not_stop_message(self):
        self.set_setting.side_effect = RuntimeError("db down")
        bot, watch = FakeBot(), broadcaster.ReserveWatch([ADMIN])
        await watch.observe(bot, plug_on(T0 + 600), StateTracker(False, T0), True, T0 + 800)
        self.assertEqual(len(bot.sent), 1)

    async def test_disabled_without_recipients(self):
        bot, watch = FakeBot(), broadcaster.ReserveWatch([])
        await watch.observe(bot, plug_on(T0 + 600), StateTracker(False, T0), True, T0 + 800)
        self.assertEqual(bot.sent, [])
        self.assertFalse(watch.tracker.on)

    def test_load_state(self):
        for raw, expected in ((None, None), ("", None), ("not json", None), ("[1]", None),
                              ('{"on": true}', {"on": True})):
            with mock.patch.object(broadcaster.db, "get_setting", return_value=raw):
                self.assertEqual(broadcaster.load_reserve_state(), expected, raw)


class PlugChecker:
    def __init__(self, *readings):
        self.readings = list(readings)

    def get_reading(self):
        return self.readings.pop(0)


@mock.patch.object(broadcaster, "SEND_DELAY", 0)
@mock.patch.object(broadcaster.db, "get_setting", NOT_TEST_MODE)
@mock.patch.object(broadcaster.db, "filter_subscribed", ALL_SUBSCRIBED)
class RunCheckReserveTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        patches = [
            mock.patch.object(broadcaster.db, "get_all_subscribed_users", return_value=[42]),
            mock.patch.object(broadcaster.db, "save_light_state"),
            mock.patch.object(broadcaster.db, "set_setting"),
            mock.patch.object(broadcaster.config, "ADMIN_CHAT_ID", ADMIN),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    async def test_reserve_uses_city_state_after_observe(self):
        # Місто зникло (модуль офлайн, роутер відповідає), а розетка вже на резерві
        city_off = Reading(has_light=False, fetched_at=0, online=False, internet=True,
                           plug=plug_on(T0 + 200))
        checker = PlugChecker(city_off, city_off)
        bot, tracker = FakeBot(), StateTracker(True, T0 - 3600)
        watch = broadcaster.ReserveWatch([ADMIN])
        with mock.patch.object(broadcaster.time, "time", side_effect=[T0 + 300, T0 + 400]):
            await broadcaster.run_check(bot, checker, tracker, reserve_watch=watch)
            self.assertEqual(bot.sent, [])  # відключення ще не підтверджене
            await broadcaster.run_check(bot, checker, tracker, reserve_watch=watch)
        self.assertEqual([chat for chat, _ in bot.sent], [42, ADMIN])
        self.assertEqual(bot.sent[0][1], "🔴 СВІТЛО ПРОПАЛО!")
        self.assertTrue(bot.sent[1][1].startswith("🔋 Вдома увімкнено резерв"))

    async def test_city_return_is_not_reserve(self):
        # Місто повернулося: модуль на зв'язку, бот ще підтверджує — резерву немає
        city_back = Reading(has_light=True, fetched_at=0, online=True, voltage=230,
                            plug=plug_on(T0 - 400))
        bot, tracker = FakeBot(), StateTracker(False, T0 - 3600)
        watch = broadcaster.ReserveWatch([ADMIN])
        with mock.patch.object(broadcaster.time, "time", side_effect=[T0, T0 + 20]):
            await broadcaster.run_check(bot, PlugChecker(city_back, city_back), tracker,
                                        reserve_watch=watch)
            await broadcaster.run_check(bot, PlugChecker(city_back), tracker, reserve_watch=watch)
        self.assertFalse(watch.tracker.on)
        self.assertEqual([chat for chat, _ in bot.sent], [42])  # лише «світло повернулось»

    async def test_reserve_errors_do_not_break_check(self):
        watch = mock.Mock()
        watch.observe = mock.AsyncMock(side_effect=RuntimeError("boom"))
        reading = Reading(has_light=True, fetched_at=0, online=True, plug=plug_on(T0))
        delay = await broadcaster.run_check(FakeBot(), PlugChecker(reading), StateTracker(True, T0),
                                            reserve_watch=watch)
        self.assertEqual(delay, broadcaster.POLL_INTERVAL)
        self.assertIs(watch.observe.call_args.args[1], reading.plug)



class ScheduleWatchTest(unittest.IsolatedAsyncioTestCase):
    """Графік відключень: зміни, нагадування, здоров'я джерела. БД — словник у пам'яті."""

    def setUp(self):
        self.settings = {}
        # (telegram_id, обрана черга); None — черга будинку
        self.subscribers = {broadcaster.db.SCHEDULE_REMIND: [(10, None), (11, None)],
                            broadcaster.db.SCHEDULE_UPDATES: [(20, None)]}
        self.owner_settings = (False, False, None)
        self.data = test_schedule.payload()
        self.fetch_error = None
        patches = [
            mock.patch.object(broadcaster, "SEND_DELAY", 0),
            mock.patch.object(broadcaster.db, "get_setting", side_effect=self.settings.get),
            mock.patch.object(broadcaster.db, "set_setting", side_effect=self.settings.__setitem__),
            mock.patch.object(broadcaster.db, "get_schedule_subscribers",
                              side_effect=lambda kind: self.subscribers[kind]),
            mock.patch.object(broadcaster.db, "get_schedule_settings",
                              side_effect=lambda uid: self.owner_settings),
            mock.patch.object(broadcaster.config, "ADMIN_CHAT_ID", 777),
            mock.patch.object(broadcaster, "light_tz", return_value=test_schedule.TZ),
            mock.patch.object(broadcaster.outage_schedule, "_tz", return_value=test_schedule.TZ),
        ]
        for patcher in patches:
            patcher.start()
            self.addCleanup(patcher.stop)
        self.bot = FakeBot()

    def fetch(self, url):
        if self.fetch_error:
            raise self.fetch_error
        return self.data

    def watch(self):
        return broadcaster.ScheduleWatch("https://example/schedule.json", "2.1", 30, fetch=self.fetch)

    def sent_to(self, *ids):
        return [text for chat_id, text in self.bot.sent if chat_id in ids]

    async def test_first_run_is_silent_then_changes_are_sent(self):
        watch = self.watch()
        await watch.tick(self.bot, at(DAY1, 8))
        self.assertEqual(self.bot.sent, [])
        self.assertIn(broadcaster.SCHEDULE_STATE_KEY, self.settings)

        self.data = test_schedule.payload(days={DAY1: TODAY, DAY2: test_schedule.ALL_YES})
        await watch.tick(self.bot, at(DAY1, 8, 1))  # графік ще не перезапитано
        self.assertEqual(self.bot.sent, [])
        await watch.tick(self.bot, at(DAY1, 8, 5))
        self.assertEqual([chat_id for chat_id, _ in self.bot.sent], [20])
        self.assertTrue(self.bot.sent[0][1].startswith("🔄 Змінено графік на завтра, вт 8 грудня"))
        # Видно, що саме змінилося порівняно з попереднім графіком
        self.assertIn("✅ Скасовано: 06:00–11:00", self.bot.sent[0][1])

        # Перезапуск бота: про ту саму зміну не повідомляє вдруге
        self.bot = FakeBot()
        await self.watch().tick(self.bot, at(DAY1, 8, 10))
        self.assertEqual(self.bot.sent, [])

    async def test_tomorrow_published(self):
        self.data = test_schedule.payload(days={DAY1: TODAY})
        watch = self.watch()
        await watch.tick(self.bot, at(DAY1, 8))
        self.data = test_schedule.payload()
        await watch.tick(self.bot, at(DAY1, 20))
        self.assertEqual(len(self.sent_to(20)), 1)
        self.assertTrue(self.sent_to(20)[0].startswith("📅 Опубліковано графік на завтра"))
        self.assertEqual(self.sent_to(10, 11), [])

    async def test_reminder_once_and_not_after_restart(self):
        watch = self.watch()
        await watch.tick(self.bot, at(DAY1, 9, 30))
        reminders = self.sent_to(10, 11)
        self.assertEqual(len(reminders), 2)
        self.assertEqual(reminders[0], "⏰ Через 30 хв відключення світла за графіком · черга 2.1\n"
                                       "🔴 10:00–16:00 (6 год)")
        self.assertEqual(self.sent_to(20), [])

        await watch.tick(self.bot, at(DAY1, 9, 31))
        await self.watch().tick(self.bot, at(DAY1, 9, 35))  # перезапуск
        self.assertEqual(len(self.sent_to(10, 11)), 2)

    async def test_test_mode_sends_only_to_owner(self):
        self.settings[broadcaster.TEST_MODE_KEY] = "1"
        await self.watch().tick(self.bot, at(DAY1, 9, 30))
        self.assertEqual([chat_id for chat_id, _ in self.bot.sent], [777])
        self.assertTrue(self.bot.sent[0][1].startswith(broadcaster.TEST_MODE_PREFIX + "⏰"))

    async def test_test_mode_skips_other_queues_than_owners(self):
        self.settings[broadcaster.TEST_MODE_KEY] = "1"
        self.owner_settings = (True, True, "1.1")  # у черзі 1.1 відключень немає
        await self.watch().tick(self.bot, at(DAY1, 9, 30))
        self.assertEqual(self.bot.sent, [])

    def set_group(self, group, day_ts, values):
        self.data = copy.deepcopy(self.data)
        self.data["fact"]["data"][str(day_ts)][f"GPV{group}"] = values

    async def test_changes_go_only_to_subscribers_of_that_queue(self):
        self.subscribers[broadcaster.db.SCHEDULE_UPDATES] = [(20, None), (21, "1.1"), (22, "2.1")]
        watch = self.watch()
        await watch.tick(self.bot, at(DAY1, 8))
        self.assertEqual(self.bot.sent, [])

        self.set_group("1.1", DAY2, test_schedule.TOMORROW)  # змінилася лише черга 1.1
        await watch.tick(self.bot, at(DAY1, 8, 5))
        self.assertEqual([chat_id for chat_id, _ in self.bot.sent], [21])
        self.assertIn("🕒 Черга 1.1", self.bot.sent[0][1])

        self.bot = FakeBot()
        self.set_group("2.1", DAY2, test_schedule.ALL_YES)  # черга будинку: обрана й типова
        await watch.tick(self.bot, at(DAY1, 8, 10))
        self.assertEqual(sorted(chat_id for chat_id, _ in self.bot.sent), [20, 22])
        self.assertIn("🕒 Черга 2.1", self.bot.sent[0][1])

    async def test_queue_seen_for_the_first_time_is_remembered_silently(self):
        self.subscribers[broadcaster.db.SCHEDULE_UPDATES] = [(23, "3.1")]
        watch = self.watch()
        await watch.tick(self.bot, at(DAY1, 8))
        self.set_group("3.1", DAY2, test_schedule.TOMORROW)  # нова черга в джерелі
        await watch.tick(self.bot, at(DAY1, 8, 5))
        self.assertEqual(self.bot.sent, [])
        self.set_group("3.1", DAY2, test_schedule.ALL_YES)
        await watch.tick(self.bot, at(DAY1, 8, 10))
        self.assertEqual([chat_id for chat_id, _ in self.bot.sent], [23])

    async def test_old_single_queue_state_is_ignored(self):
        # Стан попередньої версії (одна черга) — без хибного «🔄 Змінено» після оновлення
        self.settings["schedule_state"] = json.dumps({"2026-12-08": ",".join(["yes"] * 24)})
        await self.watch().tick(self.bot, at(DAY1, 8))
        self.assertEqual(self.bot.sent, [])

    async def test_reminders_per_queue(self):
        self.subscribers[broadcaster.db.SCHEDULE_REMIND] = [(10, None), (12, "1.1"), (13, "1.1")]
        self.set_group("1.1", DAY1, test_schedule.TODAY)
        watch = self.watch()
        await watch.tick(self.bot, at(DAY1, 9, 30))
        texts = dict(self.bot.sent)
        self.assertEqual(sorted(texts), [10, 12, 13])
        self.assertIn("· черга 2.1", texts[10])
        self.assertIn("· черга 1.1", texts[12])
        await self.watch().tick(self.bot, at(DAY1, 9, 35))  # перезапуск — без повторів
        self.assertEqual(len(self.bot.sent), 3)

    async def test_schedule_for_other_queue(self):
        watch = self.watch()
        await watch.get()
        self.assertEqual(watch.groups, ["1.1", "2.1"])
        self.assertEqual(watch.schedule_for("1.1").group, "1.1")
        self.assertIs(watch.schedule_for(), watch.schedule)
        self.assertIsNone(watch.schedule_for("9.9"))

    async def test_source_problem_alerts_owner_once_and_recovery(self):
        self.fetch_error = broadcaster.outage_schedule.ScheduleError("HTTP 503")
        watch = self.watch()
        start = at(DAY1, 8)
        for minutes in range(0, 70, 5):
            await watch.tick(self.bot, start + minutes * 60)
        owner = self.sent_to(777)
        self.assertEqual(len(owner), 1)
        self.assertTrue(owner[0].startswith("🟠 Графік відключень не оновлюється з сьогодні о 08:00"))
        self.assertNotIn("503", owner[0])  # подробиці — лише в лог

        self.fetch_error = None
        await watch.tick(self.bot, start + 75 * 60)
        await watch.tick(self.bot, start + 80 * 60)
        self.assertEqual(self.sent_to(777)[1:], ["🟢 Графік відключень знову оновлюється."])

    async def test_stale_source_alerts_owner(self):
        self.data = test_schedule.payload(lastUpdated="2026-12-05T10:00:00Z")
        await self.watch().tick(self.bot, at(DAY1, 8))
        self.assertTrue(self.sent_to(777)[0].startswith("🟠 Графік відключень не оновлюється з 05.12"))

    async def test_get_uses_cached_schedule(self):
        calls = []

        def fetch(url):
            calls.append(url)
            return self.data
        watch = broadcaster.ScheduleWatch("u", "2.1", fetch=fetch)
        first = await watch.get()
        self.assertIs(await watch.get(), first)
        self.assertEqual(len(calls), 1)
        await watch.get(max_age=0)
        self.assertEqual(len(calls), 2)

    async def test_failed_fetch_keeps_last_schedule(self):
        watch = self.watch()
        good = await watch.get()
        self.fetch_error = broadcaster.outage_schedule.ScheduleError("HTTP 503")
        self.assertIs(await watch.get(max_age=0), good)


if __name__ == "__main__":
    unittest.main()
