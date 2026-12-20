"""Полный цикл обработки Update с временной SQLite и локальной заменой Bot API."""

import asyncio
import datetime as dt
import json
import os
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

from telegram import Update
from telegram.error import BadRequest, Forbidden, NetworkError, RetryAfter, TimedOut
from telegram.ext import Application, JobQueue
from telegram.request import HTTPXRequest

with patch.dict(os.environ, BOT_TOKEN="123:offline"), patch("dotenv.load_dotenv"):
    import access
    import bot
    import cleanup
    import db
    import drafts
    import scheduler


BOT = {"id": 123, "is_bot": True, "first_name": "Tickd", "username": "tickd_bot"}


class TelegramCase(unittest.IsolatedAsyncioTestCase):
    group_type = "supergroup"

    async def asyncSetUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.object(db, "DB_PATH", str(Path(folder) / "test.db")))
        self.enterContext(patch.object(access, "ADMIN_IDS", {1}))
        self.enterContext(patch.object(cleanup, "CLEANUP_DEFAULT", False))
        self.now = dt.datetime.now(dt.timezone.utc)
        self.enterContext(patch.object(JobQueue, "_tz_now", lambda q: self.now))
        self.enterContext(patch.object(HTTPXRequest, "do_request", self.request))
        self.messages = {}
        self.deleted = []
        self.forbidden = set()
        self.answered = set()
        self.errors = []
        self.serial = 0
        with patch.object(Application, "run_polling", autospec=True) as polling:
            bot.main()
        self.app = polling.call_args.args[0]
        self.app.add_error_handler(self.error)
        await self.app.initialize()
        self.addAsyncCleanup(self.app.shutdown)
        self.queue = self.app.job_queue
        await self.queue.start()
        self.queue.scheduler.pause()
        self.addAsyncCleanup(self.queue.stop)
        cleanup.cleanup_set(1, True)

    async def error(self, update, context):
        self.errors.append(context.error)

    def message(self, chat, user, text):
        self.serial += 1
        data = {
            "message_id": self.serial, "date": int(self.now.timestamp()),
            "chat": {"id": chat, "type": "private" if chat > 0 else self.group_type},
            "from": user, "text": text,
        }
        self.messages[chat, self.serial] = data
        return data

    async def request(self, url, request_data=None, **kwargs):
        method = url.rsplit("/", 1)[-1]
        args = request_data.parameters if request_data else {}
        if method == "getMe":
            result = BOT
        elif method == "sendMessage":
            result = self.message(args["chat_id"], BOT, args["text"])
        elif method in ("editMessageText", "editMessageReplyMarkup"):
            result = self.messages[args["chat_id"], args["message_id"]]
            if method == "editMessageText":
                result["text"] = args["text"]
            result["reply_markup"] = args.get("reply_markup")
        elif method == "answerCallbackQuery":
            self.assertNotIn(args["callback_query_id"], self.answered)
            self.answered.add(args["callback_query_id"])
            result = True
        elif method == "deleteMessage":
            key = args["chat_id"], args["message_id"]
            if key in self.forbidden:
                return 403, b'{"ok":false,"error_code":403,"description":"Forbidden"}'
            self.deleted.append(key)
            self.messages.pop(key)
            result = True
        else:
            raise AssertionError(method)
        return 200, json.dumps({"ok": True, "result": result}).encode()

    async def step(self, text, chat=1, user=1, *, button_message=None, **fields):
        """Префикс > обозначает нажатие кнопки на последнем ответе бота."""
        sender = {"id": user, "first_name": "Test", "is_bot": False}
        if text.startswith(">"):
            self.serial += 1
            payload = {"callback_query": {
                "id": str(self.serial), "chat_instance": "test", "from": sender,
                "message": self.messages[button_message or self.last(chat)], "data": text[1:],
            }}
        else:
            msg = self.message(chat, sender, text)
            if text.startswith("/"):
                msg["entities"] = [{"type": "bot_command", "offset": 0,
                                    "length": len(text.split()[0])}]
            msg.update(fields)
            payload = {"message": msg}
        update = Update.de_json({"update_id": self.serial, **payload}, self.app.bot)
        await self.app.process_update(update)
        self.assertEqual(self.errors, [])
        return chat, update.effective_message.message_id

    async def steps(self, *actions, **opts):
        for action in actions:
            await self.step(action, **opts)

    def last(self, chat=1):
        return next(key for key in reversed(self.messages)
                    if key[0] == chat and self.messages[key]["from"] == BOT)

    def timer(self, key, seconds=300):
        jobs = self.queue.get_jobs_by_name("del_%s_%s" % key)
        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs[0].next_t, self.now + dt.timedelta(seconds=seconds))
        return jobs[0]

    async def run_job(self, job):
        job.schedule_removal()
        await job.run(self.app)
        self.assertEqual(self.errors, [])

    async def expire(self):
        for job in self.queue.jobs():
            if job.name.startswith("del_"):
                await self.run_job(job)
        self.assertEqual(len(self.deleted), len(set(self.deleted)))

    async def timeout(self):
        jobs = [job for job in self.queue.jobs()
                if not job.name.startswith(("del_", "rem_"))]
        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs[0].next_t, self.now + dt.timedelta(seconds=600))
        await self.run_job(jobs[0])

    def insert(self, chat=1, **fields):
        rem = drafts.draft_create(chat, 1)
        data = dict(kind="repeat", at_time="11:00", text="old")
        data.update(fields)
        drafts.draft_set(rem, **data)
        drafts.draft_finalize(rem)
        scheduler.schedule_reminder(self.app, drafts.draft_get(rem))
        return rem

    async def editor(self, field, chat=1):
        await self.steps("/list", ">open:1", ">edit:1", ">ed:" + field + ":1", chat=chat)

    async def reply_to_member(self, text, rem):
        question = await self.step("Вопрос", chat=-1, user=2)
        before = dict(drafts.draft_get(rem))
        jobs = {job.id for job in self.queue.jobs()}
        messages = set(self.messages)
        reply = await self.step(text, chat=-1, reply_to_message=self.messages[question])
        self.assertEqual(dict(drafts.draft_get(rem)), before)
        self.assertEqual(set(self.messages), messages | {reply})
        # Посторонний ответ не должен даже продлевать таймаут текущего шага.
        self.assertEqual({job.id for job in self.queue.jobs()}, jobs)
        return {question, reply}


class CleanupTests(TelegramCase):
    async def test_group_replies_during_creation(self):
        cleanup.cleanup_set(-1, True)
        cases = [
            (">kind:once", ">date:manual", "15.01.2099", ">time:manual", "09:05"),
            (">kind:repeat", ">period:ndays", "7", ">sd:manual", "15.01.2026", ">time:09:00"),
            (">kind:repeat", ">period:monthly", ">md:manual", "20", ">time:09:00"),
            (">kind:repeat", ">period:yearly", "29.02", ">time:09:00"),
        ]
        keep = set()
        for rem, actions in enumerate(cases, 1):
            await self.step("/remind", chat=-1)
            for action in (*actions, "Saved"):
                if not action.startswith(">"):
                    # Даже корректная дата или число могут быть частью переписки.
                    keep.update(await self.reply_to_member(action, rem))
                await self.step(action, chat=-1)
            await self.steps(">tg:all", ">tg:done", chat=-1)
            self.assertEqual(drafts.draft_get(rem)["text"], "Saved")
            self.assertTrue(drafts.draft_get(rem)["is_active"])
            await self.expire()
            self.assertEqual(set(self.messages), keep)

    async def test_group_replies_during_edit(self):
        cleanup.cleanup_set(-1, True)
        self.insert(chat=-1, interval_sec=86400)
        keep = set()
        for field, reply, value in (("text", "ordinary reply", "New"),
                                    ("time", "12:30", "08:00"), ("shift", "7", "+2")):
            with self.subTest(field=field):
                await self.editor(field, chat=-1)
                if field != "text":
                    await self.step(f">{field}:manual", chat=-1)
                keep.update(await self.reply_to_member(reply, 1))
                entry = await self.step(value, chat=-1)
                self.assertIn(entry, self.deleted)
                self.timer(self.last(-1))
                await self.expire()
                self.assertEqual(set(self.messages), keep)
        self.assertEqual(drafts.draft_get(1)["text"], "New")
        self.assertEqual(drafts.draft_get(1)["at_time"], "08:00")

    async def test_group_reply_to_tickd_without_cleanup(self):
        self.group_type = "group"
        self.insert(chat=-1)
        await self.editor("text", chat=-1)
        prompt = self.messages[self.last(-1)]
        await self.reply_to_member("ordinary reply", 1)
        await self.step("New", chat=-1, reply_to_message=prompt)
        self.assertEqual(drafts.draft_get(1)["text"], "New")
        await self.expire()
        self.assertFalse(self.deleted)

    async def test_group_replies_survive_timeout(self):
        cleanup.cleanup_set(-1, True)
        await self.steps("/remind", ">kind:repeat", ">period:ndays", chat=-1)
        keep = await self.reply_to_member("не число", 1)
        other_bot = self.message(-1, dict(BOT, id=456, username="other_bot"), "Question")
        keep.add((-1, other_bot["message_id"]))
        keep.add(await self.step("7", chat=-1, reply_to_message=other_bot))
        origin = {"type": "hidden_user", "sender_user_name": "Test", "date": 1234567890}
        keep.add(await self.step("8", chat=-1, external_reply={"origin": origin}))
        self.assertIsNone(drafts.draft_get(1)["interval_sec"])
        await self.timeout()
        await self.expire()
        self.assertIsNone(drafts.draft_get(1))
        self.assertEqual(set(self.messages), keep)

    async def test_edit_text_preserves_html_and_notification(self):
        self.insert()
        await self.editor("text")
        entry = await self.step("New", entities=[{"type": "bold", "offset": 0, "length": 3}])
        self.assertIn(entry, self.deleted)
        result = self.last()
        self.assertIn("Текст обновлён", self.messages[result]["text"])
        self.timer(result)
        self.assertEqual(drafts.draft_get(1)["text"], "<b>New</b>")
        await self.expire()
        self.assertFalse(self.messages)
        await self.steps("/list", ">open:1")
        self.assertIn("New", self.messages[self.last()]["text"])
        await self.run_job(self.queue.get_jobs_by_name("rem_1")[0])
        sent = self.last()
        self.assertIn("<b>New</b>", self.messages[sent]["text"])
        await self.expire()
        self.assertEqual(set(self.messages), {sent})

    async def test_manual_time_and_shift_retries(self):
        self.insert(interval_sec=3 * 86400, start_date="2025-01-01")
        for field, invalid, valid in (("time", "31:61", "09:15"), ("shift", "0", "+7")):
            with self.subTest(field=field):
                await self.editor(field)
                await self.step(f">{field}:manual")
                bad = await self.step(invalid)
                hint = self.last()
                good = await self.step(valid)
                self.assertTrue({bad, hint, good}.issubset(self.deleted))
                self.timer(self.last())
                await self.expire()
                self.assertFalse(self.messages)
        self.assertEqual(drafts.draft_get(1)["at_time"], "09:15")

    async def test_edit_in_place_restarts_single_timer(self):
        self.insert(interval_sec=86400)
        await self.step("/list")
        card = self.last()
        for choice, action in (("time", ">time:12:00"), ("shift", ">shift:1"),
                               ("time", ">cancel"), ("back", None)):
            await self.steps(">open:1", ">edit:1")
            self.assertFalse(self.queue.get_jobs_by_name("del_%s_%s" % card))
            self.now += dt.timedelta(minutes=4)
            await self.step(f">ed:{choice}:1")
            if action:
                await self.step(action)
            self.assertEqual(self.last(), card)
            self.timer(card)
        await self.expire()
        self.assertFalse(self.messages)

    async def test_cancel_and_timeout_edit(self):
        self.insert()
        for cancel in (True, False):
            await self.editor("time")
            await self.steps(">time:manual", "bad")
            if cancel:
                await self.step("/cancel")
                self.timer(self.last())
            else:
                await self.timeout()
            self.assertEqual(drafts.draft_get(1)["at_time"], "11:00")
            await self.expire()
            self.assertFalse(self.messages)

    async def test_no_cross_chat_capture_or_deletion(self):
        self.insert()
        await self.editor("text")
        comment = await self.step("ordinary group message", chat=-1)
        self.assertEqual(drafts.draft_get(1)["text"], "old")
        await self.steps("/remind", ">kind:repeat", ">period:daily", chat=-1)
        group = set(self.messages)
        await self.step("changed")
        await self.steps(">time:12:00", "group", ">tg:all", ">tg:done", chat=-1)
        await self.expire()
        self.assertEqual(drafts.draft_get(1)["text"], "changed")
        self.assertEqual(drafts.draft_get(2)["text"], "group")
        self.assertIn(comment, self.messages)
        self.assertTrue(all(k in self.messages for k in group if k[0] == -1))
        self.assertFalse(any(k[0] == 1 for k in self.messages))

    async def test_creation_all_schedules_and_manual_retries(self):
        cases = [
            (">kind:once", ">date:manual", "31.13", "15.01.2099", ">time:manual", "25:00", "09:05"),
            (">kind:once", ">date:1", ">time:09:00"),
            (">kind:repeat", ">period:daily", ">time:12:00"),
            (">kind:repeat", ">period:weekly", ">wd:done", ">wd:1", ">wd:done", ">time:12:00"),
            (">kind:repeat", ">period:ndays", "0", "7", ">sd:manual", "31.13", "15.01.2026", ">time:15:00"),
            (">kind:repeat", ">period:ndays", "3", ">sd:1", ">time:09:00"),
            (">kind:repeat", ">period:monthly", ">md:manual", "32", "30", ">time:12:00"),
            (">kind:repeat", ">period:monthly", ">md:-1", ">time:15:00"),
            (">kind:repeat", ">period:yearly", "30.02", "29.02", ">time:21:00"),
        ]
        for n, actions in enumerate(cases, 1):
            with self.subTest(actions=actions):
                command = await self.step("/remind")
                await self.steps(*actions, "Saved")
                final = self.last()
                self.assertEqual(set(self.messages), {command, final})
                self.assertIn("Готово", self.messages[final]["text"])
                self.timer(command)
                self.timer(final)
                self.assertEqual(drafts.draft_get(n)["text"], "Saved")
                self.assertTrue(self.queue.get_jobs_by_name(f"rem_{n}"))
                await self.expire()
                self.assertFalse(self.messages)

    async def test_creation_cancel_and_timeout(self):
        for n, action in enumerate((">cancel", "/cancel", None, None), 1):
            await self.step("/remind")
            if n in (2, 3):
                await self.steps(">kind:repeat", ">period:ndays", "0")
            if n == 4:
                await self.step(">kind:once")
            if action:
                await self.step(action)
            else:
                await self.timeout()
            self.assertIsNone(drafts.draft_get(n))
            self.timer(self.last())
            self.assertTrue(all(m["text"].startswith("/") or k == self.last()
                                for k, m in self.messages.items()))
            await self.expire()
            self.assertFalse(self.messages)

    async def test_group_recipients_and_missing_permission(self):
        cleanup.cleanup_set(-1, True)
        await self.steps("/remind", ">kind:repeat", ">period:daily", ">time:09:00", chat=-1)
        self.forbidden.add((-1, self.serial + 1))
        entry = await self.step("Group", chat=-1)
        await self.steps(">tg:done", ">tg:1", ">tg:2", ">tg:done", chat=-1)
        self.assertEqual(drafts.draft_get(1)["target_ids"], "1,2")
        self.timer(self.last(-1))
        await self.editor("target", chat=-1)
        await self.steps(">tg:1", ">tg:2", ">tg:done", ">tg:all", ">tg:done", chat=-1)
        self.assertEqual(drafts.draft_get(1)["target"], "all")
        self.timer(self.last(-1))
        await self.expire()
        self.assertEqual(set(self.messages), {entry})

    async def test_navigation_and_deletion(self):
        for _ in range(11):
            self.insert()
        await self.step("/list")
        card = self.last()
        await self.step(">noop")
        for action in (">page:2", ">open:11", ">list:back", ">open:1",
                       ">rm:1", ">rmno:1", ">rm:1", ">rmyes:1", ">list:back"):
            self.now += dt.timedelta(seconds=30)
            await self.step(action)
            self.timer(card)
        self.assertFalse(drafts.draft_get(1)["is_active"])
        self.assertFalse(self.queue.get_jobs_by_name("rem_1"))
        await self.step("/del 2")
        self.assertFalse(drafts.draft_get(2)["is_active"])
        await self.expire()
        self.assertFalse(self.messages)

    async def test_commands_permissions_and_system_events(self):
        for text in ("/start", "/help", "/whoami", "/list", "/del", "/del bad",
                     "/del 404", "/allow", "/allow 2 Test", "/allowlist",
                     "/disallow", "/disallow 2", "/cleanup", "/help@tickd_bot"):
            command = await self.step(text)
            self.timer(command)
            self.timer(self.last())
        for text in ("/remind", "/list", "/allowlist"):
            await self.step(text, chat=2, user=2)
        keep = {key for key in self.messages if key[0] == 2}
        self.assertEqual(len(keep), 6)
        cleanup.cleanup_set(2, True)
        for text in ("/remind", "/list", "/allowlist"):
            command = await self.step(text, chat=2, user=2)
            self.timer(command)
            self.timer(self.last(2))
        system = await self.step("", new_chat_title="Changed")
        self.timer(system, 30)
        await self.expire()
        self.assertEqual(set(self.messages), keep)

    async def test_only_service_messages(self):
        cleanup.cleanup_set(-1, True)
        await self.steps("ordinary", "comment to bot", "/help@another_bot", "/unrelated", chat=-1)
        keep = set(self.messages)
        self.insert(chat=-1)
        catchup = self.queue.run_once(scheduler.fire, when=5, data={"rem_id": 1, "catchup": True})
        await self.run_job(catchup)
        self.assertIn("пропущено", self.messages[self.last(-1)]["text"])
        keep.add(self.last(-1))
        await self.step("/allow", chat=-1, reply_to_message=self.messages[-1, 1])
        await self.expire()
        self.assertEqual(set(self.messages), keep)

    async def test_cleanup_off_and_pending_timer(self):
        await self.steps("/help", "/cleanup off")
        self.insert()
        await self.editor("text")
        entry = await self.step("new")
        await self.steps("/remind", ">cancel")
        await self.expire()
        self.assertFalse(self.deleted)
        self.assertIn(entry, self.messages)
        self.assertEqual(drafts.draft_get(1)["text"], "new")
        self.assertIsNone(drafts.draft_get(2))
        keep = set(self.messages)
        await self.steps("/cleanup on", "/help")
        await self.expire()
        self.assertEqual(set(self.messages), keep)

    async def test_two_users_in_group(self):
        cleanup.cleanup_set(-1, True)
        await self.step("/allow 2")
        await self.steps("/remind", ">kind:once", chat=-1)
        first = self.last(-1)
        await self.steps("/remind", ">kind:repeat", ">cancel", chat=-1, user=2)
        self.assertIn(first, self.messages)
        self.assertTrue(drafts.draft_get(1)["is_draft"])
        self.assertIsNone(drafts.draft_get(2))
        await self.step("/cancel", chat=-1)
        self.assertIsNone(drafts.draft_get(1))
        await self.expire()
        self.assertFalse(self.messages)

    async def test_past_date_and_shift_retry(self):
        await self.steps("/remind", ">kind:once", ">date:manual", "01.01.2000",
                         ">time:manual", "11:00", ">date:1", ">time:12:00", "Once")
        await self.expire()
        self.assertFalse(self.messages)
        await self.editor("shift")
        await self.step(">shift:manual")
        past = await self.step("-7")
        retry = self.last()
        self.assertIn("прошлом", self.messages[retry]["text"])
        await self.step("2")
        self.assertTrue({past, retry}.issubset(self.deleted))
        self.timer(self.last())
        await self.expire()
        self.assertFalse(self.messages)

    async def test_dialog_conflict_and_unrelated_edited_message(self):
        self.insert()
        await self.editor("text")
        await self.step("/remind")
        self.assertIsNone(drafts.draft_get(2))
        sender = {"id": 1, "first_name": "Test", "is_bot": False}
        comment = self.message(1, sender, "unrelated edit")
        update = Update.de_json({"update_id": self.serial, "edited_message": comment}, self.app.bot)
        await self.app.process_update(update)
        self.assertEqual(self.errors, [])
        self.assertEqual(drafts.draft_get(1)["text"], "old")
        await self.steps("new", "/remind", "/list", ">open:1", ">edit:1", "/cancel")
        self.assertIsNone(drafts.draft_get(2))
        self.assertEqual(drafts.draft_get(1)["text"], "new")
        await self.expire()
        self.assertEqual(set(self.messages), {(1, comment["message_id"])})

    async def test_timeout_without_cleanup_discards_draft_only(self):
        cleanup.cleanup_set(1, False)
        await self.steps("/remind", ">kind:repeat", ">period:monthly", ">md:manual", "32")
        await self.timeout()
        self.assertIsNone(drafts.draft_get(1))
        self.assertIn("бездействия", self.messages[self.last()]["text"])
        await self.expire()
        self.assertFalse(self.deleted)


class NetworkTests(TelegramCase):
    @contextmanager
    def failure(self, *methods, after=False):
        """Обрыв до исполнения или потеря ответа после исполнения в Telegram."""
        attempts = []

        async def broken(request, url, **kwargs):
            method = url.rsplit("/", 1)[-1]
            if method in methods:
                attempts.append(method)
                if attempts.count(method) == 1:
                    if after:
                        await self.request(url, **kwargs)
                        raise TimedOut()
                    raise NetworkError("offline")
            return await self.request(url, **kwargs)

        with patch.object(HTTPXRequest, "do_request", broken):
            yield
        self.assertEqual(attempts, list(methods))

    async def check_closed(self, chat=1, ordinary="обычная реплика", rem=1):
        self.assertNotIn(chat, self.app.user_data[1])
        self.assertFalse([j for j in self.queue.jobs()
                          if not j.name.startswith(("del_", "rem_"))])
        before = dict(drafts.draft_get(rem))
        jobs = {j.id for j in self.queue.jobs() if j.name.startswith("rem_")}
        msg = await self.step(ordinary, chat=chat)
        self.assertEqual(dict(drafts.draft_get(rem)), before)
        self.assertEqual({j.id for j in self.queue.jobs() if j.name.startswith("rem_")}, jobs)
        await self.step("/remind", chat=chat)
        self.assertIn("draft_id", self.app.user_data[1][chat])
        await self.step("/cancel", chat=chat)
        await self.expire()
        self.assertIn(msg, self.messages)

    async def test_network_text_confirmation(self):
        cleanup.cleanup_set(-1, True)
        self.insert(chat=-1)
        await self.editor("text", chat=-1)
        keep = await self.reply_to_member("В группе", 1)
        with self.failure("sendMessage"):
            entry = await self.step("Тест Б", chat=-1,
                                    entities=[{"type": "bold", "offset": 0, "length": 6}])
        self.assertEqual(drafts.draft_get(1)["text"], "<b>Тест Б</b>")
        self.assertIn(entry, self.deleted)
        await self.steps("/help", "/whoami", "/list", chat=-1)
        await self.check_closed(-1)
        self.assertTrue(keep.issubset(self.messages))

    async def test_network_lost_reply_without_cleanup(self):
        cleanup.cleanup_set(1, False)
        self.insert()
        await self.editor("text")
        with self.failure("sendMessage", after=True):
            await self.step("Saved")
        await self.check_closed()
        self.assertEqual(drafts.draft_get(1)["text"], "Saved")
        self.assertEqual(sum("Текст обновлён" in m["text"] for m in self.messages.values()), 1)
        self.assertFalse(self.deleted)

    async def test_network_create(self):
        cases = [
            (">kind:once", ">date:1"),
            (">kind:repeat", ">period:daily"),
            (">kind:repeat", ">period:weekly", ">wd:1", ">wd:done"),
            (">kind:repeat", ">period:ndays", "3", ">sd:1"),
            (">kind:repeat", ">period:monthly", ">md:15"),
            (">kind:repeat", ">period:yearly", "29.02"),
        ]
        for n, actions in enumerate(cases, 1):
            with self.subTest(actions=actions):
                await self.steps("/remind", *actions, ">time:12:00")
                rem = self.app.user_data[1][1]["draft_id"]
                with self.failure("sendMessage"):
                    await self.step("Saved")
                row = drafts.draft_get(rem)
                self.assertEqual((row["text"], row["is_active"], row["is_draft"]), ("Saved", 1, 0))
                self.assertIsNotNone(row["next_run_at"])
                self.assertEqual(len(self.queue.get_jobs_by_name(f"rem_{rem}")), 1)
                await self.check_closed(rem=rem)
                self.assertEqual(len(self.queue.jobs()), n)

    async def test_network_group_create_and_targets(self):
        await self.steps("/remind", ">kind:repeat", ">period:daily", ">time:08:00",
                         "Saved", ">tg:2", chat=-1)
        with self.failure("sendMessage"):
            await self.step(">tg:done", chat=-1)
        job, = self.queue.get_jobs_by_name("rem_1")
        self.assertEqual(drafts.draft_get(1)["target_ids"], "2")
        await self.step(">tg:done", chat=-1)
        await self.check_closed(-1)
        await self.editor("target", chat=-1)
        await self.step(">tg:all", chat=-1)
        with self.failure("editMessageText"):
            await self.step(">tg:done", chat=-1)
        await self.step(">tg:done", chat=-1)
        await self.check_closed(-1)
        self.assertEqual(drafts.draft_get(1)["target"], "all")
        self.assertEqual(self.queue.get_jobs_by_name("rem_1"), (job,))

    async def check_schedule_edits(self, *, once):
        if once:
            self.insert(kind="once", run_at="2099-01-15T11:00:00+03:00")
        else:
            self.insert(interval_sec=3 * 86400, start_date="2099-01-15")
        for field, value, manual, expected in (
            ("time", "12:00", False, "2099-01-15T12:00"),
            ("time", "08:05", True, "2099-01-15T08:05"),
            ("shift", "1", False, "2099-01-16T08:05"),
            ("shift", "7", True, "2099-01-23T08:05"),
        ):
            with self.subTest(field=field, manual=manual):
                await self.editor(field)
                if manual:
                    await self.step(f">{field}:manual")
                action = value if manual else f">{field}:{value}"
                with self.failure("sendMessage" if manual else "editMessageText"):
                    await self.step(action)
                self.assertTrue(drafts.draft_get(1)["next_run_at"].startswith(expected))
                self.assertEqual(len(self.queue.get_jobs_by_name("rem_1")), 1)
                await self.check_closed(ordinary=value)

    async def test_network_once_edits(self):
        await self.check_schedule_edits(once=True)

    async def test_network_interval_edits(self):
        await self.check_schedule_edits(once=False)

    async def test_network_delete(self):
        self.insert()
        self.insert()
        await self.steps("/list", ">open:1", ">rm:1")
        with self.failure("editMessageText"):
            await self.step(">rmyes:1")
        # Старая кнопка всё ещё видна. Повторно гасить запись нельзя.
        await self.step(">rmyes:1")
        self.assertNotIn("Удалено", self.messages[self.last()]["text"])
        with self.failure("sendMessage", after=True):
            await self.step("/del 2")
        await self.step("/del 2")
        self.assertIn("Не нашёл", self.messages[self.last()]["text"])
        for rem in (1, 2):
            self.assertFalse(drafts.draft_get(rem)["is_active"])
            self.assertFalse(self.queue.get_jobs_by_name(f"rem_{rem}"))
        await self.expire()
        # Telegram принял ответ, но не вернул message_id для автоудаления.
        self.assertEqual([m["text"] for m in self.messages.values()], ["Удалил #2."])

    async def test_network_cancel_and_timeout(self):
        self.insert()
        for action in ("/cancel", ">cancel", None):
            await self.step("/remind")
            rem = self.app.user_data[1][1]["draft_id"]
            with self.failure("sendMessage"):
                if action:
                    await self.step(action)
                else:
                    await self.timeout()
            self.assertIsNone(drafts.draft_get(rem))
            await self.check_closed()
        for action in ("/cancel", ">cancel", ">ed:back:1"):
            await self.steps("/list", ">open:1", ">edit:1")
            with self.failure("sendMessage" if action == "/cancel" else "editMessageText"):
                await self.step(action)
            await self.check_closed()
        self.assertEqual(drafts.draft_get(1)["text"], "old")

    async def test_network_old_button_cannot_repeat_shift_in_new_dialog(self):
        cleanup.cleanup_set(1, False)
        self.insert(kind="once", run_at="2099-01-15T11:00:00+03:00")
        await self.editor("shift")
        old = self.last()
        with self.failure("editMessageText"):
            await self.step(">shift:1")
        await self.editor("shift")
        await self.step(">shift:1", button_message=old)
        self.assertTrue(drafts.draft_get(1)["run_at"].startswith("2099-01-16"))
        await self.step(">shift:7")
        self.assertTrue(drafts.draft_get(1)["run_at"].startswith("2099-01-23"))

    async def test_network_initial_prompts_and_conflict(self):
        with self.failure("sendMessage"):
            await self.step("/remind")
        self.assertIsNone(drafts.draft_get(1))
        self.insert()
        await self.steps("/list", ">open:1")
        with self.failure("editMessageText"):
            await self.step(">edit:1")
        self.timer(self.last())
        await self.check_closed()
        await self.editor("text")
        with self.failure("sendMessage"):
            await self.step("/remind")
        await self.step("Saved")
        self.assertEqual(drafts.draft_get(1)["text"], "Saved")

    async def test_network_question_sent_without_response(self):
        # При потере первого ответа Telegram ID вообще не поступает боту.
        with self.failure("sendMessage", after=True):
            await self.step("/remind")
        question = self.last()
        self.assertNotIn(1, self.app.user_data[1])
        self.assertIsNone(drafts.draft_get(1))
        await self.step("/cancel")
        self.assertEqual(self.last(), question)  # Нет ответа «Отменено.»
        await self.expire()
        self.assertEqual(set(self.messages), {question})

    async def test_network_prompt_recovery_and_timeout(self):
        self.insert()
        await self.step("/remind")
        with self.failure("editMessageText"):
            await self.step(">kind:repeat")
        await self.steps(">kind:repeat", ">period:weekly")
        with self.failure("editMessageReplyMarkup"):
            await self.step(">wd:1")
        await self.steps(">wd:1", ">wd:done", ">time:12:00", "Saved")
        self.assertEqual(drafts.draft_get(2)["weekdays"], "1")
        await self.editor("time")
        await self.step(">time:manual")
        with self.failure("sendMessage"):
            await self.step("25:10")
        await self.timeout()
        self.assertEqual(drafts.draft_get(1)["at_time"], "11:00")
        await self.check_closed()

    async def test_network_button_ack(self):
        self.insert()
        await self.editor("time")
        with self.failure("answerCallbackQuery"):
            await self.step(">time:12:00")
        self.assertEqual(drafts.draft_get(1)["at_time"], "12:00")
        await self.check_closed()
        await self.step("/remind")
        with self.failure("answerCallbackQuery"):
            await self.step(">cancel")
        await self.check_closed()
        await self.steps("/list", ">open:1", ">rm:1")
        with self.failure("answerCallbackQuery"):
            await self.step(">rmyes:1")
        self.assertFalse(drafts.draft_get(1)["is_active"])
        self.assertFalse(self.queue.get_jobs_by_name("rem_1"))

    async def test_network_delete_prompt_and_refusal(self):
        self.insert()
        await self.steps("/list", ">open:1")
        with self.failure("editMessageReplyMarkup"):
            await self.step(">rm:1")
        await self.step(">rm:1")
        with self.failure("editMessageText"):
            await self.step(">rmno:1")
        self.assertTrue(drafts.draft_get(1)["is_active"])
        self.assertEqual(len(self.queue.get_jobs_by_name("rem_1")), 1)
        await self.expire()
        self.assertFalse(self.messages)

    async def test_network_confirmation_and_cleanup_both_fail(self):
        self.insert()
        await self.editor("time")
        with self.failure("editMessageText", "deleteMessage"):
            await self.step(">time:12:00")
        self.assertEqual(drafts.draft_get(1)["at_time"], "12:00")
        await self.check_closed(ordinary="14:30")

    async def test_network_unconfirmed_selection(self):
        self.insert(chat=-1, target="ids", target_ids="1")
        await self.editor("target", chat=-1)
        with self.failure("editMessageReplyMarkup", after=True):
            await self.step(">tg:all", chat=-1)
        keyboard = self.messages[self.last(-1)]["reply_markup"]["inline_keyboard"]
        self.assertIn("✅", keyboard[0][0]["text"])
        await self.step(">tg:done", chat=-1)
        self.assertEqual(drafts.draft_get(1)["target_ids"], "1")
        self.assertEqual(self.app.user_data[1][-1]["edit_id"], 1)
        await self.steps(">tg:2", ">tg:done", chat=-1)
        self.assertEqual(drafts.draft_get(1)["target_ids"], "1,2")

    async def test_network_failure_is_local_to_chat(self):
        self.insert()
        await self.editor("text")
        await self.steps("/remind", ">kind:once", chat=-1)
        with self.failure("sendMessage"):
            await self.step("Saved")
        self.assertNotIn(1, self.app.user_data[1])
        await self.steps(">date:1", ">time:12:00", "Group", ">tg:all", ">tg:done", chat=-1)
        self.assertEqual(drafts.draft_get(1)["text"], "Saved")
        self.assertEqual(drafts.draft_get(2)["text"], "Group")
        await self.check_closed()


class CancelTests(TelegramCase):
    @contextmanager
    def delete_errors(self, key, *errors):
        """Отказ только для указанного сообщения, остальные запросы штатные."""
        calls = []

        async def request(client, url, request_data=None, **kwargs):
            if url.endswith("/deleteMessage"):
                args = request_data.parameters
                if (args["chat_id"], args["message_id"]) == key:
                    calls.append(key)
                    if len(calls) <= len(errors):
                        raise errors[len(calls) - 1]
            return await self.request(url, request_data, **kwargs)

        with patch.object(HTTPXRequest, "do_request", request):
            yield calls

    async def test_cancel_group_question(self):
        cleanup.cleanup_set(-1, True)
        for group in ("group", "supergroup"):
            self.group_type = group
            for action in ("/cancel", "/cancel@tickd_bot", ">cancel"):
                with self.subTest(group=group, action=action):
                    with self.assertLogs("tickd", "INFO") as logs:
                        command = await self.step("/remind", chat=-1)
                        question = self.last(-1)
                        state = self.app.user_data[1][-1]
                        self.assertEqual(self.messages[question]["text"], "Что создаём?")
                        self.assertEqual(state["messages"], {question[1]})
                        self.assertEqual(state["keyboard_id"], question[1])
                        with self.delete_errors(question) as calls:
                            cancel = await self.step(action, chat=-1)
                            self.assertEqual(calls, [question])
                            self.assertNotIn(question, self.messages)
                            self.assertIsNone(drafts.draft_get(state["draft_id"]))
                            self.assertNotIn(-1, self.app.user_data[1])
                            self.timer(command)
                            if action.startswith("/"):
                                self.timer(cancel)
                            self.assertEqual(self.messages[self.last(-1)]["text"], "Отменено.")
                            self.timer(self.last(-1))
                            await self.expire()
                            self.assertEqual(calls, [question])
                            self.assertFalse(self.messages)
                    source = "button" if action == ">cancel" else "command"
                    self.assertIn(f"keyboard_id={question[1]}", logs.output[0])
                    self.assertIn("tracked=True", logs.output[0])
                    self.assertIn(f"source={source}", logs.output[-1])
                    self.assertIn("dialog=create", logs.output[-1])
                    self.assertIn(f"keyboard_id={question[1]}", logs.output[-1])
                    self.assertIn("tracked=True", logs.output[-1])
                    self.assertIn("result=deleted", logs.output[-1])
                    self.assertTrue(all(r.levelname == "INFO" for r in logs.records))

    async def test_cancel_untracked_and_disabled(self):
        for mode in ("untracked", "disabled"):
            cleanup.cleanup_set(1, True)
            await self.step("/remind")
            question = self.last()
            if mode == "untracked":
                self.app.user_data[1][1]["messages"].clear()
            else:
                cleanup.cleanup_set(1, False)
            with self.delete_errors(question) as calls, self.assertLogs("tickd", "INFO") as logs:
                await self.step("/cancel")
                await self.expire()
            self.assertFalse(calls)
            self.assertIn(question, self.messages)
            self.assertIn("result=" + mode, logs.output[-1])
            self.assertNotIn("deleteMessage", " ".join(logs.output))

    async def test_cancel_during_delivery_and_new_dialog(self):
        cleanup.cleanup_set(-1, True)
        self.insert(chat=-1)
        await self.step("/remind", chat=-1)
        old = self.last(-1)
        await self.run_job(self.queue.get_jobs_by_name("rem_1")[0])
        notification = self.last(-1)
        comment = await self.step("ordinary", chat=-1, user=2)
        with self.delete_errors(old, TimedOut()) as calls:
            await self.step("/cancel", chat=-1)
            await self.step("/remind", chat=-1)
            new = self.last(-1)
            await self.run_job(self.timer(old, 5))
            self.assertEqual(calls, [old, old])
            self.assertIn(new, self.messages)
            self.assertNotIn(old, self.messages)
            await self.step(">cancel", chat=-1)
        await self.expire()
        self.assertEqual(set(self.messages), {comment, notification})

    async def test_cancel_after_cleanup_enabled_mid_dialog(self):
        # Реальный переход настроек. У ранее отправленного вопроса есть ID,
        # но в момент его отправки удаление не было разрешено.
        await self.step("/cleanup off", chat=-1)
        command = await self.step("/remind", chat=-1)
        question = self.last(-1)
        state = self.app.user_data[1][-1]
        self.assertEqual(state["keyboard_id"], question[1])
        self.assertNotIn(question[1], state.get("messages", ()))
        await self.steps("/cleanup on", "/cancel", chat=-1)
        await self.expire()
        self.assertIn(question, self.messages)
        self.assertIn(command, self.messages)

    async def test_acceptance_delivery_before_wizard(self):
        await self.acceptance_flow("before")

    async def test_acceptance_delivery_while_sending(self):
        await self.acceptance_flow("sending")

    async def test_acceptance_delivery_before_send_response(self):
        await self.acceptance_flow("sent")

    async def test_acceptance_delivery_after_wizard(self):
        await self.acceptance_flow("after")

    async def acceptance_flow(self, timing):
        # Как на Кадате: очистка включена по умолчанию, без строки в settings.
        self.enterContext(patch.object(cleanup, "CLEANUP_DEFAULT", True))
        rem = self.insert(chat=-1, interval_sec=259200, at_time="22:30", text="Штатное")
        scheduled, = self.queue.get_jobs_by_name(f"rem_{rem}")
        await self.steps("/remind", ">kind:once", ">date:1", ">time:manual", "25:61",
                         "22:43", "Тест А", ">tg:1", ">tg:done", chat=-1)
        await self.steps("/list", ">open:2", ">edit:2", ">ed:text:2", chat=-1)
        keep = await self.reply_to_member("Ответ собеседнику", 2)
        await self.step("Тест Б", chat=-1)
        keep.add(await self.step("Контрольная реплика", chat=-1))
        await self.step("/list", chat=-1)
        self.assertIn("Тест Б", self.messages[self.last(-1)]["text"])
        self.assertEqual(self.app.update_processor.max_concurrent_updates, 1)

        async def deliver():
            await scheduled.run(self.app)
            self.assertEqual(self.errors, [])
            key = self.last(-1)
            self.assertIn("Штатное", self.messages[key]["text"])
            keep.add(key)

        attempts = []

        async def request(client, url, request_data=None, **kwargs):
            params = request_data.parameters
            prompt = url.endswith("/sendMessage") and params["text"] == "Что создаём?"
            if prompt and timing == "sending":
                await asyncio.create_task(deliver())
            result = await self.request(url, request_data, **kwargs)
            if prompt and timing == "sent":
                # Telegram уже создал вопрос, но PTB ещё ждёт ответ.
                await asyncio.create_task(deliver())
            if url.endswith("/deleteMessage"):
                attempts.append((params["chat_id"], params["message_id"]))
            return result

        with patch.object(HTTPXRequest, "do_request", request):
            if timing == "before":
                await deliver()
                self.now += dt.timedelta(seconds=13.602)
            await self.step("/remind", chat=-1)
            if timing == "after":
                await deliver()
            self.assertEqual(sum(v["text"].startswith("⏰") for v in self.messages.values()), 1)
            question, = [k for k, v in self.messages.items() if v["text"] == "Что создаём?"]
            state = self.app.user_data[1][-1]
            self.assertEqual(state["keyboard_id"], question[1])
            self.assertEqual(state["messages"], {question[1]})
            await self.step("/cancel", chat=-1)
            self.assertEqual(attempts, [question])
            self.assertNotIn(question, self.messages)
            self.assertEqual(self.messages[self.last(-1)]["text"], "Отменено.")
            self.assertIsNone(drafts.draft_get(state["draft_id"]))
            await self.expire()
            self.assertEqual(set(self.messages), keep)
        await self.run_job(self.queue.get_jobs_by_name("rem_2")[0])
        self.assertIn("Тест Б", self.messages[self.last(-1)]["text"])
        keep.add(self.last(-1))
        await self.expire()
        self.assertEqual(set(self.messages), keep)

    async def test_cancel_edit_keeps_only_final_card(self):
        self.insert()
        for action, result in (("/cancel", "deleted"), (">cancel", "kept")):
            await self.editor("time")
            card = self.last()
            with self.assertLogs("tickd", "INFO") as logs:
                await self.step(action)
            self.assertIn("dialog=edit", logs.output[-1])
            self.assertIn(f"keyboard_id={card[1]}", logs.output[-1])
            self.assertIn("result=" + result, logs.output[-1])
            self.assertEqual(card in self.messages, action == ">cancel")
            self.timer(self.last())
            await self.expire()
            self.assertFalse(self.messages)
        self.assertEqual(drafts.draft_get(1)["at_time"], "11:00")

    async def test_cancel_transient_error_retries_only_question(self):
        cleanup.cleanup_set(-1, True)
        for error, delay in ((NetworkError("private"), 5), (TimedOut(), 5), (RetryAfter(17), 17)):
            with self.subTest(error=type(error).__name__):
                await self.step("/remind", chat=-1)
                question = self.last(-1)
                with self.delete_errors(question, error) as calls, self.assertLogs("tickd") as logs:
                    await self.step("/cancel", chat=-1)
                    self.assertEqual(calls, [question])
                    self.assertIn(question, self.messages)
                    self.assertNotIn(-1, self.app.user_data[1])
                    reply = self.last(-1)
                    self.assertEqual(self.messages[reply]["text"], "Отменено.")
                    self.timer(reply)
                    await self.run_job(self.timer(question, delay))
                    self.assertNotIn(question, self.messages)
                    self.assertEqual(self.last(-1), reply)
                    await self.expire()
                    self.assertFalse(self.messages)
                    self.assertEqual(calls, [question, question])
                self.assertIn("WARNING:tickd:", logs.output[0])
                self.assertIn("deleteMessage", logs.output[0])
                self.assertIn(type(error).__name__, logs.output[0])
                self.assertIn(f"message_id={question[1]}", logs.output[0])
                self.assertIn("result=retry", logs.output[1])
                self.assertIn("result=deleted", logs.output[-1])
                self.assertNotIn("private", " ".join(logs.output))

    async def test_cancel_permanent_failure_safe_log(self):
        secret = "123:offline скрытая реплика\nподдельный журнал"
        for error in (Forbidden(secret), BadRequest(secret), BadRequest("Message to delete not found")):
            await self.step("/remind")
            question = self.last()
            with self.delete_errors(question, error) as calls, self.assertLogs("tickd") as logs:
                await self.step(">cancel")
                await self.expire()
            self.assertEqual(calls, [question])
            self.assertIn(question, self.messages)
            self.assertIn("result=failed", logs.output[-1])
            self.assertIn("WARNING:tickd:", logs.output[0])
            self.assertIn(type(error).__name__, logs.output[0])
            if "not found" in str(error):
                self.assertIn("сообщение не найдено", logs.output[0])
            for value in ("123:offline", "скрытая", "поддельный", "Что создаём?", "Отменено."):
                self.assertNotIn(value, " ".join(logs.output))

    async def test_cancel_retry_limit_and_cleanup_off(self):
        for disable in (False, True):
            cleanup.cleanup_set(1, True)
            await self.step("/remind")
            question = self.last()
            with self.delete_errors(question, TimedOut(), TimedOut()) as calls:
                await self.step(">cancel")
                job = self.timer(question, 5)
                if disable:
                    cleanup.cleanup_set(1, False)
                await self.run_job(job)
                self.assertEqual(len(calls), 1 if disable else 2)
                self.assertFalse(self.queue.get_jobs_by_name("del_%s_%s" % question))
                self.assertIn(question, self.messages)

    async def test_cancel_lost_delete_response(self):
        await self.step("/remind")
        question = self.last()
        # Удаление состоялось, ответ потерян. Повтор получает отказ от API.
        with self.delete_errors(question, TimedOut(), BadRequest("Message to delete not found")) as calls:
            await self.step("/cancel")
            self.messages.pop(question)
            with self.assertLogs("tickd", "WARNING") as logs:
                await self.run_job(self.timer(question, 5))
            self.assertIn("сообщение не найдено", logs.output[0])
            self.assertEqual(calls, [question, question])
            self.assertFalse(self.queue.get_jobs_by_name("del_%s_%s" % question))
        await self.expire()
        self.assertFalse(self.messages)

    async def test_cancel_negative_delete_result(self):
        await self.step("/remind")
        with patch.object(type(self.app.bot), "delete_message", return_value=False) as delete:
            with self.assertLogs("tickd") as logs:
                await self.step("/cancel")
        delete.assert_awaited_once()
        self.assertIn("WARNING:tickd:", logs.output[0])
        self.assertIn("result=failed", logs.output[-1])

    async def test_delayed_cleanup_warning_and_timeout(self):
        command = await self.step("/remind")
        with self.assertLogs("tickd", "INFO") as logs:
            await self.timeout()
            self.forbidden.add(command)
            await self.expire()
        self.assertNotIn("source=", " ".join(logs.output))
        self.assertIn("WARNING:tickd:", logs.output[-1])
        self.assertIn("Forbidden", logs.output[-1])
        self.assertEqual(set(self.messages), {command})
