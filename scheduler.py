"""
Планирование и срабатывание напоминаний через JobQueue/APScheduler.
Зависит от config, db, drafts, keyboards (mention).
"""

import datetime as dt
from zoneinfo import ZoneInfo

from telegram.constants import ParseMode
from telegram.ext import Application, ContextTypes

from config import DEFAULT_TZ, log, fmt_local
from db import db, name_of
from drafts import draft_get
from keyboards import mention


def job_next_time(job):
    """Время следующего срабатывания джоба, устойчиво к версии PTB.
    PTB 21+ имеет Job.next_t; в более старых — берём next_run_time у
    нижележащего APScheduler-джоба. Возвращает datetime или None."""
    if job is None:
        return None
    # PTB 21+
    nxt = getattr(job, "next_t", None)
    if nxt is not None:
        return nxt
    # старые версии: достаём apscheduler.job.Job и его next_run_time
    aps = getattr(job, "job", None)
    return getattr(aps, "next_run_time", None)


def jobs_next_time(jobs):
    """Первое доступное время следующего запуска из списка джобов."""
    return job_next_time(jobs[0]) if jobs else None


async def fire(context: ContextTypes.DEFAULT_TYPE):
    rem_id = context.job.data["rem_id"]
    row = draft_get(rem_id)
    if row is None or not row["is_active"] or row["is_draft"]:
        return

    target = row["target"]
    if target == "all":
        con = db()
        members = con.execute(
            "SELECT user_id, first_name FROM users WHERE chat_id=?",
            (row["chat_id"],),
        ).fetchall()
        con.close()
        tags = " ".join(mention(m["user_id"], m["first_name"]) for m in members)
    elif target == "ids" and row["target_ids"]:
        ids = [int(x) for x in row["target_ids"].split(",") if x]
        tags = " ".join(mention(uid, name_of(uid, row["chat_id"])) for uid in ids)
    else:  # legacy 'self' или пусто
        tags = mention(row["creator_id"], name_of(row["creator_id"], row["chat_id"]))

    await context.bot.send_message(
        row["chat_id"],
        f"⏰ {tags}\nНапоминаю: {row['text']}",
        parse_mode=ParseMode.HTML,
    )
    log.info("Сработало #%s в чате %s (%s)", rem_id, row["chat_id"], row["kind"])

    if row["kind"] == "once":
        con = db()
        con.execute("UPDATE reminders SET is_active=0 WHERE id=?", (rem_id,))
        con.commit()
        con.close()


def schedule_reminder(app: Application, row):
    jq = app.job_queue
    name = f"rem_{row['id']}"
    for j in jq.get_jobs_by_name(name):
        j.schedule_removal()

    tz = ZoneInfo(row["tz"] or DEFAULT_TZ)

    if row["kind"] == "once":
        when = dt.datetime.fromisoformat(row["run_at"])
        if when.tzinfo is None:
            when = when.replace(tzinfo=tz)
        if when <= dt.datetime.now(tz=tz):
            return
        jq.run_once(fire, when=when, data={"rem_id": row["id"]}, name=name)

    elif row["kind"] == "repeat":
        hh, mm = (int(p) for p in row["at_time"].split(":"))
        at = dt.time(hour=hh, minute=mm, tzinfo=tz)

        if row["weekdays"]:
            days = tuple(int(d) for d in row["weekdays"].split(","))
            # PTB: 0=Sunday..6=Saturday; у нас 0=Пн..6=Вс — конвертируем
            ptb_days = tuple((d + 1) % 7 for d in days)
            jq.run_daily(
                fire, time=at, days=ptb_days,
                data={"rem_id": row["id"]}, name=name,
            )
        elif row["interval_sec"]:
            # каждые N дней — первый запуск в дату старта (если задана) в at_time,
            # иначе ближайшее подходящее время начиная с сегодня
            now = dt.datetime.now(tz=tz)
            start_date = row["start_date"] if "start_date" in row.keys() else None
            if start_date:
                first = dt.datetime.fromisoformat(start_date).replace(
                    hour=hh, minute=mm, second=0, microsecond=0, tzinfo=tz
                )
                # если дата старта с этим временем уже в прошлом — сдвигаем
                # вперёд кратно интервалу, чтобы попасть в будущее
                if first <= now:
                    step = dt.timedelta(seconds=row["interval_sec"])
                    while first <= now:
                        first += step
            else:
                first = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
                if first <= now:
                    first += dt.timedelta(days=1)
            jq.run_repeating(
                fire, interval=row["interval_sec"], first=first,
                data={"rem_id": row["id"]}, name=name,
            )
        else:
            jq.run_daily(fire, time=at, data={"rem_id": row["id"]}, name=name)

    # своя лог-строка вместо болтовни apscheduler — в локальной TZ
    jobs = jq.get_jobs_by_name(name)
    nxt = jobs_next_time(jobs)
    log.info("Запланировано #%s (%s), ближайшее: %s",
             row["id"], row["kind"], fmt_local(nxt))


def restore_jobs(app: Application):
    con = db()
    rows = con.execute(
        "SELECT * FROM reminders WHERE is_active=1 AND is_draft=0"
    ).fetchall()
    con.close()
    for row in rows:
        schedule_reminder(app, row)
    log.info("Восстановлено напоминаний: %d", len(rows))