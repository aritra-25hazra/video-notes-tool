"""Notion (server-side, token encrypted) and the Google Docs document."""
import json

import httpx
import pytest

import database as db
from services import auth_service, doc_export, notion_service, secret_box

GOOD = "ntn_good_token_123"
PAGE = "1a2b3c4d5e6f40718293a4b5c6d7e8f9"
DATABASE = "0f9e8d7c6b5a40312f1e0d9c8b7a6f5e"
PAGE_URL = f"https://www.notion.so/acme/Class-Notes-{PAGE}"
DB_URL = f"https://www.notion.so/acme/{DATABASE}?v=aaaaaaaabbbbccccddddeeeeeeeeeeee"


def dashed(h):
    return f"{h[:8]}-{h[8:12]}-{h[12:16]}-{h[16:20]}-{h[20:]}"


@pytest.fixture
def notion(monkeypatch):
    """A fake api.notion.com that records every request."""
    class Fake:
        requests = []
        down = False

    def handler(request: httpx.Request):
        if Fake.down:
            raise httpx.ConnectError("down", request=request)
        body = json.loads(request.content) if request.content else None
        Fake.requests.append((request.method, request.url.path, body, request.headers.get("authorization")))
        assert request.url.host == "api.notion.com"
        assert request.headers["notion-version"] == notion_service.NOTION_VERSION
        if request.headers.get("authorization") != f"Bearer {GOOD}":
            return httpx.Response(401, json={"message": "API token is invalid."})
        path = request.url.path.replace("/v1/", "", 1)
        if path == "users/me":
            return httpx.Response(200, json={"name": "VideoNotes bot", "bot": {"workspace_name": "Acme"}})
        if path == f"pages/{dashed(PAGE)}":
            return httpx.Response(200, json={"url": PAGE_URL, "properties": {
                "title": {"type": "title", "title": [{"plain_text": "Class notes"}]}}})
        if path == f"databases/{dashed(DATABASE)}":
            return httpx.Response(200, json={"url": DB_URL, "title": [{"plain_text": "Lectures"}],
                                             "properties": {"Name": {"type": "title"}, "Tags": {"type": "multi_select"}}})
        if path.startswith("pages/") or path.startswith("databases/"):
            return httpx.Response(404, json={"message": "Could not find object."})
        if path == "pages" and request.method == "POST":
            return httpx.Response(200, json={"id": "new-page", "url": "https://www.notion.so/new-page"})
        if path == "blocks/new-page/children" and request.method == "PATCH":
            return httpx.Response(200, json={})
        return httpx.Response(400, json={"message": f"unexpected {request.method} {path}"})

    monkeypatch.setattr(notion_service, "_transport", httpx.MockTransport(handler))
    return Fake


def connect(client, parent=PAGE_URL, token=GOOD):
    return client.put("/api/integrations/notion", json={"token": token, "parent": parent})


# ─── Parsing ──────────────────────────────────────────────────────

@pytest.mark.parametrize("raw,expected", [
    (PAGE_URL, dashed(PAGE)),
    (DB_URL, dashed(DATABASE)),
    (f"https://notion.so/{dashed(PAGE)}", dashed(PAGE)),
    (PAGE.upper(), dashed(PAGE)),
    (f"  {PAGE}  ", dashed(PAGE)),
    (f"https://www.notion.so/Cafe{PAGE}", None),   # an id must follow a dash
    ("https://www.notion.so/acme/Just-A-Title", None),
    ("", None),
])
def test_parse_notion_ids(raw, expected):
    assert notion_service.parse_id(raw) == expected


def test_markdown_becomes_safe_html():
    notes = ("## Recursion <script>alert(1)</script>\n\nUse **base cases** and `code`; see "
             "[docs](https://python.org) or [bad](javascript:alert(1)).\n\n- one\n  - nested\n- [x] done\n\n"
             "```\n<b>raw</b>\n```")
    blocks = doc_export.build_document({"title": "T", "notes": notes, "url": ""}, tasks=[
        {"text": "Email <TA>", "status": "done", "assignee": "Riya", "due_date": "2027-01-05"}])
    out = doc_export.to_html("Lecture <1>", blocks)
    assert "<script>" not in out and "&lt;script&gt;" in out
    assert "<h1>Lecture &lt;1&gt;</h1>" in out
    assert '<a href="https://python.org">docs</a>' in out and "javascript:" not in out
    assert "<strong>base cases</strong>" in out and "<code" in out
    assert "<ul><li>one</li><ul><li>nested</li></ul>" in out
    assert "☑ Email &lt;TA&gt;" in out and "@Riya, due 2027-01-05" in out
    assert "&lt;b&gt;raw&lt;/b&gt;" in out


def test_notion_blocks_respect_limits():
    long = "word " * 900  # 4500 characters
    blocks = doc_export.to_notion_blocks(doc_export.parse_markdown(f"{long}\n\n- parent\n  - child\n- [ ] todo"))
    para = blocks[0]["paragraph"]["rich_text"]
    assert len(para) == 3 and all(len(p["text"]["content"]) <= 2000 for p in para)
    assert blocks[1]["type"] == "bulleted_list_item"
    assert blocks[1]["bulleted_list_item"]["children"][0]["bulleted_list_item"]["rich_text"][0]["text"]["content"] == "child"
    assert blocks[2] == {"object": "block", "type": "to_do", "to_do": {
        "rich_text": [{"type": "text", "text": {"content": "todo"}}], "checked": False}}


# ─── Connecting ───────────────────────────────────────────────────

def test_connect_stores_token_encrypted_and_never_returns_it(notion, make_user):
    alice = make_user()
    r = connect(alice)
    assert r.status_code == 200, r.text
    status = r.json()
    assert status["connected"] and status["usable"]
    assert status["workspace"] == "Acme" and status["parent"]["title"] == "Class notes"
    assert GOOD not in json.dumps(alice.get("/api/integrations").json())

    row = db.get_integration(alice.user["id"], "notion")
    assert GOOD not in row["secret"]  # encrypted at rest
    assert row["meta"]["parent"]["id"] == dashed(PAGE)


def test_bad_token_or_unshared_page_is_explained(notion, make_user):
    alice = make_user()
    r = connect(alice, token="ntn_wrong")
    assert r.status_code == 400 and "did not accept this token" in r.json()["detail"]
    r = connect(alice, parent="https://www.notion.so/Secret-ffffffffffffffffffffffffffffffff")
    assert r.status_code == 400 and "Connections" in r.json()["detail"]
    r = connect(alice, parent="https://www.notion.so/no-id-here")
    assert r.status_code == 400 and "link of a Notion page" in r.json()["detail"]
    assert db.get_integration(alice.user["id"], "notion") is None


def test_database_parent_and_changing_target_keeps_token(notion, make_user):
    alice = make_user()
    connect(alice)
    r = alice.put("/api/integrations/notion", json={"parent": DB_URL})  # no token: reuse saved
    assert r.status_code == 200, r.text
    assert r.json()["parent"] == {"type": "database", "title": "Lectures", "url": DB_URL}
    assert db.get_integration(alice.user["id"], "notion")["meta"]["parent"]["title_property"] == "Name"
    bob = make_user()
    assert bob.put("/api/integrations/notion", json={"parent": DB_URL}).status_code == 400


def test_disconnect(notion, make_user):
    alice = make_user()
    connect(alice)
    assert alice.delete("/api/integrations/notion").json() == {"connected": False}
    assert alice.get("/api/integrations").json()["notion"] == {"connected": False}


# ─── Exporting ────────────────────────────────────────────────────

def test_export_builds_a_page_in_batches(notion, make_user, make_job):
    alice = make_user()
    notes = "\n".join(f"- point {i}" for i in range(230))
    job = make_job(alice.user["id"], title="Recursion", notes=notes,
                   timestamps=[{"time": "0:30", "seconds": 30, "summary": "Base case"}],
                   url="https://www.youtube.com/watch?v=dQw4w9WgXcQ")
    alice.get(f"/api/tasks/{job}")
    db.add_annotation(job, alice.user["id"], 65, "Remember this")
    connect(alice)
    notion.requests.clear()

    r = alice.post(f"/api/notion/export/{job}")
    assert r.status_code == 200, r.text
    assert r.json() == {"url": "https://www.notion.so/new-page"}
    calls = [(m, p) for m, p, _, _ in notion.requests]
    assert calls == [("POST", "/v1/pages"), ("PATCH", "/v1/blocks/new-page/children"),
                     ("PATCH", "/v1/blocks/new-page/children")]
    create = notion.requests[0][2]
    assert create["parent"] == {"page_id": dashed(PAGE)}
    assert create["properties"]["title"]["title"][0]["text"]["content"] == "Recursion"
    everything = create["children"] + notion.requests[1][2]["children"] + notion.requests[2][2]["children"]
    assert len(create["children"]) == 100 and len(everything) > 230
    text = json.dumps(everything)
    assert "t=30s" in text and "Remember this" in text and "My notes" in text


def test_export_to_a_database_uses_its_title_column(notion, make_user, make_job):
    alice = make_user()
    job = make_job(alice.user["id"], title="Sorting")
    alice.put("/api/integrations/notion", json={"token": GOOD, "parent": DB_URL})
    alice.post(f"/api/notion/export/{job}")
    create = notion.requests[-1][2]
    assert create["parent"] == {"database_id": dashed(DATABASE)}
    assert create["properties"] == {"Name": {"title": [{"type": "text", "text": {"content": "Sorting"}}]}}


def test_export_errors(notion, make_user, make_job, monkeypatch):
    alice = make_user()
    job = make_job(alice.user["id"])
    r = alice.post(f"/api/notion/export/{job}")
    assert r.status_code == 400 and "Connect Notion first" in r.json()["detail"]

    connect(alice)
    notion.down = True
    assert alice.post(f"/api/notion/export/{job}").status_code == 502
    notion.down = False

    # A token sealed under an older server secret (sessions stay valid here).
    with monkeypatch.context() as m:
        m.setattr(auth_service, "JWT_SECRET", "an-older-secret")
        stale = secret_box.seal(GOOD)
    db.save_integration(alice.user["id"], "notion", stale, db.get_integration(alice.user["id"], "notion")["meta"])
    assert alice.get("/api/integrations").json()["notion"]["usable"] is False
    r = alice.post(f"/api/notion/export/{job}")
    assert r.status_code == 400 and "Connect Notion again" in r.json()["detail"]


def test_connections_are_per_user(notion, make_user, make_job):
    alice, bob = make_user(), make_user()
    connect(alice)
    job = make_job(alice.user["id"])
    assert bob.get("/api/integrations").json()["notion"] == {"connected": False}
    assert bob.post(f"/api/notion/export/{job}").status_code == 404      # not his video
    bob_job = make_job(bob.user["id"])
    assert bob.post(f"/api/notion/export/{bob_job}").status_code == 400  # not his Notion
    assert bob.get(f"/api/export/{job}/doc").status_code == 404


# ─── Google Docs ──────────────────────────────────────────────────

def test_google_docs_document_and_config(make_user, make_job, monkeypatch):
    alice = make_user()
    job = make_job(alice.user["id"], title="Recursion <x>", notes="## Base case\n\nStop **here**.")
    r = alice.get(f"/api/export/{job}/doc")
    assert r.status_code == 200
    doc = r.json()
    assert doc["title"] == "Recursion <x>"
    assert "<h1>Recursion &lt;x&gt;</h1>" in doc["html"] and "<strong>here</strong>" in doc["html"]

    monkeypatch.delenv("GOOGLE_CLIENT_ID", raising=False)
    assert alice.get("/api/integrations").json()["google"] == {"configured": False, "client_id": None}
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "123-abc.apps.googleusercontent.com")
    assert alice.get("/api/integrations").json()["google"] == {
        "configured": True, "client_id": "123-abc.apps.googleusercontent.com"}


def test_old_stub_endpoints_are_gone(make_user):
    alice = make_user()
    assert alice.get("/api/integrations/gdrive").status_code == 404
    assert alice.get("/api/integrations/notion").status_code in (404, 405)
