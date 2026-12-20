import { join } from "node:path";
import { readSettings, updateSettings } from "#lib/settings.ts";
import { button, menuBackLine } from "../telegram-buttons.ts";

type State = { page?: number };
type Context = {
  deps?: { dataDir?: string };
  tr: (en: string, ru: string) => string;
  show: (state: State, id: string) => Promise<void>;
};
function path(ctx: Context) {
  return ctx.deps?.dataDir
    ? join(ctx.deps.dataDir, "settings.json")
    : undefined;
}
export default {
  parent: "gm",
  render(_state: State, ctx: Context) {
    const T = ctx.tr;
    const settings = readSettings(path(ctx));
    return {
      text: [
        "# ⚡ Codex Fast",
        T(
          "Requests priority on Codex only. May use more quota. Priority is not guaranteed.",
          "Запрашивает приоритет только у Codex. Лимит может расходоваться быстрее. Приоритет не гарантирован.",
        ),
        ...(["chat", "background"] as const).map((scope) => {
          const enabled = settings[`codexFast_${scope}`] === true;
          const label =
            scope === "chat" ? T("Chat", "Чат") : T("Background", "Фон");
          return button(
            `${label}: ${enabled ? T("On", "Вкл") : T("Off", "Выкл")}`,
            `iva_menu:fast:set:${scope}:${enabled ? "0" : "1"}`,
          );
        }),
        menuBackLine(ctx, "gm"),
      ].join("\n\n"),
    };
  },
  async on(verb: string, args: string[], state: State, ctx: Context) {
    const [scope, value] = args;
    if (
      verb !== "set" ||
      args.length !== 2 ||
      (scope !== "chat" && scope !== "background") ||
      (value !== "0" && value !== "1")
    )
      return;
    updateSettings(
      (current) => ({ ...current, [`codexFast_${scope}`]: value === "1" }),
      path(ctx),
    );
    await ctx.show(state, "fast");
  },
};
