"""Адаптер внутри действующего процесса telegram-userbot. Не читает поток Bot API."""
import asyncio
import base64
import hashlib
import io
import json
import os
import logging
import re
import secrets
import socket
import sqlite3
import time
import urllib.error
import urllib.parse
import urllib.request
from contextlib import asynccontextmanager, suppress
from pathlib import Path

import bb_markdown

# Кнопка передаёт только происхождение. Ни чат, ни модель не выбирают адресат и задание.
UPDATE_TASK = """Обнови форк Ивы до последнего стабильного релиза smixs/iva-agent на main.
Проверь URL обоих репозиториев и SHA, стабильную метку и её принадлежность main. Не бери beta или непомеченный HEAD.
Сохрани все правки в ББ и на сервере, включая незакоммиченные и неотслеживаемые файлы. Подготовь проверяемую точку отката кода, сборки, настроек, данных и vault вне рабочего дерева. Не публикуй резервные копии.
Интегрируй релиз через git merge в актуальный main artbear/iva-agent. Сохрани доработки форка, включая маршрутизацию Telegram, мост ББ и кнопку обновления. При неоднозначных конфликтах остановись и спроси владельца.
Собери и протестируй результат, имитируя ББ без создания тредов. Проверь весь публикуемый diff и коммиты на секреты и личные данные. При проблемах остановись.
Сделай push только в artbear/iva-agent main без force, сверь SHA удалённого main. Не публикуй ничего в upstream.
Обнови сервер из проверенного коммита только для developer checkout с .iva-dev. Не запускай штатный updater, repair, установщик или кнопку обновления. Если переход ещё не выполнен, остановись до изменения сервера.
При остановленных писателях учти миграции релиза, собери, запусти службы, сверь SHA сервера, проверь здоровье Ивы, Telegram, мост ББ, таймеры и обнаружение релизов. При сбое восстанови согласованную копию и проверь её. Отчитайся об итогах, SHA, проверках и откате."""

SIZE = 5 * 1024 * 1024
CHUNK = 128 * 1024
HEX = r"[0-9a-f]{64}"
THREAD = r"thr_[a-z0-9]{5,32}"
SESSION = r"iva_[0-9a-f]{32}"


def require(value):
    if not value:
        raise ValueError("denied")


def dump(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def sha(data):
    return hashlib.sha256(data if isinstance(data, bytes) else data.encode()).hexdigest()


def number(value):
    return type(value) is int and 0 < value < 2**53


def validate(command):
    fields = {
        "projects.list": (), "threads.list": (), "threads.create": ("text",), "threads.send": ("thread", "text"),
        "threads.status": ("thread",), "threads.read": ("thread",),
        "artifacts.list": ("thread",), "artifacts.get": ("thread", "artifact"),
    }
    op = command["op"]
    needed = {"op", *fields[op]}
    extra = {"threads.read": {"limit", "before"}, "projects.list": {"offset"},
             "threads.list": {"project", "offset"}, "threads.create": {"project", "title"}}.get(op, set())
    require(needed <= command.keys() <= needed | extra)
    if "project" in command:
        value = command["project"]
        require(isinstance(value, str) and value.strip() not in ("", "*")
                and len(value.strip().encode("utf-16-le")) <= 512)
    if "title" in command:
        value = command["title"]
        require(isinstance(value, str) and "\r" not in value and "\n" not in value
                and 0 < len(value.strip("\u0009\u000b\u000c\u0020\u00a0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a\u2028\u2029\u202f\u205f\u3000\ufeff").encode("utf-16-le", "surrogatepass")) <= 160)
    if "offset" in command:
        require(type(command["offset"]) is int and 0 <= command["offset"] < 2**53)
    if "thread" in needed:
        require(re.fullmatch(THREAD, command["thread"]))
    if "text" in needed:
        require(isinstance(command["text"], str) and command["text"].strip()
                and len(command["text"].encode("utf-16-le")) <= 8000)
    if "artifact" in needed:
        require(re.fullmatch(HEX, command["artifact"]))
    require(number(command.get("limit", 5)) and command.get("limit", 5) <= 20 and number(command.get("before", 1)))


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def request(url, headers, body=None, stream=False):
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
    if isinstance(body, dict):
        headers = {**headers, "Content-Type": "application/json"}
        body = dump(body).encode()
    req = urllib.request.Request(url, data=body, headers=headers)
    with opener.open(req, timeout=100 if stream else 21) as res:
        require(res.status == 200)
        if stream:
            return stream_answer(res)
        data = res.read(2_000_001)
        require(len(data) <= 2_000_000)
        return json.loads(data)


def stream_answer(stream):
    turn, answer, total = None, None, 0
    for line in stream:
        total += len(line)
        require(total <= 4_000_000)
        if not line.strip():
            continue
        event = json.loads(line)
        kind, data = event["type"], event["data"]
        if kind == "turn.started":
            require(turn is None)
            turn = data["turnId"]
        if kind == "message.completed" and turn and data.get("turnId") == turn:
            answer = data["message"]
        if kind in {"session.failed", "turn.failed", "turn.cancelled"}:
            raise ValueError("turn failed")
        if kind == "session.waiting":
            require(turn and data.get("turnId") == turn and isinstance(answer, str) and answer.strip())
            return {"turn": turn, "text": answer[:12000], "truncated": len(answer) > 12000}
    raise ValueError("incomplete")


def multipart(fields, name, mime, content):
    boundary = secrets.token_hex(24)
    parts = [f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode()
             for k, v in fields.items()]
    parts += [f'--{boundary}\r\nContent-Disposition: form-data; name="document"; filename="{name}"\r\n'
              f'Content-Type: {mime}\r\n\r\n'.encode(), content, f"\r\n--{boundary}--\r\n".encode()]
    return {"Content-Type": "multipart/form-data; boundary=" + boundary}, b"".join(parts)


def verify_file(meta, data):
    require(len(data) == meta["size"] and 0 < len(data) <= SIZE and sha(data) == meta["sha256"])
    name, mime = meta["name"], meta["mime"]
    require(re.fullmatch(r"[\w .()-]{1,120}\.(txt|png|pdf)", name, re.I) and not name.startswith("."))
    if mime == "application/pdf":
        require(name.lower().endswith(".pdf") and data.startswith(b"%PDF-"))
    elif mime == "image/png":
        require(name.lower().endswith(".png") and data.startswith(b"\x89PNG\r\n\x1a\n"))
    else:
        require(mime == "text/plain" and name.lower().endswith(".txt") and b"\0" not in data)
        data.decode()


def topic_of(message):
    reply = message.reply_to
    if reply is None:
        return 0
    if not getattr(reply, "forum_topic", False):
        return None  # Не угадываем тему ответа без однозначного признака.
    return reply.reply_to_top_id or reply.reply_to_msg_id


class Adapter:
    def __init__(self, cfg, db, client):
        self.db, self.cfg, self.client = db, cfg, client
        self.bot, self.owner = cfg["bot"], cfg["owner"]
        require(number(self.bot) and number(self.owner) and self.bot != self.owner)
        require(cfg["botToken"].startswith(str(self.bot) + ":") and re.fullmatch(HEX, cfg["pluginToken"]))
        require(re.fullmatch(r"https://[a-zA-Z0-9.-]+(:[0-9]{1,5})?", cfg["personal"]))
        require(re.fullmatch(r"http://127\.0\.0\.1:[0-9]{1,5}", cfg["eve"]) and cfg["eveToken"])
        self.routes = {}
        self.general_channel = sha(f"{self.bot}:{self.owner}:0")
        for route in cfg["channels"]:
            a, b = route["botTopic"], route.get("userTopic")
            require((number(a) or a == 0) and (b is None or number(b) or b == 0))
            require(b is None or ((a == 0) == (b == 0)))
            channel = sha(f"{self.bot}:{self.owner}:{a}")
            require(channel not in self.routes and (b is None or all(
                b != other.get("userTopic") for other in self.routes.values())))
            self.routes[channel] = route
        require(0 < len(self.routes) <= 50)
        self.next_read = 0
        self.delivery_lock = asyncio.Lock()
        db.row_factory = sqlite3.Row
        db.executescript("""
            PRAGMA secure_delete=ON;
            CREATE TABLE IF NOT EXISTS outgoing(
                id TEXT PRIMARY KEY, channel TEXT, target TEXT, fingerprint TEXT,
                body TEXT, phase TEXT, expires INTEGER, due INTEGER, notified INTEGER DEFAULT 0,
                project_topic INTEGER);
            CREATE TABLE IF NOT EXISTS incoming(
                id TEXT PRIMARY KEY, channel TEXT, fingerprint TEXT, receipt TEXT, expires INTEGER);
            CREATE TABLE IF NOT EXISTS sessions(
                id TEXT PRIMARY KEY, channel TEXT, actor TEXT, remote TEXT UNIQUE, updated INTEGER);
            CREATE TABLE IF NOT EXISTS aliases(
                name TEXT, channel TEXT, target TEXT, thread TEXT, PRIMARY KEY(name,channel,target));
            CREATE TABLE IF NOT EXISTS bindings(
                channel TEXT PRIMARY KEY, topic INTEGER, proof TEXT, deadline INTEGER, verified INTEGER);
            CREATE TABLE IF NOT EXISTS watches(
                id TEXT PRIMARY KEY, thread TEXT NOT NULL, due REAL, created INTEGER NOT NULL,
                waiting INTEGER, event TEXT, part INTEGER DEFAULT 0, sending INTEGER DEFAULT 0,
                message_id INTEGER);
            UPDATE outgoing SET phase='unknown',body=NULL WHERE phase='sending';
        """)
        if "project_topic" not in {row["name"] for row in db.execute("PRAGMA table_info(outgoing)")}:
            db.execute("ALTER TABLE outgoing ADD COLUMN project_topic INTEGER")

    async def api(self, path, body):
        return await asyncio.to_thread(request, self.cfg["personal"] + "/api/v1/plugins/iva-personal/http/" + path,
                                       {"x-bb-plugin-token": self.cfg["pluginToken"]}, body)

    async def telegram(self, method, route, payload, file=None):
        require(method in {"createForumTopic", "sendMessage", "sendDocument"})
        body = {**payload, "chat_id": self.owner}
        if method != "createForumTopic" and route["botTopic"]:
            body["message_thread_id"] = route["botTopic"]
        if method == "sendMessage":
            body["link_preview_options"] = {"is_disabled": True}
        headers = {}
        if file:
            headers, body = multipart(body, *file)
        result = await asyncio.to_thread(request, "https://api.telegram.org/bot" + self.cfg["botToken"] + "/" + method,
                                         headers, body)
        require(result.get("ok"))
        return result["result"]

    def submit(self, packet):
        update = packet.get("action") == "update"
        require(set(packet) == {"owner", "bot", "topic", "message", "action" if update else "input"})
        require(packet["owner"] == str(self.owner) and packet["bot"] == str(self.bot))
        require(re.fullmatch("0|[1-9][0-9]{0,15}", packet["topic"]))
        require(re.fullmatch("[1-9][0-9]{0,15}", packet["message"]))
        source = sha(f"{self.bot}:{self.owner}:{packet['topic']}")
        cmd = ({"target": "personal", "op": "threads.create", "project": "iva", "text": UPDATE_TASK, "title": "Обновление форка"}
               if update else packet["input"].copy())
        target = cmd.pop("target")
        # Все темы владельца используют права базового канала, если нет явной настройки.
        # Тема ответа относится только к заявке и не открывает BB доступ к истории Telegram.
        channel = source if source in self.routes else self.general_channel
        require(channel in self.routes)
        reply_topic = None if channel == source else int(packet["topic"])
        require(reply_topic is None or number(reply_topic))
        route = self.routes[channel]
        require(target == "personal" or (target == "work" and route.get("work") is True))
        if cmd["op"] in {"threads.create", "threads.send"}:
            require(route.get("write") is True)
        if re.fullmatch(r"[PW]-[a-f0-9]{12}", cmd.get("thread", "")):
            link = self.db.execute("SELECT thread FROM aliases WHERE name=? AND channel=? AND target=?",
                                   (cmd["thread"], channel, target)).fetchone()
            require(link)
            cmd["thread"] = link[0]
        validate(cmd)
        key = sha(f"in:{source}:{packet['message']}")
        body = dump(cmd)
        fingerprint = sha(target + body)
        prior = self.db.execute("SELECT fingerprint FROM outgoing WHERE id=?", (key,)).fetchone()
        if prior:
            require(prior[0] == fingerprint)
        else:
            now = int(time.time())
            require(self.db.execute("SELECT count(*) FROM outgoing WHERE body IS NOT NULL").fetchone()[0] < 60)
            self.db.execute("""INSERT INTO outgoing
                (id,channel,target,fingerprint,body,phase,expires,due,project_topic)
                VALUES(?,?,?,?,?,?,?,?,?)""",
                (key, channel, target, fingerprint, body, "submit_once" if update else "submit", now + 900, now, reply_topic))
        return self.alias(target, key)

    @staticmethod
    def alias(target, value):
        return ("W-" if target == "work" else "P-") + value[:12]

    async def exchange(self, row, kind, **extra):
        return await self.api("exchange", {"target": row["target"], "request": {
            "id": row["id"], "channel": row["channel"], "kind": kind, **extra}})

    async def file(self, row, meta):
        require(meta["artifact"] == json.loads(row["body"])["artifact"])
        require(number(meta["size"]) and meta["size"] <= SIZE)
        data = io.BytesIO()
        for index in range((meta["size"] + CHUNK - 1) // CHUNK):
            require(row["expires"] > time.time())
            piece = await self.exchange(row, "chunk", index=index)
            chunk = base64.b64decode(piece["bytes"], validate=True)
            require(len(chunk) == min(CHUNK, meta["size"] - index * CHUNK))
            data.write(chunk)
        verify_file(meta, data.getvalue())
        final = await self.exchange(row, "check")
        require(final["state"] == "done" and json.loads(final["data"]) == meta)
        return meta["name"], meta["mime"], data.getvalue()

    def link(self, row, thread):
        require(re.fullmatch(THREAD, thread))
        name = self.alias(row["target"], sha(thread))
        self.db.execute("INSERT OR IGNORE INTO aliases VALUES(?,?,?,?)", (name, row["channel"], row["target"], thread))
        return name

    def reply_route(self, row):
        route = self.routes[row["channel"]]
        # Сохраняем имя колонки предыдущей версии для уже поставленных в очередь запросов.
        topic = row["project_topic"]
        if topic is None:
            return route
        require(route["botTopic"] == 0 and number(topic))
        return {"botTopic": topic, "work": route.get("work"), "write": route.get("write")}

    async def send_part(self, row, text, attachment=None):
        require(time.time() < row["expires"])
        route = self.reply_route(row)
        if attachment:
            sent = await self.telegram("sendDocument", route, {"caption": text, "parse_mode": "MarkdownV2"}, attachment)
        else:
            sent = await self.telegram("sendMessage", route, {"text": text, "parse_mode": "MarkdownV2"})
        if row["project_topic"] is not None:
            require(sent["chat"]["id"] == self.owner and sent["message_thread_id"] == row["project_topic"])

    async def notify(self, row, text):
        label = self.alias(row["target"], row["id"])
        async with self.delivery_lock:
            await self.send_part(row, bb_markdown.notice(row["target"], label, text))

    async def deliver(self, row):
        key, phase = row["id"], row["phase"]
        route = self.reply_route(row)
        label = self.alias(row["target"], key)
        require(row["target"] == "personal" or route.get("work") is True)
        if phase == "ack":
            await self.exchange(row, "ack")
            self.db.execute("UPDATE outgoing SET phase='delivered' WHERE id=?", (key,))
            return
        cmd = json.loads(row["body"])
        require(cmd["op"] not in {"threads.create", "threads.send"} or route.get("write") is True)
        if phase == "submit_once":
            # SQLite в autocommit. Даже при падении между записью и HTTP разрешена только сверка.
            claimed = self.db.execute("UPDATE outgoing SET phase='check' WHERE id=? AND phase='submit_once'", (key,))
            if not claimed.rowcount:
                return
            phase = "submit"
        result = await self.exchange(row, phase, **({"command": cmd} if phase == "submit" else {}))
        state = result["state"]
        if state in {"running", "unknown"}:
            self.db.execute("UPDATE outgoing SET phase='check',due=?,notified=1 WHERE id=?", (time.time()+7, key))
            if not row["notified"]:
                info = {"running": "В работе.",
                        "unknown": "Исход неизвестен. Идёт сверка, повторного запуска не будет."}
                await self.notify(row, info[state])
            return
        require(state in {"done", "rejected", "expired", "delivered"})
        attachment = None
        if state == "done":
            data = json.loads(result["data"])
            if cmd["op"] == "artifacts.get":
                attachment = await self.file(row, data)
            if cmd["op"] == "threads.list":
                for item in data:
                    item["thread"] = self.link(row, item["thread"])
            thread = cmd.get("thread")
            if cmd["op"] in {"threads.status", "threads.create", "threads.send"}:
                require(thread is None or thread == data["thread"])
                thread = data["thread"]
            pages = bb_markdown.reply(row["target"], label, cmd, data, self.link(row, thread) if thread else None)
        else:
            text = {"rejected": "Отказано.", "expired": "Срок истёк.", "delivered": "Уже доставлено."}[state]
            pages = [bb_markdown.notice(row["target"], label, text)]
        require(pages and (not attachment or len(pages) == 1))
        # Оба BB используют один чат. Отправляем части подряд, отмечая начало после ожидания.
        async with self.delivery_lock:
            require(time.time() < row["expires"])
            if state == "done" and cmd["op"] in {"threads.create", "threads.send"}:
                # Сначала сохраняем привязку. Сбой отправки квитанции не отменяет поручение.
                self.track(row, thread, cmd["op"] == "threads.create")
            self.db.execute("UPDATE outgoing SET phase='sending',body=NULL WHERE id=?", (key,))
            try:
                for index, text in enumerate(pages):
                    if index:
                        await asyncio.sleep(1)
                    await self.send_part(row, text, attachment)
            except Exception:
                # После неопределённого ответа Telegram нельзя безопасно повторить отправку.
                self.db.execute("UPDATE outgoing SET phase='unknown' WHERE id=?", (key,))
                raise
            self.db.execute("UPDATE outgoing SET phase=? WHERE id=?", ("ack" if state == "done" else state, key))

    def track(self, row, thread, created):
        require(re.fullmatch(THREAD, thread))
        self.db.execute("INSERT OR IGNORE INTO watches(id,thread,due,created) VALUES(?,?,?,?)",
                        (row["id"], thread, time.time() + 5, created))

    async def probe(self, row, op, **options):
        # BB кэширует снимок по ID. У каждого чтения собственная заявка без очереди Telegram.
        query = {"target": row["target"], "channel": row["channel"], "id": secrets.token_hex(32)}
        cmd = {"op": op, "thread": row["thread"], **options}
        result = await self.exchange(query, "submit", command=cmd)
        if result["state"] == "rejected":
            raise PermissionError()
        require(result["state"] == "done")
        data = json.loads(result["data"])
        await self.exchange(query, "ack")
        return data

    async def turn(self, row):
        """Последняя видимая реплика между меткой заявки и следующим поручением."""
        marker = "[iva-bb/" + row["id"] + "]"
        answer, newer, before = None, False, None
        while True:
            # У BB бюджет 12 000 единиц UTF-16 на страницу и 3 000 на реплику.
            # При большем лимите последняя реплика может оборваться внутри метки.
            page = await self.probe(row, "threads.read", limit=4, **({"before": before} if before else {}))
            for msg in reversed(page["messages"]):
                require(number(msg["seq"]) and (before is None or msg["seq"] < before))
                if msg["author"] == "user":
                    if msg["text"].partition("\n")[0] == marker:
                        return answer, newer
                    newer, answer = True, None
                elif msg["author"] == "assistant" and answer is None and msg["text"].strip():
                    answer = msg
            cursor = page.get("before")
            if cursor is None:
                # У продолжения в очереди ещё нет события client/turn/requested.
                return None
            require(number(cursor) and (before is None or cursor < before))
            before = cursor

    def finish(self, row):
        self.db.execute("UPDATE watches SET due=NULL WHERE id=?", (row["id"],))

    async def publish(self, row, kind, text, seq=0):
        key = row["id"]
        thread = self.alias(row["target"], sha(row["thread"]))
        pages = list(bb_markdown.outcome(row["target"], thread, kind, text))
        event = sha(dump([kind, seq, pages]))
        async with self.delivery_lock:
            if row["event"] != event:
                self.db.execute("UPDATE watches SET event=?,part=0,sending=0,message_id=NULL WHERE id=?", (event, key))
            elif row["sending"]:
                logging.warning("iva-bb watch %s %s delivery unknown, part %d",
                                row["target"], key[:12], row["part"] + 1)
            for index, page in enumerate(pages):
                if row["event"] == event and index < row["part"] + row["sending"]:
                    # Отправленную часть или часть с потерянной квитанцией не дублируем.
                    continue
                if index:
                    await asyncio.sleep(1)
                self.db.execute("UPDATE watches SET sending=1,message_id=NULL WHERE id=?", (key,))
                try:
                    route = self.reply_route(row)
                    sent = await self.telegram("sendMessage", route, {"text": page, "parse_mode": "MarkdownV2"})
                    require(sent["chat"]["id"] == self.owner and sent.get("message_thread_id", 0) == route["botTopic"])
                    require(number(sent["message_id"]))
                except urllib.error.HTTPError as error:
                    if error.code == 429 or error.code >= 500:
                        self.db.execute("UPDATE watches SET sending=0 WHERE id=?", (key,))
                    raise
                except urllib.error.URLError as error:
                    if isinstance(error.reason, (socket.gaierror, ConnectionRefusedError)):
                        self.db.execute("UPDATE watches SET sending=0 WHERE id=?", (key,))
                    raise
                self.db.execute("UPDATE watches SET part=?,sending=0,message_id=? WHERE id=?",
                                (index + 1, sent["message_id"], key))
            if kind == "question":
                self.db.execute("UPDATE watches SET waiting=?,event=NULL,part=0,sending=0 WHERE id=?", (seq, key))
            else:
                self.finish(row)

    async def follow(self, row):
        if row["channel"] not in self.routes:
            raise PermissionError()
        route = self.reply_route(row)
        if route.get("write") is not True or (row["target"] == "work" and route.get("work") is not True):
            raise PermissionError()
        if row["project_topic"] is not None and sha(f"{self.bot}:{self.owner}:{row['project_topic']}") in self.routes:
            # После смены конфигурации нельзя обходить новую политику темы через общий канал.
            raise PermissionError()
        status = await self.probe(row, "threads.status")
        require(status["thread"] == row["thread"])
        state = status["status"]
        if status["needsOwner"] and row["waiting"] is not None and state != "error":
            return
        if not status["needsOwner"] and state != "error" and (state != "idle" or status["queued"]):
            if row["waiting"] is not None:
                self.db.execute("UPDATE watches SET waiting=NULL WHERE id=?", (row["id"],))
            return
        turn = await self.turn(row)
        if turn is None and not (state == "error" and row["created"]):
            return
        answer, newer = turn or (None, False)
        if newer and (not answer or answer["seq"] == row["waiting"]):
            self.finish(row)
        elif not newer and state == "error":
            await self.publish(row, "error", "Выполнение прервано с ошибкой. Подробности доступны в BB.")
        elif not newer and status["needsOwner"]:
            seq = answer["seq"] if answer else 0
            text = answer["text"] if answer and answer["text"].rstrip().endswith("?") else (
                "Агент ждёт уточнения или подтверждения. Откройте тред в BB и ответьте.")
            await self.publish(row, "question", text, seq)
        elif answer and answer["seq"] != row["waiting"]:
            await self.publish(row, "answer", answer["text"], answer["seq"])

    async def watch(self, target):
        while True:
            row = self.db.execute("""
                SELECT w.*,o.channel,o.target,o.project_topic FROM watches w JOIN outgoing o USING(id)
                WHERE o.target=? AND w.due<=? ORDER BY w.due LIMIT 1""", (target, time.time())).fetchone()
            if not row:
                await asyncio.sleep(1)
                continue
            delay = 12
            try:
                await self.follow(row)
            except Exception as error:
                logging.warning("iva-bb watch %s %s %s", target, row["id"][:12], type(error).__name__)
                if (isinstance(error, PermissionError)
                        or isinstance(error, urllib.error.HTTPError) and error.code == 403):
                    self.finish(row)
                delay = 30
            self.db.execute("UPDATE watches SET due=? WHERE id=? AND due IS NOT NULL",
                            (time.time() + delay, row["id"]))

    async def history(self, route, cmd):
        from telethon.tl.functions.messages import GetForumTopicsRequest, GetRepliesRequest
        topic = route.get("userTopic")
        require(topic is not None)
        channel = sha(f"{self.bot}:{self.owner}:{route['botTopic']}")
        proof = self.db.execute("SELECT * FROM bindings WHERE channel=?", (channel,)).fetchone()
        # В обоих API нулевой номер обозначает общую тему личного диалога.
        general = topic == 0 and route["botTopic"] == 0
        if not general:
            require(proof and proof["topic"] == topic and (proof["verified"] or proof["deadline"] > time.time()))
        require(time.monotonic() >= self.next_read)
        self.next_read = time.monotonic() + 3
        client = self.client()
        try:
            require((await client.get_me()).id == self.owner)
            peer = await client.get_entity(self.bot)
            require(peer.id == self.bot and peer.bot)
            if not general and not proof["verified"]:
                # Именованные темы сопоставляем по метке, отправленной ботом в тот же канал.
                if topic:
                    check = (await client(GetRepliesRequest(peer, topic, 0, None, 0, 20, 0, 0, 0))).messages
                else:
                    check = await client.get_messages(peer, limit=20)
                require(sum(1 for msg in check if msg.chat_id == self.bot and msg.sender_id == self.bot
                            and not getattr(msg, "fwd_from", None) and topic_of(msg) == topic
                            and msg.raw_text and sha(msg.raw_text) == proof["proof"]) == 1)
                self.db.execute("UPDATE bindings SET verified=1,proof=NULL WHERE channel=? AND proof=?",
                                (channel, proof["proof"]))
            if cmd["op"] == "topics.list":
                if topic == 0:
                    return [{"id": 0, "title": "Общая"}]
                response = await client(GetForumTopicsRequest(peer, None, 0, 0, 100))
                return [{"id": item.id, "title": item.title} for item in response.topics
                        if item.id == topic and hasattr(item, "title")]
            offset = cmd.get("before", 0)
            if topic:
                page = await client(GetRepliesRequest(peer, topic, offset, None, 0, 40, 0, 0, 0))
                items = page.messages
            else:
                items = await client.get_messages(peer, limit=40, offset_id=offset)
            found, before, budget = [], None, 12000
            for message in items:
                before = message.id
                if (message.chat_id != self.bot or message.sender_id not in {self.bot, self.owner}
                        or not message.raw_text or topic_of(message) != topic):
                    continue
                author = "iva" if message.sender_id == self.bot else "owner"
                if cmd["author"] == "iva" and author != "iva":
                    continue
                text = message.raw_text[:min(3000, budget)]
                found.append({"id": message.id, "date": message.date.isoformat(), "author": author, "text": text})
                budget -= len(text)
                if len(found) >= cmd["limit"] or not budget:
                    break
            return {"messages": found[::-1], "before": before}
        except Exception as error:
            if type(error).__name__ == "FloodWaitError":
                self.next_read = time.monotonic() + max(3, error.seconds)
            raise

    async def eve(self, suffix, body=None, stream=False):
        headers = {"Authorization": "Bearer " + self.cfg["eveToken"]}
        return await asyncio.to_thread(request, self.cfg["eve"] + "/iva/bb/v1/session" + suffix,
                                       headers, body, stream)

    async def session(self, job):
        cmd, channel, actor = job["command"], job["channel"], job["actor"]
        op = cmd["op"]
        if op == "sessions.list":
            return [dict(row) for row in self.db.execute(
                "SELECT id,updated FROM sessions WHERE channel=? AND actor=? ORDER BY updated DESC LIMIT 20",
                (channel, actor))]
        if op == "session.start":
            session = sha("session:" + job["id"])
            accepted = await self.eve("", {"message": cmd["text"]})
            remote = accepted["sessionId"]
            require(re.fullmatch(SESSION, remote))
            self.db.execute("INSERT INTO sessions VALUES(?,?,?,?,?)", (session, channel, actor, remote, time.time()))
        else:
            session = cmd["session"]
            row = self.db.execute("SELECT remote FROM sessions WHERE id=? AND channel=? AND actor=?",
                                  (session, channel, actor)).fetchone()
            require(row and re.fullmatch(SESSION, row[0]))
            remote = row[0]
            if op == "session.read":
                snapshot = await self.eve("/"+remote+"/snapshot")
                require(snapshot["id"] == remote)
                turns = {}
                for event in snapshot["events"]:
                    data = event.get("data") or {}
                    if event["type"] == "message.completed" and data.get("turnId") and data.get("message"):
                        turns[data["turnId"]] = data["message"]
                answers, budget = [], 12000
                for turn, text in reversed(list(turns.items())[-cmd["limit"]:]):
                    answers.append({"turn": turn, "text": text[:budget]})
                    budget -= len(answers[-1]["text"])
                    if not budget:
                        break
                return {"session": session, "state": snapshot["status"], "answers": answers[::-1]}
            require(op == "session.ask")
            accepted = await self.eve("/"+remote+"/send", {"message": cmd["text"], "turnPolicy": "queue"})
            require(accepted["sessionId"] == remote)
        query = {"fromEventIndex": int(accepted["fromEventIndex"])}
        if "pendingTurnId" in accepted:
            query["pendingTurnId"] = accepted["pendingTurnId"]
        answer = await self.eve("/"+remote+"/stream?"+urllib.parse.urlencode(query), stream=True)
        self.db.execute("UPDATE sessions SET updated=? WHERE id=?", (time.time(), session))
        return {"session": session, **answer}

    async def dispatch(self, job):
        cmd, route = job["command"], self.routes[job["channel"]]
        op = cmd["op"]
        if op in {"topics.list", "messages.read"}:
            return await self.history(route, cmd)
        if op in {"topic.create", "topic.post", "session.start", "session.ask"}:
            require(route.get("write") is True)
        if op == "topic.create":
            result = await self.telegram("createForumTopic", route, {"name": cmd["name"]})
            return {"botTopic": result["message_thread_id"], "mapping": "required"}
        if op == "topic.post":
            result = await self.telegram("sendMessage", route, {"text": cmd["text"]})
            if re.fullmatch("iva-bb:[0-9a-f]{64}", cmd["text"]):
                require(route.get("userTopic") is not None and
                        result.get("message_thread_id", 0) == route["botTopic"])
                self.db.execute("INSERT OR REPLACE INTO bindings VALUES(?,?,?,?,0)",
                                (job["channel"], route["userTopic"], sha(cmd["text"]), time.time()+600))
            return {"message": result["message_id"]}
        require(op in {"session.start", "session.ask", "session.read", "sessions.list"})
        return await self.session(job)

    async def receive(self, job):
        keys = {k: job[k] for k in ("id", "channel", "actor", "lease")}
        require(re.fullmatch(THREAD, job["actor"]) and re.fullmatch(HEX, job["id"]) and
                re.fullmatch(HEX, job["lease"]) and job["channel"] in self.routes)
        expires = job["expires"]/1000
        require(time.time() < expires <= time.time()+930)
        fingerprint = sha(dump(job))
        prior = self.db.execute("SELECT fingerprint FROM incoming WHERE id=?", (job["id"],)).fetchone()
        if prior:
            require(prior[0] == fingerprint)
            return
        answer = {**keys, "state": "unknown"}
        self.db.execute("INSERT INTO incoming VALUES(?,?,?,?,?)",
                        (job["id"], job["channel"], fingerprint, dump(answer), expires))
        try:
            value = await asyncio.wait_for(self.dispatch(job), min(150, expires-time.time()))
            data = dump(value)
            require(len(data.encode("utf-16-le")) <= 64000)
            answer.update(state="done", data=data)
        except Exception:
            if job["command"]["op"] in {"topics.list", "messages.read", "session.read", "sessions.list"}:
                answer.update(state="rejected")
        self.db.execute("UPDATE incoming SET receipt=? WHERE id=?", (dump(answer), job["id"]))

    def cleanup(self):
        now = time.time()
        self.db.execute("UPDATE outgoing SET phase='expired',body=NULL WHERE expires<=? AND phase IN ('submit','submit_once','check','ack')", (now,))
        self.db.execute("UPDATE incoming SET receipt=NULL WHERE expires<=? AND receipt IS NOT NULL", (now,))
        self.db.execute("DELETE FROM incoming WHERE expires<?", (now - 30*86400,))
        self.db.execute("DELETE FROM outgoing WHERE expires<? AND id NOT IN (SELECT id FROM watches WHERE due IS NOT NULL)",
                        (now - 30*86400,))
        self.db.execute("DELETE FROM watches WHERE due IS NULL AND id NOT IN (SELECT id FROM outgoing)")
        self.db.execute("DELETE FROM sessions WHERE updated<?", (now - 30*86400,))
        self.db.execute("DELETE FROM bindings WHERE verified=0 AND deadline<=?", (now,))

    async def reverse(self):
        while True:
            try:
                self.cleanup()
                pending = self.db.execute("SELECT * FROM incoming WHERE receipt IS NOT NULL ORDER BY expires LIMIT 1").fetchone()
                if pending:
                    if pending["channel"] in self.routes:
                        await self.api("complete", json.loads(pending["receipt"]))
                    self.db.execute("UPDATE incoming SET receipt=NULL WHERE id=?", (pending["id"],))
                else:
                    job = (await self.api("pull", {}))["job"]
                    if job:
                        await self.receive(job)
                        continue
            except Exception as error:
                logging.warning("iva-bb pull %s", type(error).__name__)
                await asyncio.sleep(10)
            await asyncio.sleep(4)

    async def forward(self, target):
        while True:
            row = self.db.execute(
                "SELECT * FROM outgoing WHERE target=? AND phase IN ('submit','submit_once','check','ack') AND due<=? AND expires>? ORDER BY due LIMIT 1",
                (target, time.time(), time.time())).fetchone()
            if not row:
                await asyncio.sleep(1)
                continue
            try:
                await self.deliver(row)
            except Exception as error:
                logging.warning("iva-bb %s %s %s", target, row["id"][:12], type(error).__name__)
                denied = isinstance(error, urllib.error.HTTPError) and error.code == 403
                self.db.execute("UPDATE outgoing SET due=?,notified=1 WHERE id=?", (time.time()+15, row["id"]))
                if denied:
                    self.db.execute("UPDATE outgoing SET phase='rejected',body=NULL WHERE id=? AND phase IN ('submit','submit_once','check')", (row["id"],))
                if not row["notified"] and row["channel"] in self.routes:
                    text = "Отказано." if denied else "Канал недоступен. Проверьте состояние заявки в BB."
                    with suppress(Exception):
                        await self.notify(row, text)

    async def socket(self, reader, writer):
        try:
            line = await asyncio.wait_for(reader.readline(), 3)
            writer.write(self.submit(json.loads(line)).encode())
            await writer.drain()
        except Exception:
            pass
        finally:
            writer.close()


@asynccontextmanager
async def bridge(root: Path, get_client):
    config = root / "adapter.json"
    if not config.exists():
        yield
        return
    require(not root.is_symlink() and not config.is_symlink())
    for item in (root, config):
        require(item.stat().st_uid == os.geteuid() and item.stat().st_mode & 0o077 == 0)
    db = sqlite3.connect(root / "journal.db", isolation_level=None)
    try:
        adapter = Adapter(json.loads(config.read_text(encoding="utf-8")), db, get_client)
        sock = root / "bridge.sock"
        if sock.is_socket():
            sock.unlink()
        server = await asyncio.start_unix_server(adapter.socket, path=str(sock), limit=32000)
        sock.chmod(0o600)
        async with server:
            tasks = [asyncio.create_task(adapter.reverse())]
            tasks += [asyncio.create_task(adapter.forward(name)) for name in ("personal", "work")]
            tasks += [asyncio.create_task(adapter.watch(name)) for name in ("personal", "work")]
            try:
                yield
            finally:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
    finally:
        db.close()
