"""Контракт с плагинами iva-personal и iva-work. Без сети и учётных данных."""
import asyncio
import json
import sqlite3
import unittest
import urllib.error
from unittest.mock import AsyncMock, patch

import iva_bb


def message(seq, text, author="assistant"):
    return dict(seq=seq, author=author, text=text)


def prompt(row, seq=1):
    return message(seq, "[iva-bb/" + row["id"] + "]\nзадание", "user")


class FollowTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:", isolation_level=None)
        self.addCleanup(self.db.close)
        self.cfg = dict(owner=20, bot=10, botToken="10:dummy", personal="https://bb.example.test",
                        pluginToken="a"*64, eve="http://127.0.0.1:1234", eveToken="test",
                        channels=[dict(botTopic=0, work=True, write=True), dict(botTopic=42, write=True)])
        self.thread = "thr_12345"
        self.status = dict(thread=self.thread, status="active", queued=0, needsOwner=False)
        self.history = []
        self.calls = []
        self.sent = []
        self.start()

    def start(self):
        self.adapter = iva_bb.Adapter(self.cfg, self.db, None)
        self.adapter.api = self.api
        self.adapter.telegram = self.telegram

    async def api(self, path, body):
        self.assertEqual(path, "exchange")
        self.calls.append(body)
        req = body["request"]
        if req["kind"] == "ack":
            return {"state": "delivered"}
        self.assertEqual(req["kind"], "submit")
        cmd = req["command"]
        op = cmd["op"]
        if op == "threads.status":
            data = self.status
        elif op == "threads.read":
            msgs = [m for m in self.history if m["seq"] < cmd.get("before", 9999)][-cmd["limit"]:]
            budget, page = 12000, []
            for m in reversed(msgs):
                if budget <= 0:
                    break
                raw = m["text"].encode("utf-16-le")[:2 * min(3000, budget)]
                page.insert(0, dict(m, text=raw.decode("utf-16-le", "surrogatepass")))
                budget -= len(raw) // 2
            data = {"messages": page, "before": page[0]["seq"] if page else None}
        elif op == "threads.create":
            data = dict(thread=self.thread, delivery="created")
        elif op == "threads.send":
            data = dict(thread=self.thread, delivery="queued", queue="q")
        else:
            self.fail(op)
        return dict(state="done", data=iva_bb.dump(data))

    async def telegram(self, method, route, payload):
        self.assertEqual(method, "sendMessage")
        self.assertEqual(payload["parse_mode"], "MarkdownV2")
        self.sent.append((route["botTopic"], payload["text"]))
        return dict(chat=dict(id=20), message_thread_id=route["botTopic"], message_id=1000+len(self.sent))

    def rows(self):
        return self.db.execute("""SELECT w.*,o.channel,o.target,o.project_topic
            FROM watches w JOIN outgoing o USING(id) WHERE w.due IS NOT NULL ORDER BY o.rowid""").fetchall()

    async def launch(self, target="personal", topic=77, send=False):
        cmd = dict(target=target, op="threads.create", project="test", text="Задание")
        if send:
            cmd = dict(target=target, op="threads.send", thread=self.thread, text="Далее")
        packet = dict(bot="10", owner="20", message=str(100+len(self.calls)), topic=str(topic), input=cmd)
        self.assertEqual(self.adapter.submit(packet), self.adapter.submit(packet))
        for phase in ("submit", "ack"):
            row = self.db.execute("SELECT * FROM outgoing ORDER BY rowid DESC").fetchone()
            self.assertEqual(row["phase"], phase)
            await self.adapter.deliver(row)
        self.sent.clear()
        return self.rows()[-1]

    async def poll(self):
        for row in self.rows():
            await self.adapter.follow(row)

    async def test_create_title_validation_and_delivery(self):
        base = dict(bot="10", owner="20", topic="77")
        iva_bb.validate(dict(op="threads.create", text="x", title="\ud800" * 80))
        with self.assertRaises(ValueError):
            iva_bb.validate(dict(op="threads.create", text="x", title="\ud800" * 81))
        for i, title in enumerate([None, "  Проверка 😀  "]):
            cmd = dict(target="personal", op="threads.create", project="test", text="Задание")
            if title is not None:
                cmd["title"] = title
            self.adapter.submit(dict(base, message=str(200+i), input=cmd))
            row = self.db.execute("SELECT * FROM outgoing ORDER BY rowid DESC").fetchone()
            await self.adapter.deliver(row)
            self.assertEqual(self.calls[-1]["request"]["command"], {k:v for k,v in cmd.items() if k != "target"})
        for title in ["", "   ", "x\n", "\rx", "x"*81, "😀"*41]:
            with self.subTest(title=title), self.assertRaises(ValueError):
                self.adapter.submit(dict(base, message="300", input=dict(target="personal", op="threads.create", text="x", title=title)))
        with self.assertRaises(ValueError):
            self.adapter.submit(dict(base, message="300", input=dict(target="personal", op="threads.create", text="x", unknown=True)))

    async def test_result_after_expiry_restart_and_pagination(self):
        row = await self.launch("work")
        self.history = [prompt(row)] + [message(n, "ход работы") for n in range(2, 45)]
        self.history.append(message(45, "**Итог** — 4!"))
        self.calls.clear()
        await self.poll()
        self.assertFalse(self.sent)
        self.db.execute("UPDATE outgoing SET expires=0")
        self.adapter.cleanup()
        self.start()
        self.status.update(status="idle", queued=1)
        await self.poll()
        self.assertFalse(self.sent)
        self.status.update(queued=0)
        await self.poll()
        self.start()
        await self.poll()
        self.assertEqual(len(self.sent), 1)
        topic, text = self.sent[0]
        self.assertEqual(topic, 77)
        self.assertIn("Рабочий BB", text)
        self.assertIn("W-", text)
        self.assertIn("*Итог* — 4\\!", text)
        for hidden in ("ход работы", "задание", self.thread, "messages", "Заявка"):
            self.assertNotIn(hidden, text)
        self.assertFalse(self.rows())
        self.assertEqual(self.db.execute("SELECT message_id FROM watches").fetchone()[0], 1001)
        ids = set()
        for call, ack in zip(self.calls[::2], self.calls[1::2]):
            self.assertEqual(call["target"], "work")
            req = call["request"]
            self.assertEqual(req["channel"], row["channel"])
            self.assertNotIn(req["id"], ids)
            ids.add(req["id"])
            self.assertEqual(ack["request"], dict(channel=row["channel"], id=req["id"], kind="ack"))
        self.adapter.cleanup()
        self.assertEqual(self.db.execute("SELECT count(*) FROM outgoing").fetchone()[0], 0)

    async def test_marker_at_snapshot_budget_boundary(self):
        row = await self.launch()
        self.status.update(status="idle")
        self.history = [prompt(row)] + [message(n, "a"*3000) for n in range(2, 5)]
        self.history.append(message(5, "Р"*2990))
        await self.poll()
        self.assertEqual(len(self.sent), 1)
        self.assertIn("Р"*2990, self.sent[0][1])

    async def test_question_restart_continue_and_error(self):
        row = await self.launch(topic=42)
        self.history = [prompt(row), message(5, "Какой вариант?")]
        self.status.update(needsOwner=True)
        await self.poll()
        self.start()
        await self.poll()
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self.sent[0][0], 42)
        self.assertIn("Какой вариант?", self.sent[0][1])
        self.status.update(needsOwner=False)
        await self.poll()
        self.status.update(needsOwner=True)
        self.history.append(message(9, "промежуточный текст"))
        await self.poll()
        self.assertEqual(len(self.sent), 2)
        self.assertIn("Нужен ваш ответ", self.sent[-1][1])
        self.assertNotIn("промежуточный", self.sent[-1][1])
        self.status.update(needsOwner=False, status="error")
        await self.poll()
        await self.poll()
        self.assertEqual(len(self.sent), 3)
        self.assertIn("Ошибка", self.sent[-1][1])
        self.assertNotIn("промежуточный", self.sent[-1][1])

    async def test_wait_then_resume_in_bb(self):
        row = await self.launch(topic=0)
        self.history = [prompt(row)]
        self.status.update(needsOwner=True)
        await self.poll()
        self.history.append(message(12, "Готово"))
        self.status.update(status="idle", needsOwner=False)
        await self.poll()
        self.assertEqual([x[0] for x in self.sent], [0, 0])
        self.assertIn("Готово", self.sent[1][1])
        self.assertFalse(self.rows())

    async def test_queued_send_never_replays_previous_turn(self):
        old = await self.launch()
        self.history = [prompt(old), message(2, "Продолжить?")]
        self.status.update(needsOwner=True)
        await self.poll()
        new = await self.launch(topic=88, send=True)
        self.status.update(needsOwner=False, status="idle")
        await self.poll()
        self.assertFalse(self.sent)
        self.history.extend([prompt(new, 6), message(7, "Новый итог")])
        await self.poll()
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self.sent[0][0], 88)
        self.assertIn("Новый итог", self.sent[0][1])
        self.assertFalse(self.rows())

    async def test_two_turns_in_one_snapshot(self):
        one = await self.launch(topic=11)
        two = await self.launch(topic=22, send=True)
        self.history = [prompt(one), message(2, "первый"), prompt(two, 3), message(4, "второй")]
        self.status.update(status="idle")
        await self.poll()
        self.assertEqual([t for t, _ in self.sent], [11, 22])
        self.assertIn("первый", self.sent[0][1])
        self.assertNotIn("второй", self.sent[0][1])
        self.assertIn("второй", self.sent[1][1])

    async def test_denial_and_outage_are_silent(self):
        await self.launch("work")
        self.adapter.api = AsyncMock(side_effect=TimeoutError)
        with self.assertRaises(TimeoutError):
            await self.poll()
        self.start()
        self.cfg["channels"][0]["work"] = False
        self.calls.clear()
        with self.assertRaises(PermissionError):
            await self.poll()
        self.assertFalse(self.calls)
        self.assertFalse(self.sent)

    async def test_retry_after_429_resumes_at_failed_page(self):
        row = await self.launch()
        self.status.update(status="idle")
        self.history = [prompt(row), message(9, "!"*2900)]
        async def limited(method, route, payload):
            if self.sent:
                raise urllib.error.HTTPError("test", 429, "busy", {}, None)
            return await self.telegram(method, route, payload)
        self.adapter.telegram = limited
        with patch.object(asyncio, "sleep", new_callable=AsyncMock):
            with self.assertRaises(urllib.error.HTTPError):
                await self.poll()
            self.start()
            await self.poll()
        self.assertEqual(len(self.sent), 2)
        self.assertEqual(sum(text.count("!") for _, text in self.sent), 2900)
        self.assertFalse(self.rows())

    async def test_no_replay_after_lost_telegram_response(self):
        row = await self.launch()
        self.status.update(status="idle")
        self.history = [prompt(row), message(2, "готово")]
        async def lost(*args):
            await self.telegram(*args)
            raise TimeoutError
        self.adapter.telegram = lost
        with self.assertRaises(TimeoutError):
            await self.poll()
        self.start()
        with self.assertLogs(level="WARNING"):
            await self.poll()
        self.assertEqual(len(self.sent), 1)
        self.assertIsNone(self.db.execute("SELECT message_id FROM watches").fetchone()[0])

    async def test_active_worker_retries_then_stops(self):
        row = await self.launch("work")
        self.status.update(status="idle")
        self.history = [prompt(row), message(5, "Ответ")]
        self.adapter.api = AsyncMock(side_effect=TimeoutError)
        async def tick():
            self.db.execute("UPDATE watches SET due=0 WHERE due IS NOT NULL")
            with patch.object(asyncio, "sleep", side_effect=asyncio.CancelledError):
                with self.assertRaises(asyncio.CancelledError):
                    await self.adapter.watch("work")
        with self.assertLogs(level="WARNING"):
            await tick()
        self.assertFalse(self.sent)
        self.start()
        await tick()
        await tick()
        self.assertEqual(len(self.sent), 1)
        self.assertFalse(self.rows())

    async def test_pending_question_belongs_only_to_current_turn(self):
        one = await self.launch()
        await self.launch(topic=88, send=True)
        self.history = [prompt(one), message(2, "Уточните регион?")]
        self.status.update(needsOwner=True, queued=1)
        await self.poll()
        self.history.append(message(3, "Ожидаю"))
        await self.poll()
        self.assertEqual([t for t, _ in self.sent], [77])

    async def test_early_failure_without_turn_and_route_change(self):
        await self.launch()
        self.status.update(status="error")
        await self.poll()
        self.assertIn("Ошибка", self.sent[0][1])
        await self.launch(topic=88)
        self.cfg["channels"].append(dict(botTopic=88, write=False))
        self.start()
        with self.assertRaises(PermissionError):
            await self.poll()
        self.assertFalse(self.sent)
