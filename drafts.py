"""
Операции с записями напоминаний (включая черновики is_draft=1).
Зависит от config и db.
"""

from config import DEFAULT_TZ
from db import db


def draft_create(chat_id, creator_id):
    con = db()
    cur = con.execute(
        """INSERT INTO reminders(chat_id, creator_id, tz, is_active, is_draft)
           VALUES(?,?,?,0,1)""",
        (chat_id, creator_id, DEFAULT_TZ),
    )
    rem_id = cur.lastrowid
    con.commit()
    con.close()
    return rem_id


def draft_set(rem_id, **fields):
    if not fields:
        return
    cols = ", ".join(f"{k}=?" for k in fields)
    con = db()
    con.execute(
        f"UPDATE reminders SET {cols} WHERE id=?",
        (*fields.values(), rem_id),
    )
    con.commit()
    con.close()


def draft_get(rem_id):
    con = db()
    row = con.execute("SELECT * FROM reminders WHERE id=?", (rem_id,)).fetchone()
    con.close()
    return row


def draft_discard(rem_id):
    con = db()
    con.execute("DELETE FROM reminders WHERE id=? AND is_draft=1", (rem_id,))
    con.commit()
    con.close()


def draft_finalize(rem_id):
    con = db()
    con.execute(
        "UPDATE reminders SET is_draft=0, is_active=1 WHERE id=?", (rem_id,)
    )
    con.commit()
    con.close()


def finalize_targets(rem_id, selected: set, creator_id):
    """Преобразует набор выбора в поля БД (адресаты — это id людей или 'all')."""
    if "all" in selected:
        draft_set(rem_id, target="all", target_ids=None)
        return
    ids = sorted(x for x in selected if isinstance(x, int))
    if ids:
        draft_set(rem_id, target="ids", target_ids=",".join(str(i) for i in ids))
    else:
        # пустой выбор сюда не доходит (проверка в 'done'), но на всякий случай:
        draft_set(rem_id, target="ids", target_ids=str(creator_id))
