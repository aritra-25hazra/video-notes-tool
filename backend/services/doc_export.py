"""A video's results as a document, for Google Docs (HTML) and Notion (blocks).

Notes are Markdown written by the model (and maybe edited by the user). They
are parsed into a small list of blocks once; both outputs are built from
those blocks, so every piece of text is escaped or sent as plain text and
only http(s) links survive.
"""
import html
import re
from typing import Optional

from services.task_service import moment_link
from services.transcription import format_timestamp

# ─── Markdown → blocks ────────────────────────────────────────────
# block: {"type": heading|paragraph|bullet|number|todo|quote|code|divider,
#         "level": int, "runs": [run], "checked": bool, "text": str (code)}
# run:   {"text": str, "bold": bool, "italic": bool, "code": bool, "highlight": bool, "link": str|None}

_FENCE = re.compile(r"^\s*```")
_HEADING = re.compile(r"^(#{1,6})\s+(.*?)\s*#*\s*$")
_DIVIDER = re.compile(r"^\s*(?:(?:\*\s*){3,}|(?:-\s*){3,}|(?:_\s*){3,})$")
_TODO = re.compile(r"^(\s*)[-*+]\s+\[([ xX])\]\s+(.*)$")
_BULLET = re.compile(r"^(\s*)[-*+]\s+(.*)$")
_NUMBER = re.compile(r"^(\s*)\d{1,3}[.)]\s+(.*)$")
_QUOTE = re.compile(r"^\s*>\s?(.*)$")
# ==text== is a highlight (as in Obsidian): no line breaks, no "==" inside,
# no space just inside the markers. The page (app.js) uses the same rule.
HIGHLIGHT = re.compile(r"==(?=[^\s=])((?:[^=\n]|=(?!=))*?[^\s=])==")
_INLINE = re.compile(
    r"==(?P<mark>(?=[^\s=])(?:[^=\n]|=(?!=))*?[^\s=])=="
    r"|\*\*(?P<bold>.+?)\*\*"
    r"|`(?P<code>[^`]+)`"
    r"|\[(?P<ltext>[^\]]+)\]\((?P<url>(?:[^()\s]|\([^()\s]*\))+)\)"
    r"|(?<![\w*])\*(?P<em>[^*\s](?:[^*]*?[^*\s])?)\*(?![\w*])"
)
MAX_LIST_LEVEL = 1  # Notion takes two levels in one request; deeper items join level 1


def strip_highlights(text: str) -> str:
    """The notes without highlight markers: what the words say."""
    return HIGHLIGHT.sub(r"\1", text or "")


def safe_url(url: str) -> Optional[str]:
    return url if re.match(r"^https?://[^\s<>\"']+$", url or "") else None


def parse_inline(text: str) -> list:
    runs, pos = [], 0

    def plain(s, **style):
        if s:
            runs.append({"text": s, "bold": False, "italic": False, "code": False, "highlight": False,
                         "link": None, **style})

    def styled(inner, flag):  # bold and highlight may hold other styles
        for r in parse_inline(inner):
            runs.append({**r, flag: True})

    for m in _INLINE.finditer(text):
        plain(text[pos:m.start()])
        if m.group("mark") is not None:
            styled(m.group("mark"), "highlight")
        elif m.group("bold") is not None:
            styled(m.group("bold"), "bold")
        elif m.group("code") is not None:
            plain(m.group("code"), code=True)
        elif m.group("ltext") is not None:
            plain(m.group("ltext"), link=safe_url(m.group("url")))
        else:
            plain(m.group("em"), italic=True)
        pos = m.end()
    plain(text[pos:])
    return runs


def _indent(spaces: str) -> int:
    return min(len(spaces.replace("\t", "  ")) // 2, MAX_LIST_LEVEL)


def parse_markdown(md: str) -> list:
    blocks, para, code = [], [], None

    def flush():
        if para:
            blocks.append({"type": "paragraph", "runs": parse_inline(" ".join(para))})
            para.clear()

    for line in (md or "").replace("\r\n", "\n").split("\n"):
        if code is not None:
            if _FENCE.match(line):
                blocks.append({"type": "code", "text": "\n".join(code)})
                code = None
            else:
                code.append(line)
            continue
        if _FENCE.match(line):
            flush()
            code = []
            continue
        if not line.strip():
            flush()
            continue
        m = _HEADING.match(line)
        if m:
            flush()
            blocks.append({"type": "heading", "level": min(len(m.group(1)), 3), "runs": parse_inline(m.group(2))})
            continue
        if _DIVIDER.match(line):
            flush()
            blocks.append({"type": "divider"})
            continue
        m = _TODO.match(line)
        if m:
            flush()
            blocks.append({"type": "todo", "level": _indent(m.group(1)), "checked": m.group(2) != " ",
                           "runs": parse_inline(m.group(3))})
            continue
        for kind, pattern in (("bullet", _BULLET), ("number", _NUMBER)):
            m = pattern.match(line)
            if m:
                flush()
                blocks.append({"type": kind, "level": _indent(m.group(1)), "runs": parse_inline(m.group(2))})
                break
        else:
            m = _QUOTE.match(line)
            if m:
                flush()
                blocks.append({"type": "quote", "runs": parse_inline(m.group(1))})
            else:
                para.append(line.strip())
    flush()
    if code is not None:  # unclosed fence: keep what was there
        blocks.append({"type": "code", "text": "\n".join(code)})
    return blocks


# ─── The whole document ───────────────────────────────────────────

def _text(s: str, **style) -> dict:
    return {"text": s, "bold": False, "italic": False, "code": False, "link": None, **style}


def build_document(result: dict, tasks: Optional[list] = None, annotations: Optional[list] = None) -> list:
    """Notes, key moments, tasks and the user's pinned notes, as blocks.

    ``tasks`` are the user's tracked tasks (None: never opened, so the AI's
    action items are listed unchecked instead).
    """
    url = result.get("url") or ""
    blocks = []
    words = result.get("word_count")
    meta = [m for m in (result.get("duration") and f"Duration {result['duration']}",
                        isinstance(words, int) and words and f"{words:,} words") if m]
    intro = [_text("Made with VideoNotes AI" + (" · " + " · ".join(meta) if meta else ""), italic=True)]
    if safe_url(url):
        intro += [_text(" · "), _text("Watch the video", link=url)]
    blocks.append({"type": "paragraph", "runs": intro})

    blocks.append({"type": "heading", "level": 1, "runs": [_text("📝 Notes")]})
    blocks += parse_markdown(result.get("notes") or "No notes.")

    moments = [t for t in result.get("timestamps") or [] if isinstance(t, dict)]
    if moments:
        blocks.append({"type": "heading", "level": 1, "runs": [_text("⏱️ Key moments")]})
        for t in moments:
            link = moment_link(url, t.get("seconds")) or None
            blocks.append({"type": "bullet", "level": 0, "runs": [
                _text(str(t.get("time", "")), bold=True, link=link), _text(" — " + str(t.get("summary", ""))),
            ]})

    if tasks is None:
        items = [{"text": a.get("task", ""), "status": "open"} for a in result.get("actions") or []
                 if isinstance(a, dict) and a.get("task")]
    else:
        items = tasks
    if items:
        blocks.append({"type": "heading", "level": 1, "runs": [_text("✅ Tasks")]})
        for t in items:
            extra = [x for x in (t.get("assignee") and f"@{t['assignee']}",
                                 t.get("due_date") and f"due {t['due_date']}",
                                 t.get("status") == "in_progress" and "in progress") if x]
            runs = [_text(str(t["text"]))]
            if extra:
                runs.append(_text(" — " + ", ".join(extra), italic=True))
            blocks.append({"type": "todo", "level": 0, "checked": t.get("status") == "done", "runs": runs})

    if annotations:
        blocks.append({"type": "heading", "level": 1, "runs": [_text("📌 My notes")]})
        for a in annotations:
            link = moment_link(url, a.get("seconds")) or None
            blocks.append({"type": "bullet", "level": 0, "runs": [
                _text(format_timestamp(a.get("seconds") or 0), bold=True, link=link), _text(" " + a["text"]),
            ]})
    return blocks


# ─── HTML (Google Docs converts it into a formatted document) ─────

def _runs_html(runs: list) -> str:
    out = []
    for r in runs:
        s = html.escape(r["text"])
        if r["code"]:
            s = f'<code style="font-family:Consolas,monospace">{s}</code>'
        if r["italic"]:
            s = f"<em>{s}</em>"
        if r["bold"]:
            s = f"<strong>{s}</strong>"
        if r.get("highlight"):
            # A styled span, not <mark>: Google Docs import and email clients
            # all keep an inline background colour.
            s = f'<span style="background-color:#fef08a">{s}</span>'
        if r["link"]:
            s = f'<a href="{html.escape(r["link"], quote=True)}">{s}</a>'
        out.append(s)
    return "".join(out)


_LIST_TAGS = {"bullet": "ul", "number": "ol", "todo": "ul"}


def blocks_html(blocks: list) -> str:
    """The blocks as escaped HTML; headings start at h2."""
    parts = []
    open_lists = []  # stack of (tag, level)

    def close_to(level):
        while open_lists and open_lists[-1][1] >= level:
            parts.append(f"</{open_lists.pop()[0]}>")

    for b in blocks:
        kind = b["type"]
        if kind in _LIST_TAGS:
            tag, level = _LIST_TAGS[kind], b.get("level", 0)
            close_to(level + 1)
            if open_lists and open_lists[-1][1] == level and open_lists[-1][0] != tag:
                close_to(level)
            if not open_lists or open_lists[-1][1] < level:
                style = ' style="list-style:none"' if kind == "todo" else ""
                parts.append(f"<{tag}{style}>")
                open_lists.append((tag, level))
            box = ("☑ " if b.get("checked") else "☐ ") if kind == "todo" else ""
            parts.append(f"<li>{box}{_runs_html(b['runs'])}</li>")
            continue
        close_to(0)
        if kind == "heading":
            n = b["level"] + 1  # the document title is the only h1
            parts.append(f"<h{n}>{_runs_html(b['runs'])}</h{n}>")
        elif kind == "paragraph":
            parts.append(f"<p>{_runs_html(b['runs'])}</p>")
        elif kind == "quote":
            parts.append(f"<blockquote>{_runs_html(b['runs'])}</blockquote>")
        elif kind == "code":
            parts.append(f'<pre style="font-family:Consolas,monospace">{html.escape(b["text"])}</pre>')
        elif kind == "divider":
            parts.append("<hr>")
    close_to(0)
    return "".join(parts)


def to_html(title: str, blocks: list, footer: Optional[str] = None) -> str:
    body = f"<h1>{html.escape(title)}</h1>{blocks_html(blocks)}"
    if footer:
        body += f'<hr><p style="color:#64748b;font-size:12px">{html.escape(footer)}</p>'
    return ('<!DOCTYPE html><html><head><meta charset="utf-8">'
            f"<title>{html.escape(title)}</title></head><body>{body}</body></html>")


# ─── Plain text (the text part of an email) ──────────────────────

def _runs_text(runs: list) -> str:
    return "".join(f"{r['text']} ({r['link']})" if r["link"] and r["link"] != r["text"] else r["text"]
                   for r in runs)


def to_text(title: str, blocks: list, footer: Optional[str] = None) -> str:
    lines = [title, "=" * min(len(title), 60)]
    numbers = {}  # list level -> last number, for numbered items
    in_list = False

    for b in blocks:
        kind = b["type"]
        if kind in _LIST_TAGS:
            level = b.get("level", 0)
            if not in_list:
                lines.append("")
            in_list = True
            if kind == "number":
                numbers = {k: v for k, v in numbers.items() if k <= level}
                numbers[level] = numbers.get(level, 0) + 1
                mark = f"{numbers[level]}."
            else:
                mark = ("[x]" if b.get("checked") else "[ ]") if kind == "todo" else "-"
            lines.append(f"{'  ' * level}{mark} {_runs_text(b['runs'])}")
            continue
        numbers, in_list = {}, False
        lines.append("")
        if kind == "heading":
            text = _runs_text(b["runs"])
            lines += [text, "-" * min(len(text), 60)]
        elif kind == "paragraph":
            lines.append(_runs_text(b["runs"]))
        elif kind == "quote":
            lines.append("> " + _runs_text(b["runs"]))
        elif kind == "code":
            lines += ["    " + line for line in b["text"].splitlines()]
        elif kind == "divider":
            lines.append("---")
    if footer:
        lines += ["", "--", footer]
    return "\n".join(lines).strip() + "\n"


# ─── Slack mrkdwn (incoming webhooks) ────────────────────────────
SLACK_SECTION_LIMIT = 3000  # characters per section block
SLACK_MAX_SECTIONS = 40     # a message takes 50 blocks; leave room for the rest


def _slack_escape(text: str) -> str:
    # The three characters Slack treats as markup; escaping "<" also stops
    # <!channel> pings and <url|text> links smuggled in through the notes.
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _runs_slack(runs: list) -> str:
    out = []
    for r in runs:
        s = _slack_escape(r["text"])
        if r["code"]:
            s = f"`{s}`"
        if r["italic"]:
            s = f"_{s}_"
        if r["bold"]:
            s = f"*{s}*"
        if r["link"]:
            s = f"<{r['link'].replace('|', '%7C')}|{s.replace('|', '¦')}>"
        out.append(s)
    return "".join(out)


def to_slack_sections(blocks: list) -> list:
    """The blocks as Slack mrkdwn, cut at line ends into section-sized texts."""
    lines, numbers = [], {}
    for b in blocks:
        kind, level = b["type"], b.get("level", 0)
        if kind not in _LIST_TAGS:
            numbers = {}
        if kind == "number":
            numbers = {k: v for k, v in numbers.items() if k <= level}
            numbers[level] = numbers.get(level, 0) + 1
            lines.append(f"{'    ' * level}{numbers[level]}. {_runs_slack(b['runs'])}")
        elif kind in ("bullet", "todo"):
            mark = ("☑" if b.get("checked") else "☐") if kind == "todo" else "•"
            lines.append(f"{'    ' * level}{mark} {_runs_slack(b['runs'])}")
        elif kind == "heading":
            lines += ["", f"*{_slack_escape(_runs_text(b['runs']))}*"]
        elif kind == "paragraph":
            lines.append(_runs_slack(b["runs"]))
        elif kind == "quote":
            lines.append("> " + _runs_slack(b["runs"]))
        elif kind == "code":
            lines.append("```" + _slack_escape(b["text"]) + "```")
        elif kind == "divider":
            lines.append("───")

    sections, current = [], ""
    for line in lines:
        while len(line) > SLACK_SECTION_LIMIT:  # one huge line: cut it
            if current:
                sections.append(current)
                current = ""
            sections.append(line[:SLACK_SECTION_LIMIT])
            line = line[SLACK_SECTION_LIMIT:]
        joined = f"{current}\n{line}" if current else line
        if len(joined) > SLACK_SECTION_LIMIT:
            sections.append(current)
            current = line
        else:
            current = joined
    if current.strip():
        sections.append(current)
    sections = [s.strip("\n") for s in sections if s.strip()]
    if len(sections) > SLACK_MAX_SECTIONS:
        sections = sections[:SLACK_MAX_SECTIONS - 1] + ["_…the rest did not fit in one Slack message._"]
    return sections


# ─── Notion blocks ────────────────────────────────────────────────
NOTION_TEXT_LIMIT = 2000      # characters per text object
NOTION_RICH_TEXT_LIMIT = 100  # text objects per block
NOTION_CHILDREN_LIMIT = 100   # blocks per children array


def _rich_text(runs: list) -> list:
    out = []
    for r in runs:
        text = r["text"]
        for i in range(0, len(text), NOTION_TEXT_LIMIT):
            piece = {"type": "text", "text": {"content": text[i:i + NOTION_TEXT_LIMIT]}}
            if r["link"]:
                piece["text"]["link"] = {"url": r["link"]}
            styles = {k: True for k in ("bold", "italic", "code") if r[k]}
            if r.get("highlight"):
                styles["color"] = "yellow_background"
            if styles:
                piece["annotations"] = styles
            out.append(piece)
    return out[:NOTION_RICH_TEXT_LIMIT]


_NOTION_TYPES = {"paragraph": "paragraph", "bullet": "bulleted_list_item", "number": "numbered_list_item",
                 "todo": "to_do", "quote": "quote"}


def to_notion_blocks(blocks: list) -> list:
    out = []
    for b in blocks:
        kind = b["type"]
        if kind == "divider":
            out.append({"object": "block", "type": "divider", "divider": {}})
            continue
        if kind == "code":
            for i in range(0, max(len(b["text"]), 1), NOTION_TEXT_LIMIT * NOTION_RICH_TEXT_LIMIT):
                chunk = b["text"][i:i + NOTION_TEXT_LIMIT * NOTION_RICH_TEXT_LIMIT]
                out.append({"object": "block", "type": "code", "code": {
                    "rich_text": _rich_text([_text(chunk)]), "language": "plain text"}})
            continue
        if kind == "heading":
            name = f"heading_{b['level']}"
        else:
            name = _NOTION_TYPES[kind]
        body = {"rich_text": _rich_text(b["runs"])}
        if kind == "todo":
            body["checked"] = bool(b.get("checked"))
        block = {"object": "block", "type": name, name: body}
        parent = out[-1] if out else None
        nested = (b.get("level", 0) > 0 and parent is not None
                  and parent["type"] in ("bulleted_list_item", "numbered_list_item", "to_do"))
        if nested:
            children = parent[parent["type"]].setdefault("children", [])
            if len(children) < NOTION_CHILDREN_LIMIT:
                children.append(block)
                continue
        out.append(block)
    return out
