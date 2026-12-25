import json
import sqlite3
import tempfile
import unittest
from unittest.mock import AsyncMock

from iva_bb import Adapter, UPDATE_TASK


class UpdateButton(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = tmp.name + "/journal.db"
        self.cfg = dict(bot=7, owner=42, botToken="7:test", pluginToken="a"*64,
                        personal="https://example.invalid", eve="http://127.0.0.1:1",
                        eveToken="test", channels=[dict(botTopic=0, write=True)])
        self.packet = dict(action="update", bot="7", owner="42", topic="11", message="12")
        self.start()

    def start(self):
        db = sqlite3.connect(self.path, isolation_level=None)
        self.addCleanup(db.close)
        self.adapter = Adapter(self.cfg, db, None)
        self.adapter.api = AsyncMock()
        self.adapter.telegram = AsyncMock(return_value={"chat": {"id": 42}, "message_thread_id": 11})

    def row(self):
        rows = self.adapter.db.execute("SELECT * FROM outgoing").fetchall()
        self.assertEqual(len(rows), 1)
        return rows[0]

    def test_owner_command_redelivery(self):
        packet = dict(self.packet)
        del packet["action"]
        packet["input"] = dict(target="personal", op="threads.create", project="iva", text="task")
        receipt = self.adapter.submit(packet)
        self.start()
        self.assertEqual(self.adapter.submit(packet), receipt)
        packet["input"]["text"] = "changed"
        with self.assertRaises(ValueError):
            self.adapter.submit(packet)
        self.assertEqual(self.row()["phase"], "submit")

    async def test_fixed_task_and_topic(self):
        receipt = self.adapter.submit(self.packet)
        self.assertRegex(receipt, r"^P-[a-f0-9]{12}$")
        self.adapter.api.return_value = {"state": "done", "data": '{"thread":"thr_abcde"}'}
        await self.adapter.deliver(self.row())
        request = self.adapter.api.call_args.args[1]
        self.assertEqual(request["target"], "personal")
        self.assertEqual(request["request"]["command"],
                         dict(op="threads.create", project="iva", text=UPDATE_TASK, title="Обновление форка"))
        for word in ("git merge", "artbear/iva-agent", "smixs/iva-agent", "без force", ".iva-dev"):
            self.assertIn(word, UPDATE_TASK)
        args = self.adapter.telegram.call_args.args
        self.assertEqual(args[1]["botTopic"], 11)
        self.assertIn(receipt, args[2]["text"])
        self.assertIn("Тред создан", args[2]["text"])
        self.assertEqual(self.row()["phase"], "ack")

    async def test_lost_reply_and_restart_only_check(self):
        receipt = self.adapter.submit(self.packet)
        first = self.row()
        self.adapter.api.side_effect = TimeoutError()
        with self.assertRaises(TimeoutError):
            await self.adapter.deliver(first)
        self.assertEqual(self.adapter.api.call_args.args[1]["request"]["kind"], "submit")
        self.adapter.db.close()
        self.start()
        self.assertEqual(self.adapter.submit(self.packet), receipt)
        await self.adapter.deliver(first)  # stale snapshot cannot submit again
        self.adapter.api.assert_not_called()
        for state in ("unknown", "running", "rejected"):
            self.adapter.api.return_value = {"state": state}
            await self.adapter.deliver(self.row())
            req = self.adapter.api.call_args.args[1]["request"]
            self.assertEqual(req["kind"], "check")
            self.assertEqual(req["id"], first["id"])
            self.assertNotIn("command", req)
        self.assertEqual(self.row()["phase"], "rejected")

    def test_denies_overrides_and_uses_existing_permissions(self):
        for change in (dict(owner="43"), dict(bot="8"), dict(input={}), dict(project="other"),
                       dict(target="work"), dict(text="replace"), dict(topic="-1")):
            with self.assertRaises(ValueError):
                self.adapter.submit({**self.packet, **change})
        self.cfg["channels"][0]["write"] = False
        with self.assertRaises(ValueError):
            self.adapter.submit(self.packet)
        self.assertEqual(self.adapter.db.execute("SELECT count(*) FROM outgoing").fetchone()[0], 0)

    def test_ordinary_requests_keep_their_protocol(self):
        packet = {**self.packet, "input": dict(target="personal", op="projects.list")}
        del packet["action"]
        self.adapter.submit(packet)
        self.assertEqual(self.row()["phase"], "submit")
        self.assertEqual(json.loads(self.row()["body"]), {"op": "projects.list"})
