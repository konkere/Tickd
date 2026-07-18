"""
Форматирование напоминаний для отображения.
Зависит от config и db.
"""

import datetime as dt
import re
import html
from zoneinfo import ZoneInfo

from config import DEFAULT_TZ, WEEKDAY_NAMES
from db import name_of


def plain_text(s) -> str:
    """Превью текста без HTML-разметки: срезает теги и разэкранирует сущности.
    Само напоминание уходит с форматированием; в списках показываем читаемо."""
    if not s:
        return ""
    s = re.sub(r"<[^>]+>", "", s)   # убираем теги <b>, <i>, <a ...> и т.п.
    return html.unescape(s)          # &amp; -> &, &lt; -> < и пр.


def next_run_str(app, rem_id, tz) -> str | None:
    """Время ближайшего срабатывания из APScheduler-джоба, если он есть."""
    if app is None:
        return None
    jobs = app.job_queue.get_jobs_by_name(f"rem_{rem_id}")
    if not jobs:
        return None
    job = jobs[0]
    # PTB 21+ -> Job.next_t; старые версии -> apscheduler next_run_time
    nxt = getattr(job, "next_t", None)
    if nxt is None:
        nxt = getattr(getattr(job, "job", None), "next_run_time", None)
    if nxt is None:
        return None
    return nxt.astimezone(tz).strftime("%d.%m %H:%M")


def target_str(r) -> str:
    """Человекочитаемое «кому» — везде по именам."""
    if r["target"] == "all":
        return "всем"
    if r["target"] == "ids" and r["target_ids"]:
        ids = [int(x) for x in r["target_ids"].split(",") if x]
        return ", ".join(name_of(uid, r["chat_id"]) for uid in ids)
    # legacy ('self' или пусто) — адресат создатель, показываем его именем
    return name_of(r["creator_id"], r["chat_id"])


def format_reminder(r, app=None) -> str:
    tz = ZoneInfo(r["tz"] or DEFAULT_TZ)
    who = target_str(r)
    text = plain_text(r["text"])

    if r["kind"] == "once":
        when = dt.datetime.fromisoformat(r["run_at"]).strftime("%d.%m %H:%M")
        return f"#{r['id']} 📌 [{when}] {text}\n   👤 кому: {who}"

    if r["weekdays"]:
        days = ",".join(WEEKDAY_NAMES[int(d)] for d in r["weekdays"].split(","))
        sched = f"{days} в {r['at_time']}"
    elif r["interval_sec"]:
        sched = f"каждые {r['interval_sec'] // 86400} дн в {r['at_time']}"
        if "start_date" in r.keys() and r["start_date"]:
            sd = dt.datetime.fromisoformat(r["start_date"]).strftime("%d.%m")
            sched += f", старт {sd}"
    else:
        sched = f"ежедневно в {r['at_time']}"

    line = f"#{r['id']} 🔁 [{sched}] {text}"
    nxt = next_run_str(app, r["id"], tz)
    if nxt:
        line += f"\n   ⏭ ближайшее: {nxt}"
    line += f"\n   👤 кому: {who}"
    return line
