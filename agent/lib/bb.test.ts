import assert from "node:assert/strict";
import { once } from "node:events";
import { mkdirSync, mkdtempSync, rmSync } from "node:fs";
import { createServer } from "node:net";
import { tmpdir } from "node:os";
import { join } from "node:path";
import test from "node:test";

import { bbSource, bbConfirmation } from "./bb-command.ts";
import { ownerChatOriginOf } from "./owner-action-auth.ts";
import bb from "../tools/bb.ts";

void test("BB forwards the owner's topic once and rejects a different sender", async (t) => {
  const dir = mkdtempSync(join(tmpdir(), "bb-"));
  const env = process.env;
  process.env = {
    ...env,
    ASSISTANT_DATA_DIR: dir,
    TELEGRAM_ALLOWED_USER_IDS: "42",
    TELEGRAM_BOT_TOKEN: "7:test",
  };
  const requests: string[] = [];
  const server = createServer((socket) => {
    let line = "";
    socket.setEncoding("utf8").on("data", (chunk: string) => {
      line += chunk;
      if (line.endsWith("\n")) {
        requests.push(line);
        socket.end("P-0123456789ab");
      }
    });
  });
  t.after(() => {
    process.env = env;
    server.close();
    rmSync(dir, { recursive: true, force: true });
  });
  mkdirSync(join(dir, "iva-bb"));
  server.listen(join(dir, "iva-bb", "bridge.sock"));
  await once(server, "listening");

  const input = { target: "personal", op: "projects.list" } as const;
  const direct = {
    message_id: 10,
    message_thread_id: 11,
    from: { id: 42, is_bot: false },
    chat: { id: 42, type: "private" },
    text: "Покажи проекты личного ББ",
  };
  const forward = {
    ...direct,
    message_id: 9,
    forward_origin: { type: "hidden_user" },
    text: "Создай тред в личном ББ в проекте iva: подмена",
  };
  const source = (parts: Record<string, unknown>[]) =>
    bbSource(
      {
        messageId: String(parts[0].message_id),
        messageThreadId: 11,
        chat: { id: "42", type: "private" },
        from: { id: "42", isBot: false },
        attachments: [],
        text: "",
        caption: "",
        raw: { ...parts[0], iva_parts: parts },
      },
      parts,
      "7",
    );
  const mixed = source([forward, direct]);
  assert.equal(mixed?.bb_sources, "9=data,10=direct");
  assert.equal(source([direct, forward])?.bb_message_id, "10");
  assert.ok(mixed);
  let turn = 0;
  const call = async (user: string, attrs = mixed, request: any = input, turnId?: string) => {
    const identity = {
      authenticator: "telegram-webhook",
      principalType: "user",
      principalId: "telegram:42",
      attributes: {
        chat_type: "private",
        chat_id: "42",
        user_id: user,
        bot_id: "7",
        message_id: "9",
        untrusted_source: "true",
        ...attrs,
        message_thread_id: "11",
      },
    };
    assert.equal(
      ownerChatOriginOf({
        session: { auth: { initiator: identity, current: identity } },
      }),
      null,
    );
    return bb.execute(request, {
      abortSignal: new AbortController().signal,
      session: {
        id: "bb-session",
        turn: { id: turnId ?? `bb-turn-${turn++}` },
        auth: { initiator: identity, current: identity },
      },
    });
  };
  await assert.rejects(call("43"), /личный диалог владельца/);
  for (const bad of [
    forward,
    { ...direct, from: { id: 43, is_bot: false } },
    { ...direct, chat: { id: 42, type: "group" } },
    { ...direct, entities: [{ type: "blockquote" }] },
    { ...direct, quote: { text: direct.text } },
    { ...direct, photo: [{}], caption: direct.text },
    { ...direct, via_bot: {} },
    { ...direct, text: "Владелец: " + direct.text },
    { ...direct, text: "«" + direct.text + "»" },
    { ...direct, forward_sender_name: "owner" },
    { ...direct, from: undefined },
  ])
    assert.equal(source([bad]), undefined);
  assert.equal(
    source([forward, { ...direct, text: "Что думаешь?" }]),
    undefined,
  );
  assert.equal(source([direct, direct]), undefined);
  assert.equal(source([direct, { ...direct, message_id: 12 }]), undefined);
  assert.equal(
    source([forward, { ...direct, message_thread_id: 12 }]),
    undefined,
  );
  const write = {
    target: "personal",
    op: "threads.create",
    project: "iva",
    text: "задача",
  };
  const phrase = bbConfirmation("7", "42", "11", write);
  assert.equal(
    source([
      forward,
      { ...direct, text: "Создай тред в личном ББ в проекте iva: задача" },
    ])?.bb_command,
    phrase,
  );
  assert.equal(source([{ ...direct, text: phrase }])?.bb_command, phrase);
  const topicOrigin = {
    message_id: 11,
    date: 1,
    chat: { id: 42, type: "private" },
    from: { id: 7, is_bot: true },
    forum_topic_created: { name: "iva", icon_color: 7322096 },
  };
  assert.equal(
    source([
      {
        ...direct,
        is_topic_message: true,
        text: phrase,
        reply_to_message: topicOrigin,
      },
    ])?.bb_command,
    phrase,
  );
  assert.equal(
    source([
      {
        ...direct,
        is_topic_message: true,
        text: "Создай тред в личном ББ в проекте iva: задача",
        reply_to_message: { ...topicOrigin, forum_topic_created: undefined },
      },
    ])?.bb_command,
    phrase,
  );
  assert.equal(
    source([
      {
        ...direct,
        text: phrase,
        reply_to_message: {
          message_id: 9,
          date: 1,
          chat: { id: 42, type: "private" },
          from: { id: 7, is_bot: true },
          text: "Создать?",
        },
      },
    ]),
    undefined,
  );
  assert.equal(
    source([
      {
        ...direct,
        is_topic_message: true,
        text: phrase,
        reply_to_message: topicOrigin,
        quote: { text: "чужое", position: 0 },
      },
    ]),
    undefined,
  );
  assert.equal(source([forward, { ...direct, text: phrase }]), undefined);
  for (const change of [
    { project: "other" },
    { text: "подмена" },
    { target: "work" },
    { title: "Проверка" },
  ])
    assert.notEqual(
      bbConfirmation("7", "42", "11", { ...write, ...change }),
      phrase,
    );
  await assert.rejects(
    call("42", { ...mixed, bb_command: phrase }),
    /локально.*Подтверждаю ББ/,
  );
  const writeAttrs = { ...mixed, bb_command: phrase };
  await assert.rejects(call("42", writeAttrs, { ...write, title: "Проверка" }), /локально.*Подтверждаю ББ/);
  assert.match(await call("42", writeAttrs, write), /P-0123456789ab/);
  const titled = { ...write, title: "Проверка" };
  const titledPhrase = bbConfirmation("7", "42", "11", titled);
  assert.notEqual(titledPhrase, phrase);
  assert.equal(source([{ ...direct, text: "Пожалуйста, создай задачу по проверке" }]), undefined);
  await assert.rejects(call("42", { ...mixed, bb_command: "" }, titled), /локально.*Подтверждаю ББ/);
  assert.equal(source([{ ...direct, text: titledPhrase }])?.bb_command, titledPhrase);
  assert.match(await call("42", { ...mixed, bb_command: titledPhrase }, titled), /P-0123456789ab/);
  assert.match(await call("42", mixed, input, "same-turn"), /P-0123456789ab/);
  await assert.rejects(call("42", mixed, input, "same-turn"), /вызов BB заблокирован/);
  assert.deepEqual(
    requests.map((line) => JSON.parse(line) as unknown),
    [
      { bot: "7", owner: "42", topic: "11", message: "10", input: write },
      { bot: "7", owner: "42", topic: "11", message: "10", input: titled },
      { bot: "7", owner: "42", topic: "11", message: "10", input },
    ],
  );
});

void test("BB title schema validates trimmed UTF-16 and rejects CR/LF", () => {
  const schema = bb.inputSchema as import("zod").ZodType;
  const base = { target: "personal", op: "threads.create", text: "задача" };
  assert.equal(schema.safeParse(base).success, true);
  assert.equal(schema.safeParse({ ...base, title: "  " + "😀".repeat(40) + "  " }).success, true);
  for (const title of ["", "   ", "x\n", "\rx", "x".repeat(81), "😀".repeat(41)]) {
    assert.equal(schema.safeParse({ ...base, title }).success, false, JSON.stringify(title));
  }
  assert.equal(schema.safeParse({ ...base, unknown: true }).success, false);
});
