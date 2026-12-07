"""Спеціальні користувачі — отримують службові повідомлення (інтернет удома, резерв)
і бачать подробиці у відповіді «Перевірити». Звичайні користувачі бачать лише,
чи є світло, і напругу.

Власник (ADMIN_CHAT_ID) — спеціальний завжди. Спеціальних користувачів власник додає
й видаляє в Telegram командою /special — їх список зберігається в БД
(bot_settings, ключ internet_alert_ids). Змінна INTERNET_ALERT_CHAT_IDS теж
працює, але задані в ній ID кнопками не видалити.
"""
import config
import db

SETTING_KEY = "internet_alert_ids"


def load_ids() -> list[int]:
    """Спеціальні користувачі, додані через /special."""
    ids, _ = config.parse_chat_ids(db.get_setting(SETTING_KEY))
    return list(dict.fromkeys(ids))


def save_ids(ids: list[int]) -> None:
    db.set_setting(SETTING_KEY, ",".join(str(i) for i in dict.fromkeys(ids)))


def recipients(db_ids: list[int]) -> list[int]:
    """Усі спеціальні користувачі: власник, змінна Heroku й додані через /special."""
    return list(dict.fromkeys(config.internet_alert_chat_ids() + list(db_ids)))
