"""The processing queue: survives restarts, runs a few at a time, cancel and retry."""
import asyncio
import io
import json
import os
import time
import uuid

import pytest

import database as db
import main
from config import settings
from models import ProcessingStage
from services import video_service

QUEUED, RUNNING = ProcessingStage.QUEUED.value, ProcessingStage.TRANSCRIBING.value


@pytest.fixture(autouse=True)
def clean_queue(monkeypatch):
    monkeypatch.setattr(main.settings, "gemini_api_key", "test-key")
    before = set(main.jobs)
    yield
    for job_id in set(main.jobs) - before:
        main.jobs.pop(job_id, None)
    for row in db.queue_all():
        db.queue_remove(row["job_id"])


@pytest.fixture
def scheduled(monkeypatch):
    """Record jobs handed to the runner instead of starting them."""
    calls = []
    monkeypatch.setattr(main, "_schedule", lambda job_id: calls.append(job_id))
    return calls


def new_id():
    return uuid.uuid4().hex[:8]


def add(user_id=None, state="queued", url="https://youtu.be/x", upload=None, live=None, attempts=0,
        updated_at=None, error=None):
    job_id = new_id()
    d = settings.jobs_dir / job_id
    d.mkdir(parents=True)
    if upload:
        (d / upload).write_bytes(b"video")
    if live is not None:
        (d / "pretranscript.json").write_text(json.dumps(live))
    db.queue_add(job_id, user_id, "en", "standard", url or upload or "Live", url=url,
                 upload_name=upload, live_title="Lecture" if live is not None else None)
    with db.get_db() as conn:
        conn.execute("UPDATE job_queue SET state = ?, attempts = ?, updated_at = ?, error = ? WHERE job_id = ?",
                     (state, attempts, updated_at or time.time(), error, job_id))
    return job_id, d


# ─── Starting jobs ────────────────────────────────────────────────

def test_process_puts_an_upload_in_the_queue(make_user, scheduled):
    alice = make_user()
    r = alice.post("/api/process", data={"language": "en"},
                   files={"file": ("My Lecture 01.mp4", io.BytesIO(b"video"), "video/mp4")})
    assert r.status_code == 200
    job_id = r.json()["job_id"]
    row = db.queue_get(job_id)
    assert row["state"] == "queued" and row["upload_name"] == "source.mp4"
    assert row["label"] == "My Lecture 01.mp4" and row["user_id"] == alice.user["id"]
    assert scheduled == [job_id]
    assert alice.get(f"/api/status-poll/{job_id}").json()["stage"] == QUEUED


def test_playlist_entries_are_queued_and_checked(make_user, scheduled):
    alice = make_user()
    r = alice.post("/api/playlist/process", data={"urls": json.dumps(["https://youtu.be/a", "https://youtu.be/b"])})
    assert r.status_code == 200 and len(scheduled) == 2
    assert [db.queue_get(j)["url"] for j in scheduled] == ["https://youtu.be/a", "https://youtu.be/b"]
    assert alice.post("/api/playlist/process", data={"urls": json.dumps(["ok", 5])}).status_code == 400


def test_live_recordings_keep_their_transcript_for_the_queue(make_user, scheduled, monkeypatch):
    from services import live_service
    alice = make_user()
    session_id = "live" + new_id()
    main._live_owners[session_id] = alice.user["id"]

    async def finalize(sid, job_dir):
        return {"text": "hello class", "segments": [{"start": 0, "end": 1, "text": "hello class"}]}
    monkeypatch.setattr(live_service, "finalize_session", finalize)
    monkeypatch.setattr(live_service, "close_session", lambda sid: None)
    r = alice.post(f"/api/live/{session_id}/finalize", data={"title": "Monday lecture"})
    assert r.status_code == 200
    [job_id] = scheduled
    row = db.queue_get(job_id)
    assert row["live_title"] == "Monday lecture"
    assert main._job_source(row)["pretranscript"]["text"] == "hello class"


def test_runner_hands_the_source_to_the_pipeline(monkeypatch):
    job_id, d = add(upload="source.mkv", url=None)
    main._remember(job_id, None, "en", "standard", None, "x")
    seen = []

    async def pipeline(jid, url, upload_path, language, job_dir, note_style, **kw):
        seen.append((jid, url, upload_path, language.value, job_dir, db.queue_get(jid)["state"]))
    monkeypatch.setattr(main, "_process_pipeline", pipeline)
    asyncio.run(main._run_job(job_id))
    assert seen == [(job_id, None, d / "source.mkv", "en", d, "running")]


def test_a_missing_upload_fails_clearly(monkeypatch):
    job_id, d = add(upload="source.mp4", url=None)
    (d / "source.mp4").unlink()
    main._remember(job_id, None, "en", "standard", None, "x")
    asyncio.run(main._run_job(job_id))
    assert "Upload the video again" in main.jobs[job_id]["error"]
    assert db.queue_get(job_id)["state"] == "failed"


def test_only_a_few_run_at_once_in_order(monkeypatch):
    monkeypatch.setenv("MAX_CONCURRENT_JOBS", "2")
    running, peak, order = [0], [0], []

    async def pipeline(jid, *a, **kw):
        running[0] += 1
        peak[0] = max(peak[0], running[0])
        order.append(jid)
        await asyncio.sleep(0.02)
        running[0] -= 1
        db.queue_remove(jid)
    monkeypatch.setattr(main, "_process_pipeline", pipeline)

    async def go():
        ids = []
        for _ in range(5):
            job_id = new_id()
            ids.append(job_id)
            main._enqueue(job_id, None, "en", "standard", "v", url="https://youtu.be/x")
        await asyncio.gather(*(main.jobs[j]["task"] for j in ids))
        return ids
    ids = asyncio.run(go())
    assert peak[0] == 2 and order == ids
    assert all(db.queue_get(j) is None for j in ids)


def test_waiting_jobs_say_how_many_are_ahead(make_user, scheduled):
    alice = make_user()
    first = alice.post("/api/process", data={"url": "https://youtu.be/1"}).json()["job_id"]
    main.update_job(first, ProcessingStage.TRANSCRIBING)
    second = alice.post("/api/process", data={"url": "https://youtu.be/2"}).json()["job_id"]
    third = alice.post("/api/process", data={"url": "https://youtu.be/3"}).json()["job_id"]
    assert "1 video ahead" in alice.get(f"/api/status-poll/{second}").json()["message"]
    assert "2 videos ahead" in alice.get(f"/api/status-poll/{third}").json()["message"]


# ─── Failure, retry and cancel ───────────────────────────────────

def test_a_failed_upload_is_kept_for_retry(make_user, monkeypatch):
    alice = make_user()
    job_id, d = add(user_id=alice.user["id"], upload="source.mp4", url=None)
    main._remember(job_id, alice.user["id"], "en", "standard", None, "lecture.mp4")

    async def broken(upload_path, job_dir):
        (job_dir / "audio.wav").write_bytes(b"partial")
        (job_dir / "frames").mkdir()
        raise RuntimeError("ffmpeg could not read the file")
    monkeypatch.setattr(video_service, "extract_audio_from_file", broken)
    asyncio.run(main._run_job(job_id))
    assert sorted(p.name for p in d.iterdir()) == ["source.mp4"]
    row = db.queue_get(job_id)
    assert row["state"] == "failed" and row["error"] == "ffmpeg could not read the file"
    status = alice.get(f"/api/status-poll/{job_id}").json()
    assert status["stage"] == "failed" and status["can_retry"] is True


def test_a_failed_url_job_keeps_nothing(monkeypatch):
    job_id, d = add(url="https://youtu.be/x")
    (d / "audio.wav").write_bytes(b"partial")
    asyncio.run(main._on_job_failed(job_id, "no captions"))
    assert not d.exists() and db.queue_get(job_id)["state"] == "failed"
    assert main._can_retry(job_id)  # the URL is enough


def test_retry(make_user, scheduled):
    alice = make_user()
    job_id, d = add(user_id=alice.user["id"], state="failed", upload="source.mp4", url=None, error="boom")
    asyncio.run(main._resume_queue())  # shows the failure, as after a restart
    r = alice.post(f"/api/jobs/{job_id}/retry")
    assert r.status_code == 200 and scheduled == [job_id]
    assert db.queue_get(job_id)["state"] == "queued"
    assert main.jobs[job_id]["error"] is None and main.jobs[job_id]["status"]["stage"] == QUEUED
    assert alice.post(f"/api/jobs/{job_id}/retry").status_code == 409  # not failed any more


def test_retry_needs_the_upload(make_user, scheduled):
    alice = make_user()
    job_id, d = add(user_id=alice.user["id"], state="failed", upload="source.mp4", url=None)
    main._remember(job_id, alice.user["id"], "en", "standard", None, "x")
    (d / "source.mp4").unlink()
    r = alice.post(f"/api/jobs/{job_id}/retry")
    assert r.status_code == 409 and "Upload the video again" in r.json()["detail"] and scheduled == []


def test_cancel(make_user, make_job, scheduled):
    alice, bob = make_user(), make_user()
    job_id = alice.post("/api/process", data={"url": "https://youtu.be/x"}).json()["job_id"]
    assert bob.post(f"/api/jobs/{job_id}/cancel").status_code == 404
    assert alice.post(f"/api/jobs/{job_id}/cancel").json() == {"cancelled": True}
    assert db.queue_get(job_id) is None and job_id not in main.jobs
    assert not (settings.jobs_dir / job_id).exists()
    assert alice.get(f"/api/status-poll/{job_id}").status_code == 404
    done = make_job(alice.user["id"])
    assert alice.post(f"/api/jobs/{done}/cancel").status_code == 409


def test_cancelling_a_running_job_frees_its_slot(monkeypatch):
    monkeypatch.setenv("MAX_CONCURRENT_JOBS", "1")
    started = []

    async def pipeline(jid, *a, **kw):
        started.append(jid)
        if len(started) == 1:
            await asyncio.sleep(3600)  # "stuck"
        db.queue_remove(jid)
    monkeypatch.setattr(main, "_process_pipeline", pipeline)

    async def go():
        a, b = new_id(), new_id()
        for j in (a, b):
            main._enqueue(j, None, "en", "standard", "v", url="https://youtu.be/x")
        await asyncio.sleep(0.05)
        assert started == [a]
        await main._delete_job_everywhere(a)
        await asyncio.wait_for(main.jobs[b]["task"], 2)
        return a, b
    a, b = asyncio.run(go())
    assert started == [a, b] and db.queue_get(a) is None


# ─── Restarts ─────────────────────────────────────────────────────

def test_restart_puts_waiting_and_running_jobs_back(scheduled):
    waiting, _ = add(state="queued")
    running, _ = add(state="running", attempts=0)
    failed, _ = add(state="failed", error="no captions")
    asyncio.run(main._resume_queue())
    assert sorted(scheduled) == sorted([waiting, running])
    assert db.queue_get(running)["state"] == "queued" and db.queue_get(running)["attempts"] == 1
    assert db.queue_get(waiting)["attempts"] == 0
    assert "resumed after a server restart" in main.jobs[running]["status"]["message"]
    assert main.jobs[failed]["error"] == "no captions"
    assert main.jobs[failed]["status"]["stage"] == "failed"


def test_a_job_that_keeps_crashing_the_server_stops(scheduled):
    job_id, d = add(state="running", attempts=main.MAX_RESUMES - 1, upload="source.mp4", url=None)
    (d / "audio.wav").write_bytes(b"x")
    asyncio.run(main._resume_queue())
    assert scheduled == []
    row = db.queue_get(job_id)
    assert row["state"] == "failed" and "stopped 3 times" in row["error"]
    assert sorted(p.name for p in d.iterdir()) == ["source.mp4"]


def test_failures_expire_after_a_day():
    old, old_dir = add(state="failed", upload="source.mp4", url=None, updated_at=time.time() - main.FAILED_KEEP_S - 5)
    new, new_dir = add(state="failed", upload="source.mp4", url=None)
    assert asyncio.run(main._expire_failed_jobs()) == 1
    assert db.queue_get(old) is None and not old_dir.exists()
    assert db.queue_get(new) and new_dir.exists()


def test_the_sweep_leaves_queued_jobs_alone():
    job_id, d = add(state="failed", upload="source.mp4", url=None)
    old = time.time() - 2 * main.ORPHAN_MIN_AGE_S
    for p in (d / "source.mp4", d):
        os.utime(p, (old, old))
    main._sweep_orphan_job_dirs()
    assert (d / "source.mp4").exists()


# ─── Listing and erasing ─────────────────────────────────────────

def test_queue_lists_only_my_unfinished_videos(make_user, make_job, scheduled):
    alice, bob = make_user(), make_user()
    first = alice.post("/api/process", data={"url": "https://youtu.be/1"}).json()["job_id"]
    second = alice.post("/api/process", data={"url": "https://youtu.be/2"}).json()["job_id"]
    main.update_job(second, ProcessingStage.TRANSCRIBING)
    bob.post("/api/process", data={"url": "https://youtu.be/bob"})
    finished = alice.post("/api/process", data={"url": "https://youtu.be/3"}).json()["job_id"]
    main.update_job(finished, ProcessingStage.COMPLETED)
    data = alice.get("/api/queue").json()
    assert [j["job_id"] for j in data["jobs"]] == [first, second]
    assert data["jobs"][0]["label"] == "https://youtu.be/1" and data["jobs"][1]["stage"] == RUNNING
    assert data["max_concurrent"] == settings.max_concurrent_jobs


def test_erasing_my_data_clears_my_queue(make_user, scheduled):
    alice, bob = make_user(), make_user()
    mine, mine_dir = add(user_id=alice.user["id"], state="failed", upload="source.mp4", url=None)
    theirs, _ = add(user_id=bob.user["id"], state="failed")
    r = alice.post("/api/account/erase", json={"password": "correct-horse"})
    assert r.status_code == 200
    assert db.queue_get(mine) is None and not mine_dir.exists()
    assert db.queue_get(theirs) is not None
