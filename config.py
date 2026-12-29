import os
import re

# Telegram
TELEGRAM_TOKEN = os.getenv("BOT_TOKEN")

# Shelly Cloud
SHELLY_AUTH_KEY = os.getenv("SHELLY_AUTH_KEY")
SHELLY_BASE_URL = os.getenv("SHELLY_BASE_URL", "https://shelly-237-eu.shelly.cloud")


def normalize_mac(value: str | None) -> str | None:
    """«DC:DA:0C:DF:CE:18» → «dcda0cdfce18»; порожнє значення — None."""
    mac = (value or "").strip().lower().replace(":", "").replace("-", "")
    return mac or None


# MAC модуля на лінії міста; порожнє значення — брати перший пристрій з акаунта
TARGET_MAC = normalize_mac(os.getenv("TARGET_MAC", "48f6eeb6ec00"))

# MAC розетки в квартирі після перемикача «місто — резерв». Якщо задано, власник
# отримує повідомлення про роботу на резерві. Порожньо — вимкнено.
PLUG_MAC = normalize_mac(os.getenv("PLUG_MAC"))

# Домашній роутер на ДБЖ (білий IP або домен). Якщо Shelly офлайн, а роутер
# відповідає, — інтернет у будинку є, отже світла в місті немає. Порожньо — вимкнено.
ROUTER_HOST = os.getenv("ROUTER_HOST", "").strip() or None
ROUTER_PORT = int(os.getenv("ROUTER_PORT", "80"))

# Telegram ID власника бота для службових сповіщень (немає інтернету в будинку,
# Shelly Cloud не відповідає). Порожньо — вимкнено.
ADMIN_CHAT_ID = int(os.getenv("ADMIN_CHAT_ID", "0")) or None


def parse_chat_ids(value: str | None) -> tuple[list[int], list[str]]:
    """Розбирає «123, 456» у ([123, 456], []); неправильні значення — у другий список."""
    ids, invalid = [], []
    for token in (value or "").replace(";", ",").split(","):
        token = token.strip()
        if not token:
            continue
        try:
            ids.append(int(token))
        except ValueError:
            invalid.append(token)
    return ids, invalid


# Додаткові спеціальні користувачі (Telegram ID через кому): отримують службові
# повідомлення (інтернет удома, резерв). Власник (ADMIN_CHAT_ID) отримує їх і так.
INTERNET_ALERT_CHAT_IDS, _INVALID_INTERNET_ALERT_IDS = parse_chat_ids(
    os.getenv("INTERNET_ALERT_CHAT_IDS")
)


def internet_alert_chat_ids() -> list[int]:
    """Власник і спеціальні користувачі зі змінної Heroku (службові повідомлення), без дублікатів."""
    ids = ([ADMIN_CHAT_ID] if ADMIN_CHAT_ID else []) + INTERNET_ALERT_CHAT_IDS
    return list(dict.fromkeys(ids))

# База даних
DATABASE_URL = os.getenv("DATABASE_URL")

# Таймзона для відображення часу
TIMEZONE = os.getenv("TIMEZONE", "Europe/Kyiv")

# Графік відключень ДТЕК (розділ «📅 Графік відключень», див. README).
# Джерело — відкритий проєкт outage-data-ua, що читає графік із сайту ДТЕК КРЕМ.
SCHEDULE_URL = os.getenv(
    "SCHEDULE_URL",
    "https://raw.githubusercontent.com/uapowerguardkit/outage-data-ua/main/data/kyiv-region.json",
).strip()


def normalize_group(value: str | None) -> str | None:
    """«2.1», «GPV2.1» → «2.1»; порожнє значення — None."""
    group = (value or "").strip().upper().removeprefix("GPV").strip()
    return group or None


# Черга будинку — для тих, хто не обрав у боті іншу; порожньо — розділ вимкнено
SCHEDULE_GROUP = normalize_group(os.getenv("SCHEDULE_GROUP", "6.1"))
# За скільки хвилин до відключення нагадувати
SCHEDULE_REMIND_MINUTES = int(os.getenv("SCHEDULE_REMIND_MINUTES", "30"))

_REQUIRED = {
    "BOT_TOKEN": TELEGRAM_TOKEN,
    "SHELLY_AUTH_KEY": SHELLY_AUTH_KEY,
    "DATABASE_URL": DATABASE_URL,
}


def validate() -> None:
    """Зупиняє запуск, якщо не задані обов'язкові змінні середовища."""
    missing = [name for name, value in _REQUIRED.items() if not value]
    if missing:
        raise SystemExit("Не задано змінні середовища: " + ", ".join(missing))
    if SCHEDULE_GROUP and not re.fullmatch(r"\d+\.\d+", SCHEDULE_GROUP):
        raise SystemExit(f"SCHEDULE_GROUP має бути чергою на кшталт 2.1, а не «{SCHEDULE_GROUP}»")
    if SCHEDULE_GROUP and not SCHEDULE_URL:
        raise SystemExit("SCHEDULE_URL порожній — задайте адресу графіка або вимкніть розділ "
                         "порожнім SCHEDULE_GROUP")
    if not 1 <= SCHEDULE_REMIND_MINUTES <= 180:
        raise SystemExit("SCHEDULE_REMIND_MINUTES має бути від 1 до 180")
    if _INVALID_INTERNET_ALERT_IDS:
        raise SystemExit("INTERNET_ALERT_CHAT_IDS має містити Telegram ID через кому, "
                         "неправильні значення: " + ", ".join(_INVALID_INTERNET_ALERT_IDS))
