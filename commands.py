"""
Команды и фоновые хендлеры: start/list/del/whoami, allowlist,
cleanup, удаление системных сообщений и команд, track участников.
"""

import datetime as dt

from telegram import Update
from telegram.ext import ContextTypes

from config import (
    ADMIN_IDS, CLEANUP_DELAY_SYSTEM, CLEANUP_DELAY_SERVICE, log,
)
from db import db, remember_user
from access import is_admin, restricted, admin_only
from cleanup import cleanup_enabled, cleanup_set, schedule_delete, service_reply
from formatting import format_reminder, format_line
from keyboards import kb_item, kb_list, PAGE_SIZE


# ----------------------------------------------------------------------
# Простые команды
# ----------------------------------------------------------------------
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    remember_user(update.effective_chat.id, update.effective_user)
    u = update.effective_user
    base = (
        "Привет! Я Tickd — бот напоминаний.\n\n"
        "/remind — создать напоминание (кнопками)\n"
        "/list — список (с кнопками изменить/удалить)\n"
        "/del <id> — удалить\n"
        "/whoami — мой ID и роль"
    )
    admin = (
        "\n\n— Команды админа —\n"
        "/allow <id> [пометка] — дать доступ (можно reply'ем)\n"
        "/disallow <id> — забрать доступ\n"
        "/allowlist — кто имеет доступ\n"
        "/cleanup on|off — авточистка чата"
    )
    await service_reply(update, context, base + (admin if (u and is_admin(u.id)) else ""))


def build_list(chat_id, app, page=1):
    """Готовит (текст, клавиатура) для страницы списка напоминаний чата.
    page — номер страницы с 1. Возвращает (None, None), если активных нет."""
    con = db()
    rows = con.execute(
        "SELECT * FROM reminders WHERE chat_id=? AND is_active=1 AND is_draft=0 ORDER BY id",
        (chat_id,),
    ).fetchall()
    con.close()
    if not rows:
        return None, None

    total = len(rows)
    total_pages = (total + PAGE_SIZE - 1) // PAGE_SIZE
    page = max(1, min(page, total_pages))          # зажимаем в границы
    start = (page - 1) * PAGE_SIZE                  # индекс первого на странице
    page_rows = rows[start:start + PAGE_SIZE]
    start_pos = start + 1                           # сквозной номер первого пункта

    lines = [
        format_line(r, start_pos + i, app)
        for i, r in enumerate(page_rows)
    ]
    if total_pages > 1:
        header = (f"📋 Напоминаний: {total} · стр {page}/{total_pages}\n"
                  f"Нажми номер, чтобы открыть.\n\n")
    else:
        header = f"📋 Напоминаний: {total}\nНажми номер, чтобы открыть.\n\n"

    ids = [r["id"] for r in page_rows]
    markup = kb_list(ids, page, total_pages, start_pos)
    return header + "\n".join(lines), markup


@restricted
async def list_reminders(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat = update.effective_chat
    text, markup = build_list(chat.id, context.application, page=1)
    if text is None:
        await service_reply(update, context, "Активных напоминаний нет.")
        return
    # ОДНО сообщение с пагинацией — не упираемся ни в лимит сообщений,
    # ни в лимит длины: на странице максимум PAGE_SIZE пунктов.
    m = await update.message.reply_text(text, reply_markup=markup)
    schedule_delete(context, m.chat_id, m.message_id, CLEANUP_DELAY_SERVICE)


async def list_back(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Кнопка «К списку» из карточки — возвращаем список (первую страницу)."""
    q = update.callback_query
    await q.answer()
    text, markup = build_list(update.effective_chat.id, context.application, page=1)
    if text is None:
        await q.edit_message_text("Активных напоминаний нет.")
        return
    await q.edit_message_text(text, reply_markup=markup)


async def list_page(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Навигация по страницам: callback 'page:<n>'."""
    q = update.callback_query
    await q.answer()
    page = int(q.data.split(":")[1])
    text, markup = build_list(update.effective_chat.id, context.application, page=page)
    if text is None:
        await q.edit_message_text("Активных напоминаний нет.")
        return
    await q.edit_message_text(text, reply_markup=markup)


async def list_noop(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Заглушка для неактивных кнопок навигации (·, счётчик страниц)."""
    await update.callback_query.answer()


@restricted
async def delete(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat = update.effective_chat
    if not context.args:
        await service_reply(update, context, "Формат: /del <id>")
        return
    try:
        rem_id = int(context.args[0])
    except ValueError:
        await service_reply(update, context, "id — число")
        return
    con = db()
    row = con.execute(
        "SELECT * FROM reminders WHERE id=? AND chat_id=? AND is_active=1 AND is_draft=0",
        (rem_id, chat.id),
    ).fetchone()
    if row is None:
        con.close()
        await service_reply(update, context, "Не нашёл такое.")
        return
    con.execute("UPDATE reminders SET is_active=0 WHERE id=?", (rem_id,))
    con.commit()
    con.close()
    for j in context.application.job_queue.get_jobs_by_name(f"rem_{rem_id}"):
        j.schedule_removal()
    await service_reply(update, context, f"Удалил #{rem_id}.")


@restricted
async def whoami(update: Update, context: ContextTypes.DEFAULT_TYPE):
    u = update.effective_user
    role = "админ" if is_admin(u.id) else "allowlist"
    await service_reply(update, context, f"Твой ID: {u.id}\nРоль: {role}")


# ----------------------------------------------------------------------
# Allowlist (только админы)
# ----------------------------------------------------------------------
def _parse_target_id(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if context.args:
        try:
            return int(context.args[0])
        except ValueError:
            return None
    if update.message and update.message.reply_to_message:
        return update.message.reply_to_message.from_user.id
    return None


@admin_only
async def allow_add(update: Update, context: ContextTypes.DEFAULT_TYPE):
    target = _parse_target_id(update, context)
    if target is None:
        await service_reply(
            update, context,
            "Формат: /allow <user_id> [пометка]\n"
            "или ответь /allow на сообщение нужного человека."
        )
        return
    note = " ".join(context.args[1:]) if len(context.args) > 1 else None
    if note is None and update.message.reply_to_message:
        note = update.message.reply_to_message.from_user.first_name
    con = db()
    con.execute(
        """INSERT INTO allowlist(user_id, note, added_by, added_at)
           VALUES(?,?,?,?)
           ON CONFLICT(user_id) DO UPDATE SET
             note=excluded.note, added_by=excluded.added_by, added_at=excluded.added_at""",
        (target, note, update.effective_user.id,
         dt.datetime.now().isoformat(timespec="seconds")),
    )
    con.commit()
    con.close()
    await service_reply(
        update, context,
        f"Добавил {target} в allowlist" + (f" ({note})" if note else "") + "."
    )


@admin_only
async def allow_del(update: Update, context: ContextTypes.DEFAULT_TYPE):
    target = _parse_target_id(update, context)
    if target is None:
        await service_reply(
            update, context,
            "Формат: /disallow <user_id>\nили ответь /disallow на сообщение человека."
        )
        return
    con = db()
    cur = con.execute("DELETE FROM allowlist WHERE user_id=?", (target,))
    con.commit()
    con.close()
    if cur.rowcount:
        await service_reply(update, context, f"Убрал {target} из allowlist.")
    else:
        await service_reply(update, context, f"{target} и так не было в allowlist.")


@admin_only
async def allow_list(update: Update, context: ContextTypes.DEFAULT_TYPE):
    con = db()
    rows = con.execute("SELECT user_id, note FROM allowlist ORDER BY user_id").fetchall()
    con.close()
    lines = []
    if ADMIN_IDS:
        lines.append("👑 Админы (.env): " + ", ".join(str(a) for a in sorted(ADMIN_IDS)))
    if rows:
        lines.append("✅ Allowlist:")
        for r in rows:
            lines.append(f"  {r['user_id']}" + (f" — {r['note']}" if r["note"] else ""))
    else:
        lines.append("✅ Allowlist пуст.")
    await service_reply(update, context, "\n".join(lines))


# ----------------------------------------------------------------------
# Авточистка: команда и фоновые удаления
# ----------------------------------------------------------------------
@admin_only
async def cleanup_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    arg = (context.args[0].lower() if context.args else "")
    if arg in ("on", "вкл", "1"):
        cleanup_set(chat_id, True)
        await service_reply(
            update, context,
            "🧹 Авточистка включена. Системные сообщения и служебная переписка "
            "будут удаляться (системные ~30 сек, ответы бота ~5 мин). "
            "Напоминания и сообщения людей не трогаю.\n\n"
            "Важно: дай боту право «Удаление сообщений» в настройках группы."
        )
    elif arg in ("off", "выкл", "0"):
        cleanup_set(chat_id, False)
        await service_reply(update, context, "🧹 Авточистка выключена.")
    else:
        state = "включена" if cleanup_enabled(chat_id) else "выключена"
        await service_reply(
            update, context,
            f"Авточистка сейчас {state}.\n"
            "Команды: /cleanup on — включить, /cleanup off — выключить."
        )


async def on_system_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Системные сообщения (вход/выход, смена темы/фото и т.п.) — на быстрое удаление."""
    msg = update.effective_message
    if msg is None:
        return
    schedule_delete(context, msg.chat_id, msg.message_id, CLEANUP_DELAY_SYSTEM)


async def on_user_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Сообщения-команды пользователя (/...) — служебные, удаляем через 5 минут.
    Обычные реплики людей сюда не попадают (нет ведущего слэша)."""
    msg = update.effective_message
    if msg is None:
        return
    schedule_delete(context, msg.chat_id, msg.message_id, CLEANUP_DELAY_SERVICE)


async def track(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user and update.effective_chat:
        remember_user(update.effective_chat.id, update.effective_user)
