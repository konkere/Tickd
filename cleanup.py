"""
Авточистка чата: пер-чатный флаг, отложенное удаление сообщений,
служебная отправка ответов с авто-удалением.
Зависит от config и db.
"""

from telegram.ext import ContextTypes

from config import CLEANUP_DEFAULT, CLEANUP_DELAY_SERVICE, log
from db import db


def cleanup_enabled(chat_id) -> bool:
    """Включена ли авточистка в этом чате (с учётом пер-чатной настройки)."""
    con = db()
    row = con.execute(
        "SELECT cleanup FROM settings WHERE chat_id=?", (chat_id,)
    ).fetchone()
    con.close()
    if row is None or row["cleanup"] is None:
        return CLEANUP_DEFAULT
    return bool(row["cleanup"])


def cleanup_set(chat_id, value: bool):
    con = db()
    con.execute(
        """INSERT INTO settings(chat_id, cleanup) VALUES(?,?)
           ON CONFLICT(chat_id) DO UPDATE SET cleanup=excluded.cleanup""",
        (chat_id, 1 if value else 0),
    )
    con.commit()
    con.close()


async def _del_job(context: ContextTypes.DEFAULT_TYPE):
    """Отложенное удаление одного сообщения (по таймеру JobQueue)."""
    chat_id, message_id = context.job.data
    try:
        await context.bot.delete_message(chat_id, message_id)
    except Exception as e:
        # сообщение могло быть уже удалено вручную, устарело (>48ч) или нет прав
        log.debug("Не удалил %s/%s: %s", chat_id, message_id, e)


def schedule_delete(context, chat_id, message_id, delay):
    """Ставит удаление сообщения через delay секунд, если чистка включена."""
    if message_id is None or not cleanup_enabled(chat_id):
        return
    context.job_queue.run_once(
        _del_job, when=delay, data=(chat_id, message_id),
        name=f"del_{chat_id}_{message_id}",
    )


async def service_reply(update, context, text, **kwargs):
    """Служебный ответ бота: отправляет и ставит на удаление через 5 минут
    (если авточистка включена). Для подтверждений визарда, списков, ошибок ввода."""
    msg = await update.effective_message.reply_text(text, **kwargs)
    schedule_delete(context, msg.chat_id, msg.message_id, CLEANUP_DELAY_SERVICE)
    return msg


# --- Трекинг сообщений визарда (удаляются пачкой по завершении) --------
def track_msg(context, chat_id, message_id):
    """Запоминает id сообщения визарда (реплики бота или ответа юзера),
    чтобы удалить всю переписку-черновик разом по завершении/отмене."""
    if message_id is None:
        return
    bucket = context.user_data.setdefault("_wiz_msgs", [])
    bucket.append((chat_id, message_id))


async def purge_tracked(context):
    """Удаляет все накопленные сообщения визарда сразу (если чистка включена)."""
    bucket = context.user_data.pop("_wiz_msgs", [])
    for chat_id, message_id in bucket:
        if not cleanup_enabled(chat_id):
            continue
        try:
            await context.bot.delete_message(chat_id, message_id)
        except Exception as e:
            log.debug("Не удалил из визарда %s/%s: %s", chat_id, message_id, e)