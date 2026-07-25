"""
Конфигурация Tickd: переменные окружения, константы, настройка логирования.
Импортируется всеми остальными модулями, сам ничего из проекта не импортирует.
"""

import os
import logging
import warnings

from dotenv import load_dotenv

# Грузим .env для локального запуска. В Docker реальное окружение приоритетнее.
load_dotenv()

# Визард намеренно смешивает callback-кнопки и текстовые шаги — для этого
# нужен per_message=False. PTB предупреждает об этом, но поведение корректно.
warnings.filterwarnings("ignore", message=".*per_message.*")

# --- Переменные окружения ---------------------------------------------
BOT_TOKEN = os.environ["BOT_TOKEN"]
DEFAULT_TZ = os.environ.get("TZ", "Europe/Moscow")
DB_PATH = os.environ.get("DB_PATH", "reminders.db")

ADMIN_IDS = {
    int(x) for x in os.environ.get("ADMIN_IDS", "").replace(" ", "").split(",") if x
}

# Догон пропущенных напоминаний после простоя: при старте бот отправляет
# уведомления, чьё расчётное время пришлось на даунтайм, если пропуск не
# старше этого окна (в часах). 0 — отключить догон совсем.
CATCHUP_WINDOW_HOURS = int(os.environ.get("CATCHUP_WINDOW_HOURS", "24"))

# Авточистка чата: удалять системные сообщения и служебную переписку с ботом,
# оставляя сработавшие напоминания и обычные сообщения людей.
# Значение по умолчанию берётся из .env (CLEANUP=on|off), дальше переключается
# командой /cleanup и хранится в таблице settings (пер-чатно).
CLEANUP_DEFAULT = os.environ.get("CLEANUP", "off").strip().lower() in (
    "on", "1", "true", "yes",
)

# Задержки удаления (секунды)
CLEANUP_DELAY_SYSTEM = 30        # системные сообщения — быстро
CLEANUP_DELAY_SERVICE = 5 * 60   # служебные ответы/команды — через 5 минут

# Таймаут бездействия визарда (секунды): по истечении — авто-отмена с очисткой
WIZARD_TIMEOUT = 10 * 60

# --- Логирование ------------------------------------------------------
logging.basicConfig(
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
    level=logging.INFO,
)
log = logging.getLogger("tickd")

# httpx логирует полный URL запроса на уровне INFO, а в URL Telegram зашит токен
# (/bot<TOKEN>/getUpdates). Поднимаем до WARNING — токен в лог больше не попадёт.
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
# APScheduler сыпет INFO-болтовнёй про каждый джоб, причём во внутреннем UTC,
# что путает с нашей TZ. Глушим до ERROR (реальные сбои планировщика пройдут),
# а нужные события логируем сами в локальной таймзоне.
logging.getLogger("apscheduler").setLevel(logging.ERROR)


def scrub(text: str) -> str:
    """Вырезает токен бота из произвольной строки (на случай попадания в лог)."""
    if text and BOT_TOKEN:
        return text.replace(BOT_TOKEN, "<TOKEN>")
    return text


def fmt_local(when) -> str:
    """Форматирует datetime в локальной таймзоне (DEFAULT_TZ) для логов.
    Принимает aware или naive datetime; naive считается уже локальным."""
    from datetime import datetime
    from zoneinfo import ZoneInfo
    if when is None:
        return "—"
    tz = ZoneInfo(DEFAULT_TZ)
    if isinstance(when, datetime):
        if when.tzinfo is not None:
            when = when.astimezone(tz)
        return when.strftime("%d.%m.%Y %H:%M:%S %Z")
    return str(when)


# --- Прочие константы -------------------------------------------------
WEEKDAY_NAMES = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"]

# Состояния визарда создания
(
    S_KIND,         # выбор разовое/период
    S_DATE,         # дата (для once)
    S_TIME,         # время (для once и repeat)
    S_PERIOD,       # частота (для repeat: день/неделя/N)
    S_WEEKDAYS,     # дни недели (для repeat weekly)
    S_NDAYS,        # ручной ввод N дней
    S_MONTHDAY,     # день месяца (для repeat monthly)
    S_MONTHDAY_MANUAL,  # ручной ввод дня месяца
    S_YEARDATE,     # дата ДД.ММ (для repeat yearly)
    S_STARTDATE,    # дата старта (для repeat «каждые N дней»)
    S_STARTDATE_MANUAL,  # ручной ввод даты старта
    S_TIME_MANUAL,  # ручной ввод времени ЧЧ:ММ
    S_DATE_MANUAL,  # ручной ввод даты
    S_TEXT,         # текст напоминания
    S_TARGET,       # кого тегать
) = range(15)

# Состояния визарда редактирования
(E_MENU, E_TIME, E_TIME_MANUAL, E_TEXT, E_TARGET, E_SHIFT, E_SHIFT_MANUAL) = range(100, 107)
