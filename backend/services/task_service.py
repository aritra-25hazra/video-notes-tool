"""Tasks made from a video's action items: seeding, calendar and CSV export.

Pure helpers: no database access here, so main.py owns where data comes from.
"""
import csv
import datetime
import io
import re
from typing import Optional, get_args

from models import MAX_TASK_CHARS, TaskCategory, TaskPriority
from services.transcription import format_timestamp
from services.video_service import extract_video_id

CATEGORIES = get_args(TaskCategory)
PRIORITIES = get_args(TaskPriority)
STATUS_LABELS = {"open": "To do", "in_progress": "In progress", "done": "Done"}
MAX_TASKS_PER_JOB = 300

_TIMESTAMP = re.compile(r"^\s*(?:(\d{1,2}):)?(\d{1,2}):(\d{2})\s*$")


def parse_timestamp(value) -> Optional[float]:
    """'05:23' or '1:02:03' to seconds; None for anything else ('N/A', '', None)."""
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value) if 0 <= value <= 86_400 else None
    if not isinstance(value, str):
        return None
    m = _TIMESTAMP.match(value)
    if not m:
        return None
    hours, minutes, seconds = int(m.group(1) or 0), int(m.group(2)), int(m.group(3))
    if seconds >= 60 or (m.group(1) and minutes >= 60):
        return None
    return float(hours * 3600 + minutes * 60 + seconds)


def tasks_from_actions(actions) -> list:
    """Turn the LLM's action items into task rows, dropping malformed ones.

    The model's output is untrusted: unknown categories and priorities fall
    back to defaults, and text is trimmed to the task limit.
    """
    items = []
    for index, action in enumerate(actions if isinstance(actions, list) else []):
        if not isinstance(action, dict):
            continue
        text = str(action.get("task") or "").strip()[:MAX_TASK_CHARS]
        if not text:
            continue
        category = action.get("category")
        priority = action.get("priority")
        seconds = parse_timestamp(action.get("seconds"))
        if seconds is None:
            seconds = parse_timestamp(action.get("timestamp"))
        items.append({
            "source_index": index,
            "text": text,
            "category": category if category in CATEGORIES else "todo",
            "priority": priority if priority in PRIORITIES else "medium",
            "seconds": seconds,
        })
        if len(items) >= MAX_TASKS_PER_JOB:
            break
    return items


def moment_link(video_url: str, seconds: Optional[float]) -> str:
    """A link that opens the YouTube video at the task's moment ('' if none)."""
    video_id = extract_video_id(video_url or "")
    if not video_id:
        return ""
    link = f"https://www.youtube.com/watch?v={video_id}"
    if seconds:
        link += f"&t={int(seconds)}s"
    return link


def file_slug(title: str) -> str:
    slug = re.sub(r"[^A-Za-z0-9._-]+", "-", title or "").strip("-.")[:60]
    return slug or "video"


def _describe(task: dict, video_title: str, video_url: str) -> str:
    lines = [f'From "{video_title}"']
    if task.get("seconds") is not None:
        lines[0] += f" at {format_timestamp(task['seconds'])}"
    if task.get("assignee"):
        lines.append(f"Assigned to: {task['assignee']}")
    lines.append(f"Priority: {task.get('priority', 'medium')}")
    link = moment_link(video_url, task.get("seconds"))
    if link:
        lines.append(f"Watch: {link}")
    return "\n".join(lines)


# ─── iCalendar (RFC 5545) ─────────────────────────────────────────

def _ics_text(value: str) -> str:
    value = value.replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,")
    return value.replace("\r\n", "\\n").replace("\r", "\\n").replace("\n", "\\n")


def _ics_fold(line: str) -> str:
    """Fold a content line at 75 octets without splitting a UTF-8 character."""
    out, current, size = [], "", 0
    for ch in line:
        width = len(ch.encode("utf-8"))
        limit = 75 if not out else 74  # continuation lines start with a space
        if size + width > limit:
            out.append(current)
            current, size = "", 0
        current += ch
        size += width
    out.append(current)
    return "\r\n ".join(out)


def calendar_tasks(tasks: list) -> list:
    """Tasks that belong on a calendar: not done, with a due date."""
    return [t for t in tasks if t.get("due_date") and t.get("status") != "done"]


def build_ics(tasks: list, video_title: str, video_url: str = "",
              now: Optional[datetime.datetime] = None) -> str:
    """All-day events, one per open task with a due date.

    Events rather than VTODOs, because Google Calendar ignores VTODO on import.
    """
    now = now or datetime.datetime.now(datetime.timezone.utc)
    stamp = now.strftime("%Y%m%dT%H%M%SZ")
    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//VideoNotes AI//Tasks//EN",
        "CALSCALE:GREGORIAN",
        "METHOD:PUBLISH",
        f"X-WR-CALNAME:{_ics_text('Tasks: ' + video_title)}",
    ]
    for task in calendar_tasks(tasks):
        day = datetime.date.fromisoformat(task["due_date"])
        lines += [
            "BEGIN:VEVENT",
            f"UID:task-{task['id']}-{task['job_id']}@videonotes.ai",
            f"DTSTAMP:{stamp}",
            f"DTSTART;VALUE=DATE:{day.strftime('%Y%m%d')}",
            f"DTEND;VALUE=DATE:{(day + datetime.timedelta(days=1)).strftime('%Y%m%d')}",
            f"SUMMARY:{_ics_text(task['text'])}",
            f"DESCRIPTION:{_ics_text(_describe(task, video_title, video_url))}",
            "TRANSP:TRANSPARENT",
            "END:VEVENT",
        ]
    lines.append("END:VCALENDAR")
    return "\r\n".join(_ics_fold(line) for line in lines) + "\r\n"


# ─── CSV (Google Sheets, Excel, Todoist, Notion, Trello imports) ──

def _cell(value) -> str:
    """Stop spreadsheet apps from running task text as a formula."""
    text = "" if value is None else str(value)
    if text[:1] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + text
    return text


def build_csv(tasks: list, video_title: str, video_url: str = "") -> str:
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\r\n")
    writer.writerow(["Task", "Status", "Assignee", "Due date", "Priority", "Category",
                     "Video time", "Video", "Link"])
    for t in tasks:
        seconds = t.get("seconds")
        writer.writerow([_cell(v) for v in (
            t["text"],
            STATUS_LABELS.get(t.get("status"), t.get("status")),
            t.get("assignee") or "",
            t.get("due_date") or "",
            t.get("priority", "medium"),
            t.get("category", "todo"),
            format_timestamp(seconds) if seconds is not None else "",
            video_title,
            moment_link(video_url, seconds),
        )])
    # The BOM makes Excel read the file as UTF-8 (Hindi task text).
    return "\ufeff" + buf.getvalue()


# ─── Markdown checklist ───────────────────────────────────────────

def markdown_checklist(tasks: list) -> str:
    md = ""
    for t in tasks:
        box = "x" if t.get("status") == "done" else " "
        icon = {"high": "🔴", "medium": "🟡", "low": "🟢"}.get(t.get("priority"), "🟡")
        extras = []
        if t.get("status") == "in_progress":
            extras.append("in progress")
        if t.get("assignee"):
            extras.append(f"@{t['assignee']}")
        if t.get("due_date"):
            extras.append(f"due {t['due_date']}")
        if t.get("seconds") is not None:
            extras.append(format_timestamp(t["seconds"]))
        tail = f" *({', '.join(extras)})*" if extras else ""
        md += f"- [{box}] {icon} **[{t.get('category', 'todo').upper()}]** {t['text']}{tail}\n"
    return md
