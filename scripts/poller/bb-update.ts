import { mkdir, readFile, writeFile } from "node:fs/promises";
import { join } from "node:path";
import { submitBB } from "#lib/bb-client.ts";
import { writeFileAtomic } from "#lib/fs-atomic.ts";
import { BOT_USER_ID, DATA_DIR } from "./config.ts";
import type { UpdateButtonHandler } from "./update-flow.ts";

// The bridge owns the destination and task. A lost socket reply is ambiguous even
// if the poller dies before Telegram sees the receipt. Never resubmit that offer.
export const requestBBUpdate: UpdateButtonHandler = async ({
  owner,
  topic,
  messageId,
}) => {
  if (!BOT_USER_ID) throw new Error("Missing bot identity");
  const dir = join(DATA_DIR, "iva-bb", "update-buttons");
  await mkdir(dir, { recursive: true, mode: 0o700 });
  const claim = join(dir, `${BOT_USER_ID}-${owner}-${messageId}`);
  let receipt: string;
  try {
    await writeFile(claim, "", { flag: "wx", mode: 0o600, flush: true });
  } catch (error) {
    if ((error as NodeJS.ErrnoException).code !== "EEXIST") throw error;
    receipt = await readFile(claim, "utf8");
    return receiptText(receipt);
  }
  receipt = await submitBB(DATA_DIR, {
    action: "update",
    bot: BOT_USER_ID,
    owner,
    topic: String(topic),
    message: String(messageId),
  });
  const text = receiptText(receipt);
  await writeFileAtomic(claim, receipt, { mode: 0o600 });
  return text;
};

function receiptText(receipt: string): string {
  if (!/^P-[0-9a-f]{12}$/u.test(receipt))
    throw new Error("Unconfirmed receipt");
  return `Заявка ${receipt} принята мостом. Личный ББ · проект iva. Подтверждение создания треда придёт отдельно.`;
}
