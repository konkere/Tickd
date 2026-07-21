"""
Tickd — селфхостед Telegram-бот напоминаний. Точка входа.

Кнопочный визард создания напоминаний (разовые и периодические),
работа в группах, выбор адресатов из участников чата, allowlist
с админами из .env, авточистка чата. Источник правды — SQLite;
задачи восстанавливаются из БД при старте.

Модули:
  config     — переменные окружения, константы, логирование
  db         — подключение, схема, миграции, users
  drafts     — CRUD напоминаний и черновиков
  access     — allowlist и декораторы доступа
  cleanup    — авточистка чата
  keyboards  — инлайн-клавиатуры
  formatting — отображение напоминаний
  scheduler  — планирование и срабатывание (JobQueue)
  commands   — простые команды, allowlist, cleanup, фоновые хендлеры
  wizard     — визард создания (ConversationHandler)
  edit       — удаление и редактирование из /list
"""

from telegram import Update
from telegram.error import NetworkError, TimedOut
from telegram.ext import (
    Application, CommandHandler, CallbackQueryHandler, MessageHandler,
    ContextTypes, filters,
)

from config import BOT_TOKEN, log, scrub
from db import init_db
from scheduler import restore_jobs
from commands import (
    start, list_reminders, delete, whoami,
    allow_add, allow_del, allow_list, cleanup_cmd,
    on_system_message, on_user_command, track, list_back, list_page, list_noop,
)
from wizard import build_wizard
from edit import build_edit_handler, rm_ask, rm_yes, rm_no, open_card


async def on_error(update: object, context: ContextTypes.DEFAULT_TYPE):
    err = context.error
    # Сетевые обрывы на long-polling — обычное дело, не шумим трейсбеком.
    if isinstance(err, (NetworkError, TimedOut)):
        log.warning("Сетевой сбой (переподключаемся): %s", scrub(str(err)))
        return
    log.error("Необработанная ошибка: %s", scrub(repr(err)))


async def _post_init(application: Application):
    restore_jobs(application)


def main():
    init_db()
    app = Application.builder().token(BOT_TOKEN).build()

    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("help", start))
    app.add_handler(build_wizard())
    app.add_handler(build_edit_handler())
    app.add_handler(CommandHandler("list", list_reminders))
    app.add_handler(CommandHandler("del", delete))
    app.add_handler(CommandHandler("whoami", whoami))
    app.add_handler(CommandHandler("allow", allow_add))
    app.add_handler(CommandHandler("disallow", allow_del))
    app.add_handler(CommandHandler("allowlist", allow_list))
    app.add_handler(CommandHandler("cleanup", cleanup_cmd))
    # инлайн-удаление из /list
    app.add_handler(CallbackQueryHandler(rm_ask, pattern=r"^rm:\d+$"))
    app.add_handler(CallbackQueryHandler(rm_yes, pattern=r"^rmyes:\d+$"))
    app.add_handler(CallbackQueryHandler(rm_no, pattern=r"^rmno:\d+$"))
    # список: открыть карточку по номеру и вернуться к списку
    app.add_handler(CallbackQueryHandler(open_card, pattern=r"^open:\d+$"))
    app.add_handler(CallbackQueryHandler(list_back, pattern=r"^list:back$"))
    app.add_handler(CallbackQueryHandler(list_page, pattern=r"^page:\d+$"))
    app.add_handler(CallbackQueryHandler(list_noop, pattern=r"^noop$"))
    # авточистка: системные сообщения — быстро, команды пользователя — через 5 мин.
    # group=1, чтобы не перехватывать обработку у команд/визарда (они в group=0).
    app.add_handler(MessageHandler(filters.StatusUpdate.ALL, on_system_message), group=1)
    app.add_handler(MessageHandler(filters.COMMAND, on_user_command), group=1)
    app.add_handler(MessageHandler(filters.ALL & ~filters.COMMAND, track))
    app.add_error_handler(on_error)

    app.post_init = _post_init
    log.info("Tickd запускается (polling)...")
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
