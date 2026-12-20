"""Run via stdin in a networkless Tickd container with an empty tmpfs at /data."""

import asyncio
import os
import platform
import sqlite3
import sys
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

assert Path.cwd() == Path("/app")
assert not Path(".env").exists()
assert platform.machine() == {"amd64": "x86_64", "arm64": "aarch64"}[sys.argv[1]]
assert os.environ["DB_PATH"] == "/data/reminders.db"
assert not Path(os.environ["DB_PATH"]).exists()
os.environ["BOT_TOKEN"] = "123456:offline"

import bot
import config

ZoneInfo(config.DEFAULT_TZ)
with patch.object(bot.Application, "run_polling", autospec=True) as polling:
    bot.main()
    polling.assert_called_once()
    app = polling.call_args.args[0]
    assert app.job_queue is not None
    asyncio.run(app.post_init(app))

with sqlite3.connect(config.DB_PATH) as db:
    db.execute("SELECT next_run_at FROM reminders LIMIT 0")
    assert db.execute("PRAGMA integrity_check").fetchone() == ("ok",)

print(f"OK: {platform.machine()}, Python {platform.python_version()}, SQLite {sqlite3.sqlite_version}")
