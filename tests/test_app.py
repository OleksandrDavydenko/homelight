import asyncio
import unittest
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest import mock

from telegram import Chat, Message, MessageEntity, Update, User
from telegram.constants import ChatMemberStatus, ChatType
from telegram.error import NetworkError
from telegram.ext import CallbackQueryHandler, CommandHandler, TypeHandler

import app
import light_checker
from light_checker import Reading, StateTracker
from reserve import ReserveTracker
from tests import test_schedule


def make_update(user_id=7, first_name="Олена", text=None):
    message = SimpleNamespace(text=text, reply_text=mock.AsyncMock())
    return SimpleNamespace(
        effective_user=SimpleNamespace(id=user_id, first_name=first_name),
        effective_chat=SimpleNamespace(id=user_id),
        effective_message=message,
    )


def make_context(args=None, **bot_data):
    return SimpleNamespace(bot=SimpleNamespace(set_my_commands=mock.AsyncMock()),
                           bot_data=bot_data, args=args)


def first_button(reply_text_mock):
    markup = reply_text_mock.call_args.kwargs["reply_markup"]
    return markup.keyboard[0][0].text


class HandlersTest(unittest.IsolatedAsyncioTestCase):
    async def test_start_keeps_existing_subscription(self):
        update, context = make_update(), make_context()
        with mock.patch.object(app.db, "ensure_user") as ensure, \
                mock.patch.object(app.db, "set_subscription") as set_sub, \
                mock.patch.object(app.db, "get_user_subscription", return_value=True):
            await app.start(update, context)
        ensure.assert_called_once_with(7, "Олена")
        set_sub.assert_not_called()
        self.assertEqual(first_button(update.effective_message.reply_text), app.BTN_UNSUBSCRIBE)
        commands = context.bot.set_my_commands.call_args.args[0]
        self.assertEqual(commands[0].command, "unsubscribe")

    async def test_subscribe_button(self):
        update, context = make_update(text=app.BTN_SUBSCRIBE), make_context()
        with mock.patch.object(app.db, "set_subscription") as set_sub:
            await app.subscribe(update, context)
        set_sub.assert_called_once_with(7, "Олена", True)
        self.assertEqual(first_button(update.effective_message.reply_text), app.BTN_UNSUBSCRIBE)
        self.assertEqual(context.bot.set_my_commands.call_args.args[0][0].command, "unsubscribe")

    async def test_unsubscribe_survives_command_menu_failure(self):
        update, context = make_update(), make_context()
        context.bot.set_my_commands.side_effect = NetworkError("timeout")
        with mock.patch.object(app.db, "unsubscribe_all") as unsubscribe_all:
            await app.unsubscribe(update, context)
        unsubscribe_all.assert_called_once_with(7)
        self.assertEqual(first_button(update.effective_message.reply_text), app.BTN_SUBSCRIBE)

    async def test_unsubscribe_turns_off_everything(self):
        for handler, text in ((app.unsubscribe, None), (app.unsubscribe, app.BTN_UNSUBSCRIBE)):
            update, context = make_update(text=text), make_context()
            with mock.patch.object(app.db, "unsubscribe_all") as unsubscribe_all, \
                    mock.patch.object(app.db, "set_subscription") as set_sub:
                await handler(update, context)
            unsubscribe_all.assert_called_once_with(7)  # і світло, і графік
            set_sub.assert_not_called()
            self.assertEqual(reply_texts(update),
                             ["❌ Ви відписалися від усіх сповіщень: про світло й графік відключень."])

        update = make_update()
        with mock.patch.object(app.db, "unsubscribe_all"), \
                mock.patch.object(app.config, "SCHEDULE_GROUP", None):
            await app.unsubscribe(update, make_context())
        self.assertEqual(reply_texts(update), ["❌ Ви відписалися від сповіщень про світло."])

    async def test_subscribe_points_to_schedule_section(self):
        update = make_update()
        with mock.patch.object(app.db, "set_subscription"):
            await app.subscribe(update, make_context())
        self.assertIn(f"у розділі «{app.BTN_SCHEDULE}»", reply_texts(update)[0])

    async def test_check_uses_cache_and_does_not_touch_state(self):
        checker = mock.Mock()
        checker.get_reading.return_value = Reading(has_light=True, fetched_at=0, voltage=230)
        tracker = StateTracker(False, 0)
        update, context = make_update(), make_context(checker=checker, tracker=tracker)
        with mock.patch.object(app.db, "get_user_subscription", return_value=False):
            await app.check(update, context)
        self.assertEqual(first_button(update.effective_message.reply_text), app.BTN_SUBSCRIBE)
        checker.get_reading.assert_called_once_with(
            max_age=app.CHECK_CACHE_SECONDS, attempts=app.CHECK_ATTEMPTS, timeout=app.CHECK_TIMEOUT)
        self.assertIn("СВІТЛО Є", update.effective_message.reply_text.call_args.args[0])
        self.assertEqual((tracker.has_light, tracker.since), (False, 0))

    async def test_check_shows_reserve_only_to_special_users(self):
        now = 1_700_000_000
        checker = mock.Mock()
        checker.get_reading.return_value = Reading(has_light=False, fetched_at=now, online=False,
                                                   internet=True)
        watch = app.broadcaster.ReserveWatch([777, 555], ReserveTracker(on=True, since=now - 3900))
        internet_watch = app.broadcaster.InternetWatch([777, 555])
        # 777 — власник, 555 — спеціальний користувач, 123 — звичайний
        for user_id, expected in ((777, True), (555, True), (123, False)):
            update = make_update(user_id=user_id)
            context = make_context(checker=checker, tracker=StateTracker(False, now - 4000),
                                   reserve_watch=watch, internet_watch=internet_watch)
            with mock.patch.object(app.config, "ADMIN_CHAT_ID", 777), \
                    mock.patch.object(app.db, "get_user_subscription", return_value=True), \
                    mock.patch.object(app.time, "time", return_value=now):
                await app.check(update, context)
            text = update.effective_message.reply_text.call_args.args[0]
            self.assertIn("СВІТЛА НЕМАЄ", text)
            self.assertEqual("🔋 Вдома резерв з" in text, expected, text)
            if expected:
                self.assertIn("1 год 5 хв", text)
            else:
                self.assertNotIn("резерв", text)

    async def test_check_details_only_for_special_users(self):
        now = 1_700_000_000
        checker = mock.Mock()
        checker.get_reading.return_value = Reading(has_light=False, fetched_at=now, online=False,
                                                   internet=True)
        internet_watch = app.broadcaster.InternetWatch([777, 555])
        texts = {}
        for user_id in (777, 555, 123):
            update = make_update(user_id=user_id)
            context = make_context(checker=checker, tracker=StateTracker(False, now - 600),
                                   internet_watch=internet_watch)
            with mock.patch.object(app.config, "ADMIN_CHAT_ID", 777), \
                    mock.patch.object(app.db, "get_user_subscription", return_value=True), \
                    mock.patch.object(app.time, "time", return_value=now):
                await app.check(update, context)
            texts[user_id] = update.effective_message.reply_text.call_args.args[0]
        for user_id in (777, 555):
            self.assertIn("інтернет", texts[user_id])
        self.assertIn("❌ СВІТЛА НЕМАЄ", texts[123])
        for word in ("інтернет", "Пристрій", "роутер", "датчик", "зв'язку"):
            self.assertNotIn(word, texts[123])

    async def test_check_without_reserve_has_no_reserve_line(self):
        checker = mock.Mock()
        checker.get_reading.return_value = Reading(has_light=True, fetched_at=0, voltage=230)
        watch = app.broadcaster.ReserveWatch([777], ReserveTracker())
        update = make_update(user_id=777)
        context = make_context(checker=checker, tracker=StateTracker(True, 0), reserve_watch=watch)
        with mock.patch.object(app.config, "ADMIN_CHAT_ID", 777), \
                mock.patch.object(app.db, "get_user_subscription", return_value=True):
            await app.check(update, context)
        self.assertNotIn("резерв", update.effective_message.reply_text.call_args.args[0])

    def test_is_special(self):
        bot_data = {"internet_watch": app.broadcaster.InternetWatch([777, 555])}
        with mock.patch.object(app.config, "ADMIN_CHAT_ID", 777):
            self.assertTrue(app.is_special(777, {}))  # власник — завжди
            self.assertTrue(app.is_special(555, bot_data))
            self.assertFalse(app.is_special(123, bot_data))
            self.assertFalse(app.is_special(555, {}))

    async def test_help_and_info_restore_keyboard(self):
        for handler in (app.help_command, app.info):
            update = make_update()
            with mock.patch.object(app.db, "get_user_subscription", return_value=True):
                await handler(update, make_context())
            self.assertEqual(first_button(update.effective_message.reply_text), app.BTN_UNSUBSCRIBE)

    def test_keyboard_is_visible_in_private_chats(self):
        markup = app.build_keyboard(False)
        self.assertFalse(markup.selective)  # з selective у приватному чаті клавіатуру не видно
        self.assertTrue(markup.is_persistent)
        self.assertTrue(markup.resize_keyboard)

    async def test_blocked_bot_unsubscribes(self):
        update = SimpleNamespace(my_chat_member=SimpleNamespace(
            chat=SimpleNamespace(id=7, type=ChatType.PRIVATE),
            new_chat_member=SimpleNamespace(status=ChatMemberStatus.BANNED),
        ))
        with mock.patch.object(app.db, "unsubscribe_all") as unsubscribe_all:
            await app.on_my_chat_member(update, make_context())
        unsubscribe_all.assert_called_once_with(7)  # і від світла, і від графіка

    async def test_unblocked_bot_does_nothing(self):
        update = SimpleNamespace(my_chat_member=SimpleNamespace(
            chat=SimpleNamespace(id=7, type=ChatType.PRIVATE),
            new_chat_member=SimpleNamespace(status=ChatMemberStatus.MEMBER),
        ))
        with mock.patch.object(app.db, "unsubscribe_all") as unsubscribe_all:
            await app.on_my_chat_member(update, make_context())
        unsubscribe_all.assert_not_called()


def router_checker(result=None, online=True, host="195.0.2.10", trusted=True):
    checker = mock.Mock(router_host=host, router_port=80, router_trusted=trusted)
    checker.check_router.return_value = (result, online)
    return checker


def reply_texts(update):
    return [c.args[0] for c in update.effective_message.reply_text.call_args_list]


GOOD_LATENCY = ([30.0, 28.4, 41.2, 31.0, 29.9], 0)


@mock.patch.object(app, "measure_router_latency", mock.Mock(return_value=GOOD_LATENCY))
class RouterCommandTest(unittest.IsolatedAsyncioTestCase):
    async def run_router(self, checker, args=None):
        update = make_update()
        await app.router_command(update, make_context(args=args, checker=checker))
        texts = reply_texts(update)
        for text in texts:  # жодних технічних слів і назв пристроїв
            for word in ("відмов", "порт закритий", "порт відкритий", "Shelly"):
                self.assertNotIn(word, text)
        return texts

    async def test_not_configured(self):
        checker = router_checker(host=None)
        texts = await self.run_router(checker)
        self.assertEqual(len(texts), 1)
        self.assertIn("Перевірку роутера не налаштовано", texts[0])
        checker.check_router.assert_not_called()

    async def test_router_online(self):
        for result in (light_checker.ROUTER_OPEN, light_checker.ROUTER_REFUSED):
            texts = await self.run_router(router_checker(result))
            self.assertEqual(texts[0], "🔄 Перевіряю зв'язок з роутером...")
            self.assertEqual(texts[1], "🟢 Інтернет удома є\n"
                                       "Роутер на зв'язку (195.0.2.10, порт 80).\n"
                                       "📶 Зв'язок стабільний: затримка 32 мс (від 28 до 41), втрат немає.")

    async def test_refused_in_strict_mode(self):
        texts = await self.run_router(router_checker(light_checker.ROUTER_REFUSED, online=False))
        self.assertTrue(texts[1].startswith("🔴 Інтернету вдома, ймовірно, немає"))
        self.assertIn("обладнання провайдера", texts[1])

    async def test_silent(self):
        texts = await self.run_router(router_checker(light_checker.ROUTER_SILENT, online=False))
        self.assertEqual(texts[1], "🔴 Інтернету вдома немає\n"
                                   "Роутер не відповідає (195.0.2.10, порт 80).\n"
                                   "Поки так, бот не бачить світла й нічого не надсилає підписникам.")

    async def test_silent_router_that_never_answered(self):
        checker = router_checker(light_checker.ROUTER_SILENT, online=False, trusted=False)
        texts = await self.run_router(checker)
        self.assertTrue(texts[1].startswith("⚪️ Роутер не відповідає (195.0.2.10, порт 80)"))
        self.assertIn("жодного разу не відповідав", texts[1])
        self.assertIn("лише за датчиком", texts[1])

    async def test_latency_not_measured_when_router_silent(self):
        with mock.patch.object(app, "measure_router_latency") as measure:
            await self.run_router(router_checker(light_checker.ROUTER_SILENT, online=False))
        measure.assert_not_called()

    async def test_one_off_port(self):
        checker = router_checker()
        with mock.patch.object(app, "probe_router", return_value=light_checker.ROUTER_REFUSED) as probe:
            texts = await self.run_router(checker, args=["8443"])
        probe.assert_called_once_with("195.0.2.10", 8443)
        checker.check_router.assert_not_called()  # стан перевірки бота не чіпаємо
        self.assertTrue(texts[1].startswith("🟢 195.0.2.10:8443 відповідає.\n📶 Зв'язок стабільний"))
        self.assertIn("ROUTER_HOST=195.0.2.10 і ROUTER_PORT=8443", texts[1])
        self.assertTrue(texts[1].endswith("ℹ️ Разова перевірка: налаштування бота не змінено."))

    async def test_one_off_host_and_port_without_router_host(self):
        with mock.patch.object(app, "probe_router", return_value=light_checker.ROUTER_SILENT) as probe:
            texts = await self.run_router(router_checker(host=None), args=["198.51.100.7", "22"])
        probe.assert_called_once_with("198.51.100.7", 22)
        self.assertTrue(texts[1].startswith("🔴 198.51.100.7:22 не відповідає."))
        self.assertNotIn("ROUTER_PORT=", texts[1])

    async def test_bad_arguments(self):
        for args in (["99999"], ["host", "port"], ["a", "1", "b"]):
            with mock.patch.object(app, "probe_router") as probe:
                texts = await self.run_router(router_checker(), args=args)
            probe.assert_not_called()
            self.assertIn("Не вдалося розібрати", texts[0])

    def test_parse_router_args(self):
        parse = app.parse_router_args
        self.assertEqual(parse([], "h", 80), ("h", 80))
        self.assertEqual(parse(["8443"], "h", 80), ("h", 8443))
        self.assertEqual(parse(["other"], "h", 80), ("other", 80))
        self.assertEqual(parse(["other", "22"], None, 80), ("other", 22))

    def test_describe_latency(self):
        self.assertEqual(app.describe_latency([20.0, 30.0], 0),
                         "📶 Зв'язок стабільний: затримка 25 мс (від 20 до 30), втрат немає.")
        self.assertEqual(app.describe_latency([20.0, 30.0, 40.0, 50.0], 1),
                         "📶 Зв'язок майже стабільний: затримка 35 мс, втрачено 1 з 5.")
        self.assertEqual(app.describe_latency([20.0, 40.0, 60.0], 2),
                         "🟠 Зв'язок нестабільний: затримка 40 мс, втрачено 2 з 5.")
        self.assertEqual(app.describe_latency([], 5), "🟠 Зв'язок нестабільний: усі 5 спроб втрачено.")


def command_update(user_id, text="/router"):
    message = Message(
        message_id=1, date=datetime.now(timezone.utc), text=text,
        chat=Chat(id=user_id, type=Chat.PRIVATE), from_user=User(id=user_id, first_name="x", is_bot=False),
        entities=[MessageEntity(type=MessageEntity.BOT_COMMAND, offset=0, length=len(text))],
    )
    return Update(update_id=1, message=message)


class TestmodeCommandTest(unittest.IsolatedAsyncioTestCase):
    async def run_testmode(self, args=None, current=None):
        update = make_update()
        with mock.patch.object(app.db, "get_setting", return_value=current), \
                mock.patch.object(app.db, "set_setting") as set_setting:
            await app.testmode_command(update, make_context(args=args))
        return reply_texts(update), set_setting

    async def test_status(self):
        texts, set_setting = await self.run_testmode(current="1")
        self.assertIn("Тестовий режим увімкнено", texts[0])
        set_setting.assert_not_called()
        texts, _ = await self.run_testmode(current=None)
        self.assertIn("Тестовий режим вимкнено", texts[0])

    async def test_on_and_off(self):
        texts, set_setting = await self.run_testmode(["on"])
        set_setting.assert_called_once_with("test_mode", "1")
        self.assertIn("отримуєте лише ви", texts[0])
        self.assertIn("(світло, інтернет, резерв)", texts[0])
        texts, set_setting = await self.run_testmode(["OFF"])
        set_setting.assert_called_once_with("test_mode", "0")
        self.assertIn("знову отримують усі підписники", texts[0])

    async def test_bad_argument(self):
        texts, set_setting = await self.run_testmode(["maybe"])
        set_setting.assert_not_called()
        self.assertIn("Не зрозумів", texts[0])


class FakeScheduleWatch:
    def __init__(self, schedule, groups=("1.1", "2.1"), default_group="2.1"):
        self.schedule = schedule
        self.groups = list(groups)
        self.default_group = default_group
        self.get = mock.AsyncMock(return_value=schedule)


class ScheduleSectionTest(unittest.IsolatedAsyncioTestCase):
    """Розділ «📅 Графік відключень»: для всіх, дві окремі підписки."""

    def setUp(self):
        self.schedule = test_schedule.parsed()
        self.watch = FakeScheduleWatch(self.schedule)
        self.subscriptions = (False, True, None)  # нагадування, зміни, обрана черга
        patches = [
            mock.patch.object(app.db, "get_schedule_settings",
                              side_effect=lambda uid: self.subscriptions),
            mock.patch.object(app.db, "set_schedule_subscription"),
            mock.patch.object(app.db, "set_schedule_group"),
            mock.patch.object(app.time, "time", return_value=test_schedule.at(test_schedule.DAY1, 9)),
            mock.patch.object(app.outage_schedule, "_tz", return_value=test_schedule.TZ),
        ]
        for patcher in patches:
            patcher.start()
            self.addCleanup(patcher.stop)

    @staticmethod
    def buttons(markup):
        return [(b.text, b.callback_data) for row in markup.inline_keyboard for b in row]

    async def test_button_shows_schedule_and_subscriptions(self):
        update = make_update(user_id=123, text=app.BTN_SCHEDULE)
        await app.schedule_command(update, make_context(schedule_watch=self.watch))
        call = update.effective_message.reply_text.call_args
        text = call.args[0]
        self.assertTrue(text.startswith("📅 Графік відключень · черга 2.1\n\n"
                                        "🟢 Зараз за графіком світло є — відключення о 10:00"))
        self.assertIn("⏰ нагадаю за 30 хв до кожного відключення", text)
        self.assertEqual(self.buttons(call.kwargs["reply_markup"]), [
            ("⏰ Нагадування перед відключенням: ❌", "sch:remind"),
            ("📅 Новий і змінений графік: ✅", "sch:updates"),
            ("🔢 Черга 2.1 · змінити", "sch:group"),
            ("🔄 Оновити", "sch:refresh"),
        ])
        self.watch.get.assert_awaited_once_with(max_age=app.broadcaster.SCHEDULE_FETCH_INTERVAL,
                                                group="2.1")

    async def test_unavailable(self):
        self.watch = FakeScheduleWatch(None)
        update = make_update()
        await app.schedule_command(update, make_context(schedule_watch=self.watch))
        self.assertTrue(reply_texts(update)[0].startswith(app.SCHEDULE_UNAVAILABLE))

        update = make_update()
        with mock.patch.object(app.db, "get_user_subscription", return_value=False):
            await app.schedule_command(update, make_context())
        self.assertEqual(reply_texts(update), ["Графік відключень зараз недоступний."])

    async def press(self, data):
        query = SimpleNamespace(data=data, from_user=SimpleNamespace(id=123, first_name="Олена"),
                                answer=mock.AsyncMock(), edit_message_text=mock.AsyncMock())
        context = SimpleNamespace(bot_data={"schedule_watch": self.watch})
        await app.schedule_callback(SimpleNamespace(callback_query=query), context)
        return query

    async def test_toggle_reminders(self):
        query = await self.press("sch:remind")
        app.db.set_schedule_subscription.assert_called_once_with(123, "Олена", "remind", True)
        query.answer.assert_awaited_once_with("✅ Нагадуватиму за 30 хв до кожного відключення")
        self.assertIn("📅 Графік відключень", query.edit_message_text.call_args.args[0])

    async def test_toggle_updates_off(self):
        query = await self.press("sch:updates")
        app.db.set_schedule_subscription.assert_called_once_with(123, "Олена", "updates", False)
        query.answer.assert_awaited_once_with("Повідомлення про графік вимкнено")

    async def test_refresh_fetches_fresh_data(self):
        query = await self.press("sch:refresh")
        app.db.set_schedule_subscription.assert_not_called()
        self.watch.get.assert_awaited_once_with(max_age=app.SCHEDULE_REFRESH_SECONDS, group="2.1")
        query.answer.assert_awaited_once_with(None)

    async def test_chosen_queue_is_shown(self):
        self.subscriptions = (False, False, "1.1")
        query = await self.press("sch:refresh")
        self.watch.get.assert_awaited_once_with(max_age=app.SCHEDULE_REFRESH_SECONDS, group="1.1")
        self.assertIn(("🔢 Черга 1.1 · змінити", "sch:group"),
                      self.buttons(query.edit_message_text.call_args.kwargs["reply_markup"]))

    async def test_queue_picker(self):
        self.watch.groups = [f"{a}.{b}" for a in range(1, 7) for b in (1, 2)]
        query = await self.press("sch:group")
        text = query.edit_message_text.call_args.args[0]
        self.assertTrue(text.startswith("🔢 Оберіть свою чергу відключень"))
        self.assertIn("Черга будинку — 2.1", text)
        rows = [[b.text for b in row]
                for row in query.edit_message_text.call_args.kwargs["reply_markup"].inline_keyboard]
        self.assertEqual(rows, [["1.1", "1.2", "✅ 2.1", "2.2"], ["3.1", "3.2", "4.1", "4.2"],
                                ["5.1", "5.2", "6.1", "6.2"], ["↩️ Назад"]])
        self.watch.get.assert_not_awaited()

    async def test_choose_queue(self):
        query = await self.press("sch:set:1.1")
        app.db.set_schedule_group.assert_called_once_with(123, "Олена", "1.1")
        query.answer.assert_awaited_once_with("✅ Черга 1.1")
        self.assertIn("📅 Графік відключень", query.edit_message_text.call_args.args[0])

    async def test_unknown_queue_is_ignored(self):
        query = await self.press("sch:set:9.9")
        app.db.set_schedule_group.assert_not_called()
        query.answer.assert_awaited_once_with("Такої черги немає")
        query.edit_message_text.assert_not_awaited()

    async def test_standard_queues_before_schedule_is_loaded(self):
        self.watch.groups = []
        await self.press("sch:set:6.2")
        app.db.set_schedule_group.assert_called_once_with(123, "Олена", "6.2")

    async def test_back_returns_to_schedule(self):
        query = await self.press("sch:back")
        app.db.set_schedule_group.assert_not_called()
        self.assertIn("📅 Графік відключень", query.edit_message_text.call_args.args[0])

    async def test_unchanged_message_is_fine(self):
        self.watch.get = mock.AsyncMock(return_value=self.schedule)
        query = SimpleNamespace(data="sch:refresh", from_user=SimpleNamespace(id=1, first_name=""),
                                answer=mock.AsyncMock(),
                                edit_message_text=mock.AsyncMock(
                                    side_effect=app.BadRequest("Message is not modified")))
        await app.schedule_callback(SimpleNamespace(callback_query=query),
                                    SimpleNamespace(bot_data={"schedule_watch": self.watch}))

    def test_keyboard_has_schedule_button(self):
        rows = [[b.text for b in row] for row in app.build_keyboard(False).keyboard]
        self.assertEqual(rows[2], [app.BTN_SCHEDULE, app.BTN_INFO])
        rows = [[b.text for b in row] for row in app.build_keyboard(False, schedule=False).keyboard]
        self.assertEqual(rows[2], [app.BTN_INFO])

    def test_handlers_only_when_enabled(self):
        def commands(group):
            with mock.patch.object(app.config, "TELEGRAM_TOKEN", "123:abc"), \
                    mock.patch.object(app.config, "ADMIN_CHAT_ID", None), \
                    mock.patch.object(app.config, "SCHEDULE_GROUP", group):
                application = app.build_application()
            return [c for h in application.handlers[0] if isinstance(h, CommandHandler)
                    for c in h.commands]
        self.assertIn("schedule", commands("2.1"))
        self.assertNotIn("schedule", commands(None))


NAMES = {111: "Олена", 222: "Петро", 333: "Іван", 777: "Власник"}
USERNAMES = {333: "ivan_k"}  # @username відомий лише для Івана


class AdminsCommandTest(unittest.IsolatedAsyncioTestCase):
    """/special і кнопки під ним. Власник — 777, Олена (111) додана в БД, Петро (222) — у Heroku."""

    def setUp(self):
        self.stored = "111"
        self.recent_users = [333, 222, 111, 777]
        self.subscribed = {777, 111, 222, 333}
        patches = [
            mock.patch.object(app.config, "ADMIN_CHAT_ID", 777),
            mock.patch.object(app.config, "INTERNET_ALERT_CHAT_IDS", [222]),
            mock.patch.object(app.db, "get_setting", side_effect=lambda key: self.stored),
            mock.patch.object(app.db, "set_setting", side_effect=self.store),
            mock.patch.object(app.db, "get_users",
                              side_effect=lambda ids: {i: (NAMES[i], USERNAMES.get(i))
                                                       for i in ids if i in NAMES}),
            mock.patch.object(app.db, "get_recent_users", side_effect=self.recent),
            mock.patch.object(app.db, "count_users", side_effect=self.count),
            mock.patch.object(app.db, "filter_subscribed",
                              side_effect=lambda ids: {i for i in ids if i in self.subscribed}),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def store(self, key, value):
        self.assertEqual(key, app.admins.SETTING_KEY)
        self.stored = value

    def candidates(self, exclude):
        return [uid for uid in self.recent_users if uid not in exclude]

    def recent(self, limit, exclude, offset=0):
        return [(uid, NAMES.get(uid, f"User{uid}"), USERNAMES.get(uid))
                for uid in self.candidates(exclude)[offset:offset + limit]]

    def count(self, exclude):
        return len(self.candidates(exclude))

    async def press(self, data, user_id=777, watch=None, reserve_watch=None):
        query = SimpleNamespace(data=data, from_user=SimpleNamespace(id=user_id),
                                answer=mock.AsyncMock(), edit_message_text=mock.AsyncMock())
        bot_data = {"internet_watch": watch, "reserve_watch": reserve_watch}
        context = SimpleNamespace(bot=SimpleNamespace(send_message=mock.AsyncMock()),
                                  bot_data={k: v for k, v in bot_data.items() if v is not None})
        await app.admins_callback(SimpleNamespace(callback_query=query), context)
        return query, context

    @staticmethod
    def buttons(markup):
        return [(b.text, b.callback_data) for row in markup.inline_keyboard for b in row]

    async def test_list(self):
        update = make_update(user_id=777)
        await app.admins_command(update, make_context())
        call = update.effective_message.reply_text.call_args
        self.assertEqual(call.args[0], "👥 Спеціальні користувачі\nОтримують службові повідомлення (інтернет удома, резерв) "
                                       "і бачать подробиці в «Перевірити»:\n"
                                       "• Ви (власник)\n"
                                       "• Олена · 111\n"
                                       "• Петро · 222 (задано в Heroku)")
        self.assertEqual(self.buttons(call.kwargs["reply_markup"]),
                         [("❌ Олена · 111", "adm:del:111"), ("➕ Додати", "adm:add")])

    async def test_unsubscribed_are_marked_owner_too(self):
        self.subscribed = {222}
        update = make_update(user_id=777)
        await app.admins_command(update, make_context())
        self.assertEqual(update.effective_message.reply_text.call_args.args[0],
                         "👥 Спеціальні користувачі\nОтримують службові повідомлення (інтернет удома, резерв) "
                         "і бачать подробиці в «Перевірити»:\n"
                         "• Ви (власник) 🔕\n"
                         "• Олена · 111 🔕\n"
                         "• Петро · 222 (задано в Heroku)\n"
                         "\n🔕 — не підписані на сповіщення про світло, тому службових "
                         "повідомлень не отримують.")

    async def test_add_marks_unsubscribed(self):
        self.subscribed = {777, 111, 222}
        query, _ = await self.press("adm:add")
        call = query.edit_message_text.call_args
        self.assertIn("🔕 — ще не підписані", call.args[0])
        self.assertEqual(self.buttons(call.kwargs["reply_markup"])[0],
                         ("🔕 Іван @ivan_k · 333", "adm:pick:333"))

    async def test_pick_unsubscribed_asks_to_subscribe(self):
        self.subscribed = {777, 111, 222}
        query, context = await self.press("adm:pick:333")
        context.bot.send_message.assert_awaited_once_with(
            chat_id=333, text=app.WELCOME_ADMIN + app.WELCOME_ADMIN_SUBSCRIBE)
        query.answer.assert_awaited_once_with(
            "✅ Іван @ivan_k · 333 додано. Повідомлення отримуватиме, коли підпишеться")

    async def test_add_shows_only_people_who_are_not_admins_yet(self):
        query, _ = await self.press("adm:add")
        call = query.edit_message_text.call_args
        self.assertTrue(call.args[0].startswith("Кого додати до спеціальних користувачів?"))
        self.assertNotIn("Сторінка", call.args[0])  # усі вміщуються на одну сторінку
        self.assertEqual(self.buttons(call.kwargs["reply_markup"]),
                         [("Іван @ivan_k · 333", "adm:pick:333"), ("↩️ Назад до списку", "adm:list")])

    async def test_add_pages(self):
        self.recent_users = list(range(1001, 1021)) + [111, 222, 777]  # 20 кандидатів, по 8 на сторінку
        self.subscribed |= set(range(1001, 1021))
        query, _ = await self.press("adm:add")
        call = query.edit_message_text.call_args
        self.assertIn("Сторінка 1 з 3 (усього 20).", call.args[0])
        buttons = self.buttons(call.kwargs["reply_markup"])
        self.assertEqual(buttons[0], ("User1001 · 1001", "adm:pick:1001"))
        self.assertEqual(buttons[8:], [("Далі ➡️", "adm:add:1"), ("↩️ Назад до списку", "adm:list")])

        query, _ = await self.press("adm:add:1")
        call = query.edit_message_text.call_args
        self.assertIn("Сторінка 2 з 3", call.args[0])
        buttons = self.buttons(call.kwargs["reply_markup"])
        self.assertEqual(buttons[0], ("User1009 · 1009", "adm:pick:1009"))
        self.assertEqual(buttons[8:], [("⬅️ Попередні", "adm:add:0"), ("Далі ➡️", "adm:add:2"),
                                       ("↩️ Назад до списку", "adm:list")])

        query, _ = await self.press("adm:add:2")
        buttons = self.buttons(query.edit_message_text.call_args.kwargs["reply_markup"])
        self.assertEqual(len(buttons), 4 + 2)  # 4 останні + «Попередні» + «До списку»
        self.assertEqual(buttons[-2:], [("⬅️ Попередні", "adm:add:1"), ("↩️ Назад до списку", "adm:list")])

        query, _ = await self.press("adm:add:99")  # за межами — остання сторінка
        self.assertIn("Сторінка 3 з 3", query.edit_message_text.call_args.args[0])

    async def test_nobody_to_add(self):
        self.recent_users = [111, 222, 777]
        query, _ = await self.press("adm:add")
        self.assertTrue(query.edit_message_text.call_args.args[0].startswith("Поки немає кого додати"))

    async def test_pick_adds_admin_and_updates_recipients_at_once(self):
        watch = app.broadcaster.InternetWatch([777, 222, 111])
        reserve_watch = app.broadcaster.ReserveWatch([777, 222, 111], ReserveTracker())
        query, context = await self.press("adm:pick:333", watch=watch, reserve_watch=reserve_watch)
        self.assertEqual(self.stored, "111,333")
        self.assertEqual(watch.chat_ids, [777, 222, 111, 333])
        self.assertEqual(reserve_watch.chat_ids, [777, 222, 111, 333])
        context.bot.send_message.assert_awaited_once_with(chat_id=333, text=app.WELCOME_ADMIN)
        query.answer.assert_awaited_once_with("✅ Іван @ivan_k · 333 тепер отримує службові повідомлення")
        self.assertIn("• Іван @ivan_k · 333", query.edit_message_text.call_args.args[0])

    async def test_delete(self):
        watch = app.broadcaster.InternetWatch([777, 222, 111])
        reserve_watch = app.broadcaster.ReserveWatch([777, 222, 111], ReserveTracker())
        query, _ = await self.press("adm:del:111", watch=watch, reserve_watch=reserve_watch)
        self.assertEqual(self.stored, "")
        self.assertEqual(watch.chat_ids, [777, 222])
        self.assertEqual(reserve_watch.chat_ids, [777, 222])
        query.answer.assert_awaited_once_with("Видалено: Олена · 111")
        self.assertNotIn("Олена", query.edit_message_text.call_args.args[0])

    async def test_back_to_list(self):
        query, _ = await self.press("adm:list")
        self.assertTrue(query.edit_message_text.call_args.args[0].startswith("👥"))

    async def test_buttons_rejected_for_anyone_but_owner(self):
        query, context = await self.press("adm:pick:333", user_id=123)
        query.answer.assert_awaited_once_with("Недоступно")
        query.edit_message_text.assert_not_called()
        context.bot.send_message.assert_not_called()
        self.assertEqual(self.stored, "111")


class RememberUserTest(unittest.IsolatedAsyncioTestCase):
    def update(self, user_id=7, first_name="Олена", username="olena", is_bot=False):
        return SimpleNamespace(effective_user=SimpleNamespace(
            id=user_id, first_name=first_name, username=username, is_bot=is_bot))

    async def test_writes_only_when_something_changed(self):
        context = make_context()
        with mock.patch.object(app.db, "remember_user") as remember:
            await app.remember_user(self.update(), context)
            await app.remember_user(self.update(), context)          # те саме — без запису
            await app.remember_user(self.update(username="olena_new"), context)
            await app.remember_user(self.update(username=None), context)
        self.assertEqual(remember.call_args_list, [
            mock.call(7, "Олена", "olena"),
            mock.call(7, "Олена", "olena_new"),
            mock.call(7, "Олена", None),
        ])

    async def test_bots_and_empty_updates_are_ignored(self):
        with mock.patch.object(app.db, "remember_user") as remember:
            await app.remember_user(self.update(is_bot=True), make_context())
            await app.remember_user(SimpleNamespace(effective_user=None), make_context())
        remember.assert_not_called()

    async def test_db_error_does_not_break_handling(self):
        context = make_context()
        with mock.patch.object(app.db, "remember_user", side_effect=RuntimeError("db down")) as remember:
            await app.remember_user(self.update(), context)
            await app.remember_user(self.update(), context)  # не запам'ятали — спробує ще раз
        self.assertEqual(remember.call_count, 2)

    def test_registered_before_all_other_handlers(self):
        with mock.patch.object(app.config, "TELEGRAM_TOKEN", "123:abc"):
            application = app.build_application()
        [handler] = application.handlers[-1]
        self.assertIsInstance(handler, TypeHandler)
        self.assertIs(handler.callback, app.remember_user)

    def test_user_label(self):
        self.assertEqual(app.user_label(123, "Влад", "vlad"), "Влад @vlad · 123")
        self.assertEqual(app.user_label(123, "Влад"), "Влад · 123")
        self.assertEqual(app.user_label(123, "", None), "Без імені · 123")


class AdminOnlyTest(unittest.TestCase):
    def router_handlers(self, admin_id, command="router"):
        with mock.patch.object(app.config, "TELEGRAM_TOKEN", "123:abc"), \
                mock.patch.object(app.config, "ADMIN_CHAT_ID", admin_id):
            application = app.build_application()
        return [h for h in application.handlers[0]
                if isinstance(h, CommandHandler) and command in h.commands]

    def test_admin_commands_only_for_admin(self):
        for command in ("router", "testmode", "special", "admins"):  # /admins — стара назва
            [handler] = self.router_handlers(777, command)
            self.assertTrue(handler.filters.check_update(command_update(777, f"/{command}")))
            self.assertFalse(handler.filters.check_update(command_update(123, f"/{command}")))

    def test_no_admin_commands_without_admin(self):
        for command in ("router", "testmode", "special", "admins"):
            self.assertEqual(self.router_handlers(None, command), [])

    def test_admin_buttons_handler_only_with_admin(self):
        def callback_handlers(admin_id):
            with mock.patch.object(app.config, "TELEGRAM_TOKEN", "123:abc"), \
                    mock.patch.object(app.config, "ADMIN_CHAT_ID", admin_id):
                application = app.build_application()
            return [h for h in application.handlers[0] if isinstance(h, CallbackQueryHandler)
                    and h.pattern.pattern == r"^adm:"]
        self.assertEqual(len(callback_handlers(777)), 1)
        self.assertEqual(callback_handlers(None), [])

    def test_callback_queries_are_received(self):
        self.assertIn(Update.CALLBACK_QUERY, app.ALLOWED_UPDATES)

    def test_admin_menu_has_router(self):
        admin_menu = [c.command for c in app.chat_commands(True, admin=True)]
        self.assertIn("router", admin_menu)
        self.assertIn("special", admin_menu)
        self.assertNotIn("router", [c.command for c in app.chat_commands(True)])
        self.assertNotIn("special", [c.command for c in app.chat_commands(True)])
        with mock.patch.object(app.config, "ADMIN_CHAT_ID", 777):
            self.assertTrue(app.is_admin(777))
            self.assertFalse(app.is_admin(123))
        with mock.patch.object(app.config, "ADMIN_CHAT_ID", None):
            self.assertFalse(app.is_admin(777))


async def fake_schedule_loop(bot, watch):
    await asyncio.Event().wait()


class LifecycleTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        # Без справжніх запитів графіка під час тестів запуску
        patcher = mock.patch.object(app.broadcaster, "schedule_loop", fake_schedule_loop)
        patcher.start()
        self.addCleanup(patcher.stop)

    async def test_monitor_starts_even_if_menu_fails_and_stops_cleanly(self):
        started = asyncio.Event()

        async def fake_monitor(bot, checker, tracker, admin_watch, internet_watch, reserve_watch):
            self.assertIsInstance(admin_watch, app.broadcaster.AdminWatch)
            self.assertIsInstance(internet_watch, app.broadcaster.InternetWatch)
            self.assertEqual(internet_watch.chat_ids, app.config.internet_alert_chat_ids())
            self.assertIsNone(reserve_watch)  # PLUG_MAC не задано
            self.assertIsNone(checker.plug_mac)
            started.set()
            await asyncio.Event().wait()

        application = SimpleNamespace(
            bot=SimpleNamespace(set_my_commands=mock.AsyncMock(side_effect=NetworkError("down"))),
            bot_data={},
        )
        with mock.patch.object(app.db, "init_db") as init_db, \
                mock.patch.object(app.db, "get_light_state",
                                  return_value={"has_light": False, "since": 123, "offline": False, "light_since": None}), \
                mock.patch.object(app.db, "get_setting", return_value=None), \
                mock.patch.object(app.broadcaster, "monitor_loop", fake_monitor):
            await app.post_init(application)
            await asyncio.wait_for(started.wait(), 1)

        init_db.assert_called_once()
        tracker = application.bot_data["tracker"]
        self.assertEqual((tracker.has_light, tracker.since), (False, 123))

        task = application.bot_data["monitor_task"]
        schedule_task = application.bot_data["schedule_task"]
        self.assertIsInstance(application.bot_data["schedule_watch"], app.broadcaster.ScheduleWatch)
        await app.post_stop(application)
        self.assertTrue(task.cancelled())
        self.assertTrue(schedule_task.cancelled())

    async def test_admin_gets_router_menu_on_start(self):
        async def fake_monitor(*args):
            await asyncio.Event().wait()

        application = SimpleNamespace(bot=SimpleNamespace(set_my_commands=mock.AsyncMock()), bot_data={})
        with mock.patch.object(app.config, "ADMIN_CHAT_ID", 777), \
                mock.patch.object(app.db, "init_db"), \
                mock.patch.object(app.db, "get_light_state", return_value=None), \
                mock.patch.object(app.db, "get_user_subscription", return_value=True), \
                mock.patch.object(app.db, "get_setting", return_value="1"), \
                mock.patch.object(app.broadcaster, "monitor_loop", fake_monitor):
            await app.post_init(application)
            await app.post_stop(application)
        admin_call = application.bot.set_my_commands.call_args_list[-1]
        self.assertEqual(admin_call.kwargs["scope"].chat_id, 777)
        self.assertEqual([c.command for c in admin_call.args[0]],
                         ["unsubscribe", "check", "schedule", "help", "router", "testmode", "special"])

    async def test_reserve_watch_created_with_plug_mac(self):
        captured = {}

        async def fake_monitor(bot, checker, tracker, admin_watch, internet_watch, reserve_watch):
            captured.update(checker=checker, reserve_watch=reserve_watch,
                            internet_watch=internet_watch)
            await asyncio.Event().wait()

        saved = '{"on": true, "since": 100, "plug_boot": 100, "last_seen": 200}'

        def get_setting(key):
            return saved if key == app.broadcaster.RESERVE_STATE_KEY else None

        application = SimpleNamespace(bot=SimpleNamespace(set_my_commands=mock.AsyncMock()), bot_data={})
        with mock.patch.object(app.config, "ADMIN_CHAT_ID", 777), \
                mock.patch.object(app.config, "PLUG_MAC", "48f6eeb6ec00"), \
                mock.patch.object(app.config, "TARGET_MAC", "dcda0cdfce18"), \
                mock.patch.object(app.db, "init_db"), \
                mock.patch.object(app.db, "get_light_state", return_value=None), \
                mock.patch.object(app.db, "get_user_subscription", return_value=True), \
                mock.patch.object(app.db, "get_setting", side_effect=get_setting), \
                mock.patch.object(app.broadcaster, "monitor_loop", fake_monitor):
            await app.post_init(application)
            await asyncio.sleep(0)
            await app.post_stop(application)

        watch = application.bot_data["reserve_watch"]
        self.assertIs(captured["reserve_watch"], watch)
        self.assertEqual(watch.chat_ids, captured["internet_watch"].chat_ids)
        self.assertIn(777, watch.chat_ids)
        self.assertTrue(watch.tracker.on)
        self.assertEqual(watch.tracker.since, 100)
        self.assertEqual(captured["checker"].plug_mac, "48f6eeb6ec00")

    async def test_reserve_watch_disabled(self):
        cases = [
            (None, [777], "без PLUG_MAC"),
            ("48f6eeb6ec00", [], "немає кому надсилати"),
            ("dcda0cdfce18", [777], "той самий пристрій"),
        ]
        for plug_mac, chat_ids, name in cases:
            with self.subTest(name), \
                    mock.patch.multiple(app.config, TARGET_MAC="dcda0cdfce18", PLUG_MAC=plug_mac), \
                    mock.patch.object(app.db, "get_setting", return_value=None):
                self.assertIsNone(await app.create_reserve_watch(chat_ids))

    async def test_reserve_watch_for_special_users(self):
        with mock.patch.multiple(app.config, PLUG_MAC="48f6eeb6ec00", TARGET_MAC="dcda0cdfce18",
                                 ADMIN_CHAT_ID=None), \
                mock.patch.object(app.db, "get_setting", return_value=None):
            watch = await app.create_reserve_watch([555, 666])
        self.assertEqual(watch.chat_ids, [555, 666])
        self.assertFalse(watch.tracker.on)

    async def test_broken_reserve_state_starts_fresh(self):
        with mock.patch.multiple(app.config, PLUG_MAC="48f6eeb6ec00", TARGET_MAC="dcda0cdfce18",
                                 ADMIN_CHAT_ID=777), \
                mock.patch.object(app.db, "get_setting", side_effect=RuntimeError("db down")):
            watch = await app.create_reserve_watch([777])
        self.assertFalse(watch.tracker.on)

    def test_build_application_registers_handlers(self):
        with mock.patch.object(app.config, "TELEGRAM_TOKEN", "123:abc"), \
                mock.patch.object(app.config, "ADMIN_CHAT_ID", None):
            application = app.build_application()
        self.assertEqual(len(application.handlers[0]), 14)
        self.assertEqual(len(application.error_handlers), 1)


if __name__ == "__main__":
    unittest.main()
