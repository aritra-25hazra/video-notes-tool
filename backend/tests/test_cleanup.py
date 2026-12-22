"""Quote caching (LLM cost) and deleting a job everywhere."""
import asyncio
import json
import threading

import pytest
from fastapi import HTTPException

import database as db
import main
from config import settings
from services import global_search_service, llm_processor, rag_service, srs_service

QUOTES = json.dumps([{"text": "Recursion needs a base case.", "time": "0:30"}])


@pytest.fixture
def fake_llm(monkeypatch):
    calls = []

    def fake(prompt):
        calls.append(prompt)
        return fake.reply(prompt) if callable(fake.reply) else fake.reply
    fake.reply = QUOTES
    monkeypatch.setattr(llm_processor, "_call_llm", fake)
    return calls, fake


def test_quotes_are_generated_once_then_cached(make_user, make_job, fake_llm):
    calls, _ = fake_llm
    alice = make_user()
    job = make_job(alice.user["id"])
    first = alice.get(f"/api/quotes/{job}").json()
    second = alice.get(f"/api/quotes/{job}").json()
    assert first["quotes"][0]["text"] == "Recursion needs a base case."
    assert second == {**first, "cached": True}
    assert len(calls) == 1


def test_quotes_regenerate_after_notes_edit_or_on_request(make_user, make_job, fake_llm):
    calls, _ = fake_llm
    alice = make_user()
    job = make_job(alice.user["id"])
    alice.get(f"/api/quotes/{job}")
    alice.put(f"/api/notes/{job}", json={"notes": "new notes", "base_version": 0})
    alice.get(f"/api/quotes/{job}")
    assert len(calls) == 2 and "new notes" in calls[-1]
    alice.get(f"/api/quotes/{job}?regenerate=true")
    assert len(calls) == 3


def test_failed_quote_call_is_not_cached(make_user, make_job, fake_llm):
    calls, fake = fake_llm
    alice = make_user()
    job = make_job(alice.user["id"])
    fake.reply = "sorry, not JSON"
    assert alice.get(f"/api/quotes/{job}").json()["quotes"] == []
    fake.reply = QUOTES
    assert alice.get(f"/api/quotes/{job}").json()["quotes"]  # retried, not stuck empty
    assert len(calls) == 2


def test_quote_cache_never_undoes_a_concurrent_notes_edit(make_user, make_job, fake_llm):
    _, fake = fake_llm
    alice = make_user()
    job = make_job(alice.user["id"])

    def edit_while_generating(prompt):
        # Runs in the executor thread mid-request, like a save from another tab.
        result = db.get_job(job)["result_json"]
        result.update(notes="edited meanwhile", notes_version=1)
        db.update_job_result(job, result)
        return QUOTES
    fake.reply = edit_while_generating
    alice.get(f"/api/quotes/{job}")
    assert alice.get(f"/api/history/{job}").json()["notes"] == "edited meanwhile"


def test_quotes_shape_is_cleaned(make_user, make_job, fake_llm):
    _, fake = fake_llm
    alice = make_user()
    job = make_job(alice.user["id"])
    fake.reply = json.dumps([{"text": "  kept  "}, {"text": ""}, "junk", {"time": "1:00"}])
    assert alice.get(f"/api/quotes/{job}").json()["quotes"] == [{"text": "kept", "time": ""}]


def test_delete_removes_every_trace(make_user, make_job, monkeypatch):
    cleaned = []

    async def record(job_id):
        cleaned.append(job_id)
    monkeypatch.setattr(rag_service, "cleanup_job", record)
    monkeypatch.setattr(global_search_service, "remove_from_global", record)

    alice = make_user()
    job = make_job(alice.user["id"])
    job_dir = settings.jobs_dir / job
    (job_dir / "slides").mkdir(parents=True)
    (job_dir / "upload.mp4").write_bytes(b"video")
    (job_dir / "slides" / "f1.jpg").write_bytes(b"img")
    srs_service._seed_sync(job, "t", [{"front": "Q", "back": "A"}], user_id=alice.user["id"])
    alice.post(f"/api/annotations/{job}", json={"seconds": 1, "text": "mine"})
    token = alice.post(f"/api/share/{job}").json()["token"]

    assert alice.delete(f"/api/db/jobs/{job}").status_code == 200

    assert not job_dir.exists()
    assert cleaned == [job, job]  # chat index + cross-video library
    assert srs_service.get_stats(user_id=alice.user["id"])["total"] == 0
    assert db.list_annotations(job) == []
    assert db.resolve_share_link(token) is None
    assert alice.get(f"/api/history/{job}").status_code == 404


def test_other_delete_route_does_the_same(make_user, make_job, monkeypatch):
    async def noop(job_id):
        return None
    monkeypatch.setattr(rag_service, "cleanup_job", noop)
    monkeypatch.setattr(global_search_service, "remove_from_global", noop)
    alice = make_user()
    job = make_job(alice.user["id"])
    (settings.jobs_dir / job).mkdir(parents=True)
    assert alice.delete(f"/api/jobs/{job}").status_code == 200
    assert not (settings.jobs_dir / job).exists()


def test_deleting_a_running_job_cancels_its_pipeline(monkeypatch):
    async def noop(job_id):
        return None
    monkeypatch.setattr(rag_service, "cleanup_job", noop)
    monkeypatch.setattr(global_search_service, "remove_from_global", noop)

    async def scenario():
        task = asyncio.ensure_future(asyncio.sleep(3600))
        main.jobs["runjob01"] = {"status": None, "result": None, "task": task}
        await main._delete_job_everywhere("runjob01")
        await asyncio.sleep(0)
        return task
    task = asyncio.run(scenario())
    assert task.cancelled() and "runjob01" not in main.jobs


@pytest.mark.parametrize("bad", ["..", ".", "a/b", "../../etc", "x" * 65, ""])
def test_unsafe_job_ids_never_reach_the_filesystem(bad):
    class Req:
        state = type("S", (), {"user": {"user_id": None, "local": True, "role": "admin"}})()
    with pytest.raises(HTTPException) as e:
        main.require_job(bad, Req())
    assert e.value.status_code == 404
    with pytest.raises(ValueError):
        asyncio.run(main._delete_job_everywhere(bad))


def test_dot_dot_over_http_in_single_user_mode(client, monkeypatch):
    monkeypatch.setenv("AUTH_DISABLED", "1")
    marker = settings.data_dir / "keep-me.txt"
    marker.write_text("x")
    r = client.delete("/api/db/jobs/%2E%2E")
    assert r.status_code == 404
    assert marker.exists() and settings.jobs_dir.exists()


def test_expired_jobs_are_found_for_full_cleanup(make_user, make_job):
    alice = make_user()
    job = make_job(alice.user["id"])
    with db.get_db() as conn:
        conn.execute("UPDATE jobs SET created_at = 0 WHERE id = ?", (job,))
    assert job in db.get_job_ids_older_than(days=30)


@pytest.mark.parametrize("raw,expected", [("", None), ("0", None), ("-5", None), ("abc", None), ("30", 30)])
def test_retention_is_off_unless_configured(monkeypatch, raw, expected):
    monkeypatch.setenv("RETENTION_DAYS", raw)
    assert settings.retention_days == expected
