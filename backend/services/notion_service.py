"""Talking to the Notion API on the user's behalf.

The browser cannot call api.notion.com itself (Notion sends no CORS
headers), so the server does it with the user's internal integration token.
Requests only ever go to api.notion.com, and page ids are checked to be
UUIDs before they are put into a path.
"""
import re
from typing import Optional

import httpx

NOTION_API = "https://api.notion.com/v1/"
NOTION_VERSION = "2022-06-28"
TIMEOUT = 20
_transport = None  # tests put an httpx.MockTransport here

_UUID = re.compile(r"([0-9a-fA-F]{8})-?([0-9a-fA-F]{4})-?([0-9a-fA-F]{4})-?([0-9a-fA-F]{4})-?([0-9a-fA-F]{12})$")


class NotionError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


def parse_id(value: str) -> Optional[str]:
    """A page or database id from a pasted Notion link or a bare id.

    Links look like notion.so/Some-Title-<32 hex>?v=<view id>; the id is at
    the end of the path (the ?v= part is a view, not the database).
    """
    path = (value or "").strip().split("?", 1)[0].split("#", 1)[0].rstrip("/")
    last = path.rsplit("/", 1)[-1]
    m = _UUID.search(last)
    if not m or (m.start() and last[m.start() - 1] != "-"):
        return None
    return "-".join(m.groups()).lower()


def _friendly(status: int, body: dict) -> str:
    if status == 401:
        return "Notion did not accept this token. Copy the integration's secret again."
    if status == 404:
        return ("Notion cannot see that page. Open it in Notion, choose ••• → Connections, "
                "and add your integration.")
    if status == 403:
        return "Your integration is not allowed to do that. Give it permission to insert content."
    if status == 429:
        return "Notion is busy (rate limit). Try again in a minute."
    if status == 400:
        return f"Notion refused the request: {body.get('message', 'invalid data')}"
    return "Notion had a problem. Try again in a moment."


async def _call(token: str, method: str, path: str, json: Optional[dict] = None) -> dict:
    headers = {"Authorization": f"Bearer {token}", "Notion-Version": NOTION_VERSION}
    try:
        async with httpx.AsyncClient(base_url=NOTION_API, timeout=TIMEOUT, transport=_transport) as client:
            r = await client.request(method, path, headers=headers, json=json)
    except httpx.HTTPError:
        raise NotionError(502, "Could not reach Notion. Try again in a moment.")
    try:
        body = r.json()
    except ValueError:
        body = {}
    if r.status_code >= 400:
        raise NotionError(r.status_code, _friendly(r.status_code, body))
    return body


def _plain(rich: list) -> str:
    return "".join(p.get("plain_text") or p.get("text", {}).get("content", "") for p in rich or []).strip()


async def whoami(token: str) -> dict:
    """The integration (bot) behind a token: proves the token works."""
    me = await _call(token, "GET", "users/me")
    return {"bot": me.get("name") or "Notion integration",
            "workspace": (me.get("bot") or {}).get("workspace_name") or "your workspace"}


async def resolve_parent(token: str, raw: str) -> dict:
    """Where exports go: a page (new pages nest inside it) or a database
    (new pages become rows; the title goes in its title property)."""
    pid = parse_id(raw)
    if not pid:
        raise NotionError(400, "Paste the link of a Notion page or database (or its 32-character id).")
    try:
        page = await _call(token, "GET", f"pages/{pid}")
        title = next((_plain(p.get("title")) for p in (page.get("properties") or {}).values()
                      if p.get("type") == "title"), "")
        return {"type": "page", "id": pid, "title": title or "Untitled", "url": page.get("url")}
    except NotionError as e:
        if e.status not in (400, 404):
            raise
    db = await _call(token, "GET", f"databases/{pid}")  # a 404 here is the real answer
    title_prop = next((name for name, p in (db.get("properties") or {}).items() if p.get("type") == "title"), None)
    if not title_prop:
        raise NotionError(400, "That database has no title column.")
    return {"type": "database", "id": pid, "title": _plain(db.get("title")) or "Untitled",
            "url": db.get("url"), "title_property": title_prop}


async def create_page(token: str, parent: dict, title: str, blocks: list) -> str:
    """Create the export page and return its URL. Notion takes at most 100
    blocks per request, so the rest are appended in batches."""
    title_rt = [{"type": "text", "text": {"content": (title or "Video notes")[:2000]}}]
    if parent["type"] == "database":
        target = {"database_id": parent["id"]}
        properties = {parent["title_property"]: {"title": title_rt}}
    else:
        target = {"page_id": parent["id"]}
        properties = {"title": {"title": title_rt}}
    page = await _call(token, "POST", "pages", {
        "parent": target, "properties": properties, "children": blocks[:100],
    })
    for i in range(100, len(blocks), 100):
        await _call(token, "PATCH", f"blocks/{page['id']}/children", {"children": blocks[i:i + 100]})
    return page.get("url") or ""
