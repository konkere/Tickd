"""
Планирование и срабатывание напоминаний через JobQueue/APScheduler.
Зависит от config, db, drafts, keyboards (mention).
"""

import calendar
import datetime as dt
from zoneinfo import ZoneInfo

from telegram.constants import ParseMode
from telegram.ext import Application, ContextTypes

from config import DEFAULT_TZ, CATCHUP_WINDOW_HOURS, log, fmt_local
from db import db, name_of
from drafts import draft_get
from keyboards import mention


def _save_next_run(rem_id, when: dt.datetime | None):
    """Запоминает в БД расчётное время следующего срабатывания —
    по нему при старте определяем пропуски за время простоя."""
    # Отсутствие времени в очереди не отменяет сохранённый срок.
    # У разового напоминания очищаем его вместе с деактивацией.
    if when is None:
        return
    con = db()
    con.execute(
        "UPDATE reminders SET next_run_at=? WHERE id=?",
        (when.isoformat(), rem_id),
    )
    con.commit()
    con.close()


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
    aps = getattr(job, "job", None)
    if getattr(aps, "pending", False):
        # В post_init JobQueue ещё не запущена. Используем тот же триггер,
        # которым APScheduler вычислит первый срок при старте.
        return aps.trigger.get_next_fire_time(None, dt.datetime.now(dt.timezone.utc))
    return getattr(aps, "next_run_time", None)


def jobs_next_time(jobs):
    """Ближайшее время следующего запуска из списка джобов (их может быть
    несколько: у monthly-напоминаний есть страховочный джоб)."""
    times = []
    for job in jobs:
        if job.data.get("catchup"):
            continue
        when = job_next_time(job)
        day = job.data.get("fallback_for_day")
        # В длинном месяце страховочный запуск ничего не отправит.
        # Не сохраняем его как основание для последующей досылки.
        while day and when and when.day >= day:
            when = job.job.trigger.get_next_fire_time(when, when)
        if when is not None:
            times.append(when)
    return min(times) if times else None


def next_annual_run(year_date: str, hh: int, mm: int, tz) -> dt.datetime:
    """Ближайшее будущее срабатывание ежегодной даты 'MM-DD' в hh:mm.
    29.02 в невисокосный год превращается в 28.02."""
    month, day = (int(p) for p in year_date.split("-"))
    now = dt.datetime.now(tz=tz)
    for year in (now.year, now.year + 1, now.year + 2):
        try:
            cand = dt.datetime(year, month, day, hh, mm, tzinfo=tz)
        except ValueError:  # 29 февраля в невисокосный год
            cand = dt.datetime(year, 2, 28, hh, mm, tzinfo=tz)
        if cand > now:
            return cand
    raise AssertionError("unreachable")  # кандидат в year+1 всегда в будущем


async def fire(context: ContextTypes.DEFAULT_TYPE):
    rem_id = context.job.data["rem_id"]
    row = draft_get(rem_id)
    if row is None or not row["is_active"] or row["is_draft"]:
        return

    # Страховочный джоб для «каждое 29/30/31-е»: он стоит на последний день
    # месяца и нужен только когда самого числа в месяце нет (иначе уже
    # сработал/сработает основной джоб) — в остальных случаях молчим.
    if context.job.data.get("fallback_for_day"):
        tz = ZoneInfo(row["tz"] or DEFAULT_TZ)
        today = dt.datetime.now(tz=tz).date()
        days_in_month = calendar.monthrange(today.year, today.month)[1]
        if days_in_month >= row["month_day"]:
            return

    target = row["target"]
    if target == "all":
        con = db()
        members = con.execute(
            "SELECT user_id, first_name FROM users WHERE chat_id=?",
            (row["chat_id"],),
        ).fetchall()
        con.close()
        tags = ", ".join(mention(m["user_id"], m["first_name"]) for m in members)
    elif target == "ids" and row["target_ids"]:
        ids = [int(x) for x in row["target_ids"].split(",") if x]
        tags = ", ".join(mention(uid, name_of(uid, row["chat_id"])) for uid in ids)
    else:  # legacy 'self' или пусто
        tags = mention(row["creator_id"], name_of(row["creator_id"], row["chat_id"]))

    catchup = context.job.data.get("catchup", False)
    note = "Напоминаю (пропущено во время простоя бота)" if catchup else "Напоминаю"
    await context.bot.send_message(
        row["chat_id"],
        f"⏰ {tags}\n{note}: {row['text']}",
        parse_mode=ParseMode.HTML,
    )
    log.info("Сработало #%s в чате %s (%s%s)",
             rem_id, row["chat_id"], row["kind"], ", догон" if catchup else "")

    if row["kind"] == "once":
        con = db()
        con.execute(
            "UPDATE reminders SET is_active=0, next_run_at=NULL WHERE id=?",
            (rem_id,),
        )
        con.commit()
        con.close()
    elif "year_date" in row.keys() and row["year_date"]:
        # ежегодные живут на run_once — после срабатывания планируем следующий
        # год (next_annual_run от «сейчас» даст дату через год)
        schedule_reminder(context.application, row)
    else:
        # периодические PTB перепланирует сам — фиксируем новое расчётное
        # время в БД (без учёта одноразового догоняющего джоба)
        jobs = context.application.job_queue.get_jobs_by_name(f"rem_{rem_id}")
        _save_next_run(rem_id, jobs_next_time(jobs))


def deactivate_reminder(app: Application, chat_id, rem_id) -> bool:
    """Повтор команды или нажатия старой кнопки не удаляет запись дважды."""
    con = db()
    try:
        changed = con.execute(
            "UPDATE reminders SET is_active=0 "
            "WHERE id=? AND chat_id=? AND is_active=1 AND is_draft=0",
            (rem_id, chat_id),
        ).rowcount
        con.commit()
    finally:
        con.close()
    if not changed:
        return False
    for job in app.job_queue.get_jobs_by_name(f"rem_{rem_id}"):
        job.schedule_removal()
    return True


def schedule_reminder(app: Application, row, *, save_next=True):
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

        month_day = row["month_day"] if "month_day" in row.keys() else None
        year_date = row["year_date"] if "year_date" in row.keys() else None

        if year_date:
            # у PTB нет run_yearly — ставим run_once на ближайшее вхождение
            # даты, а после срабатывания fire перепланирует на следующий год
            when = next_annual_run(year_date, hh, mm, tz)
            jq.run_once(fire, when=when, data={"rem_id": row["id"]}, name=name)
        elif month_day:
            # -1 = последний день месяца, PTB понимает нативно
            jq.run_monthly(
                fire, when=at, day=month_day,
                data={"rem_id": row["id"]}, name=name,
            )
            # PTB пропускает месяц целиком, если в нём нет такого числа
            # (напр. 31-е в апреле). Для 29-31 добавляем страховку на последний
            # день месяца — fire сам решит, срабатывать ли (см. выше).
            if month_day >= 29:
                jq.run_monthly(
                    fire, when=at, day=-1,
                    data={"rem_id": row["id"], "fallback_for_day": month_day},
                    name=name,
                )
        elif row["weekdays"]:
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
    if save_next:
        _save_next_run(row["id"], nxt)
    log.info("Запланировано #%s (%s), ближайшее: %s",
             row["id"], row["kind"], fmt_local(nxt))


def restore_jobs(app: Application):
    con = db()
    rows = con.execute(
        "SELECT * FROM reminders WHERE is_active=1 AND is_draft=0"
    ).fetchall()
    con.close()

    window = dt.timedelta(hours=CATCHUP_WINDOW_HOURS)
    caught_up = expired = 0

    for row in rows:
        # запомненное расчётное время ДО перепланирования (оно его перезапишет);
        # для once без next_run_at (записи до апдейта) берём run_at
        saved = row["next_run_at"] if "next_run_at" in row.keys() else None
        if saved is None and row["kind"] == "once":
            saved = row["run_at"]
        tz = ZoneInfo(row["tz"] or DEFAULT_TZ)
        missed_at = None
        if saved:
            when = dt.datetime.fromisoformat(saved)
            if when.tzinfo is None:
                when = when.replace(tzinfo=tz)
            # В старой БД для 29–30-го мог сохраниться холостой запуск
            # в конце длинного месяца. Фактический день не бывает позже
            # заданного: в коротком месяце он сдвигается только назад.
            day = row["month_day"]
            unused_fallback = (row["kind"] == "repeat" and day in (29, 30)
                               and when.astimezone(tz).day > day)
            if not unused_fallback and when < dt.datetime.now(tz=tz):
                missed_at = when

        catchup = (missed_at is not None and CATCHUP_WINDOW_HOURS > 0
                   and dt.datetime.now(tz=tz) - missed_at <= window)
        # До успешной отправки сохраняем пропущенный срок. Иначе рестарт
        # между постановкой досылки и fire потеряет её.
        schedule_reminder(app, row, save_next=not catchup)
        if catchup:
            # пропуск свежий — досылаем с пометкой сразу после старта
            app.job_queue.run_once(
                fire, when=dt.timedelta(seconds=5 + caught_up * 2),
                data={"rem_id": row["id"], "catchup": True},
                name=f"rem_{row['id']}",
            )
            caught_up += 1
            log.info("Догон #%s: пропущено %s", row["id"], fmt_local(missed_at))
        elif missed_at is not None and row["kind"] == "once":
            # разовое протухло за пределами окна — деактивируем, чтобы не
            # висело вечным «активным» без джоба
            con = db()
            con.execute(
                "UPDATE reminders SET is_active=0, next_run_at=NULL WHERE id=?",
                (row["id"],),
            )
            con.commit()
            con.close()
            expired += 1
            log.info("Разовое #%s истекло во время простоя (%s) — деактивировано",
                     row["id"], fmt_local(missed_at))

    log.info("Восстановлено напоминаний: %d (догоняем: %d, истекло разовых: %d)",
             len(rows), caught_up, expired)
