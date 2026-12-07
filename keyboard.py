"""Клавіатура з кнопками під полем вводу."""
from telegram import KeyboardButton, ReplyKeyboardMarkup

import config

# Тексти кнопок не змінювати: їх надсилають клавіатури, які вже є в користувачів
BTN_SUBSCRIBE = "🔔 Підписатись"
BTN_UNSUBSCRIBE = "🔕 Відписатись"
BTN_CHECK = "🔌 Перевірити наявність електроенергії"
BTN_INFO = "ℹ️ Довідка"
BTN_SCHEDULE = "📅 Графік відключень"


def build_keyboard(subscribed: bool, schedule: bool | None = None) -> ReplyKeyboardMarkup:
    """schedule — чи показувати кнопку графіка; за замовчуванням — якщо задано SCHEDULE_GROUP."""
    if schedule is None:
        schedule = bool(config.SCHEDULE_GROUP)
    # Без selective: з ним Telegram показує клавіатуру лише згаданим користувачам
    # або автору повідомлення, на яке бот відповідає цитатою, — а в приватному
    # чаті бот відповідає без цитати, і клавіатуру не бачив ніхто.
    return ReplyKeyboardMarkup(
        [
            [KeyboardButton(BTN_UNSUBSCRIBE if subscribed else BTN_SUBSCRIBE)],
            [KeyboardButton(BTN_CHECK)],
            [KeyboardButton(BTN_SCHEDULE), KeyboardButton(BTN_INFO)] if schedule
            else [KeyboardButton(BTN_INFO)],
        ],
        resize_keyboard=True,
        is_persistent=True,
    )
