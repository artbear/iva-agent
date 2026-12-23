import assert from "node:assert/strict";
import { once } from "node:events";
import { mkdirSync, mkdtempSync, rmSync } from "node:fs";
import { createServer } from "node:net";
import { tmpdir } from "node:os";
import { join } from "node:path";
import test from "node:test";

import bb from "../tools/bb.ts";

void test("BB forwards the owner's topic once and rejects a different sender", async (t) => {
  const dir = mkdtempSync(join(tmpdir(), "bb-"));
  const env = process.env;
  process.env = { ...env, ASSISTANT_DATA_DIR: dir, TELEGRAM_BOT_TOKEN: "7:test" };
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
  const call = async (user: string) => {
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
        message_thread_id: "11",
      },
    };
    return bb.execute(input, {
      abortSignal: new AbortController().signal,
      session: {
        id: "bb-session",
        turn: { id: "bb-turn" },
        auth: { initiator: identity, current: identity },
      },
    });
  };
  await assert.rejects(call("43"), /личный диалог владельца/);
  assert.match(await call("42"), /P-0123456789ab/);
  await assert.rejects(call("42"), /вызов BB заблокирован/);
  assert.deepEqual(requests.map((line) => JSON.parse(line) as unknown), [
    { bot: "7", owner: "42", topic: "11", message: "9", input },
  ]);
});
