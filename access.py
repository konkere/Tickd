"""
Контроль доступа: admin (из .env) и allowlist (в БД), декораторы.
Зависит от config и db.
"""

import functools

from telegram import Update
from telegram.ext import ContextTypes

from config import ADMIN_IDS
from db import db
from cleanup import service_reply


def is_allowed(user_id: int) -> bool:
    if user_id in ADMIN_IDS:
        return True
    con = db()
    row = con.execute(
        "SELECT 1 FROM allowlist WHERE user_id=?", (user_id,)
    ).fetchone()
    con.close()
    return row is not None


def is_admin(user_id: int) -> bool:
    return user_id in ADMIN_IDS


def restricted(func):
    @functools.wraps(func)
    async def wrapper(update: Update, context: ContextTypes.DEFAULT_TYPE):
        user = update.effective_user
        if user is None or not is_allowed(user.id):
            if update.effective_chat and update.effective_chat.type == "private":
                await service_reply(
                    update, context,
                    "Нет доступа. Попроси админа добавить твой ID в allowlist.\n"
                    f"Твой ID: {user.id if user else '—'}"
                )
            return
        return await func(update, context)

    return wrapper


def admin_only(func):
    @functools.wraps(func)
    async def wrapper(update: Update, context: ContextTypes.DEFAULT_TYPE):
        user = update.effective_user
        if user is None or not is_admin(user.id):
            await service_reply(update, context, "Эта команда только для админов.")
            return
        return await func(update, context)

    return wrapper
