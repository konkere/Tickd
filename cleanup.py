"""
Авточистка чата: пер-чатный флаг, отложенное удаление сообщений,
служебная отправка ответов с авто-удалением.
Зависит от config и db.
"""

from functools import wraps

from telegram import Message
from telegram.constants import ChatType
from telegram.error import BadRequest, Forbidden, NetworkError, RetryAfter, TelegramError
from telegram.ext import CallbackQueryHandler, MessageHandler, filters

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


def _delete_failure(exc):
    """Безопасная причина и пауза для временного сбоя. Не печатаем ответ API."""
    if isinstance(exc, RetryAfter):
        return "лимит Telegram", max(1, exc.retry_after)
    if isinstance(exc, Forbidden):
        return "доступ запрещён", None
    # В PTB BadRequest тоже наследуется от NetworkError.
    if isinstance(exc, BadRequest):
        if str(exc).casefold() == "message to delete not found":
            return "сообщение не найдено", None
        if str(exc).casefold() == "message can't be deleted":
            return "удаление запрещено", None
        return "запрос отклонён", None
    if isinstance(exc, NetworkError):
        return "сетевой сбой", 5
    return "ошибка Telegram", None


async def _delete(context, chat_id, message_id, *, allow_retry=False):
    try:
        deleted = await context.bot.delete_message(chat_id, message_id)
    except TelegramError as exc:
        reason, delay = _delete_failure(exc)
        retry = False
        if allow_retry and delay is not None:
            retry = schedule_delete(context, chat_id, message_id, delay, retry=True)
        log.warning(
            "deleteMessage chat_id=%s message_id=%s %s (%s) retry_delay=%s",
            chat_id, message_id, type(exc).__name__, reason, delay if retry else None,
        )
        return "retry" if retry else "failed"
    if not deleted:
        log.warning("deleteMessage chat_id=%s message_id=%s нет подтверждения удаления",
                    chat_id, message_id)
        return "failed"
    return "deleted"


async def _del_job(context):
    chat_id, message_id, retry = context.job.data
    result = "disabled"
    if cleanup_enabled(chat_id):
        result = await _delete(context, chat_id, message_id)
    if retry:
        log.info("Повтор deleteMessage chat_id=%s message_id=%s result=%s",
                 chat_id, message_id, result)


def _cancel_timer(context, chat_id, message_id):
    name = f"del_{chat_id}_{message_id}"
    for job in context.job_queue.get_jobs_by_name(name):
        job.schedule_removal()
    return name


def schedule_delete(context, chat_id, message_id, delay=CLEANUP_DELAY_SERVICE, *, retry=False) -> bool:
    """Отсчитываем срок от последнего изменения. Возвращаем, создан ли таймер."""
    if message_id is None:
        return False
    name = _cancel_timer(context, chat_id, message_id)
    if not cleanup_enabled(chat_id):
        return False
    context.job_queue.run_once(
        _del_job, when=delay, data=(chat_id, message_id, retry), name=name,
    )
    return True


async def try_telegram(action, request):
    """Одна попытка. После таймаута Telegram уже мог выполнить запрос."""
    try:
        return await request
    except TelegramError as exc:
        log.warning("Сбой Telegram (%s): %s", action, type(exc).__name__)
        return None


async def answer_button(query, *args, **kwargs):
    # Сбой при закрытии индикатора на кнопке не отменяет действие пользователя.
    await try_telegram("answerCallbackQuery", query.answer(*args, **kwargs))


async def service_reply(update, context, text, **kwargs):
    msg = await update.effective_message.reply_text(text, **kwargs)
    schedule_delete(context, msg.chat_id, msg.message_id)
    return msg


async def service_edit(update, context, text, **kwargs):
    q = update.callback_query
    result = await q.edit_message_text(text, **kwargs)
    schedule_delete(context, q.message.chat_id, q.message.message_id)
    return result


def dialog(update, context):
    """Как и ConversationHandler, разделяем состояние по пользователю и чату."""
    return context.user_data.setdefault(update.effective_chat.id, {})


async def update_selection(update, context, key, selected, markup):
    """При потере ответа видимые галочки могут расходиться с нашим выбором."""
    state = dialog(update, context)
    state["selection_pending"] = True
    await update.callback_query.edit_message_reply_markup(reply_markup=markup)
    state[key] = selected
    state.pop("selection_pending")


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


def telegram_step(callback):
    """При сбое промежуточного вопроса PTB оставит шаг и обновит таймаут.

    После записи результата обрабатываем сбой отдельно и всегда возвращаем END.
    """
    @wraps(callback)
    async def step(update, context):
        return await try_telegram(callback.__name__, callback(update, context))

    return step


def button_step(callback, pattern):
    @wraps(callback)
    async def current(update, context):
        # После сбоя Telegram старая клавиатура может остаться в чате.
        q = update.callback_query
        state = dialog(update, context)
        if q.message.message_id != state.get("keyboard_id"):
            await answer_button(q, "Эта кнопка устарела")
            return None
        if state.get("selection_pending") and q.data in ("wd:done", "tg:done"):
            await answer_button(
                q, "Не удалось проверить выбор. Измени его ещё раз или отправь /cancel.",
                show_alert=True,
            )
            return None
        return await callback(update, context)

    return CallbackQueryHandler(telegram_step(current), pattern=pattern)


def text_step(callback):
    """Только новый ответ пользователя на активном текстовом шаге диалога."""
    @wraps(callback)
    async def tracked(update, context):
        _track_msg(update, context, update.message)
        return await callback(update, context)

    return MessageHandler(_TEXT_INPUT, telegram_step(tracked))


async def dialog_reply(update, context, text, **kwargs):
    msg = await update.message.reply_text(text, **kwargs)
    if kwargs.get("reply_markup") is not None:
        dialog(update, context)["keyboard_id"] = msg.message_id
    _track_msg(update, context, msg)
    return msg


def begin_edit(update, context):
    # Пока открыта форма, карточку не должен удалить старый таймер /list.
    msg = update.callback_query.message
    dialog(update, context)["keyboard_id"] = msg.message_id
    _cancel_timer(context, msg.chat_id, msg.message_id)
    _track_msg(update, context, msg)


async def finish_dialog(update, context, *, keep=None, cancelled=False):
    """Забываем только этот диалог. Итоговая карточка живёт по своему таймеру."""
    chat_id = update.effective_chat.id
    state = context.user_data.pop(chat_id, {})
    messages = state.get("messages", ())
    keyboard = state.get("keyboard_id")
    result = "untracked"
    if cancelled and keyboard not in messages and not cleanup_enabled(chat_id):
        result = "disabled"
    for message_id in messages:
        if message_id == keep:
            outcome = "kept"
        elif not cleanup_enabled(chat_id):
            outcome = "disabled"
        else:
            # Только клавиатуру отменённого диалога можно удалить повторно.
            outcome = await _delete(
                context, chat_id, message_id, allow_retry=cancelled and message_id == keyboard,
            )
        if message_id == keyboard:
            result = outcome
    if cancelled:
        log.info(
            "Ручная отмена dialog=%s source=%s chat_id=%s user_id=%s "
            "keyboard_id=%s tracked=%s messages=%d result=%s",
            "edit" if "edit_id" in state else "create",
            "button" if update.callback_query else "command", chat_id, update.effective_user.id,
            keyboard, keyboard in messages, len(messages), result,
        )
