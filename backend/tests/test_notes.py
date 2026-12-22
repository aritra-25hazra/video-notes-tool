"""Editable notes, version conflicts, restore, annotations, and search."""
import json

import database as db
from config import settings


def test_edit_notes_persists_everywhere(make_user, make_job):
    alice = make_user()
    job = make_job(alice.user["id"])
    r = alice.put(f"/api/notes/{job}", json={"notes": "# Mine\n\nRewritten by hand", "base_version": 0})
    assert r.status_code == 200, r.text
    assert r.json() == {**r.json(), "notes_version": 1, "edited": True}

    assert alice.get(f"/api/history/{job}").json()["notes"].startswith("# Mine")
    assert "Rewritten by hand" in alice.get(f"/api/export/{job}").json()["markdown"]
    assert db.get_job(job)["result_json"]["notes_original"] == "Some notes about recursion."


def test_stale_editor_gets_conflict_not_overwrite(make_user, make_job):
    alice = make_user()
    job = make_job(alice.user["id"])
    assert alice.put(f"/api/notes/{job}", json={"notes": "tab one", "base_version": 0}).status_code == 200
    r = alice.put(f"/api/notes/{job}", json={"notes": "tab two", "base_version": 0})
    assert r.status_code == 409
    assert r.json()["detail"]["notes"] == "tab one"  # the client can show what won
    assert alice.get(f"/api/history/{job}").json()["notes"] == "tab one"


def test_restore_ai_version(make_user, make_job):
    alice = make_user()
    job = make_job(alice.user["id"])
    assert alice.post(f"/api/notes/{job}/revert").status_code == 400  # nothing to restore
    alice.put(f"/api/notes/{job}", json={"notes": "edited", "base_version": 0})
    r = alice.post(f"/api/notes/{job}/revert")
    assert r.status_code == 200 and r.json()["edited"] is False
    assert r.json()["notes"] == "Some notes about recursion."
    assert r.json()["notes_version"] == 2


def test_result_json_on_disk_follows_edits(make_user, make_job):
    alice = make_user()
    job = make_job(alice.user["id"])
    job_dir = settings.jobs_dir / job
    job_dir.mkdir(parents=True, exist_ok=True)
    (job_dir / "result.json").write_text("{}")
    alice.put(f"/api/notes/{job}", json={"notes": "on disk too", "base_version": 0})
    assert json.loads((job_dir / "result.json").read_text())["notes"] == "on disk too"


def test_shared_view_hides_ai_draft(client, make_user, make_job):
    alice = make_user()
    job = make_job(alice.user["id"])
    alice.put(f"/api/notes/{job}", json={"notes": "final", "base_version": 0})
    token = alice.post(f"/api/share/{job}").json()["token"]
    shared = client.get(f"/api/share/{token}/result").json()
    assert shared["notes"] == "final" and "notes_original" not in shared


def test_others_cannot_edit(make_user, make_job):
    alice, bob = make_user(), make_user()
    job = make_job(alice.user["id"])
    assert bob.put(f"/api/notes/{job}", json={"notes": "x", "base_version": 0}).status_code == 404
    assert bob.post(f"/api/annotations/{job}", json={"seconds": 1, "text": "x"}).status_code == 404


def test_notes_size_limit(make_user, make_job):
    alice = make_user()
    job = make_job(alice.user["id"])
    r = alice.put(f"/api/notes/{job}", json={"notes": "x" * 200_001, "base_version": 0})
    assert r.status_code == 422


def test_annotations_crud_and_export(make_user, make_job):
    alice = make_user()
    job = make_job(alice.user["id"])
    late = alice.post(f"/api/annotations/{job}", json={"seconds": 95, "text": "Ask about tail calls"}).json()
    alice.post(f"/api/annotations/{job}", json={"seconds": 12.5, "text": "Base case!"})
    listed = alice.get(f"/api/annotations/{job}").json()["annotations"]
    assert [a["text"] for a in listed] == ["Base case!", "Ask about tail calls"]  # time order

    r = alice.patch(f"/api/annotations/{job}/{late['id']}", json={"text": "Tail calls in Python?"})
    assert r.status_code == 200 and r.json()["seconds"] == 95
    md = alice.get(f"/api/export/{job}").json()["markdown"]
    assert "## 📌 My Notes" in md and "Tail calls in Python?" in md and "01:35" in md

    assert alice.delete(f"/api/annotations/{job}/{late['id']}").status_code == 200
    assert alice.delete(f"/api/annotations/{job}/{late['id']}").status_code == 404
    assert len(alice.get(f"/api/annotations/{job}").json()["annotations"]) == 1


def test_annotation_ids_are_scoped_to_the_job(make_user, make_job):
    """An id from one of my jobs cannot be edited through another of my jobs' URLs."""
    alice = make_user()
    a, b = make_job(alice.user["id"]), make_job(alice.user["id"])
    ann = alice.post(f"/api/annotations/{a}", json={"seconds": 1, "text": "on a"}).json()
    assert alice.patch(f"/api/annotations/{b}/{ann['id']}", json={"text": "hijack"}).status_code == 404
    assert alice.delete(f"/api/annotations/{b}/{ann['id']}").status_code == 404


def test_annotation_validation(make_user, make_job):
    alice = make_user()
    job = make_job(alice.user["id"])
    assert alice.post(f"/api/annotations/{job}", json={"seconds": 1, "text": "   "}).status_code == 422
    assert alice.post(f"/api/annotations/{job}", json={"seconds": -1, "text": "x"}).status_code == 422


def test_deleting_job_removes_its_annotations(make_user, make_job):
    alice = make_user()
    job = make_job(alice.user["id"])
    alice.post(f"/api/annotations/{job}", json={"seconds": 1, "text": "bye"})
    alice.delete(f"/api/db/jobs/{job}")
    assert db.list_annotations(job) == []


def test_full_text_search_finds_jobs_and_edits(make_user, make_job):
    alice, bob = make_user(), make_user()
    job = make_job(alice.user["id"], title="Dynamic programming")
    assert [r["id"] for r in alice.get("/api/search?q=recursion").json()["results"]] == [job]
    assert bob.get("/api/search?q=recursion").json()["results"] == []

    alice.put(f"/api/notes/{job}", json={"notes": "memoization tables", "base_version": 0})
    assert [r["id"] for r in alice.get("/api/search?q=memoization").json()["results"]] == [job]

    alice.delete(f"/api/db/jobs/{job}")
    assert alice.get("/api/search?q=memoization").json()["results"] == []


def test_old_contentless_index_is_rebuilt(tmp_path, monkeypatch):
    import sqlite3
    db_file = tmp_path / "old.db"
    conn = sqlite3.connect(str(db_file))
    conn.executescript("""
        CREATE TABLE jobs (id TEXT PRIMARY KEY, title TEXT NOT NULL DEFAULT 'Untitled', url TEXT,
            language TEXT, duration TEXT, word_count INTEGER, status TEXT, created_at REAL NOT NULL,
            completed_at REAL, folder TEXT DEFAULT 'default', result_json TEXT, analytics_json TEXT,
            content_json TEXT, transcript TEXT);
        CREATE VIRTUAL TABLE jobs_fts USING fts5(job_id, title, transcript, notes, content='', tokenize='porter');
        INSERT INTO jobs (id, title, created_at, result_json, transcript)
            VALUES ('old1', 'Graph theory', 0, '{"notes": "dijkstra shortest path"}', 'edges and nodes');
    """)
    conn.commit(); conn.close()
    monkeypatch.setattr(db, "DB_PATH", db_file)
    db.init_db()
    assert [r["id"] for r in db.search_jobs("dijkstra")] == ["old1"]
