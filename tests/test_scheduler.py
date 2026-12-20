"""Восстановление на настоящей JobQueue и временной SQLite без сети."""

import asyncio
import datetime as dt
import os
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch
from zoneinfo import ZoneInfo

from apscheduler.events import EVENT_JOB_EXECUTED
from telegram.ext import Application, ExtBot, JobQueue

with patch.dict(os.environ, BOT_TOKEN="123:offline"), patch("dotenv.load_dotenv"):
    import bot
    import commands
    import db
    import formatting
    import scheduler


TZ = ZoneInfo("Europe/Moscow")
# Воскресенье, последний день невисокосного февраля.
DUE = dt.datetime(2027, 2, 28, 8, 0, tzinfo=TZ)
BEFORE = DUE - dt.timedelta(minutes=5)
AFTER = DUE + dt.timedelta(minutes=5)


class Clock(dt.datetime):
    instant = BEFORE

    @classmethod
    def now(cls, tz=None):
        return cls.instant.astimezone(tz)


class RestoreTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.enterContext(patch.object(db, "DB_PATH", str(Path(folder.name) / "test.db")))
        self.enterContext(patch.object(scheduler, "CATCHUP_WINDOW_HOURS", 24))
        self.enterContext(patch.object(scheduler, "DEFAULT_TZ", "Europe/Moscow"))
        clock = Mock(wraps=dt, datetime=Clock, timezone=dt.timezone)
        self.enterContext(patch.object(scheduler, "dt", clock))
        self.enterContext(patch.object(formatting, "dt", clock))
        self.enterContext(patch("apscheduler.schedulers.base.datetime", Clock))
        self.enterContext(patch("apscheduler.executors.base_py3.datetime", Clock))
        self.enterContext(patch.object(JobQueue, "_tz_now", lambda q: Clock.now(q.scheduler.timezone)))
        self.send = self.enterContext(patch.object(ExtBot, "send_message", new_callable=AsyncMock))
        self.enterContext(patch.object(scheduler.log, "info"))
        self.app = None
        self.addAsyncCleanup(self.stop)
        db.init_db()

    def insert(self, text, saved=None, **fields):
        values = dict(chat_id=1, creator_id=1, text=text, kind="repeat", tz=TZ.key,
                      at_time="08:00", next_run_at=saved.isoformat() if saved else None)
        values.update(fields)
        with closing(db.db()) as con, con:
            return con.execute(
                f"INSERT INTO reminders ({','.join(values)}) VALUES ({','.join('?' for _ in values)})",
                tuple(values.values()),
            ).lastrowid

    def add_schedules(self, saved):
        # Одинаковый первый срок, разные следующие даты.
        return {
            self.insert("once", saved, kind="once", run_at=DUE.replace(tzinfo=None).isoformat()): None,
            self.insert("daily", saved, tz=None): DUE + dt.timedelta(days=1),
            self.insert("weekly", saved, weekdays="1,6"): DUE + dt.timedelta(days=2),
            self.insert("interval", saved, interval_sec=14 * 86400, start_date="2027-02-14"):
                DUE + dt.timedelta(days=14),
            self.insert("monthly", saved, month_day=28): DUE.replace(month=3),
            self.insert("last", saved, month_day=-1): DUE.replace(month=3, day=31),
            self.insert("annual", saved, year_date="02-28"): DUE.replace(year=2028),
            self.insert("leap", saved, year_date="02-29"): DUE.replace(year=2028, day=29),
            **{self.insert(f"day-{day}", saved, month_day=day): DUE.replace(month=3, day=day)
               for day in (29, 30, 31)},
        }

    async def stop(self):
        if self.app and self.app.job_queue.scheduler.running:
            await self.app.job_queue.stop()
            self.app = None

    async def restart(self, instant):
        await self.stop()
        Clock.instant = instant
        db.init_db()
        self.app = Application.builder().token("123:offline").build()
        await bot._post_init(self.app)
        await self.app.job_queue.start()
        # Реальные триггеры и обработчики, но без ожидания календарных дат.
        self.app.job_queue.scheduler.pause()

    def jobs(self, rem_id):
        return self.app.job_queue.get_jobs_by_name(f"rem_{rem_id}")

    def catchups(self):
        return [j for j in self.app.job_queue.jobs() if j.data.get("catchup")]

    def check_next(self, rem_id, expected):
        row = scheduler.draft_get(rem_id)
        self.assertEqual(row["is_active"], int(expected is not None))
        if expected is None:
            self.assertIsNone(row["next_run_at"])
            self.assertFalse(self.jobs(rem_id))
        else:
            self.assertIsNotNone(row["next_run_at"], row["text"])
            self.assertEqual(dt.datetime.fromisoformat(row["next_run_at"]), expected, row["text"])
            self.assertIn(expected, [j.next_t for j in self.jobs(rem_id)], row["text"])

    async def advance(self, instant):
        queue = self.app.job_queue
        pending = {j.job.id for j in queue.jobs() if j.next_t <= instant}
        self.assertTrue(pending)
        done = asyncio.Event()

        def finished(event):
            pending.discard(event.job_id)
            if not pending:
                done.set()

        Clock.instant = instant
        queue.scheduler.add_listener(finished, EVENT_JOB_EXECUTED)
        queue.scheduler.resume()
        try:
            await asyncio.wait_for(done.wait(), timeout=10)
        finally:
            queue.scheduler.pause()
            queue.scheduler.remove_listener(finished)

    async def deliver(self):
        for when in sorted(j.next_t for j in self.catchups()):
            await self.advance(when)

    def check_deliveries(self, schedules, *, catchup):
        messages = [call.args[1] for call in self.send.await_args_list]
        self.assertCountEqual(
            [message.rsplit(": ", 1)[-1] for message in messages],
            [scheduler.draft_get(key)["text"] for key in schedules],
        )
        for message in messages:
            self.assertEqual("пропущено" in message, catchup)

    def check_display(self, key, expected):
        row = scheduler.draft_get(key)
        listing, _ = commands.build_list(row["chat_id"], self.app)
        card = formatting.format_reminder(row, self.app)
        self.assertIn(f"(ближ. {expected})", listing)
        self.assertIn(f"⏭ ближайшее: {expected}\n", card)

    async def test_display_skips_idle_month_end_and_matches_delivery(self):
        key = self.insert("day-29", month_day=29)
        jan = DUE.replace(month=1, day=30)
        await self.restart(jan)
        self.assertEqual(dt.datetime.fromisoformat(scheduler.draft_get(key)["next_run_at"]), DUE)
        self.check_display(key, "28.02 08:00")
        await self.advance(jan.replace(day=31))
        self.send.assert_not_awaited()
        self.check_display(key, "28.02 08:00")
        await self.advance(DUE)
        self.send.assert_awaited_once()
        self.check_next(key, DUE.replace(month=3, day=29))
        self.check_display(key, "29.03 08:00")

    async def test_display_uses_leap_day_for_short_month(self):
        key = self.insert("day-30", month_day=30)
        await self.restart(DUE.replace(year=2028, month=1, day=31, hour=7))
        self.check_display(key, "29.02 08:00")

    async def test_display_excludes_catchup_timer(self):
        key = self.insert("daily", DUE)
        await self.restart(AFTER)
        self.assertEqual(len(self.catchups()), 1)
        self.check_display(key, "01.03 08:00")
        await self.deliver()
        self.check_display(key, "01.03 08:00")

    async def test_display_preserves_local_time_and_year(self):
        key = self.insert("daily", tz="Asia/Novosibirsk", at_time="00:15")
        await self.restart(dt.datetime(2026, 12, 31, 18, tzinfo=TZ))
        self.check_display(key, "01.01.2027 00:15")
        await self.advance(dt.datetime(2027, 1, 1, 0, 15, tzinfo=ZoneInfo("Asia/Novosibirsk")))
        await self.restart(dt.datetime(2027, 1, 1, 18, tzinfo=TZ))
        self.check_display(key, "02.01 00:15")

    async def test_display_annual_includes_year_and_omits_missing_job(self):
        key = self.insert("annual", year_date="02-29")
        await self.restart(BEFORE)
        self.check_display(key, "28.02.2027 08:00")
        self.jobs(key)[0].schedule_removal()
        listing, _ = commands.build_list(1, self.app)
        self.assertNotIn("ближ.", listing)
        self.assertNotIn("ближайшее", formatting.format_reminder(scheduler.draft_get(key), self.app))

    async def test_regular_delivery_and_restart(self):
        schedules = self.add_schedules(DUE)
        await self.restart(BEFORE)
        await self.advance(DUE)
        self.check_deliveries(schedules, catchup=False)
        for key, expected in schedules.items():
            self.check_next(key, expected)
        await self.restart(AFTER)
        self.assertFalse(self.catchups())

    async def test_restore_miss_catch_up_and_restart(self):
        schedules = self.add_schedules(DUE)
        for instant in (BEFORE, BEFORE + dt.timedelta(minutes=1)):
            await self.restart(instant)
            self.assertFalse(self.catchups())
            for key in schedules:
                self.check_next(key, DUE)

        await self.restart(AFTER)
        self.assertCountEqual([j.data["rem_id"] for j in self.catchups()], list(schedules))
        await self.deliver()
        self.check_deliveries(schedules, catchup=True)
        for key, expected in schedules.items():
            self.check_next(key, expected)
        await self.restart(AFTER + dt.timedelta(minutes=1))
        self.assertFalse(self.catchups())
        for key, expected in schedules.items():
            self.check_next(key, expected)

    async def test_null_restores_future_without_guessing_past(self):
        schedules = self.add_schedules(None)
        await self.restart(BEFORE)
        self.assertFalse(self.catchups())
        for key in schedules:
            self.check_next(key, DUE)
        await self.restart(AFTER)
        self.assertCountEqual([j.data["rem_id"] for j in self.catchups()], list(schedules))
        await self.deliver()
        self.check_deliveries(schedules, catchup=True)
        await self.restart(AFTER + dt.timedelta(minutes=1))
        self.assertFalse(self.catchups())

    async def test_null_after_deadline_only_once_has_run_at(self):
        schedules = self.add_schedules(None)
        await self.restart(AFTER)
        self.assertEqual(len(self.catchups()), 1)
        await self.deliver()
        self.send.assert_awaited_once()
        self.assertIn("once", self.send.await_args.args[1])
        for key, expected in schedules.items():
            self.check_next(key, expected)
        await self.restart(AFTER)
        self.assertFalse(self.catchups())

    async def test_restart_before_catchup_is_sent(self):
        key = self.insert("daily", DUE)
        await self.restart(AFTER)
        self.assertEqual(len(self.catchups()), 1)
        await self.restart(AFTER + dt.timedelta(seconds=1))
        self.assertEqual(len(self.catchups()), 1)
        await self.deliver()
        self.send.assert_awaited_once()
        self.check_next(key, DUE + dt.timedelta(days=1))
        await self.restart(AFTER + dt.timedelta(minutes=1))
        self.assertFalse(self.catchups())

    async def test_expired_disabled_and_excluded(self):
        for hours, age in [(24, 25), (0, 1)]:
            with self.subTest(hours=hours), patch.object(scheduler, "CATCHUP_WINDOW_HOURS", hours):
                missed = AFTER - dt.timedelta(hours=age)
                once = self.insert("expired", kind="once", run_at=missed.isoformat())
                daily = self.insert("daily", missed)
                excluded = [self.insert("inactive", missed, is_active=0),
                            self.insert("draft", missed, is_draft=1)]
                await self.restart(AFTER)
                self.assertFalse(self.catchups())
                self.check_next(once, None)
                self.check_next(daily, DUE + dt.timedelta(days=1))
                for key in excluded:
                    self.assertFalse(self.jobs(key))
                    self.assertEqual(scheduler.draft_get(key)["next_run_at"], missed.isoformat())

    async def test_skip_month_end_when_regular_day_exists(self):
        jan = DUE.replace(month=1, day=30)
        key = self.insert("day-29", month_day=29)
        last = self.insert("day-31", month_day=31)
        await self.restart(jan)
        # 31 января страховочный обработчик проснётся, но ничего не отправит.
        self.assertEqual(min(j.next_t for j in self.jobs(key)), jan.replace(day=31))
        self.assertEqual(dt.datetime.fromisoformat(scheduler.draft_get(key)["next_run_at"]), DUE)
        await self.advance(jan.replace(day=31))
        self.send.assert_awaited_once()
        self.assertIn("day-31", self.send.await_args.args[1])
        self.check_next(last, DUE)
        await self.restart(jan.replace(month=2, day=1, hour=7))
        self.assertFalse(self.catchups())
        self.check_next(key, DUE)

    async def test_window_boundary_and_multiple_missed_days(self):
        key = self.insert("daily", AFTER - dt.timedelta(days=3))
        with patch.object(scheduler, "CATCHUP_WINDOW_HOURS", 72):
            await self.restart(AFTER)
            self.assertEqual(len(self.catchups()), 1)
            await self.deliver()
            self.send.assert_awaited_once()
            self.check_next(key, DUE + dt.timedelta(days=1))
            await self.restart(AFTER + dt.timedelta(minutes=1))
            self.assertFalse(self.catchups())

    async def test_legacy_month_end_checkpoint_is_not_a_missed_notification(self):
        jan31 = DUE.replace(month=1, day=31)
        key = self.insert("day-29", jan31, month_day=29)
        actual = self.insert("day-31", jan31, month_day=31)
        await self.restart(jan31 + dt.timedelta(minutes=10))
        self.assertEqual([j.data["rem_id"] for j in self.catchups()], [actual])
        await self.deliver()
        self.send.assert_awaited_once()
        self.check_next(key, DUE)
        self.check_next(actual, DUE)

    async def test_legacy_naive_time_uses_reminder_timezone(self):
        # 08:00 в Новосибирске уже прошло, в Москве ещё нет.
        local = DUE.replace(tzinfo=None)
        key = self.insert("east", local, tz="Asia/Novosibirsk")
        self.insert("west", local)
        await self.restart(BEFORE)
        self.assertEqual([j.data["rem_id"] for j in self.catchups()], [key])
        await self.deliver()
        self.check_next(key, (local + dt.timedelta(days=1)).replace(tzinfo=ZoneInfo("Asia/Novosibirsk")))
