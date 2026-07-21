"""
Слой БД: подключение, инициализация схемы, миграции, операции с users.
Зависит только от config.
"""

import sqlite3

from config import DB_PATH


def db():
    con = sqlite3.connect(DB_PATH)
    con.row_factory = sqlite3.Row
    return con


def init_db():
    con = db()
    con.executescript(
        """
        CREATE TABLE IF NOT EXISTS users (
            user_id    INTEGER,
            chat_id    INTEGER,
            username   TEXT,
            first_name TEXT,
            PRIMARY KEY (user_id, chat_id)
        );

        CREATE TABLE IF NOT EXISTS reminders (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            chat_id       INTEGER NOT NULL,
            creator_id    INTEGER NOT NULL,
            text          TEXT,
            kind          TEXT,               -- 'once' | 'repeat'
            run_at        TEXT,               -- ISO datetime для 'once'
            interval_sec  INTEGER,            -- период в секундах для 'repeat'
            weekdays      TEXT,               -- CSV дней недели 0-6 (для weekly)
            month_day     INTEGER,            -- день месяца 1-31 или -1 (последний)
            year_date     TEXT,               -- 'MM-DD' для ежегодных
            next_run_at   TEXT,               -- ISO ближайшего срабатывания (для догона)
            at_time       TEXT,               -- 'HH:MM' для repeat
            start_date    TEXT,               -- ISO date: старт для 'каждые N дней'
            target        TEXT,               -- 'self' | 'all' | 'ids'
            target_ids    TEXT,               -- CSV user_id адресатов (для target='ids')
            tz            TEXT,
            is_active     INTEGER NOT NULL DEFAULT 1,
            is_draft      INTEGER NOT NULL DEFAULT 0
        );

        CREATE TABLE IF NOT EXISTS allowlist (
            user_id    INTEGER PRIMARY KEY,
            note       TEXT,
            added_by   INTEGER,
            added_at   TEXT
        );

        CREATE TABLE IF NOT EXISTS settings (
            chat_id    INTEGER PRIMARY KEY,
            cleanup    INTEGER          -- 1/0; NULL = брать CLEANUP_DEFAULT
        );
        """
    )
    # Миграции для существующих БД (CREATE IF NOT EXISTS не добавляет колонки).
    cols = {r["name"] for r in con.execute("PRAGMA table_info(reminders)").fetchall()}
    if "target_ids" not in cols:
        con.execute("ALTER TABLE reminders ADD COLUMN target_ids TEXT")
    if "start_date" not in cols:
        con.execute("ALTER TABLE reminders ADD COLUMN start_date TEXT")
    if "month_day" not in cols:
        con.execute("ALTER TABLE reminders ADD COLUMN month_day INTEGER")
    if "year_date" not in cols:
        con.execute("ALTER TABLE reminders ADD COLUMN year_date TEXT")
    if "next_run_at" not in cols:
        con.execute("ALTER TABLE reminders ADD COLUMN next_run_at TEXT")
    con.commit()
    con.close()


def remember_user(chat_id, user):
    if user is None:
        return
    con = db()
    con.execute(
        """INSERT INTO users(user_id, chat_id, username, first_name)
           VALUES(?,?,?,?)
           ON CONFLICT(user_id, chat_id) DO UPDATE SET
             username=excluded.username, first_name=excluded.first_name""",
        (user.id, chat_id, user.username, user.first_name),
    )
    con.commit()
    con.close()


def chat_members(chat_id):
    """Известные боту участники чата (кого он «видел»)."""
    con = db()
    rows = con.execute(
        "SELECT user_id, first_name FROM users WHERE chat_id=? ORDER BY first_name",
        (chat_id,),
    ).fetchall()
    con.close()
    return rows


def name_of(uid, chat_id):
    """Имя пользователя в чате; если неизвестно — строковый id."""
    con = db()
    u = con.execute(
        "SELECT first_name FROM users WHERE user_id=? AND chat_id=?",
        (uid, chat_id),
    ).fetchone()
    con.close()
    return u["first_name"] if u and u["first_name"] else str(uid)
