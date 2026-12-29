import asyncio
import contextlib
import logging
import time

from telegram import (
    BotCommand,
    BotCommandScopeChat,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    ReplyKeyboardMarkup,
    Update,
)
from telegram.constants import ChatMemberStatus, ChatType
from telegram.error import BadRequest, TelegramError
from telegram.ext import (
    Application,
    ApplicationBuilder,
    CallbackQueryHandler,
    ChatMemberHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    TypeHandler,
    filters,
)

import admins
import broadcaster
import config
import db
import outage_schedule
from keyboard import (
    BTN_CHECK,
    BTN_INFO,
    BTN_SCHEDULE,
    BTN_SUBSCRIBE,
    BTN_UNSUBSCRIBE,
    build_keyboard,
)
from light_checker import (
    ROUTER_OPEN,
    ROUTER_REFUSED,
    ROUTER_SILENT,
    LightChecker,
    StateTracker,
    format_status_message,
    measure_router_latency,
    probe_router,
)
from reserve import ReserveTracker, format_reserve_status

logger = logging.getLogger(__name__)

# Кнопка «Перевірити»: швидше за фонову перевірку, щоб користувач не чекав довго
CHECK_CACHE_SECONDS = 15
CHECK_ATTEMPTS = 2
CHECK_TIMEOUT = 8

ABOUT = "Я бот для перевірки наявності електроенергії в будинку на Полтавській 64."

# Які оновлення отримувати від Telegram (CALLBACK_QUERY — натискання кнопок під /special і графіком)
ALLOWED_UPDATES = [Update.MESSAGE, Update.MY_CHAT_MEMBER, Update.CALLBACK_QUERY]

DEFAULT_COMMANDS = [
    BotCommand("check", "Перевірити наявність світла"),
    *([BotCommand("schedule", "Графік відключень")] if config.SCHEDULE_GROUP else []),
    BotCommand("help", "Показати довідку"),
]


async def keyboard_for(user_id: int) -> ReplyKeyboardMarkup:
    """Клавіатура з урахуванням того, чи підписаний користувач."""
    return build_keyboard(await asyncio.to_thread(db.get_user_subscription, user_id))


def chat_commands(subscribed: bool, admin: bool = False) -> list[BotCommand]:
    toggle = (BotCommand("unsubscribe", "Відписатись") if subscribed
              else BotCommand("subscribe", "Підписатись"))
    commands = [toggle, *DEFAULT_COMMANDS]
    if admin:
        commands.append(BotCommand("router", "Перевірити роутер"))
        commands.append(BotCommand("testmode", "Тестовий режим сповіщень"))
        commands.append(BotCommand("special", "Спеціальні користувачі"))
    return commands


def is_admin(user_id: int) -> bool:
    return bool(config.ADMIN_CHAT_ID) and user_id == config.ADMIN_CHAT_ID


def is_special(user_id: int, bot_data: dict) -> bool:
    """Власник або спеціальний користувач (/special, INTERNET_ALERT_CHAT_IDS): бачить подробиці."""
    if is_admin(user_id):
        return True
    watch = bot_data.get("internet_watch")
    return watch is not None and user_id in watch.chat_ids


def apply_special_ids(bot_data: dict, db_ids: list[int]) -> None:
    """Оновлює отримувачів службових повідомлень (інтернет, резерв) без перезапуску."""
    recipients = admins.recipients(db_ids)
    for key in ("internet_watch", "reserve_watch"):
        watch = bot_data.get(key)
        if watch is not None:
            watch.chat_ids = list(recipients)


async def update_chat_commands(bot, chat_id: int, subscribed: bool) -> None:
    """Меню команд для конкретного чату. Помилка тут не критична."""
    try:
        await bot.set_my_commands(chat_commands(subscribed, admin=is_admin(chat_id)),
                                  scope=BotCommandScopeChat(chat_id=chat_id))
    except TelegramError as e:
        logger.warning("Не вдалося оновити меню команд для %s: %s", chat_id, e)


# ---------- Обробники ----------

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user, message = update.effective_user, update.effective_message
    if user is None or message is None:
        return
    await asyncio.to_thread(db.ensure_user, user.id, user.first_name or "")
    subscribed = await asyncio.to_thread(db.get_user_subscription, user.id)
    await message.reply_text(
        f"👋 Вітаю, {user.first_name}!\n\n{ABOUT}\nНатисніть на потрібну кнопку.",
        reply_markup=build_keyboard(subscribed),
    )
    await update_chat_commands(context.bot, user.id, subscribed)


async def _change_subscription(update: Update, context: ContextTypes.DEFAULT_TYPE,
                               subscribe: bool) -> None:
    user, message = update.effective_user, update.effective_message
    if user is None or message is None:
        return
    if subscribe:
        await asyncio.to_thread(db.set_subscription, user.id, user.first_name or "", True)
        text = "✅ Ви підписалися на сповіщення про те, що світло зникло чи з'явилося."
        if config.SCHEDULE_GROUP:
            text += f"\n\nГрафік відключень і нагадування — у розділі «{BTN_SCHEDULE}»."
    else:
        # «Відписатись» вимикає все: і світло, і підписки на графік
        await asyncio.to_thread(db.unsubscribe_all, user.id)
        text = ("❌ Ви відписалися від усіх сповіщень: про світло й графік відключень."
                if config.SCHEDULE_GROUP else "❌ Ви відписалися від сповіщень про світло.")
    await message.reply_text(text, reply_markup=build_keyboard(subscribe))
    await update_chat_commands(context.bot, user.id, subscribe)


async def subscribe(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await _change_subscription(update, context, True)


async def unsubscribe(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await _change_subscription(update, context, False)


async def check(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user, message = update.effective_user, update.effective_message
    if user is None or message is None:
        return
    await message.reply_text("🔄 Перевіряю наявність електроенергії...")
    checker: LightChecker = context.bot_data["checker"]
    tracker: StateTracker = context.bot_data["tracker"]
    reading = await asyncio.to_thread(
        checker.get_reading,
        max_age=CHECK_CACHE_SECONDS, attempts=CHECK_ATTEMPTS, timeout=CHECK_TIMEOUT,
    )
    now = int(time.time())
    # Подробиці (датчик, інтернет у будинку, резерв) — лише спеціальним користувачам
    detailed = is_special(user.id, context.bot_data)
    text = format_status_message(reading, tracker, now, detailed=detailed)
    reserve_watch = context.bot_data.get("reserve_watch")
    if reserve_watch is not None and detailed:
        reserve_line = format_reserve_status(reserve_watch.tracker, now)
        if reserve_line:
            text += "\n\n" + reserve_line
    await message.reply_text(text, reply_markup=await keyboard_for(user.id))


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user, message = update.effective_user, update.effective_message
    if user is None or message is None:
        return
    await message.reply_text(
        "Доступні команди:\n"
        "/start - Почати роботу з ботом\n"
        "/check - Перевірити наявність світла\n"
        "/subscribe - Підписатись на сповіщення\n"
        "/unsubscribe - Відписатись від усіх сповіщень\n"
        + ("/schedule - Графік відключень, нагадування і вибір черги\n" if config.SCHEDULE_GROUP else "")
        + "/help - Показати це повідомлення\n\n"
        f"Ви також можете натиснути кнопку '{BTN_CHECK}' у клавіатурі.",
        reply_markup=await keyboard_for(user.id),
    )


async def info(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user, message = update.effective_user, update.effective_message
    if user is None or message is None:
        return
    await message.reply_text(
        f"{ABOUT}\n\n"
        f"- Натисніть '{BTN_CHECK}' для миттєвої перевірки.\n"
        f"- Натисніть '{BTN_SUBSCRIBE}', щоб отримувати повідомлення, коли світло зникає "
        f"або з'являється, або '{BTN_UNSUBSCRIBE}', щоб вимкнути сповіщення.\n"
        + (f"- Натисніть '{BTN_SCHEDULE}', щоб побачити графік на сьогодні й завтра, "
           "підписатися на нагадування перед відключеннями чи на зміни графіка "
           "й обрати свою чергу відключень.\n"
           if config.SCHEDULE_GROUP else "")
        + "\nЯкщо потрібна допомога — напишіть /help",
        reply_markup=await keyboard_for(user.id),
    )


async def show_menu(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Будь-яке інше повідомлення в приватному чаті — показати клавіатуру."""
    user, message = update.effective_user, update.effective_message
    if user is None or message is None:
        return
    await message.reply_text("Оберіть дію з клавіатури:", reply_markup=await keyboard_for(user.id))


ROUTER_USAGE = (
    "Як користуватися:\n"
    "/router — перевірити роутер з налаштувань (ROUTER_HOST, ROUTER_PORT)\n"
    "/router 8443 — перевірити інший порт\n"
    "/router адреса порт — перевірити довільну адресу й порт\n\n"
    "Перевірка з адресою чи портом разова: налаштування бота не змінюються."
)


def parse_router_args(args: list[str], host: str | None, port: int) -> tuple[str | None, int]:
    """Аргументи /router: [] | [порт] | [адреса] | [адреса, порт]. ValueError — якщо неправильні."""
    def parse_port(text: str) -> int:
        value = int(text)
        if not 1 <= value <= 65535:
            raise ValueError(text)
        return value

    if len(args) > 2:
        raise ValueError(args)
    if len(args) == 2:
        return args[0], parse_port(args[1])
    if len(args) == 1:
        return (host, parse_port(args[0])) if args[0].isdigit() else (args[0], port)
    return host, port


def describe_latency(latencies: list[float], lost: int) -> str:
    """Рядок про якість зв'язку для /router (без оцінок «добре/погано» в мс)."""
    total = len(latencies) + lost
    if not latencies:
        return f"🟠 Зв'язок нестабільний: усі {total} спроб втрачено."
    avg, low, high = (round(v) for v in (sum(latencies) / len(latencies),
                                          min(latencies), max(latencies)))
    if lost == 0:
        return f"📶 Зв'язок стабільний: затримка {avg} мс (від {low} до {high}), втрат немає."
    if lost == 1:
        return f"📶 Зв'язок майже стабільний: затримка {avg} мс, втрачено 1 з {total}."
    return f"🟠 Зв'язок нестабільний: затримка {avg} мс, втрачено {lost} з {total}."


TESTMODE_USAGE = (
    "/testmode on — увімкнути: усі сповіщення (світло, інтернет, резерв) отримуєте лише ви\n"
    "/testmode off — вимкнути: сповіщення знову отримують усі підписники"
)


async def testmode_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/testmode [on|off] — лише для власника: сповіщення тільки власнику замість підписників."""
    message = update.effective_message
    if message is None:
        return
    args = [a.lower() for a in (context.args or [])]

    if not args:
        enabled = await asyncio.to_thread(broadcaster.is_test_mode)
        state = ("🧪 Тестовий режим увімкнено: усі сповіщення отримуєте лише ви." if enabled
                 else "Тестовий режим вимкнено: сповіщення отримують усі підписники.")
        await message.reply_text(f"{state}\n\n{TESTMODE_USAGE}")
        return
    if len(args) != 1 or args[0] not in ("on", "off"):
        await message.reply_text("⚠️ Не зрозумів команду.\n\n" + TESTMODE_USAGE)
        return

    enabled = args[0] == "on"
    await asyncio.to_thread(broadcaster.set_test_mode, enabled)
    if enabled:
        await message.reply_text("🧪 Тестовий режим увімкнено. Усі сповіщення (світло, інтернет, "
                                 "резерв) тепер отримуєте лише ви, інші нічого не отримують.\n"
                                 "Вимкнути: /testmode off")
    else:
        await message.reply_text("✅ Тестовий режим вимкнено. Сповіщення знову отримують усі підписники.")


async def router_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/router — лише для власника: перевірити домашній роутер просто зараз.

    Нічого не розсилає, тож нею можна безпечно перевірити налаштування
    (наприклад, вийнявши кабель інтернету з роутера) або підібрати порт.
    """
    message = update.effective_message
    if message is None:
        return
    checker: LightChecker = context.bot_data["checker"]
    args = context.args or []
    try:
        host, port = parse_router_args(args, checker.router_host, checker.router_port)
    except ValueError:
        await message.reply_text("⚠️ Не вдалося розібрати адресу чи порт.\n\n" + ROUTER_USAGE)
        return
    if not host:
        await message.reply_text("ℹ️ Перевірку роутера не налаштовано: задайте ROUTER_HOST у Heroku."
                                 "\n\n" + ROUTER_USAGE)
        return

    await message.reply_text("🔄 Перевіряю зв'язок з роутером...")

    if args:
        # Разова перевірка іншої адреси чи порту: стан перевірки бота не змінюється
        result = await asyncio.to_thread(probe_router, host, port)
        if result == ROUTER_SILENT:
            text = f"🔴 {host}:{port} не відповідає."
        else:
            latency = await asyncio.to_thread(measure_router_latency, host, port)
            text = (f"🟢 {host}:{port} відповідає.\n{describe_latency(*latency)}\n\n"
                    f"Щоб бот перевіряв саме так, задайте в Heroku "
                    f"ROUTER_HOST={host} і ROUTER_PORT={port}.")
        await message.reply_text(text + "\n\nℹ️ Разова перевірка: налаштування бота не змінено.")
        return

    where = f"{host}, порт {port}"
    result, online = await asyncio.to_thread(checker.check_router)
    if online:
        latency = await asyncio.to_thread(measure_router_latency, host, port)
        text = f"🟢 Інтернет удома є\nРоутер на зв'язку ({where}).\n{describe_latency(*latency)}"
    elif result == ROUTER_REFUSED:
        # Суворий режим: раніше порт був відкритий, тож ця відповідь — не від роутера
        text = ("🔴 Інтернету вдома, ймовірно, немає\n"
                "Відповів не ваш роутер, а, схоже, обладнання провайдера.")
    elif checker.router_trusted:
        text = (f"🔴 Інтернету вдома немає\nРоутер не відповідає ({where}).\n"
                "Поки так, бот не бачить світла й нічого не надсилає підписникам.")
    else:
        text = (f"⚪️ Роутер не відповідає ({where})\n"
                "Він жодного разу не відповідав від запуску бота: схоже, неправильна адреса "
                "чи порт або провайдер не пропускає вхідні з'єднання. Поки так, бот визначає "
                "світло лише за датчиком.")
    await message.reply_text(text)


# ---------- /special: спеціальні користувачі (службові повідомлення й подробиці) ----------

ADD_PAGE_SIZE = 8  # скільки користувачів показувати на одній сторінці «➕ Додати»
WELCOME_ADMIN = ("👋 Вас додано до спеціальних користувачів: ви отримуватимете службові "
                 "повідомлення — коли вдома зникає й повертається інтернет і коли вмикається "
                 "й вимикається резерв.")
WELCOME_ADMIN_SUBSCRIBE = ("\n\nВони надходять лише тим, хто підписаний на сповіщення про світло, — "
                           "натисніть «🔔 Підписатись».")
NOT_SUBSCRIBED_MARK = "🔕"


def user_label(user_id: int, name: str | None, username: str | None = None) -> str:
    """Ім'я, @username (якщо відомий) і повний Telegram ID, щоб точно розрізнити людей."""
    label = (name or "").strip() or "Без імені"
    if username:
        label += f" @{username}"
    return f"{label} · {user_id}"


async def remember_user(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Запам'ятовує ім'я та @username кожного, хто взаємодіє з ботом (для /special).

    Працює перед усіма іншими обробниками. У БД пише лише тоді, коли щось
    змінилося з минулого разу (або вперше після запуску бота).
    """
    user = update.effective_user
    if user is None or user.is_bot:
        return
    info = (user.first_name or "", user.username or None)
    known = context.bot_data.setdefault("known_users", {})
    if known.get(user.id) == info:
        return
    try:
        await asyncio.to_thread(db.remember_user, user.id, *info)
        known[user.id] = info
    except Exception:
        logger.exception("Не вдалося запам'ятати користувача %s", user.id)


async def admins_view() -> tuple[str, InlineKeyboardMarkup]:
    """Спеціальні користувачі з кнопками «❌» (для доданих через бота) і «➕ Додати»."""
    db_ids = await asyncio.to_thread(admins.load_ids)
    heroku_ids = [i for i in config.INTERNET_ALERT_CHAT_IDS if i not in db_ids]
    others = [i for i in dict.fromkeys(db_ids + heroku_ids) if i != config.ADMIN_CHAT_ID]
    users = await asyncio.to_thread(db.get_users, others) if others else {}
    subscribed = await asyncio.to_thread(db.filter_subscribed, [config.ADMIN_CHAT_ID, *others])

    def mark(user_id: int) -> str:
        return "" if user_id in subscribed else f" {NOT_SUBSCRIBED_MARK}"

    lines = ["👥 Спеціальні користувачі\nОтримують службові повідомлення (інтернет удома, резерв) "
             "і бачать подробиці в «Перевірити»:",
             f"• Ви (власник){mark(config.ADMIN_CHAT_ID)}"]
    buttons = []
    for user_id in others:
        label = user_label(user_id, *users.get(user_id, ("", None)))
        if user_id in db_ids:
            lines.append(f"• {label}{mark(user_id)}")
            buttons.append([InlineKeyboardButton(f"❌ {label}", callback_data=f"adm:del:{user_id}")])
        else:
            lines.append(f"• {label}{mark(user_id)} (задано в Heroku)")
    if any(mark(i) for i in [config.ADMIN_CHAT_ID, *others]):
        lines.append(f"\n{NOT_SUBSCRIBED_MARK} — не підписані на сповіщення про світло, тому "
                     "службових повідомлень не отримують.")
    if not others:
        lines.append("\nЩоб додати людину, попросіть її натиснути /start у боті, "
                     "а потім натисніть «➕ Додати».")
    buttons.append([InlineKeyboardButton("➕ Додати", callback_data="adm:add")])
    return "\n".join(lines), InlineKeyboardMarkup(buttons)


async def add_admin_view(page: int = 0) -> tuple[str, InlineKeyboardMarkup]:
    """Користувачі, які ще не спеціальні, сторінками (новіші першими)."""
    current = admins.recipients(await asyncio.to_thread(admins.load_ids))
    total = await asyncio.to_thread(db.count_users, current)
    pages = max(1, -(-total // ADD_PAGE_SIZE))  # округлення вгору
    page = min(max(page, 0), pages - 1)
    users = await asyncio.to_thread(db.get_recent_users, ADD_PAGE_SIZE, current,
                                    page * ADD_PAGE_SIZE)

    subscribed = (await asyncio.to_thread(db.filter_subscribed, [u[0] for u in users])
                  if users else set())

    if users:
        text = ("Кого додати до спеціальних користувачів? Людина має спершу натиснути /start у боті. "
                "Нові користувачі — вгорі.")
        if len(subscribed) < len(users):
            text += (f"\n{NOT_SUBSCRIBED_MARK} — ще не підписані на сповіщення про світло: "
                     "службові повідомлення отримуватимуть, коли підпишуться.")
        if pages > 1:
            text += f"\n\nСторінка {page + 1} з {pages} (усього {total})."
    else:
        text = "Поки немає кого додати: попросіть людину натиснути /start у боті."

    buttons = [[InlineKeyboardButton(
                    ("" if uid in subscribed else f"{NOT_SUBSCRIBED_MARK} ") + user_label(uid, name, username),
                    callback_data=f"adm:pick:{uid}")]
               for uid, name, username in users]
    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton("⬅️ Попередні", callback_data=f"adm:add:{page - 1}"))
    if page < pages - 1:
        nav.append(InlineKeyboardButton("Далі ➡️", callback_data=f"adm:add:{page + 1}"))
    if nav:
        buttons.append(nav)
    buttons.append([InlineKeyboardButton("↩️ Назад до списку", callback_data="adm:list")])
    return text, InlineKeyboardMarkup(buttons)


async def admins_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/special (або /admins) — лише для власника: спеціальні користувачі."""
    message = update.effective_message
    if message is None:
        return
    text, markup = await admins_view()
    await message.reply_text(text, reply_markup=markup)


async def admins_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Кнопки під /special: adm:list | adm:add[:<сторінка>] | adm:pick:<id> | adm:del:<id>."""
    query = update.callback_query
    if query is None:
        return
    if not is_admin(query.from_user.id):
        await query.answer("Недоступно")
        return

    parts = (query.data or "").split(":")
    action = parts[1] if len(parts) > 1 else "list"
    popup = None

    if action in ("pick", "del"):
        try:
            user_id = int(parts[2])
        except (IndexError, ValueError):
            await query.answer()
            return
        ids = await asyncio.to_thread(admins.load_ids)
        users = await asyncio.to_thread(db.get_users, [user_id])
        label = user_label(user_id, *users.get(user_id, ("", None)))
        if action == "pick":
            is_subscribed = bool(await asyncio.to_thread(db.filter_subscribed, [user_id]))
            if user_id not in ids and user_id != config.ADMIN_CHAT_ID:
                ids.append(user_id)
                welcome = WELCOME_ADMIN + ("" if is_subscribed else WELCOME_ADMIN_SUBSCRIBE)
                try:
                    await context.bot.send_message(chat_id=user_id, text=welcome)
                except TelegramError as e:
                    logger.warning("Не вдалося привітати нового спеціального користувача %s: %s", user_id, e)
            popup = (f"✅ {label} тепер отримує службові повідомлення" if is_subscribed
                     else f"✅ {label} додано. Повідомлення отримуватиме, коли підпишеться")
        else:
            ids = [i for i in ids if i != user_id]
            popup = f"Видалено: {label}"
        await asyncio.to_thread(admins.save_ids, ids)
        apply_special_ids(context.bot_data, ids)
        text, markup = await admins_view()
    elif action == "add":
        page = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else 0
        text, markup = await add_admin_view(page)
    else:
        text, markup = await admins_view()

    await query.answer(popup)
    try:
        await query.edit_message_text(text, reply_markup=markup)
    except BadRequest as e:
        if "not modified" not in str(e).lower():
            raise


# ---------- 📅 Графік відключень (для всіх) ----------

SCHEDULE_REFRESH_SECONDS = 60  # «🔄 Оновити» не частіше за раз на хвилину
SCHEDULE_UNAVAILABLE = ("⚠️ Зараз не вдається отримати графік відключень. "
                        "Спробуйте пізніше — підписки при цьому працюють.")


def schedule_hint() -> str:
    return ("Підписки — кнопками нижче (натисніть, щоб увімкнути чи вимкнути):\n"
            f"⏰ нагадаю за {config.SCHEDULE_REMIND_MINUTES} хв до кожного відключення\n"
            "📅 повідомлю, коли з'явиться графік на завтра або зміниться поточний")


def schedule_markup(remind: bool, updates: bool, group: str) -> InlineKeyboardMarkup:
    def mark(enabled: bool) -> str:
        return "✅" if enabled else "❌"
    return InlineKeyboardMarkup([
        [InlineKeyboardButton(f"⏰ Нагадування перед відключенням: {mark(remind)}",
                              callback_data="sch:remind")],
        [InlineKeyboardButton(f"📅 Новий і змінений графік: {mark(updates)}",
                              callback_data="sch:updates")],
        [InlineKeyboardButton(f"🔢 Черга {group} · змінити", callback_data="sch:group")],
        [InlineKeyboardButton("🔄 Оновити", callback_data="sch:refresh")],
    ])


def schedule_groups(watch: "broadcaster.ScheduleWatch") -> list[str]:
    """Черги, які можна обрати: з графіка, а поки його немає — стандартні 1.1–6.2."""
    return list(watch.groups) or list(broadcaster.DEFAULT_GROUPS)


def groups_text(default_group: str) -> str:
    return ("🔢 Оберіть свою чергу відключень\n\n"
            f"Черга будинку — {default_group}. Свою чергу можна дізнатися на сайті ДТЕК "
            "за адресою.\nГрафік, нагадування й повідомлення про зміни будуть для обраної черги.")


def groups_markup(groups: list[str], current: str) -> InlineKeyboardMarkup:
    buttons = [InlineKeyboardButton(f"✅ {group}" if group == current else group,
                                    callback_data=f"sch:set:{group}") for group in groups]
    rows = [buttons[i:i + 4] for i in range(0, len(buttons), 4)]
    rows.append([InlineKeyboardButton("↩️ Назад", callback_data="sch:back")])
    return InlineKeyboardMarkup(rows)


async def schedule_view(watch: "broadcaster.ScheduleWatch", user_id: int,
                        max_age: float = broadcaster.SCHEDULE_FETCH_INTERVAL
                        ) -> tuple[str, InlineKeyboardMarkup]:
    remind, updates, chosen = await asyncio.to_thread(db.get_schedule_settings, user_id)
    group = chosen or watch.default_group
    schedule = await watch.get(max_age=max_age, group=group)
    if schedule is None:
        text = SCHEDULE_UNAVAILABLE
    else:
        text = outage_schedule.format_view(schedule, time.time())
    return f"{text}\n\n{schedule_hint()}", schedule_markup(remind, updates, group)


async def schedule_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Кнопка «📅 Графік відключень» і /schedule: графік і підписки на нього."""
    user, message = update.effective_user, update.effective_message
    if user is None or message is None:
        return
    watch = context.bot_data.get("schedule_watch")
    if watch is None:
        await message.reply_text("Графік відключень зараз недоступний.",
                                 reply_markup=await keyboard_for(user.id))
        return
    text, markup = await schedule_view(watch, user.id)
    await message.reply_text(text, reply_markup=markup)


SCHEDULE_POPUPS = {
    (db.SCHEDULE_REMIND, True): "✅ Нагадуватиму за {minutes} хв до кожного відключення",
    (db.SCHEDULE_REMIND, False): "Нагадування вимкнено",
    (db.SCHEDULE_UPDATES, True): "✅ Повідомлятиму про новий і змінений графік",
    (db.SCHEDULE_UPDATES, False): "Повідомлення про графік вимкнено",
}


async def schedule_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Кнопки під графіком: підписки, вибір черги (sch:group → sch:set:<черга>, sch:back), оновити."""
    query = update.callback_query
    if query is None:
        return
    watch = context.bot_data.get("schedule_watch")
    if watch is None:
        await query.answer("Графік відключень зараз недоступний")
        return
    user_id = query.from_user.id
    action, _, argument = (query.data or "").partition(":")[2].partition(":")
    popup = None
    max_age = broadcaster.SCHEDULE_FETCH_INTERVAL
    if action == "group":
        _, _, chosen = await asyncio.to_thread(db.get_schedule_settings, user_id)
        await query.answer()
        await _edit(query, groups_text(watch.default_group),
                    groups_markup(schedule_groups(watch), chosen or watch.default_group))
        return
    if action == "set":
        if argument not in schedule_groups(watch):
            await query.answer("Такої черги немає")
            return
        await asyncio.to_thread(db.set_schedule_group, user_id,
                                query.from_user.first_name or "", argument)
        popup = f"✅ Черга {argument}"
    elif action in (db.SCHEDULE_REMIND, db.SCHEDULE_UPDATES):
        remind, updates, _ = await asyncio.to_thread(db.get_schedule_settings, user_id)
        enabled = not (remind if action == db.SCHEDULE_REMIND else updates)
        await asyncio.to_thread(db.set_schedule_subscription, user_id,
                                query.from_user.first_name or "", action, enabled)
        popup = SCHEDULE_POPUPS[(action, enabled)].format(minutes=config.SCHEDULE_REMIND_MINUTES)
    elif action == "refresh":
        max_age = SCHEDULE_REFRESH_SECONDS

    text, markup = await schedule_view(watch, user_id, max_age=max_age)
    await query.answer(popup)
    await _edit(query, text, markup)


async def _edit(query, text: str, markup: InlineKeyboardMarkup) -> None:
    try:
        await query.edit_message_text(text, reply_markup=markup)
    except BadRequest as e:
        if "not modified" not in str(e).lower():
            raise


async def on_my_chat_member(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Користувач заблокував бота — відписуємо, щоб не слати йому сповіщення."""
    change = update.my_chat_member
    if change is None or change.chat.type != ChatType.PRIVATE:
        return
    if change.new_chat_member.status in (ChatMemberStatus.BANNED, ChatMemberStatus.LEFT):
        logger.info("Користувач %s заблокував бота — відписую", change.chat.id)
        await asyncio.to_thread(db.unsubscribe_all, change.chat.id)


async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    logger.error("Помилка під час обробки оновлення", exc_info=context.error)
    if isinstance(update, Update) and update.effective_message:
        try:
            await update.effective_message.reply_text("⚠️ Сталася помилка. Спробуйте пізніше.")
        except TelegramError as e:
            logger.warning("Не вдалося повідомити користувача про помилку: %s", e)


# ---------- Запуск ----------

async def post_init(app: Application) -> None:
    # Без БД бот працювати не може: якщо тут впаде, процес завершиться,
    # і хостинг його перезапустить
    await asyncio.to_thread(db.init_db)
    state = await asyncio.to_thread(db.get_light_state)

    db_admin_ids = await asyncio.to_thread(admins.load_ids)
    special = admins.recipients(db_admin_ids)
    reserve_watch = await create_reserve_watch(special)
    checker = LightChecker(plug_mac=config.PLUG_MAC if reserve_watch is not None else None)
    tracker = StateTracker.from_dict(state)
    admin_watch = broadcaster.AdminWatch(config.ADMIN_CHAT_ID)
    internet_watch = broadcaster.InternetWatch(special)
    app.bot_data["checker"] = checker
    app.bot_data["tracker"] = tracker
    # /special змінює списки отримувачів на льоту, без перезапуску (apply_special_ids)
    app.bot_data["internet_watch"] = internet_watch
    app.bot_data["reserve_watch"] = reserve_watch
    app.bot_data["monitor_task"] = asyncio.create_task(
        broadcaster.monitor_loop(app.bot, checker, tracker, admin_watch, internet_watch,
                                 reserve_watch),
        name="light-monitor",
    )
    if config.SCHEDULE_GROUP:
        schedule_watch = broadcaster.ScheduleWatch(config.SCHEDULE_URL, config.SCHEDULE_GROUP,
                                                   config.SCHEDULE_REMIND_MINUTES)
        app.bot_data["schedule_watch"] = schedule_watch
        app.bot_data["schedule_task"] = asyncio.create_task(
            broadcaster.schedule_loop(app.bot, schedule_watch), name="schedule-monitor")
    else:
        logger.info("SCHEDULE_GROUP не задано — розділ «Графік відключень» вимкнено")

    if not config.ADMIN_CHAT_ID:
        logger.info("ADMIN_CHAT_ID не задано — службові сповіщення власнику вимкнені")
    if await asyncio.to_thread(broadcaster.is_test_mode):
        logger.warning("🧪 Тестовий режим увімкнено: усі сповіщення отримує лише власник "
                       "(вимкнути: /testmode off)")
    await log_router_check(checker)

    try:
        await app.bot.set_my_commands(DEFAULT_COMMANDS)
    except TelegramError as e:
        logger.warning("Не вдалося встановити меню команд: %s", e)

    if config.ADMIN_CHAT_ID:
        # Меню власника з командою /router — одразу, без очікування /start
        try:
            subscribed = await asyncio.to_thread(db.get_user_subscription, config.ADMIN_CHAT_ID)
            await update_chat_commands(app.bot, config.ADMIN_CHAT_ID, subscribed)
        except Exception:
            logger.exception("Не вдалося встановити меню команд власника")


async def create_reserve_watch(chat_ids: list[int]) -> "broadcaster.ReserveWatch | None":
    """Повідомлення про резерв спеціальним користувачам (chat_ids), якщо задано PLUG_MAC."""
    if not config.PLUG_MAC:
        return None
    if not chat_ids:
        logger.warning("PLUG_MAC задано, але немає ні власника (ADMIN_CHAT_ID), ні спеціальних "
                       "користувачів — повідомлення про резерв вимкнені")
        return None
    if config.PLUG_MAC == config.TARGET_MAC:
        logger.warning("PLUG_MAC збігається з TARGET_MAC — повідомлення про резерв вимкнені "
                       "(PLUG_MAC — це розетка після перемикача резерву, а не модуль на лінії міста)")
        return None
    try:
        state = await asyncio.to_thread(broadcaster.load_reserve_state)
    except Exception:
        logger.exception("Не вдалося прочитати стан резерву з БД — починаю з нуля")
        state = None
    tracker = ReserveTracker.from_dict(state)
    logger.info("Повідомлення про резерв увімкнені%s",
                " (зараз резерв)" if tracker.on else "")
    return broadcaster.ReserveWatch(chat_ids, tracker)


async def log_router_check(checker: LightChecker) -> None:
    """Під час старту перевіряє, чи відповідає домашній роутер, і пише результат у лог.

    IP-адресу в лог не пишемо — лише порт.
    """
    if not checker.router_host:
        logger.info("ROUTER_HOST не задано — перевірка інтернету в будинку вимкнена")
        return
    result, _ = await asyncio.to_thread(checker.check_router)
    port = checker.router_port
    if result == ROUTER_OPEN:
        logger.info("Роутер (порт %s) відкритий — перевірка інтернету в будинку працює "
                    "в найнадійнішому режимі", port)
    elif result == ROUTER_REFUSED:
        logger.info("Роутер (порт %s) відповідає відмовою — перевірка працює; надійніше "
                    "відкрити порт (віддалене керування роутером)", port)
    else:
        logger.warning("Роутер (порт %s) не відповідає: перевірте ROUTER_HOST/ROUTER_PORT "
                       "або ввімкніть віддалене керування роутером. Поки роутер жодного разу "
                       "не відповів, бот не довіряє його мовчанню", port)


async def post_stop(app: Application) -> None:
    for key in ("monitor_task", "schedule_task"):
        task = app.bot_data.pop(key, None)
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task


def register_handlers(app: Application) -> None:
    # Група -1 виконується перед усіма: запам'ятати ім'я та @username для /special
    app.add_handler(TypeHandler(Update, remember_user), group=-1)

    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("help", help_command))
    app.add_handler(CommandHandler("check", check))
    app.add_handler(CommandHandler("subscribe", subscribe))
    app.add_handler(CommandHandler("unsubscribe", unsubscribe))
    if config.ADMIN_CHAT_ID:
        # Лише для власника; для інших це невідомі команди (спрацює show_menu)
        only_admin = filters.User(user_id=config.ADMIN_CHAT_ID)
        app.add_handler(CommandHandler("router", router_command, filters=only_admin))
        app.add_handler(CommandHandler("testmode", testmode_command, filters=only_admin))
        # /admins — стара назва команди, лишається для зручності
        app.add_handler(CommandHandler(["special", "admins"], admins_command, filters=only_admin))
        # Кнопки під /special; хто натиснув, перевіряється в самому обробнику
        app.add_handler(CallbackQueryHandler(admins_callback, pattern=r"^adm:"))

    app.add_handler(MessageHandler(filters.Text([BTN_SUBSCRIBE]), subscribe))
    app.add_handler(MessageHandler(filters.Text([BTN_UNSUBSCRIBE]), unsubscribe))
    app.add_handler(MessageHandler(filters.Text([BTN_CHECK]), check))
    app.add_handler(MessageHandler(filters.Text([BTN_INFO]), info))
    if config.SCHEDULE_GROUP:
        app.add_handler(CommandHandler("schedule", schedule_command))
        app.add_handler(MessageHandler(filters.Text([BTN_SCHEDULE]), schedule_command))
        app.add_handler(CallbackQueryHandler(schedule_callback, pattern=r"^sch:"))

    app.add_handler(ChatMemberHandler(on_my_chat_member, ChatMemberHandler.MY_CHAT_MEMBER))

    # Останнім: усе інше в приватному чаті (текст, стікери, невідомі команди)
    app.add_handler(MessageHandler(filters.ChatType.PRIVATE, show_menu))

    app.add_error_handler(error_handler)


def build_application() -> Application:
    app = (
        ApplicationBuilder()
        .token(config.TELEGRAM_TOKEN)
        .concurrent_updates(True)
        .post_init(post_init)
        .post_stop(post_stop)
        .build()
    )
    register_handlers(app)
    return app


def main() -> None:
    config.validate()
    logging.basicConfig(
        format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
        level=logging.INFO,
    )
    # httpx на рівні INFO пише кожен URL запиту, а в ньому — токен бота
    logging.getLogger("httpx").setLevel(logging.WARNING)

    app = build_application()
    logger.info("🤖 Бот запущено")
    app.run_polling(allowed_updates=ALLOWED_UPDATES)


if __name__ == "__main__":
    main()
