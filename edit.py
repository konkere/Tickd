"""
Удаление из /list (инлайн с подтверждением) и визард редактирования.
"""

import datetime as dt
from zoneinfo import ZoneInfo

from telegram import Update
from telegram.ext import (
    CommandHandler, CallbackQueryHandler, MessageHandler,
    ConversationHandler, ContextTypes, filters,
)

from config import (
    DEFAULT_TZ, log, WIZARD_TIMEOUT,
    E_MENU, E_TIME, E_TIME_MANUAL, E_TEXT, E_TARGET, E_SHIFT, E_SHIFT_MANUAL,
)
from db import db
from drafts import draft_get, draft_set, finalize_targets
from access import is_admin
from formatting import format_reminder
from keyboards import kb, btn, kb_item, kb_edit_menu, kb_target, KB_TIME, KB_SHIFT
from scheduler import schedule_reminder, jobs_next_time


# ======================================================================
# УДАЛЕНИЕ из /list (с подтверждением, инлайн)
# ======================================================================
def _shiftable(row) -> bool:
    """Сдвиг по датам осмыслен для разовых (двигаем run_at) и «каждые N
    дней» (двигаем дату старта — всю сетку). У остальных видов сетка
    абсолютная (день недели / число месяца / дата года) — их меняют
    редактированием, а не сдвигом."""
    return row["kind"] == "once" or bool(row["interval_sec"])


def _owns(row, user) -> bool:
    """Менять/удалять может создатель или админ."""
    return row is not None and (row["creator_id"] == user.id or is_admin(user.id))


async def rm_ask(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    rem_id = int(q.data.split(":")[1])
    row = draft_get(rem_id)
    if not _owns(row, update.effective_user):
        await q.answer("Это не твоё напоминание", show_alert=True)
        return
    await q.answer()
    await q.edit_message_reply_markup(kb([[
        btn("✅ Да, удалить", f"rmyes:{rem_id}"),
        btn("↩️ Нет", f"rmno:{rem_id}"),
    ]]))


async def rm_yes(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    rem_id = int(q.data.split(":")[1])
    row = draft_get(rem_id)
    if not _owns(row, update.effective_user):
        await q.answer("Это не твоё напоминание", show_alert=True)
        return
    await q.answer()
    con = db()
    con.execute("UPDATE reminders SET is_active=0 WHERE id=?", (rem_id,))
    con.commit()
    con.close()
    for j in context.application.job_queue.get_jobs_by_name(f"rem_{rem_id}"):
        j.schedule_removal()
    log.info("Удалено #%s пользователем %s", rem_id, update.effective_user.id)
    await q.edit_message_text(
        f"🗑 Удалено #{rem_id}.",
        reply_markup=kb([[btn("↩️ К списку", "list:back")]]),
    )


async def rm_no(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    rem_id = int(q.data.split(":")[1])
    await q.answer()
    row = draft_get(rem_id)
    if row:
        await q.edit_message_text(
            format_reminder(row, context.application), reply_markup=kb_item(rem_id)
        )


async def open_card(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Тап по номеру #N в списке — раскрываем карточку в том же сообщении."""
    q = update.callback_query
    rem_id = int(q.data.split(":")[1])
    row = draft_get(rem_id)
    if row is None or not row["is_active"] or row["is_draft"]:
        await q.answer("Напоминание не найдено", show_alert=True)
        return
    await q.answer()
    await q.edit_message_text(
        format_reminder(row, context.application), reply_markup=kb_item(rem_id)
    )


# ======================================================================
# РЕДАКТИРОВАНИЕ из /list (мини-визард)
# ======================================================================
async def edit_open(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    rem_id = int(q.data.split(":")[1])
    row = draft_get(rem_id)
    if not _owns(row, update.effective_user):
        await q.answer("Это не твоё напоминание", show_alert=True)
        return ConversationHandler.END
    await q.answer()
    context.user_data["edit_id"] = rem_id
    with_target = update.effective_chat.type != "private"
    await q.edit_message_text(
        "Что меняем?\n\n" + format_reminder(row, context.application),
        reply_markup=kb_edit_menu(rem_id, with_target, with_shift=_shiftable(row)),
    )
    return E_MENU


async def edit_menu(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    _, what, rid = q.data.split(":")
    rem_id = int(rid)
    await q.answer()

    if what == "back":
        row = draft_get(rem_id)
        context.user_data.clear()
        await q.edit_message_text(
            format_reminder(row, context.application), reply_markup=kb_item(rem_id)
        )
        return ConversationHandler.END

    if what == "time":
        await q.edit_message_text("Новое время:", reply_markup=KB_TIME)
        return E_TIME

    if what == "shift":
        row = draft_get(rem_id)
        what_moves = ("дату напоминания" if row["kind"] == "once"
                      else "всю сетку срабатываний")
        await q.edit_message_text(
            f"На сколько дней сдвинуть {what_moves}?", reply_markup=KB_SHIFT
        )
        return E_SHIFT

    if what == "target":
        # начнём с текущего набора адресатов
        row = draft_get(rem_id)
        cur = set()
        if row["target"] == "all":
            cur.add("all")
        elif row["target"] == "ids" and row["target_ids"]:
            for x in row["target_ids"].split(","):
                if x:
                    cur.add(int(x))
        else:
            # старое 'self' — это создатель как обычный адресат
            cur.add(row["creator_id"])
        context.user_data["etargets"] = cur
        await q.edit_message_text(
            "Кому напоминать? Можно выбрать несколько.",
            reply_markup=kb_target(update.effective_chat.id, cur, row["creator_id"]),
        )
        return E_TARGET

    # what == "text"
    await q.edit_message_text("Пришли новый текст сообщением:")
    return E_TEXT


async def edit_target(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    val = q.data.split(":")[1]
    rem_id = context.user_data["edit_id"]
    selected = context.user_data.setdefault("etargets", set())
    row = draft_get(rem_id)
    creator_id = row["creator_id"]

    if val == "done":
        if not selected:
            await q.answer("Выбери хотя бы одного", show_alert=True)
            return E_TARGET
        await q.answer()
        finalize_targets(rem_id, selected, creator_id)
        row = draft_get(rem_id)
        log.info("Изменён адресат #%s", rem_id)
        context.user_data.clear()
        await q.edit_message_text(
            "✅ Адресаты обновлены.\n\n" + format_reminder(row, context.application),
            reply_markup=kb_item(rem_id),
        )
        return ConversationHandler.END

    await q.answer()
    if val == "all":
        selected.clear()
        selected.add("all")
    else:
        uid = int(val)
        selected.discard("all")
        if uid in selected:
            selected.remove(uid)
        else:
            selected.add(uid)

    await q.edit_message_reply_markup(
        reply_markup=kb_target(update.effective_chat.id, selected, creator_id)
    )
    return E_TARGET


async def edit_time(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    val = q.data.split(":", 1)[1]
    if val == "manual":
        await q.edit_message_text("Введи время в формате ЧЧ:ММ:")
        return E_TIME_MANUAL
    return await _edit_apply_time(update, context, val, via_callback=True)


async def edit_time_manual(update: Update, context: ContextTypes.DEFAULT_TYPE):
    txt = update.message.text.strip()
    try:
        hh, mm = (int(p) for p in txt.replace(".", ":").split(":"))
        assert 0 <= hh < 24 and 0 <= mm < 60
    except Exception:
        await update.message.reply_text("Формат ЧЧ:ММ. Попробуй ещё:")
        return E_TIME_MANUAL
    return await _edit_apply_time(update, context, f"{hh:02d}:{mm:02d}", via_callback=False)


async def _edit_apply_time(update, context, hhmm, via_callback):
    rem_id = context.user_data["edit_id"]
    row = draft_get(rem_id)
    hh, mm = (int(p) for p in hhmm.split(":"))
    tz = ZoneInfo(row["tz"] or DEFAULT_TZ)

    async def reply(text, markup=None):
        if via_callback:
            await update.callback_query.edit_message_text(text, reply_markup=markup)
        else:
            await update.message.reply_text(text, reply_markup=markup)

    if row["kind"] == "once":
        old = dt.datetime.fromisoformat(row["run_at"])
        new = old.replace(hour=hh, minute=mm)
        if new.tzinfo is None:
            new = new.replace(tzinfo=tz)
        if new <= dt.datetime.now(tz=tz):
            await reply("Это время уже прошло. Введи другое (ЧЧ:ММ):")
            return E_TIME_MANUAL
        draft_set(rem_id, run_at=new.isoformat())
    else:
        draft_set(rem_id, at_time=hhmm)

    row = draft_get(rem_id)
    schedule_reminder(context.application, row)
    log.info("Изменено время #%s -> %s", rem_id, hhmm)
    context.user_data.clear()
    await reply(
        "✅ Время обновлено.\n\n" + format_reminder(row, context.application),
        kb_item(rem_id),
    )
    return ConversationHandler.END


async def edit_shift(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    val = q.data.split(":", 1)[1]
    if val == "manual":
        await q.edit_message_text(
            "На сколько дней сдвинуть? Пришли число со знаком:\n"
            "например 7 (вперёд) или -3 (назад)"
        )
        return E_SHIFT_MANUAL
    return await _edit_apply_shift(update, context, int(val), via_callback=True)


async def edit_shift_manual(update: Update, context: ContextTypes.DEFAULT_TYPE):
    txt = update.message.text.strip().replace("−", "-").replace("+", "")
    try:
        days = int(txt)
        assert days != 0 and abs(days) <= 3650
    except Exception:
        await update.message.reply_text(
            "Нужно целое число дней (не 0), например 7 или -3. Попробуй ещё:"
        )
        return E_SHIFT_MANUAL
    return await _edit_apply_shift(update, context, days, via_callback=False)


async def _edit_apply_shift(update, context, days, via_callback):
    rem_id = context.user_data["edit_id"]
    row = draft_get(rem_id)
    tz = ZoneInfo(row["tz"] or DEFAULT_TZ)
    delta = dt.timedelta(days=days)

    async def reply(text, markup=None):
        if via_callback:
            await update.callback_query.edit_message_text(text, reply_markup=markup)
        else:
            await update.message.reply_text(text, reply_markup=markup)

    if row["kind"] == "once":
        new = dt.datetime.fromisoformat(row["run_at"])
        if new.tzinfo is None:
            new = new.replace(tzinfo=tz)
        new += delta
        if new <= dt.datetime.now(tz=tz):
            await reply(
                "Так напоминание окажется в прошлом. Введи другой сдвиг "
                "(число дней, например 7 или -1):"
            )
            return E_SHIFT_MANUAL
        draft_set(rem_id, run_at=new.isoformat())
    else:
        # «каждые N дней»: переякориваем сетку от ближайшего запланированного
        # срабатывания — «+7» значит «следующее на неделю позже, дальше каждые
        # N дней от него». Сдвиг сырой даты старта был бы контринтуитивен:
        # если стартовая точка уже в прошлом, «+7» мог бы ПРИБЛИЗИТЬ ближайшее.
        nxt = jobs_next_time(
            context.application.job_queue.get_jobs_by_name(f"rem_{rem_id}"))
        base = (nxt.astimezone(tz).date() if nxt
                else dt.date.fromisoformat(row["start_date"] or dt.date.today().isoformat()))
        new_start = base + delta
        # в прошлое можно: планировщик сдвинет вперёд кратно интервалу
        draft_set(rem_id, start_date=new_start.isoformat())

    row = draft_get(rem_id)
    schedule_reminder(context.application, row)
    sign = f"+{days}" if days > 0 else str(days)
    log.info("Сдвиг #%s на %s дн.", rem_id, sign)
    context.user_data.clear()
    await reply(
        f"✅ Сдвинуто на {sign} дн.\n\n" + format_reminder(row, context.application),
        kb_item(rem_id),
    )
    return ConversationHandler.END


async def edit_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    rem_id = context.user_data["edit_id"]
    draft_set(rem_id, text=(update.message.text_html or "").strip())
    row = draft_get(rem_id)
    log.info("Изменён текст #%s", rem_id)
    # текст не влияет на расписание — пере-планировать не нужно
    context.user_data.clear()
    await update.message.reply_text(
        "✅ Текст обновлён.\n\n" + format_reminder(row, context.application),
        reply_markup=kb_item(rem_id),
    )
    return ConversationHandler.END


async def edit_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data.clear()
    if update.message:
        await update.message.reply_text("Редактирование отменено.")
    return ConversationHandler.END


async def edit_cancel_cb(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    rem_id = context.user_data.get("edit_id")
    context.user_data.clear()
    row = draft_get(rem_id) if rem_id else None
    if row:
        await q.edit_message_text(
            format_reminder(row, context.application), reply_markup=kb_item(rem_id)
        )
    else:
        await q.edit_message_text("Редактирование отменено.")
    return ConversationHandler.END


async def edit_timeout(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Истёк таймаут бездействия в редактировании — просто закрываем диалог.
    Черновика тут нет (редактируется готовое напоминание), чистить нечего."""
    rem_id = context.user_data.get("edit_id")
    context.user_data.clear()
    if rem_id:
        log.info("Редактирование #%s закрыто по таймауту", rem_id)
    return ConversationHandler.END


def build_edit_handler() -> ConversationHandler:
    return ConversationHandler(
        entry_points=[CallbackQueryHandler(edit_open, pattern=r"^edit:\d+$")],
        states={
            E_MENU: [CallbackQueryHandler(edit_menu, pattern=r"^ed:(time|text|target|shift|back):")],
            E_TIME: [CallbackQueryHandler(edit_time, pattern=r"^time:")],
            E_TIME_MANUAL: [MessageHandler(filters.TEXT & ~filters.COMMAND, edit_time_manual)],
            E_TEXT: [MessageHandler(filters.TEXT & ~filters.COMMAND, edit_text)],
            E_TARGET: [CallbackQueryHandler(edit_target, pattern=r"^tg:")],
            E_SHIFT: [CallbackQueryHandler(edit_shift, pattern=r"^shift:")],
            E_SHIFT_MANUAL: [MessageHandler(filters.TEXT & ~filters.COMMAND, edit_shift_manual)],
            ConversationHandler.TIMEOUT: [
                MessageHandler(filters.ALL, edit_timeout),
                CallbackQueryHandler(edit_timeout),
            ],
        },
        fallbacks=[
            CommandHandler("cancel", edit_cancel),
            CallbackQueryHandler(edit_cancel_cb, pattern=r"^cancel$"),
        ],
        conversation_timeout=WIZARD_TIMEOUT,
        per_chat=False,
        per_user=True,
        per_message=False,
    )
