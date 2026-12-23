import assert from "node:assert/strict";
import { once } from "node:events";
import { existsSync, mkdirSync, writeFileSync } from "node:fs";
import { createServer } from "node:net";
import { join } from "node:path";
import test from "node:test";
import { tempDir } from "../fixtures/temp-dir.ts";

const dir = tempDir("iva-bb-update-");
Object.assign(process.env, {
  ASSISTANT_DATA_DIR: dir,
  TELEGRAM_ALLOWED_USER_IDS: "42,43",
  TELEGRAM_BOT_TOKEN: "7:test",
  IVA_UPDATE_HANDLER: "bb-personal",
  AGENT_LANGUAGE: "ru",
});
const { handleControl } = await import("./control.ts");
const { handleUpdateCheck, reconcileUpdateJobs } =
  await import("./update-flow.ts");
const { updateOffer } = await import("../lib/update-check.ts");

void test("only the owner's Update tap submits an immutable request and reuses the receipt", async (t) => {
  const calls: unknown[] = [];
  let response = "P-0123456789ab";
  const server = createServer((socket) => {
    let line = "";
    socket.setEncoding("utf8").on("data", (chunk: string) => {
      line += chunk;
      if (line.endsWith("\n")) {
        calls.push(JSON.parse(line));
        socket.end(response);
      }
    });
  });
  t.after(() => {
    server.close();
  });
  mkdirSync(join(dir, "iva-bb"), { recursive: true });
  server.listen(join(dir, "iva-bb", "bridge.sock"));
  await once(server, "listening");
  const screens: string[] = [];
  let rejectEdit = false;
  t.mock.method(globalThis, "fetch", (url: string, init: RequestInit) => {
    if (!url.endsWith("answerCallbackQuery")) {
      assert.equal(typeof init.body, "string");
      screens.push(init.body as string);
      if (rejectEdit) return Promise.resolve(Response.json({ ok: false }));
    }
    return Promise.resolve(
      Response.json({ ok: true, result: { message_id: 12 } }),
    );
  });
  let seq = 0;
  const tap = (
    messageId: number,
    user = 42,
    chat = user,
    type = "private",
    isBot = false,
    data = "iva_update:do",
  ) =>
    handleControl({
      update_id: ++seq,
      callback_query: {
        id: String(seq),
        data,
        from: { id: user, is_bot: isBot },
        message: {
          message_id: messageId,
          message_thread_id: 11,
          text: "send to work",
          chat: { id: chat, type },
        },
      },
    });
  await tap(1, 43);
  await tap(2, 99);
  await tap(3, 42, 43);
  await tap(4, 42, 42, "group");
  await tap(5, 42, 42, "private", true);
  await tap(0);
  assert.deepEqual(calls, []);
  const offer = updateOffer("1.0.0", "1.1.0", "ru", true);
  assert.match(offer.actions, /iva_update:do/);
  assert.doesNotMatch(offer.text, /repair.sh|не переносятся/);
  await tap(6, 42, 42, "private", false, "iva_update:skip");
  assert.match(screens.at(-1)!, /отложено/);
  await handleUpdateCheck(42, { force: true });
  assert.match(screens.at(-1)!, /отключена/);
  assert.deepEqual(calls, []);
  await Promise.all([tap(12), tap(12)]);
  rejectEdit = true;
  assert.equal(await tap(12), true);
  rejectEdit = false;
  await tap(12);
  assert.match(screens.at(-1)!, /P-0123456789ab/);
  assert.deepEqual(calls, [
    { action: "update", bot: "7", owner: "42", topic: "11", message: "12" },
  ]);
  for (const [id, reply] of [
    [13, ""],
    [14, "W-0123456789ab"],
  ] as const) {
    response = reply;
    await tap(id);
    await tap(id);
    assert.match(screens.at(-1)!, /не подтверждена/);
  }
  process.env.IVA_UPDATE_HANDLER = "constructor";
  await tap(15);
  assert.match(screens.at(-1)!, /не подтверждена/);
  assert.equal(calls.length, 3);
  const jobs = join(dir, "update-jobs");
  assert.equal(existsSync(jobs), false);
  mkdirSync(jobs);
  writeFileSync(
    join(jobs, "deadbeefdeadbeef.json"),
    JSON.stringify({ chatId: 42, messageId: 16 }),
  );
  const watchers = await reconcileUpdateJobs({
    tickMs: 1,
    graceMs: 1,
    launchImpl: () => assert.fail("local retry"),
  });
  await Promise.all(watchers);
  assert.equal(existsSync(join(jobs, "deadbeefdeadbeef.json.retried")), false);
});

void test("an unavailable bridge leaves a durable claim, even after it comes back", async (t) => {
  const { submitBB } = await import("../../agent/lib/bb-client.ts");
  const { requestBBUpdate } = await import("./bb-update.ts");
  const tap = { owner: "42", topic: 0, messageId: 99 };
  await assert.rejects(requestBBUpdate(tap), /недоступен/);
  const server = createServer((socket) => {
    socket.end("P-0123456789ab");
  });
  t.after(() => {
    server.close();
  });
  server.listen(join(dir, "iva-bb", "bridge.sock"));
  await once(server, "listening");
  assert.equal(await submitBB(dir, { probe: true }), "P-0123456789ab");
  await assert.rejects(requestBBUpdate(tap), /Unconfirmed receipt/);
});
