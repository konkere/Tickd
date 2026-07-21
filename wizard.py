"""
Визард создания напоминания (ConversationHandler).
"""

import datetime as dt
import re
from zoneinfo import ZoneInfo

import dateparser
from telegram import Update
from telegram.ext import (
    CommandHandler, CallbackQueryHandler, MessageHandler,
    ConversationHandler, ContextTypes, filters,
)

from config import (
    DEFAULT_TZ, log,
    S_KIND, S_DATE, S_TIME, S_PERIOD, S_WEEKDAYS, S_NDAYS,
    S_MONTHDAY, S_MONTHDAY_MANUAL, S_YEARDATE,
    S_STARTDATE, S_STARTDATE_MANUAL,
    S_TIME_MANUAL, S_DATE_MANUAL, S_TEXT, S_TARGET,
    CLEANUP_DELAY_SERVICE, CLEANUP_DELAY_SYSTEM, WIZARD_TIMEOUT, WEEKDAY_NAMES,
)
from db import remember_user
from drafts import (
    draft_create, draft_set, draft_get, draft_discard, draft_finalize,
    finalize_targets,
)
from access import is_allowed
from cleanup import schedule_delete, track_msg, purge_tracked
from formatting import plain_text, month_day_str, year_date_str
from keyboards import (
    KB_KIND, KB_DATE, KB_TIME, KB_PERIOD, KB_MONTHDAY, KB_STARTDATE,
    kb_weekdays, kb_target,
)
from scheduler import schedule_reminder


async def wiz_reply(update, context, text, **kwargs):
    """Реплика бота внутри визарда новым сообщением + трекинг для удаления."""
    msg = await update.message.reply_text(text, **kwargs)
    track_msg(context, msg.chat_id, msg.message_id)
    return msg


def track_user_msg(update, context):
    """Запомнить сообщение пользователя (ответ на шаг визарда) для удаления."""
    if update.message:
        track_msg(context, update.message.chat_id, update.message.message_id)


def parse_date(text: str):
    """Разбирает дату из строки. Сначала строгий формат ДД.ММ[.ГГГГ] своими
    силами (иначе dateparser принимает '03.07' за время 03:07!), затем — как
    запасной вариант — dateparser для свободных форм ('3 июля', 'завтра').
    Возвращает date или None. Если год не указан и дата уже прошла — берём
    следующий год."""
    text = text.strip()
    m = re.fullmatch(r"(\d{1,2})[.\-/](\d{1,2})(?:[.\-/](\d{2,4}))?", text)
    if m:
        day, month = int(m.group(1)), int(m.group(2))
        year = m.group(3)
        today = dt.date.today()
        if year:
            year = int(year)
            if year < 100:
                year += 2000
        else:
            year = today.year
        try:
            d = dt.date(year, month, day)
        except ValueError:
            return None
        # год не указан и дата уже прошла — переносим на следующий год
        if not m.group(3) and d < today:
            try:
                d = dt.date(year + 1, month, day)
            except ValueError:
                return None
        return d
    # свободная форма — отдаём dateparser
    parsed = dateparser.parse(
        text, languages=["ru"],
        settings={"DATE_ORDER": "DMY", "PREFER_DATES_FROM": "future"},
    )
    return parsed.date() if parsed else None


async def wiz_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    chat = update.effective_chat
    if not is_allowed(user.id):
        if chat.type == "private":
            await update.message.reply_text(f"Нет доступа. Твой ID: {user.id}")
        return ConversationHandler.END

    remember_user(chat.id, user)
    rem_id = draft_create(chat.id, user.id)
    context.user_data["draft_id"] = rem_id
    log.info("/remind: визард открыт пользователем %s в чате %s", user.id, chat.id)
    m = await update.message.reply_text("Что создаём?", reply_markup=KB_KIND)
    track_msg(context, m.chat_id, m.message_id)
    return S_KIND


async def wiz_cancel_cb(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    rem_id = context.user_data.get("draft_id")
    if rem_id:
        draft_discard(rem_id)
    chat_id = q.message.chat_id
    await purge_tracked(context)   # стираем всю возню, включая якорное сообщение
    context.user_data.clear()
    m = await context.bot.send_message(chat_id, "Отменено.")
    schedule_delete(context, m.chat_id, m.message_id, CLEANUP_DELAY_SYSTEM)
    return ConversationHandler.END


async def wiz_cancel_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    track_user_msg(update, context)
    rem_id = context.user_data.get("draft_id")
    if rem_id:
        draft_discard(rem_id)
    chat_id = update.message.chat_id
    await purge_tracked(context)
    context.user_data.clear()
    m = await context.bot.send_message(chat_id, "Отменено.")
    schedule_delete(context, m.chat_id, m.message_id, CLEANUP_DELAY_SYSTEM)
    return ConversationHandler.END


async def on_kind(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    kind = q.data.split(":")[1]
    rem_id = context.user_data["draft_id"]
    draft_set(rem_id, kind=kind)

    if kind == "once":
        await q.edit_message_text("На какой день?", reply_markup=KB_DATE)
        return S_DATE
    else:
        await q.edit_message_text("Как часто повторять?", reply_markup=KB_PERIOD)
        return S_PERIOD


# --- ветка ONCE -------------------------------------------------------
async def on_date(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    val = q.data.split(":")[1]

    if val == "manual":
        await q.edit_message_text(
            "Введи дату сообщением: ДД.ММ или ДД.ММ.ГГГГ\n(например 31.12)"
        )
        return S_DATE_MANUAL

    day = (dt.date.today() + dt.timedelta(days=int(val))).isoformat()
    context.user_data["date"] = day
    await q.edit_message_text("Во сколько?", reply_markup=KB_TIME)
    return S_TIME


async def on_date_manual(update: Update, context: ContextTypes.DEFAULT_TYPE):
    track_user_msg(update, context)
    d = parse_date(update.message.text)
    if d is None:
        await wiz_reply(update, context, "Не понял дату. Формат ДД.ММ, попробуй ещё:")
        return S_DATE_MANUAL
    context.user_data["date"] = d.isoformat()
    await wiz_reply(update, context, "Во сколько?", reply_markup=KB_TIME)
    return S_TIME


async def on_time(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    val = q.data.split(":", 1)[1]
    if val == "manual":
        await q.edit_message_text("Введи время сообщением в формате ЧЧ:ММ (например 08:30)")
        return S_TIME_MANUAL
    return await _apply_time(update, context, val, via_callback=True)


async def on_time_manual(update: Update, context: ContextTypes.DEFAULT_TYPE):
    track_user_msg(update, context)
    txt = update.message.text.strip()
    try:
        hh, mm = (int(p) for p in txt.replace(".", ":").split(":"))
        assert 0 <= hh < 24 and 0 <= mm < 60
    except Exception:
        await wiz_reply(update, context, "Формат ЧЧ:ММ. Попробуй ещё:")
        return S_TIME_MANUAL
    return await _apply_time(update, context, f"{hh:02d}:{mm:02d}", via_callback=False)


async def _apply_time(update, context, hhmm, via_callback):
    rem_id = context.user_data["draft_id"]
    row = draft_get(rem_id)

    async def reply(text, markup=None):
        if via_callback:
            await update.callback_query.edit_message_text(text, reply_markup=markup)
        else:
            m = await update.message.reply_text(text, reply_markup=markup)
            track_msg(context, m.chat_id, m.message_id)

    if row["kind"] == "once":
        date_str = context.user_data["date"]
        hh, mm = (int(p) for p in hhmm.split(":"))
        when = dt.datetime.fromisoformat(date_str).replace(hour=hh, minute=mm)
        tz = ZoneInfo(DEFAULT_TZ)
        when = when.replace(tzinfo=tz)
        if when <= dt.datetime.now(tz=tz):
            await reply("Это время уже прошло. Выбери день заново:", KB_DATE)
            return S_DATE
        draft_set(rem_id, run_at=when.isoformat())
    else:
        # для repeat сохраняем время и (если есть) дату старта «каждые N дней»
        fields = {"at_time": hhmm}
        if context.user_data.get("start_date"):
            fields["start_date"] = context.user_data["start_date"]
        draft_set(rem_id, **fields)

    await reply("Текст напоминания? Пришли сообщением.")
    return S_TEXT


# --- ветка REPEAT -----------------------------------------------------
async def on_period(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    period = q.data.split(":")[1]
    rem_id = context.user_data["draft_id"]

    if period == "daily":
        draft_set(rem_id, weekdays=None, interval_sec=None, month_day=None, year_date=None)
        await q.edit_message_text("Во сколько каждый день?", reply_markup=KB_TIME)
        return S_TIME
    elif period == "weekly":
        context.user_data["weekdays"] = set()
        await q.edit_message_text("Выбери дни недели:", reply_markup=kb_weekdays(set()))
        return S_WEEKDAYS
    elif period == "monthly":
        await q.edit_message_text("Какого числа каждый месяц?", reply_markup=KB_MONTHDAY)
        return S_MONTHDAY
    elif period == "yearly":
        await q.edit_message_text(
            "Какая дата? Пришли сообщением: ДД.ММ\n(например 14.07 или «8 марта»)"
        )
        return S_YEARDATE
    else:  # ndays
        await q.edit_message_text("Каждые сколько дней? Пришли число (например 3):")
        return S_NDAYS


async def on_weekdays(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    val = q.data.split(":")[1]
    selected = context.user_data.setdefault("weekdays", set())

    if val == "done":
        if not selected:
            await q.answer("Выбери хотя бы один день", show_alert=True)
            return S_WEEKDAYS
        rem_id = context.user_data["draft_id"]
        csv = ",".join(str(d) for d in sorted(selected))
        draft_set(rem_id, weekdays=csv, interval_sec=None, month_day=None, year_date=None)
        await q.edit_message_text("Во сколько?", reply_markup=KB_TIME)
        return S_TIME

    i = int(val)
    if i in selected:
        selected.remove(i)
    else:
        selected.add(i)
    await q.edit_message_reply_markup(reply_markup=kb_weekdays(selected))
    return S_WEEKDAYS


async def on_ndays(update: Update, context: ContextTypes.DEFAULT_TYPE):
    track_user_msg(update, context)
    try:
        n = int(update.message.text.strip())
        assert n >= 1
    except Exception:
        await wiz_reply(update, context, "Нужно целое число ≥ 1. Попробуй ещё:")
        return S_NDAYS
    rem_id = context.user_data["draft_id"]
    draft_set(rem_id, interval_sec=n * 86400, weekdays=None, month_day=None, year_date=None)
    # для «каждые N дней» нужна дата старта — спрашиваем
    await wiz_reply(update, context, "С какого дня начинаем?", reply_markup=KB_STARTDATE)
    return S_STARTDATE


def _apply_month_day(rem_id, md: int):
    """Сохраняет день месяца и обнуляет поля других видов периодики."""
    draft_set(rem_id, month_day=md, weekdays=None, interval_sec=None, year_date=None)


async def on_monthday(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    val = q.data.split(":")[1]
    if val == "manual":
        await q.edit_message_text(
            "Введи число месяца сообщением (от 1 до 31, например 20):"
        )
        return S_MONTHDAY_MANUAL
    md = int(val)
    _apply_month_day(context.user_data["draft_id"], md)
    await q.edit_message_text(
        f"Ок, {month_day_str(md)}. Во сколько?", reply_markup=KB_TIME
    )
    return S_TIME


async def on_monthday_manual(update: Update, context: ContextTypes.DEFAULT_TYPE):
    track_user_msg(update, context)
    try:
        md = int(update.message.text.strip())
        assert 1 <= md <= 31
    except Exception:
        await wiz_reply(update, context, "Нужно число от 1 до 31. Попробуй ещё:")
        return S_MONTHDAY_MANUAL
    _apply_month_day(context.user_data["draft_id"], md)
    hint = ""
    if md >= 29:
        hint = "\n(в коротких месяцах сработает в последний день)"
    await wiz_reply(
        update, context,
        f"Ок, {month_day_str(md)}.{hint} Во сколько?", reply_markup=KB_TIME,
    )
    return S_TIME


async def on_yeardate(update: Update, context: ContextTypes.DEFAULT_TYPE):
    track_user_msg(update, context)
    text = update.message.text.strip()
    # Сначала разбираем ДД.ММ сами через високосный опорный год: parse_date
    # валидирует дату текущим годом и отверг бы 29.02 в невисокосный.
    m = re.fullmatch(r"(\d{1,2})[.\-/](\d{1,2})(?:[.\-/]\d{2,4})?", text)
    if m:
        day, month = int(m.group(1)), int(m.group(2))
        try:
            dt.date(2024, month, day)   # 2024 високосный: 29.02 проходит
        except ValueError:
            day = None
    else:
        d = parse_date(text)            # свободные формы: «8 марта» и т.п.
        day, month = (d.day, d.month) if d else (None, None)
    if day is None:
        await wiz_reply(update, context, "Не понял дату. Формат ДД.ММ, попробуй ещё:")
        return S_YEARDATE
    # год из ввода не важен — напоминание ежегодное, храним только MM-DD
    draft_set(
        context.user_data["draft_id"],
        year_date=f"{month:02d}-{day:02d}",
        weekdays=None, interval_sec=None, month_day=None,
    )
    hint = ""
    if (month, day) == (2, 29):
        hint = "\n(в невисокосные годы сработает 28.02)"
    await wiz_reply(
        update, context,
        f"Ок, каждый год {day:02d}.{month:02d}.{hint} Во сколько?",
        reply_markup=KB_TIME,
    )
    return S_TIME


async def on_startdate(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    val = q.data.split(":")[1]
    if val == "manual":
        await q.edit_message_text(
            "Введи дату старта сообщением: ДД.ММ или ДД.ММ.ГГГГ\n(например 01.08)"
        )
        return S_STARTDATE_MANUAL
    day = (dt.date.today() + dt.timedelta(days=int(val))).isoformat()
    context.user_data["start_date"] = day
    await q.edit_message_text("Во сколько?", reply_markup=KB_TIME)
    return S_TIME


async def on_startdate_manual(update: Update, context: ContextTypes.DEFAULT_TYPE):
    track_user_msg(update, context)
    d = parse_date(update.message.text)
    if d is None:
        await wiz_reply(update, context, "Не понял дату. Формат ДД.ММ, попробуй ещё:")
        return S_STARTDATE_MANUAL
    context.user_data["start_date"] = d.isoformat()
    await wiz_reply(update, context, "Во сколько?", reply_markup=KB_TIME)
    return S_TIME


# --- общий хвост: текст и адресаты ------------------------------------
async def on_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    track_user_msg(update, context)
    rem_id = context.user_data["draft_id"]
    # text_html сохраняет разметку (болд/курсив/ссылки) — отправляем потом как HTML
    draft_set(rem_id, text=(update.message.text_html or "").strip())
    # в личке адресат всегда сам пользователь — без шага выбора
    if update.effective_chat.type == "private":
        draft_set(rem_id, target="ids", target_ids=str(update.effective_user.id))
        return await _finish(update, context, via_callback=False)
    context.user_data["targets"] = set()
    m = await update.message.reply_text(
        "Кому напоминать? Можно выбрать несколько.",
        reply_markup=kb_target(update.effective_chat.id, set(), update.effective_user.id),
    )
    track_msg(context, m.chat_id, m.message_id)
    return S_TARGET


async def on_target(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    val = q.data.split(":")[1]
    rem_id = context.user_data["draft_id"]
    selected = context.user_data.setdefault("targets", set())
    creator_id = update.effective_user.id

    if val == "done":
        if not selected:
            await q.answer("Выбери хотя бы одного", show_alert=True)
            return S_TARGET
        await q.answer()
        finalize_targets(rem_id, selected, creator_id)
        return await _finish(update, context, via_callback=True)

    await q.answer()
    if val == "all":
        # «всех» — эксклюзивно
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
    return S_TARGET


async def _finish(update, context, via_callback):
    rem_id = context.user_data["draft_id"]
    draft_finalize(rem_id)
    row = draft_get(rem_id)
    schedule_reminder(context.application, row)
    log.info(
        "Создано #%s (%s) пользователем %s в чате %s",
        rem_id, row["kind"], update.effective_user.id, row["chat_id"],
    )

    preview = plain_text(row["text"])
    if row["kind"] == "once":
        when = dt.datetime.fromisoformat(row["run_at"]).strftime("%d.%m в %H:%M")
        summary = f"📌 Разовое #{rem_id}\n{when}\n{preview}"
    else:
        month_day = row["month_day"] if "month_day" in row.keys() else None
        year_date = row["year_date"] if "year_date" in row.keys() else None
        if row["weekdays"]:
            days = ",".join(WEEKDAY_NAMES[int(d)] for d in row["weekdays"].split(","))
            sched = f"{days} в {row['at_time']}"
        elif month_day:
            sched = f"{month_day_str(month_day)} в {row['at_time']}"
        elif year_date:
            sched = f"каждый год {year_date_str(year_date)} в {row['at_time']}"
        elif row["interval_sec"]:
            sched = f"каждые {row['interval_sec'] // 86400} дн в {row['at_time']}"
            if "start_date" in row.keys() and row["start_date"]:
                sd = dt.datetime.fromisoformat(row["start_date"]).strftime("%d.%m")
                sched += f", старт {sd}"
        else:
            sched = f"ежедневно в {row['at_time']}"
        summary = f"🔁 Периодическое #{rem_id}\n{sched}\n{preview}"

    text = "✅ Готово!\n\n" + summary
    # стираем всю переписку-черновик визарда разом (читает _wiz_msgs из user_data)
    await purge_tracked(context)
    context.user_data.clear()
    # финальное «Готово» — отдельным сообщением с обычным 5-мин авто-удалением
    m = await context.bot.send_message(row["chat_id"], text)
    schedule_delete(context, m.chat_id, m.message_id, CLEANUP_DELAY_SERVICE)
    return ConversationHandler.END


async def wiz_timeout(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Истёк таймаут бездействия: удаляем черновик и всю возню визарда."""
    rem_id = context.user_data.get("draft_id")
    if rem_id:
        draft_discard(rem_id)
        log.info("Визард #%s заброшен (таймаут), черновик удалён", rem_id)
    chat_id = None
    if context.user_data.get("_wiz_msgs"):
        chat_id = context.user_data["_wiz_msgs"][0][0]
    await purge_tracked(context)
    context.user_data.clear()
    if chat_id is not None:
        m = await context.bot.send_message(
            chat_id, "⌛ Создание напоминания отменено из-за бездействия."
        )
        schedule_delete(context, m.chat_id, m.message_id, CLEANUP_DELAY_SYSTEM)
    return ConversationHandler.END


def build_wizard() -> ConversationHandler:
    return ConversationHandler(
        entry_points=[CommandHandler("remind", wiz_start)],
        states={
            S_KIND: [CallbackQueryHandler(on_kind, pattern=r"^kind:")],
            S_DATE: [CallbackQueryHandler(on_date, pattern=r"^date:")],
            S_DATE_MANUAL: [MessageHandler(filters.TEXT & ~filters.COMMAND, on_date_manual)],
            S_TIME: [CallbackQueryHandler(on_time, pattern=r"^time:")],
            S_TIME_MANUAL: [MessageHandler(filters.TEXT & ~filters.COMMAND, on_time_manual)],
            S_PERIOD: [CallbackQueryHandler(on_period, pattern=r"^period:")],
            S_WEEKDAYS: [CallbackQueryHandler(on_weekdays, pattern=r"^wd:")],
            S_NDAYS: [MessageHandler(filters.TEXT & ~filters.COMMAND, on_ndays)],
            S_MONTHDAY: [CallbackQueryHandler(on_monthday, pattern=r"^md:")],
            S_MONTHDAY_MANUAL: [MessageHandler(filters.TEXT & ~filters.COMMAND, on_monthday_manual)],
            S_YEARDATE: [MessageHandler(filters.TEXT & ~filters.COMMAND, on_yeardate)],
            S_STARTDATE: [CallbackQueryHandler(on_startdate, pattern=r"^sd:")],
            S_STARTDATE_MANUAL: [MessageHandler(filters.TEXT & ~filters.COMMAND, on_startdate_manual)],
            S_TEXT: [MessageHandler(filters.TEXT & ~filters.COMMAND, on_text)],
            S_TARGET: [CallbackQueryHandler(on_target, pattern=r"^tg:")],
            ConversationHandler.TIMEOUT: [
                MessageHandler(filters.ALL, wiz_timeout),
                CallbackQueryHandler(wiz_timeout),
            ],
        },
        fallbacks=[
            CallbackQueryHandler(wiz_cancel_cb, pattern=r"^cancel$"),
            CommandHandler("cancel", wiz_cancel_cmd),
        ],
        conversation_timeout=WIZARD_TIMEOUT,
        # в группах визард ведём пер-юзер, чтобы двое могли создавать параллельно
        per_chat=False,
        per_user=True,
        per_message=False,
    )
