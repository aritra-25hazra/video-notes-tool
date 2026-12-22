"""Export and integration service.

Provides export to various formats and integration stubs for
Google Drive, Notion, Slack, and email.
"""
import json
import logging
import smtplib
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart

logger = logging.getLogger(__name__)


def export_to_pdf_html(result: dict) -> str:
    """Generate rich HTML for PDF export via html2pdf.js on the client side."""
    notes = result.get("notes", "No notes.")
    timestamps = result.get("timestamps", [])
    actions = result.get("actions", [])
    title = result.get("title", "Video Notes")
    duration = result.get("duration", "N/A")
    words = result.get("word_count", "N/A")
    language = result.get("language", "en")
    content = result.get("content_analysis", {})
    analytics = result.get("analytics", {})
    chapters = content.get("chapters", [])
    concepts = content.get("concepts", [])
    auto_tags = content.get("auto_tags", [])

    ts_rows = "".join(
        f'<tr><td class="ts-time">{t.get("time","")}</td>'
        f'<td>{t.get("summary","")}</td>'
        f'<td class="imp imp-{t.get("importance","medium")}">{t.get("importance","medium")}</td></tr>'
        for t in timestamps
    )

    action_items = "".join(
        f'<div class="action-item"><span class="action-cat {a.get("category","todo")}">{a.get("category","todo").upper()}</span>'
        f' {a.get("task","")} <span class="priority">[{a.get("priority","medium")}]</span></div>'
        for a in actions
    )

    chapter_rows = "".join(
        f'<tr><td style="color:#6366f1;font-weight:700">{ch.get("chapter_number","")}</td>'
        f'<td><strong>{ch.get("title","")}</strong></td>'
        f'<td>{ch.get("start_time","")} — {ch.get("end_time","")}</td></tr>'
        for ch in chapters
    )

    tags_html = " ".join(f'<span class="tag">#{t}</span>' for t in auto_tags[:12])

    # Analytics summary
    analytics_html = ""
    eff = analytics.get("meeting_effectiveness", {})
    if eff:
        analytics_html += f'<p><strong>Meeting Score:</strong> {eff.get("score","N/A")}/100 (Grade: <strong>{eff.get("grade","N/A")}</strong>)</p>'
    pace = analytics.get("speaking_pace", {})
    if pace:
        analytics_html += f'<p><strong>Speaking Pace:</strong> {pace.get("average_wpm","N/A")} WPM — {pace.get("pace_label","")}</p>'
    fillers = analytics.get("filler_words", {})
    if fillers:
        analytics_html += f'<p><strong>Filler Words:</strong> {fillers.get("total_fillers",0)} total ({fillers.get("filler_rate",0)}/min) — {fillers.get("filler_rate_label","")}</p>'
    diff = analytics.get("difficulty", {})
    if diff:
        analytics_html += f'<p><strong>Difficulty Level:</strong> {diff.get("level","N/A")} ({diff.get("score","N/A")}/10)</p>'

    concept_list = "".join(
        f'<span style="display:inline-block;margin:3px;background:#f1f5f9;border-radius:12px;padding:3px 10px;font-size:12px;color:#475569">'
        f'{c.get("concept","")} <span style="color:#94a3b8">({c.get("count",1)}×)</span></span>'
        for c in concepts[:15]
    )

    html = f"""<!DOCTYPE html>
<html><head><meta charset="UTF-8">
<style>
  @import url('https://fonts.googleapis.com/css2?family=Inter:wght@400;600;700&family=Outfit:wght@700;900&display=swap');
  * {{ margin: 0; padding: 0; box-sizing: border-box; }}
  body {{ font-family: 'Inter', Arial, sans-serif; color: #0f172a; background: #fff; }}
  .cover {{ padding: 60px 48px; background: linear-gradient(135deg, #6366f1 0%, #ec4899 100%); color: white; min-height: 180px; }}
  .cover h1 {{ font-family: 'Outfit', sans-serif; font-size: 2.2em; font-weight: 900; line-height: 1.2; margin-bottom: 12px; }}
  .cover .meta {{ font-size: 0.9em; opacity: 0.85; display: flex; gap: 20px; flex-wrap: wrap; }}
  .cover .brand {{ font-size: 0.8em; opacity: 0.7; margin-bottom: 8px; text-transform: uppercase; letter-spacing: 0.1em; }}
  .tags {{ padding: 16px 48px; background: #f8fafc; border-bottom: 1px solid #e2e8f0; }}
  .tag {{ display: inline-block; background: #e0e7ff; color: #4338ca; border-radius: 999px; padding: 3px 12px; font-size: 12px; font-weight: 600; margin: 2px; }}
  .content {{ padding: 32px 48px; max-width: 100%; }}
  h2 {{ font-family: 'Outfit', sans-serif; font-size: 1.4em; color: #6366f1; border-bottom: 2px solid #e0e7ff; padding-bottom: 8px; margin: 28px 0 16px; page-break-after: avoid; }}
  h3 {{ font-size: 1.1em; color: #1e293b; margin: 20px 0 8px; }}
  p {{ line-height: 1.7; color: #334155; margin: 8px 0; }}
  ul {{ padding-left: 20px; margin: 8px 0; }}
  li {{ margin: 4px 0; line-height: 1.6; color: #334155; }}
  strong {{ color: #0f172a; }}
  table {{ width: 100%; border-collapse: collapse; margin: 12px 0; font-size: 0.9em; }}
  th {{ background: #f1f5f9; color: #475569; font-weight: 700; padding: 10px 12px; text-align: left; border-bottom: 2px solid #e2e8f0; }}
  td {{ padding: 9px 12px; border-bottom: 1px solid #f1f5f9; vertical-align: top; }}
  tr:nth-child(even) td {{ background: #f8fafc; }}
  .ts-time {{ color: #6366f1; font-weight: 700; font-family: monospace; white-space: nowrap; }}
  .imp {{ font-size: 0.75em; font-weight: 700; text-transform: uppercase; padding: 2px 8px; border-radius: 999px; }}
  .imp-high {{ background: #fee2e2; color: #dc2626; }}
  .imp-medium {{ background: #fef9c3; color: #b45309; }}
  .imp-low {{ background: #e0e7ff; color: #4338ca; }}
  .action-item {{ padding: 10px 14px; margin: 6px 0; background: #f8fafc; border-radius: 8px; border-left: 4px solid #6366f1; }}
  .action-cat {{ font-size: 0.75em; font-weight: 700; text-transform: uppercase; color: #6366f1; background: #e0e7ff; border-radius: 999px; padding: 2px 8px; margin-right: 6px; }}
  .priority {{ color: #94a3b8; font-size: 0.85em; }}
  .analytics-box {{ background: #f8fafc; border-radius: 12px; padding: 16px 20px; border: 1px solid #e2e8f0; }}
  .footer {{ text-align: center; padding: 24px; color: #94a3b8; font-size: 0.8em; border-top: 1px solid #e2e8f0; margin-top: 48px; }}
  @media print {{
    .cover {{ -webkit-print-color-adjust: exact; print-color-adjust: exact; }}
    h2 {{ page-break-before: auto; }}
    table {{ page-break-inside: avoid; }}
    .action-item {{ page-break-inside: avoid; }}
  }}
</style></head>
<body>
<div class="cover">
  <div class="brand">📄 VideoNotes AI</div>
  <h1>{title}</h1>
  <div class="meta">
    <span>⏱️ {duration}</span>
    <span>📝 {words} words</span>
    <span>🌐 {language.upper()}</span>
  </div>
</div>
{f'<div class="tags">{tags_html}</div>' if tags_html else ''}
<div class="content">
  <h2>📝 Notes</h2>
  <div>{notes.replace(chr(10), "<br>") if notes else "<p>No notes generated.</p>"}</div>

  {f'''<h2>⏱️ Key Timestamps ({len(timestamps)})</h2>
  <table><tr><th>Time</th><th>Description</th><th>Importance</th></tr>{ts_rows}</table>''' if timestamps else ''}

  {f'<h2>✅ Action Items ({len(actions)})</h2><div>{action_items}</div>' if actions else ''}

  {f'''<h2>📑 Chapters ({len(chapters)})</h2>
  <table><tr><th>#</th><th>Title</th><th>Time Range</th></tr>{chapter_rows}</table>''' if chapters else ''}

  {f'<h2>📊 Analytics Summary</h2><div class="analytics-box">{analytics_html}</div>' if analytics_html else ''}

  {f'<h2>🔗 Key Concepts</h2><div>{concept_list}</div>' if concepts else ''}
</div>
<div class="footer">Generated by VideoNotes AI · {title}</div>
</body></html>"""
    return html



async def send_email_summary(to_email: str, result: dict,
                              smtp_host: str = None, smtp_port: int = 587,
                              smtp_user: str = None, smtp_pass: str = None) -> bool:
    """Send processed notes as a formatted email.

    Returns True on success, False on failure.
    """
    if not smtp_host or not smtp_user:
        logger.warning("Email not configured (no SMTP settings)")
        return False

    try:
        msg = MIMEMultipart("alternative")
        msg["Subject"] = f"📄 VideoNotes: {result.get('title', 'Video Notes')}"
        msg["From"] = smtp_user
        msg["To"] = to_email

        html_content = export_to_pdf_html(result)
        msg.attach(MIMEText(html_content, "html"))

        with smtplib.SMTP(smtp_host, smtp_port) as server:
            server.starttls()
            server.login(smtp_user, smtp_pass)
            server.send_message(msg)

        logger.info(f"Email sent to {to_email}")
        return True
    except Exception as e:
        logger.error(f"Email send failed: {e}")
        return False


async def send_slack_webhook(webhook_url: str, result: dict) -> bool:
    """Send summary to Slack via incoming webhook.

    Returns True on success, False on failure.
    """
    import requests

    try:
        title = result.get("title", "Video Notes")
        duration = result.get("duration", "N/A")
        action_count = len(result.get("actions", []))
        notes_preview = (result.get("notes", "")[:500] + "...") if result.get("notes") else "No notes."

        payload = {
            "blocks": [
                {"type": "header", "text": {"type": "plain_text", "text": f"🎬 {title}"}},
                {"type": "section", "text": {"type": "mrkdwn", "text": f"*Duration:* {duration} | *Actions:* {action_count}"}},
                {"type": "divider"},
                {"type": "section", "text": {"type": "mrkdwn", "text": f"*Notes Preview:*\n{notes_preview}"}},
            ]
        }

        resp = requests.post(webhook_url, json=payload, timeout=10)
        logger.info(f"Slack webhook sent: {resp.status_code}")
        return resp.status_code == 200
    except Exception as e:
        logger.error(f"Slack webhook failed: {e}")
        return False


def generate_google_drive_stub() -> dict:
    """Stub for Google Drive integration — returns setup instructions."""
    return {
        "status": "not_configured",
        "message": "Google Drive integration requires OAuth2 setup.",
        "setup_steps": [
            "1. Create a Google Cloud project",
            "2. Enable Google Drive API",
            "3. Create OAuth2 credentials",
            "4. Set CLIENT_ID and CLIENT_SECRET in .env",
        ]
    }


def generate_notion_stub() -> dict:
    """Stub for Notion integration — returns setup instructions."""
    return {
        "status": "not_configured",
        "message": "Notion integration requires API key.",
        "setup_steps": [
            "1. Go to notion.so/my-integrations",
            "2. Create a new integration",
            "3. Copy the Internal Integration Token",
            "4. Set NOTION_API_KEY in .env",
        ]
    }


def _email_line(item: dict) -> str:
    details = []
    if item.get("assignee"):
        details.append(f"Owner: {item['assignee']}")
    if item.get("due_date"):
        details.append(f"Due: {item['due_date']}")
    details.append(f"Priority: {item.get('priority', 'medium')}")
    return f"  • {item['task']} ({', '.join(details)})"


def generate_follow_up_email(result: dict, tasks: list = None) -> str:
    """Generate a follow-up email draft from action items.

    ``tasks`` are the user's tracked tasks; when given they replace the AI's
    action items, so owners, due dates and finished work show up.
    """
    title = result.get("title", "Meeting")
    if tasks is None:
        actions = [a for a in result.get("actions", []) if isinstance(a, dict) and a.get("task")]
    else:
        actions = [{"task": t["text"], "priority": t.get("priority"), "category": t.get("category"),
                    "assignee": t.get("assignee"), "due_date": t.get("due_date"),
                    "done": t.get("status") == "done"} for t in tasks]

    if not actions:
        return f"Subject: Follow-up: {title}\n\nHi team,\n\nNo specific action items were identified. Please review the attached notes.\n\nBest regards"

    is_task = [a for a in actions if a.get("category") in ("todo", "follow-up")]
    todo_items = "\n".join(_email_line(a) for a in is_task if not a.get("done"))
    done_items = "\n".join(f"  • {a['task']}" for a in is_task if a.get("done"))

    decisions = "\n".join(
        f"  • {a['task']}"
        for a in actions if a.get("category") == "decision"
    )

    done_section = f"\n\n✅ Already Done:\n{done_items}" if done_items else ""
    email = f"""Subject: Follow-up: {title}

Hi team,

Here's a summary of action items from our recent session:

📋 Tasks & Follow-ups:
{todo_items or "  No open tasks."}{done_section}

📌 Decisions Made:
{decisions or "  No specific decisions recorded."}

Please review and let me know if I've missed anything.

Best regards"""
    return email
