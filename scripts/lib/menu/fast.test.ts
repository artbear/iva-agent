import test from "node:test";
import assert from "node:assert/strict";
import { mkdtempSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import fast from "./fast.ts";
await test("Fast menu: off by default, idempotent and independent", async (t) => {
  const dir = mkdtempSync(join(tmpdir(), "iva-fast-"));
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  const ctx = {
    deps: { dataDir: dir },
    tr: (en: string) => en,
    show: () => Promise.resolve(),
  };
  const render = () => fast.render({}, ctx).text;
  assert.match(render(), /Chat: Off/);
  assert.match(render(), /Background: Off/);
  for (const args of [
    ["chat", "1"],
    ["chat", "1"],
    ["background", "yes"],
  ])
    await fast.on("set", args, {}, ctx);
  assert.match(render(), /Chat: On/);
  assert.match(render(), /Background: Off/);
  await fast.on("set", ["background", "1"], {}, ctx);
  await fast.on("set", ["chat", "0"], {}, ctx);
  assert.match(render(), /Chat: Off/);
  assert.match(render(), /Background: On/);
});
