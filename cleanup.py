"""
Авточистка чата: пер-чатный флаг, отложенное удаление сообщений,
служебная отправка ответов с авто-удалением.
Зависит от config и db.
"""

from telegram import Message
from telegram.constants import ChatType
from telegram.error import TelegramError
from telegram.ext import MessageHandler, filters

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


async def _delete(bot, chat_id, message_id):
    try:
        await bot.delete_message(chat_id, message_id)
    except TelegramError as exc:
        # Уже удалено, истёк срок или в группе не дали достаточно прав.
        log.debug("Не удалил %s/%s: %s", chat_id, message_id, type(exc).__name__)


async def _del_job(context):
    chat_id, message_id = context.job.data
    if cleanup_enabled(chat_id):
        await _delete(context.bot, chat_id, message_id)


def _cancel_timer(context, chat_id, message_id):
    name = f"del_{chat_id}_{message_id}"
    for job in context.job_queue.get_jobs_by_name(name):
        job.schedule_removal()
    return name


def schedule_delete(context, chat_id, message_id, delay=CLEANUP_DELAY_SERVICE):
    """Отсчитываем срок от последнего изменения сообщения, включая кнопки."""
    if message_id is None:
        return
    name = _cancel_timer(context, chat_id, message_id)
    if cleanup_enabled(chat_id):
        context.job_queue.run_once(
            _del_job, when=delay, data=(chat_id, message_id), name=name,
        )


async def service_reply(update, context, text, **kwargs):
    msg = await update.effective_message.reply_text(text, **kwargs)
    schedule_delete(context, msg.chat_id, msg.message_id)
    return msg


async def service_edit(update, context, text, **kwargs):
    q = update.callback_query
    await q.edit_message_text(text, **kwargs)
    schedule_delete(context, q.message.chat_id, q.message.message_id)


def dialog(update, context):
    """Как и ConversationHandler, разделяем состояние по пользователю и чату."""
    return context.user_data.setdefault(update.effective_chat.id, {})


def _track_msg(update, context, msg):
    """Временная реплика конкретного диалога, включая неверный ввод."""
    if cleanup_enabled(msg.chat_id):
        dialog(update, context).setdefault("messages", set()).add(msg.message_id)


class _DialogInput(filters.MessageFilter):
    """В группе принимаем обычный ввод и явные ответы самому Tickd."""

    def filter(self, message: Message) -> bool:
        if message.chat.type not in (ChatType.GROUP, ChatType.SUPERGROUP):
            return True
        reply = message.reply_to_message
        if reply is None:
            return message.external_reply is None
        return reply.from_user is not None and reply.from_user.id == message.get_bot().id


_TEXT_INPUT = filters.UpdateType.MESSAGE & filters.TEXT & ~filters.COMMAND & _DialogInput()


def text_step(callback):
    """Только новый ответ пользователя на активном текстовом шаге диалога."""
    async def tracked(update, context):
        _track_msg(update, context, update.message)
        return await callback(update, context)

    return MessageHandler(_TEXT_INPUT, tracked)


async def dialog_reply(update, context, text, **kwargs):
    msg = await update.message.reply_text(text, **kwargs)
    _track_msg(update, context, msg)
    return msg


def begin_edit(update, context):
    # Пока открыта форма, карточку не должен удалить старый таймер /list.
    msg = update.callback_query.message
    _cancel_timer(context, msg.chat_id, msg.message_id)
    _track_msg(update, context, msg)


async def finish_dialog(update, context, *, keep=None):
    """Забываем только этот диалог. Итоговая карточка живёт по своему таймеру."""
    chat_id = update.effective_chat.id
    state = context.user_data.pop(chat_id, {})
    for message_id in state.get("messages", ()):
        if message_id != keep and cleanup_enabled(chat_id):
            await _delete(context.bot, chat_id, message_id)
