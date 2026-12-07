"""Фонова перевірка стану світла і розсилка сповіщень підписникам.

Запускається з app.py (post_init) як фонова задача в тому ж event loop,
що й бот. Окремо цей модуль не запускається: другий процес-розсилач
дублював би сповіщення.
"""
import asyncio
import json
import logging
import time
from dataclasses import replace

from telegram import Bot
from telegram.error import Forbidden, RetryAfter, TelegramError

import config
import db
from keyboard import build_keyboard
from light_checker import (
    LightChecker,
    Reading,
    StateTracker,
    format_alert,
    format_duration,
    format_moment,
)
from reserve import BOILER_ON, STARTED, ReserveTracker, format_reserve_event

logger = logging.getLogger(__name__)

POLL_INTERVAL = 15      # с між звичайними перевірками (ліміт Shelly Cloud — ~1 запит/с)
CONFIRM_INTERVAL = 10   # с до повторної перевірки, коли стан, схоже, змінився
SEND_DELAY = 0.05       # с між повідомленнями (ліміт Telegram ~30 повідомлень/с)
ADMIN_ALERT_AFTER = 180  # с без даних про стан світла, після яких повідомити власника


async def _send(bot: Bot, user_id: int, text: str, reply_markup=None) -> bool:
    """Надсилає повідомлення одному користувачу. True — якщо успішно."""
    for attempt in (1, 2):
        try:
            await bot.send_message(chat_id=user_id, text=text, reply_markup=reply_markup)
            return True
        except RetryAfter as e:
            if attempt == 2:
                logger.error("Flood control для %s, повідомлення не надіслано", user_id)
                return False
            logger.warning("Flood control: чекаю %s с", e.retry_after)
            await asyncio.sleep(float(e.retry_after) + 1)
        except Forbidden:
            logger.info("Користувач %s заблокував бота — відписую", user_id)
            try:
                await asyncio.to_thread(db.update_subscription, user_id, False)
            except Exception:
                logger.exception("Не вдалося відписати %s", user_id)
            return False
        except TelegramError as e:
            logger.error("Не вдалося надіслати повідомлення %s: %s", user_id, e)
            return False
    return False


TEST_MODE_KEY = "test_mode"
TEST_MODE_PREFIX = "🧪 Тестовий режим — підписники цього не отримали.\n\n"
SPECIAL_TEST_MODE_PREFIX = "🧪 Тестовий режим — інші користувачі цього не отримали.\n\n"


def is_test_mode() -> bool:
    """Тестовий режим: сповіщення отримує лише власник (вмикається командою /testmode)."""
    return db.get_setting(TEST_MODE_KEY) == "1"


def set_test_mode(enabled: bool) -> None:
    db.set_setting(TEST_MODE_KEY, "1" if enabled else "0")


async def notify_subscribers(bot: Bot, message: str, special_message: str | None = None,
                             special_ids=()) -> int:
    """Розсилає повідомлення всім підписникам. Повертає кількість успішних відправок.

    special_message — детальніший текст для спеціальних користувачів (special_ids);
    решта підписників отримує message. У тестовому режимі повідомлення
    отримує лише власник (ADMIN_CHAT_ID), у детальному варіанті.
    """
    special_message = special_message or message
    if await asyncio.to_thread(is_test_mode):
        if not config.ADMIN_CHAT_ID:
            logger.warning("Тестовий режим, але ADMIN_CHAT_ID не задано — сповіщення нікому не надіслано")
            return 0
        logger.info("Тестовий режим: сповіщення лише власнику: %s", message.splitlines()[0])
        sent = await _send(bot, config.ADMIN_CHAT_ID, TEST_MODE_PREFIX + special_message,
                           reply_markup=build_keyboard(True))
        return int(sent)

    special = set(special_ids)
    user_ids = await asyncio.to_thread(db.get_all_subscribed_users)
    logger.info("Розсилка %d підписникам: %s", len(user_ids), message.splitlines()[0])
    # Адресати підписані, тож у клавіатурі кнопка «Відписатись».
    # Заодно повертає клавіатуру тим, у кого вона зникла.
    keyboard = build_keyboard(True)
    sent = 0
    for user_id in user_ids:
        text = special_message if user_id in special else message
        if await _send(bot, user_id, text, reply_markup=keyboard):
            sent += 1
        await asyncio.sleep(SEND_DELAY)
    logger.info("Розсилку завершено: %d/%d", sent, len(user_ids))
    return sent


async def notify_special(bot: Bot, chat_ids, text: str) -> int:
    """Службове повідомлення (інтернет удома, резерв) спеціальним користувачам.

    Отримують лише ті з chat_ids, хто підписаний на сповіщення про світло.
    У тестовому режимі — лише власник. Повертає кількість успішних відправок.
    """
    chat_ids = list(dict.fromkeys(chat_ids))
    try:
        test_mode = await asyncio.to_thread(is_test_mode)
    except Exception:
        logger.exception("Не вдалося перевірити тестовий режим — вважаю його вимкненим")
        test_mode = False
    if test_mode:
        if not config.ADMIN_CHAT_ID:
            logger.warning("Тестовий режим, але ADMIN_CHAT_ID не задано — службове повідомлення "
                           "нікому не надіслано")
            return 0
        logger.info("Тестовий режим: службове повідомлення лише власнику: %s", text.splitlines()[0])
        return int(await _send(bot, config.ADMIN_CHAT_ID, SPECIAL_TEST_MODE_PREFIX + text))

    try:
        subscribed = await asyncio.to_thread(db.filter_subscribed, chat_ids)
    except Exception:
        # Не вдалося перевірити підписку — краще повідомити всіх отримувачів, ніж нікого
        logger.exception("Не вдалося перевірити підписку отримувачів, надсилаю всім")
        subscribed = set(chat_ids)
    sent = 0
    for chat_id in chat_ids:
        if chat_id not in subscribed:
            logger.info("Отримувач %s не підписаний — службове повідомлення не надсилаю", chat_id)
            continue
        try:
            sent += int(await _send(bot, chat_id, text))
        except Exception:
            logger.exception("Не вдалося надіслати службове повідомлення %s", chat_id)
    return sent


class AdminWatch:
    """Службові сповіщення лише власнику бота (ADMIN_CHAT_ID), не підписникам.

    Якщо дані з Shelly Cloud недоступні довше за alert_after, надсилає одне
    попередження, а коли дані знову з'являються — повідомлення про відновлення.
    Зникнення інтернету вдома відстежує окремо InternetWatch.
    """

    def __init__(self, chat_id: int | None, alert_after: float = ADMIN_ALERT_AFTER):
        self.chat_id = chat_id
        self.alert_after = alert_after
        self._unknown_since: int | None = None
        self._alerted = False

    async def observe(self, bot: Bot, reading: Reading, now: int) -> None:
        if not self.chat_id:
            return

        # internet=False — дані з Shelly Cloud отримано, просто вдома немає інтернету
        # (про це повідомляє InternetWatch), тож для цієї перевірки все гаразд
        if reading.known or reading.internet is False:
            if self._alerted:
                gap = format_duration(now - self._unknown_since)
                await _send(bot, self.chat_id,
                            f"🟢 Дані від датчика світла знову надходять\nЇх не було {gap}.")
            self._unknown_since, self._alerted = None, False
            return

        if self._unknown_since is None:
            self._unknown_since = now
        if self._alerted or now - self._unknown_since < self.alert_after:
            return

        self._alerted = True
        since = format_moment(self._unknown_since, now)
        # Технічні подробиці — лише в лог, у повідомленні їх немає
        logger.warning("Дані з Shelly Cloud недоступні з %s: %s", since, reading.error)
        await _send(bot, self.chat_id,
                    f"🟠 Немає даних від датчика світла\n"
                    f"З {since} бот не може отримати дані датчика. Подробиці — у логах бота.")


class InternetWatch:
    """Окрема перевірка інтернету вдома — повідомлення лише власнику й спеціальним користувачам.

    Роутер перевіряється на кожній ітерації, незалежно від Shelly. Якщо він
    мовчить довше за alert_after, кожен отримувач (власник і спеціальні користувачі з /special чи
    INTERNET_ALERT_CHAT_IDS) отримує одне попередження, а коли роутер знову
    відповідає — повідомлення про відновлення. Отримують лише ті з них, хто
    підписаний на сповіщення про світло (і власник теж). У тестовому режимі —
    лише власник.
    """

    def __init__(self, chat_ids: list[int] | None, alert_after: float = ADMIN_ALERT_AFTER):
        self.chat_ids = list(chat_ids or [])
        self.alert_after = alert_after
        self._down_since: int | None = None
        self._alerted = False

    @property
    def pending(self) -> bool:
        """Роутер уже мовчить, але попередження ще не надіслано."""
        return bool(self.chat_ids) and self._down_since is not None and not self._alerted

    async def _notify(self, bot: Bot, text: str) -> None:
        await notify_special(bot, self.chat_ids, text)

    async def observe(self, bot: Bot, internet: bool | None, shelly_online: bool | None,
                      now: int) -> None:
        """internet: True/False — чи відповідає роутер; None — перевірка недоступна."""
        if not self.chat_ids or internet is None:
            return

        if internet:
            if self._alerted:
                gap = format_duration(now - self._down_since)
                await self._notify(bot, f"🟢 Інтернет удома відновився\nЙого не було {gap}.")
            self._down_since, self._alerted = None, False
            return

        if self._down_since is None:
            self._down_since = now
        if self._alerted or now - self._down_since < self.alert_after:
            return

        self._alerted = True
        text = (f"🔴 Вдома немає інтернету\n"
                f"З {format_moment(self._down_since, now)} роутер не відповідає. ")
        if shelly_online:
            text += ("Але датчик світла на зв'язку, тож вихідний інтернет працює — схоже, "
                     "не проходять вхідні з'єднання на реальну IP. Поки так, бот не відрізнить "
                     "відключення світла від збою інтернету.")
        else:
            text += "Поки так, бот не бачить світла й нічого не надсилає підписникам."
        await self._notify(bot, text)


RESERVE_STATE_KEY = "reserve_state"


def load_reserve_state() -> dict | None:
    """Збережений стан резерву (bot_settings); None — немає або пошкоджений."""
    raw = db.get_setting(RESERVE_STATE_KEY)
    if not raw:
        return None
    try:
        data = json.loads(raw)
    except ValueError:
        logger.warning("Пошкоджений стан резерву в БД — починаю з нуля")
        return None
    return data if isinstance(data, dict) else None


class ReserveWatch:
    """Робота на резерві — повідомлення спеціальним користувачам.

    Отримують ті самі люди й за тим самим правилом, що й повідомлення про
    інтернет (див. notify_special). Технічне попередження про ввімкнений бойлер —
    лише власнику (ADMIN_CHAT_ID). Логіку визначення резерву див. у reserve.py.
    Стан зберігається в БД (bot_settings), тож перезапуск бота не дає повторних
    повідомлень.
    """

    def __init__(self, chat_ids: list[int] | None, tracker: ReserveTracker | None = None):
        self.chat_ids = list(chat_ids or [])
        self.tracker = tracker or ReserveTracker()

    async def _owner(self, bot: Bot, text: str) -> None:
        if config.ADMIN_CHAT_ID:
            await _send(bot, config.ADMIN_CHAT_ID, text)

    async def observe(self, bot: Bot, plug: Reading | None, city: StateTracker,
                      internet: bool | None, now: int, city_online: bool | None = None) -> None:
        if not self.chat_ids:
            return
        before = self.tracker.to_dict()
        events = self.tracker.observe(plug, city.has_light, city.since, internet, now,
                                      city_online=city_online)
        state = self.tracker.to_dict()
        if state != before:
            try:
                await asyncio.to_thread(db.set_setting, RESERVE_STATE_KEY, json.dumps(state))
            except Exception:
                logger.exception("Не вдалося зберегти стан резерву в БД")
        for event in events:
            logger.info("Резерв: %s", event)
            if event.kind == BOILER_ON:
                await self._owner(bot, format_reserve_event(event, now))
                continue
            await notify_special(bot, self.chat_ids, format_reserve_event(event, now))
            if event.kind == STARTED and event.boiler_on:
                # Резерв почався з увімкненим бойлером — попередження лише власнику
                await self._owner(bot, format_reserve_event(replace(event, kind=BOILER_ON), now))


def special_recipients(internet_watch: InternetWatch | None) -> list[int]:
    """Спеціальні користувачі (власник і список із /special); без InternetWatch — лише власник."""
    if internet_watch is not None:
        return list(internet_watch.chat_ids)
    return [config.ADMIN_CHAT_ID] if config.ADMIN_CHAT_ID else []


async def _check_internet(checker: LightChecker) -> bool | None:
    """Чи є інтернет удома (за роутером); None — перевірка не налаштована чи недоступна."""
    if not getattr(checker, "router_host", None):
        return None
    try:
        # Свіжа перевірка; get_reading потім використає цей самий результат
        _, online = await asyncio.to_thread(checker.check_router)
    except Exception:
        logger.exception("Не вдалося перевірити роутер")
        return None
    # Мовчанню роутера, який жодного разу не відповідав, не довіряємо
    return online if online or checker.router_trusted else None


async def run_check(bot: Bot, checker: LightChecker, tracker: StateTracker,
                    admin_watch: AdminWatch | None = None,
                    internet_watch: InternetWatch | None = None,
                    reserve_watch: ReserveWatch | None = None) -> float:
    """Одна перевірка: інтернет удома → читання Shelly → підтвердження зміни →
    збереження → розсилка → резерв (спеціальним користувачам).

    Повертає, через скільки секунд робити наступну перевірку.
    """
    internet = await _check_internet(checker) if internet_watch is not None else None
    reading = await asyncio.to_thread(checker.get_reading)
    now = int(time.time())

    if admin_watch is not None:
        try:
            await admin_watch.observe(bot, reading, now)
        except Exception:
            logger.exception("Не вдалося надіслати службове сповіщення")

    if internet_watch is not None:
        try:
            await internet_watch.observe(bot, internet, reading.online, now)
        except Exception:
            logger.exception("Не вдалося надіслати сповіщення про інтернет")

    change = tracker.observe(reading, now)

    if change is not None:
        try:
            await asyncio.to_thread(db.save_light_state, tracker.to_dict())
        except Exception:
            # Стан у пам'яті вже оновлено, тож розсилку все одно робимо
            logger.exception("Не вдалося зберегти стан світла в БД")

        if change.initial:
            logger.info("Початковий стан: світло %s", "Є" if change.has_light else "НЕМАЄ")
        else:
            logger.info("Зміна стану: %s", change)
            await notify_subscribers(bot, format_alert(change), format_alert(change, detailed=True),
                                     special_recipients(internet_watch))

    if reserve_watch is not None:
        # Після tracker.observe — щоб стан світла від міста був актуальний
        try:
            await reserve_watch.observe(bot, reading.plug, tracker,
                                        internet if internet is not None else reading.internet, now,
                                        city_online=reading.online)
        except Exception:
            logger.exception("Не вдалося обробити стан резерву")

    pending = tracker.pending or (internet_watch is not None and internet_watch.pending)
    return CONFIRM_INTERVAL if pending else POLL_INTERVAL


async def monitor_loop(bot: Bot, checker: LightChecker, tracker: StateTracker,
                       admin_watch: AdminWatch | None = None,
                       internet_watch: InternetWatch | None = None,
                       reserve_watch: ReserveWatch | None = None) -> None:
    logger.info("Фонова перевірка світла запущена")
    while True:
        delay = POLL_INTERVAL
        try:
            delay = await run_check(bot, checker, tracker, admin_watch, internet_watch,
                                    reserve_watch)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Помилка під час перевірки світла")
        await asyncio.sleep(delay)
