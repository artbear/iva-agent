"""Ответы BB для Telegram MarkdownV2. Внутренний протокол BB остаётся JSON."""
import re

from markdown_it import MarkdownIt


PARSER = MarkdownIt("commonmark", {"html": False}).enable(["strikethrough", "table"])
SPECIAL = re.compile(r"([\\_*\[\]()~`>#+=|{}.!-])")
STATUS = {"active": "в работе", "idle": "свободен", "pending": "ожидает",
          "starting": "запускается", "stopping": "останавливается", "error": "ошибка"}
TITLES = {"projects.list": "Проекты", "threads.list": "Треды", "threads.status": "Статус треда",
          "threads.read": "Сообщения", "threads.create": "Тред создан", "threads.send": "Поручение",
          "artifacts.list": "Файлы", "artifacts.get": "Файл"}


def clean(value):
    # BB обрезает длинные строки по UTF-16. На границе может остаться половина эмодзи.
    return re.sub(r"[\x00\ud800-\udfff]", "�", str(value))


def escape(value):
    return SPECIAL.sub(r"\\\1", clean(value))


def code(value, fence="`"):
    raw = clean(value).replace("\\", "\\\\").replace("`", "\\`")
    return fence + ("\n" if fence == "```" else "") + raw + fence


def line(value):
    return " ".join(clean(value).split())


def pack(parts, separator, limit=3400):
    """Собираем целые фрагменты с закрытой разметкой, оставляя место для шапки и подписи."""
    group = []
    size = styles = 0
    for part, count in parts:
        # В MarkdownV2 два соседних знака курсива иначе превращаются в подчёркивание.
        if not separator and group and group[-1].endswith("_") and part.startswith("_"):
            part = "**" + part
        width = len(part.encode("utf-16-le")) // 2
        if group and (size + len(separator) + width > limit or styles + count > 80):
            yield separator.join(group), styles
            group = []
            size = styles = 0
        size += width + (len(separator) if group else 0)
        styles += count
        group.append(part)
    if group:
        yield separator.join(group), styles


def styled(raw, marker=""):
    """Режем длинный текст до экранирования. У каждого куска свои парные маркеры."""
    while raw:
        piece, raw = raw[:1500], raw[1500:]
        if marker in ("`", "```"):
            yield code(piece, marker), 1
        else:
            yield marker + escape(piece) + marker, int(bool(marker))


def inline(tokens, heading):
    markers = {"strong": "*", "em": "_", "s": "~"}
    stack = ["*"] if heading else []
    for i, t in enumerate(tokens):
        kind = t.type.split("_")[0]
        if kind in markers:
            if t.nesting > 0:
                stack.append(markers[kind])
            else:
                stack.pop()
        elif t.type == "text":
            yield from styled(t.content, stack[-1] if stack else "")
        elif t.type == "code_inline":
            yield from styled(t.content, "`")
        elif t.type in ("softbreak", "hardbreak"):
            yield "\n", 0
        elif t.type == "link_open":
            # Показываем адрес из переписки явно. Не создаём скрытые ссылки и упоминания.
            href = t.attrGet("href")
            if href and tokens[i + 1].content != href:
                yield from styled(href + " — ")
        elif t.type == "image":
            yield from styled(t.content + " " + t.attrGet("src"))


def body(text):
    """Только содержимое реплик интерпретируется как Markdown. Метаданные всегда буквальны."""
    lists = []
    heading = quoted = 0
    for t in PARSER.parse(clean(text)):
        kind = t.type
        if kind in ("heading_open", "heading_close", "thead_open", "thead_close"):
            heading += t.nesting
            if kind == "heading_close":
                yield "\n\n", 0
        elif kind in ("blockquote_open", "blockquote_close"):
            quoted += t.nesting
        elif kind in ("ordered_list_open", "bullet_list_open"):
            lists.append(t.attrs.get("start", 1) if kind == "ordered_list_open" else None)
        elif kind in ("ordered_list_close", "bullet_list_close"):
            lists.pop()
        elif kind == "list_item_open":
            num = lists[-1]
            if num is not None:
                lists[-1] += 1
            yield "  " * (len(lists) - 1) + ("• " if num is None else f"{num}\\. "), 0
        elif kind == "inline":
            if quoted:
                yield "│ ", 0
            yield from inline(t.children, heading)
        elif kind in ("fence", "code_block"):
            yield from styled(t.content.rstrip("\n"), "```")
            yield "\n\n", 0
        elif kind == "hr":
            yield "────────\n", 0
        elif kind in ("td_close", "th_close"):
            yield "   ", 0
        elif kind in ("paragraph_close", "tr_close"):
            yield "\n" if lists or kind == "tr_close" else "\n\n", 0


def status(value):
    return escape(STATUS.get(value, value))


def entries(cmd, data):
    op = cmd["op"]
    if op in ("projects.list", "threads.list", "artifacts.list"):
        if not data:
            yield "Список пуст\\.", 0
        for n, item in enumerate(data, cmd.get("offset", 0) + 1):
            prefix = f"{n}\\. "
            if op == "projects.list":
                yield prefix + escape(line(item["name"])) + " · " + code(item["project"]), 1
            elif op == "artifacts.list":
                yield prefix + escape(line(item["name"])) + "\nID файла " + code(item["artifact"]), 1
            else:
                title = line(item.get("title") or "")
                row = prefix + (escape(title) + "\n" if title else "") + code(item["thread"])
                row += " · " + status(item["status"])
                project = item.get("project") if not cmd.get("project") else None
                if project:
                    row += " · " + code(project)
                yield row, 2 if project else 1
    elif op == "threads.status":
        owner = "Нужен ваш ответ" if data["needsOwner"] else "Ответ не требуется"
        yield f"Состояние · {status(data['status'])}\nВ очереди · {escape(data['queued'])}\n{owner}", 0
    elif op == "threads.read":
        if not data["messages"]:
            yield "Сообщений нет\\.", 0
        for message in data["messages"]:
            author = "Вы" if message["author"] == "user" else "BB"
            heading = f"*{author} · № {escape(message['seq'])}*"
            displayed = False
            for part, count in pack(body(message["text"]), "", 3200):
                if part.strip():
                    yield heading + "\n" + part.strip(), count + 1
                    displayed = True
            if not displayed:
                yield heading + "\n_Нет текста_", 2
        if data.get("before") is not None:
            yield "Предыдущие сообщения · до № " + code(data["before"]), 1
    elif op == "threads.create":
        yield "Поручение передано агенту\\.", 0
    elif op == "threads.send":
        if data["delivery"] == "queued":
            yield "Поручение в очереди · " + code(data["queue"]), 1
        else:
            yield "Отправлено · сообщение № " + code(data["seq"]), 1
    elif op == "artifacts.get":
        yield f"{escape(data['name'])} · {data['size']} байт\nSHA\\-256 {code(data['sha256'])}", 1


def server(target):
    return "Личный BB" if target == "personal" else "Рабочий BB"


def notice(target, label, text):
    return f"*{server(target)}* · {escape(text)}\nЗаявка {code(label)}"


def outcome(target, thread, kind, text):
    titles = {"answer": "Итог", "error": "Ошибка", "question": "Нужен ваш ответ"}
    title = f"*{server(target)} · {titles[kind]}*"
    pages = [part.strip() for part, _ in pack(body(text), "") if part.strip()]
    if not pages:
        pages = [escape(text)]
    for n, page in enumerate(pages, 1):
        part = f" · {n}/{len(pages)}" if len(pages) > 1 else ""
        yield f"{title}{part}\nТред {code(thread)}\n\n{page}"


def reply(target, label, cmd, data, thread=None):
    """Возвращает только готовые к отправке сообщения или одну подпись файла."""
    title = f"*{server(target)} · {TITLES[cmd['op']]}*"
    context = ""
    if cmd.get("project"):
        context += "\nПроект " + code(line(cmd["project"]))
        if cmd["op"] == "threads.list" and data:
            project = data[0].get("project")
            if project and project != cmd["project"]:
                context += " · " + code(project)
    if thread:
        context += "\nТред " + code(thread)
    pages = [text for text, _ in pack(entries(cmd, data), "\n\n")]
    result = []
    for n, page in enumerate(pages, 1):
        part = f" · {n}/{len(pages)}" if len(pages) > 1 else ""
        result.append(f"{title}{part}{context}\n\n{page}\n\nЗаявка {code(label)}")
    if not result:
        raise ValueError("empty reply")
    return result
