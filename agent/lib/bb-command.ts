import { isDeepStrictEqual } from "node:util";
import { createHash } from "node:crypto";
import { hasInboundAttackSignal, sanitizeInbound } from "./security-gate.ts";
import { allowedTelegramUsers } from "./telegram-allowlist.ts";
import type { TelegramInboundMessage } from "./telegram-inbound.ts";
import {
  TELEGRAM_BOT_ID_FIELD,
  TELEGRAM_QUEUE_RECEIPT_FIELD,
  type TelegramRawMessage,
} from "./telegram-parts.ts";

// Only a native, standalone text can carry intent. Unknown payloads fail closed.
const plain = new Set([
  "message_id",
  "message_thread_id",
  "is_topic_message",
  "chat",
  "from",
  "date",
  "text",
  "entities",
  "link_preview_options",
  "has_protected_content",
  TELEGRAM_BOT_ID_FIELD,
  TELEGRAM_QUEUE_RECEIPT_FIELD,
]);

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

// Forum topics, including private bot topics, attach reply_to_message to the
// topic-created service message even when the owner did not tap Reply. That
// field is routing metadata, not a quote. An explicit reply to another message
// still fails closed.
function topicOriginReply(part: TelegramRawMessage): boolean {
  if (part.quote !== undefined || part.external_reply !== undefined) return false;
  const thread = part.message_thread_id;
  const reply = part.reply_to_message;
  if (
    typeof thread !== "number" ||
    !Number.isSafeInteger(thread) ||
    thread <= 0 ||
    !isRecord(reply)
  )
    return false;
  return isRecord(reply.forum_topic_created) || reply.message_id === thread;
}

function nativeTextKeys(part: TelegramRawMessage): boolean {
  return Object.keys(part).every(
    (key) =>
      plain.has(key) ||
      (key === "reply_to_message" && topicOriginReply(part)),
  );
}

export function bbSource(
  message: TelegramInboundMessage,
  parts: TelegramRawMessage[],
  bot?: string,
) {
  const raw = message.raw;
  const owner = allowedTelegramUsers().values().next().value;
  if (
    !owner ||
    !bot ||
    message.chat.type !== "private" ||
    message.chat.id !== owner ||
    message.from?.id !== owner ||
    message.from.isBot ||
    raw.iva_buffered !== undefined ||
    raw.iva_button_tap !== undefined ||
    String(parts[0]?.message_id) !== message.messageId ||
    (raw.iva_parts !== undefined &&
      (!Array.isArray(raw.iva_parts) || raw.iva_parts.length !== parts.length))
  )
    return;
  if (raw.iva_parts !== undefined) {
    // joinUpdates mirrors the first original message on the envelope. Only
    // routing and delivery metadata can be added after collection.
    const carrier = { ...raw };
    delete carrier.iva_parts;
    delete carrier[TELEGRAM_QUEUE_RECEIPT_FIELD];
    const first = { ...parts[0] };
    delete first[TELEGRAM_QUEUE_RECEIPT_FIELD];
    if (
      carrier[TELEGRAM_BOT_ID_FIELD] === bot &&
      first[TELEGRAM_BOT_ID_FIELD] === undefined
    )
      delete carrier[TELEGRAM_BOT_ID_FIELD];
    if (!isDeepStrictEqual(carrier, first)) return;
  }
  const ids = new Set<number>();
  const sources: string[] = [];
  let direct: { id: string; text: string } | undefined;
  for (const part of parts) {
    const from = part.from as TelegramRawMessage | undefined;
    const chat = part.chat as TelegramRawMessage | undefined;
    const id = part.message_id;
    if (
      typeof id !== "number" ||
      !Number.isSafeInteger(id) ||
      id <= 0 ||
      ids.has(id) ||
      from?.id !== Number(owner) ||
      from.is_bot !== false ||
      chat?.id !== Number(owner) ||
      chat.type !== "private" ||
      part.message_thread_id !== message.messageThreadId ||
      (part[TELEGRAM_BOT_ID_FIELD] !== undefined &&
        part[TELEGRAM_BOT_ID_FIELD] !== bot) ||
      part.iva_parts !== undefined ||
      part.iva_button_tap !== undefined ||
      part.iva_buffered !== undefined
    )
      return;
    ids.add(id);
    const text = part.text;
    if (
      typeof text !== "string" ||
      !text.trim() ||
      !nativeTextKeys(part) ||
      (part.entities !== undefined &&
        (!Array.isArray(part.entities) ||
          part.entities.some(
            (e: unknown) =>
              !e ||
              typeof e !== "object" ||
              !("type" in e) ||
              typeof e.type !== "string" ||
              !["bold", "italic", "underline", "url"].includes(e.type),
          )))
    ) {
      sources.push(id + "=data");
      continue;
    }
    const clean = sanitizeInbound(text);
    if (
      direct ||
      hasInboundAttackSignal(clean) ||
      clean.text !== text ||
      clean.truncatedChars
    )
      return;
    direct = { id: String(id), text: text.trim() };
    sources.push(id + "=direct");
  }
  if (!direct) return;
  const command = parseCommand(direct.text);
  // Keep the text out of session auth, including unrelated private messages.
  const key = command
    ? bbConfirmation(bot, owner, String(message.messageThreadId ?? 0), command)
    : parts.length === 1 &&
        /^Подтверждаю ББ (personal|work) [a-z.]+ [a-f0-9]{16}$/u.test(
          direct.text,
        )
      ? direct.text
      : undefined;
  if (key)
    return {
      bb_message_id: direct.id,
      bb_command: key,
      bb_sources: sources.join(","),
    };
}

type Request = {
  target: string;
  op: string;
  project?: string;
  title?: string;
  thread?: string;
  text?: string;
  artifact?: string;
  offset?: number;
  limit?: number;
  before?: number;
};

// Match the ENTIRE operation, including the destination and write body.
// No inference from model context, labels, or any of the data parts.
function parseCommand(text: string): Request | undefined {
  const projects =
    /^покажи проекты (?:в (личном|рабочем)|(личного|рабочего)) (?:ББ|BB)[.!]?$/iu.exec(
      text,
    );
  if (projects)
    return {
      target: targetOf(projects[1] ?? projects[2]),
      op: "projects.list",
    };
  const write =
    /^(создай (?:новый )?тред|отправь в тред) в (личном|рабочем) (?:ББ|BB) (в проекте )?([^:\s]+): ([\s\S]+)$/iu.exec(
      text,
    );
  if (write) {
    const [, verb, where, project, dest, body] = write;
    const target = targetOf(where);
    if (/^создай/iu.test(verb) && project)
      return { target, op: "threads.create", project: dest, text: body.trim() };
    if (/^отправь/iu.test(verb) && !project)
      return { target, op: "threads.send", thread: dest, text: body.trim() };
    return;
  }
  const read = /^(.+) в (личном|рабочем) (?:ББ|BB)[.!]?$/iu.exec(text);
  if (!read) return;
  const target = targetOf(read[2]);
  const list =
    /^покажи (?:последние )?треды(?: (?:в проекте|проекта) (\S+))?$/iu.exec(
      read[1],
    );
  if (list)
    return {
      target,
      op: "threads.list",
      ...(list[1] ? { project: list[1] } : {}),
    };
  const item =
    /^(прочитай тред|покажи статус треда|покажи артефакты треда|получи артефакт ([a-f0-9]{64}) из треда) (\S+)$/iu.exec(
      read[1],
    );
  if (!item) return;
  const thread = item[3];
  if (item[2])
    return { target, op: "artifacts.get", thread, artifact: item[2] };
  const op = /^прочитай/iu.test(item[1])
    ? "threads.read"
    : /статус/iu.test(item[1])
      ? "threads.status"
      : "artifacts.list";
  return { target, op, thread };
}

function targetOf(word: string) {
  return /^личн/iu.test(word) ? "personal" : "work";
}

export function bbConfirmation(
  bot: string,
  owner: string,
  topic: string,
  input: Request,
) {
  const fields = Object.entries(input).sort(([a], [b]) =>
    a.localeCompare(b, "en"),
  );
  const code = createHash("sha256")
    .update(JSON.stringify([bot, owner, topic, fields]))
    .digest("hex")
    .slice(0, 16);
  return "Подтверждаю ББ " + input.target + " " + input.op + " " + code;
}
