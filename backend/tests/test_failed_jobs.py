"""A failed or interrupted job leaves no files behind."""
import asyncio
import os
import time
import uuid

import pytest

import database as db
import main
from config import settings
from models import Language, ProcessingStage
from services import global_search_service, live_service, rag_service, video_service

OLD = time.time() - 2 * main.ORPHAN_MIN_AGE_S


@pytest.fixture
def cleanups(monkeypatch):
    calls = []

    def recorder(name):
        async def fake(job_id):
            calls.append((name, job_id))
        return fake
    monkeypatch.setattr(rag_service, "cleanup_job", recorder("rag"))
    monkeypatch.setattr(global_search_service, "remove_from_global", recorder("global"))
    return calls


def job_dir_with(files, age=None):
    job_id = uuid.uuid4().hex[:8]
    d = settings.jobs_dir / job_id
    d.mkdir(parents=True)
    for name, data in files.items():
        (d / name).write_bytes(data)
    if age is not None:
        for p in list(d.iterdir()) + [d]:
            os.utime(p, (age, age))
    return job_id, d


def test_pipeline_failure_removes_the_upload_and_keeps_the_error(cleanups, monkeypatch):
    job_id, d = job_dir_with({"source.mp4": b"video bytes"})

    async def broken(upload_path, job_dir):
        (job_dir / "audio.wav").write_bytes(b"half an audio file")
        raise RuntimeError("ffmpeg could not read the file")
    monkeypatch.setattr(video_service, "extract_audio_from_file", broken)
    main.jobs[job_id] = {"status": None, "result": None, "error": None, "user_id": None}
    try:
        asyncio.run(main._process_pipeline(job_id, None, d / "source.mp4", Language.ENGLISH, d))
        assert not d.exists()
        assert ("rag", job_id) in cleanups and ("global", job_id) in cleanups
        assert main.jobs[job_id]["error"] == "ffmpeg could not read the file"
        assert main.jobs[job_id]["status"]["stage"] == ProcessingStage.FAILED.value
    finally:
        main.jobs.pop(job_id, None)


def test_a_saved_job_is_not_discarded(make_user, make_job, cleanups):
    alice = make_user()
    job_id = make_job(alice.user["id"])
    d = settings.jobs_dir / job_id
    d.mkdir(parents=True)
    (d / "source.mp4").write_bytes(b"video")
    asyncio.run(main._on_job_failed(job_id, "boom"))
    assert (d / "source.mp4").exists() and db.get_job(job_id)
    assert cleanups == []


def test_discard_never_raises(monkeypatch):
    def broken(job_id):
        raise RuntimeError("database is locked")
    monkeypatch.setattr(db, "get_job_owner", broken)
    asyncio.run(main._on_job_failed("abc123", "boom"))  # logged, not raised


def test_sweep_removes_only_old_orphans(make_user, make_job, tmp_path):
    alice = make_user()
    old_a, dir_a = job_dir_with({"audio.wav": b"x" * 1000, "source.mp4": b"y" * 24}, age=OLD)
    old_b, dir_b = job_dir_with({}, age=OLD)
    _, recent = job_dir_with({"audio.wav": b"z"})  # may still be in use
    saved = make_job(alice.user["id"])
    saved_dir = settings.jobs_dir / saved
    saved_dir.mkdir()
    os.utime(saved_dir, (OLD, OLD))
    in_memory, memory_dir = job_dir_with({}, age=OLD)
    main.jobs[in_memory] = {"status": None}
    odd = settings.jobs_dir / "not a job id"
    odd.mkdir()
    os.utime(odd, (OLD, OLD))
    stray_file = settings.jobs_dir / uuid.uuid4().hex[:8]
    stray_file.write_bytes(b"file, not a folder")
    os.utime(stray_file, (OLD, OLD))
    outside = tmp_path / "keep"
    outside.mkdir()
    (outside / "precious.txt").write_text("mine")
    link = settings.jobs_dir / uuid.uuid4().hex[:8]
    link.symlink_to(outside, target_is_directory=True)
    try:
        removed, freed = main._sweep_orphan_job_dirs()
        assert not dir_a.exists() and not dir_b.exists()
        assert (removed, freed) == (2, 1024)
        for kept in (recent, saved_dir, memory_dir, odd, stray_file):
            assert kept.exists(), kept
        assert (outside / "precious.txt").exists() and link.is_symlink()
    finally:
        main.jobs.pop(in_memory, None)
        link.unlink()
        odd.rmdir()
        stray_file.unlink()


def test_sweep_runs_at_startup(monkeypatch):
    ran = []
    monkeypatch.setattr(main, "_sweep_orphan_job_dirs", lambda: ran.append(True))
    monkeypatch.delenv("RETENTION_DAYS", raising=False)  # no retention loop

    async def start():
        await main.startup_event()
        await asyncio.sleep(0.05)  # the sweep runs in a worker thread
    asyncio.run(start())
    assert ran == [True]


@pytest.fixture
def live_session(make_user):
    alice = make_user()
    session_id = "live" + uuid.uuid4().hex[:8]
    main._live_owners[session_id] = alice.user["id"]
    yield alice, session_id
    main._live_owners.pop(session_id, None)


def job_dirs():
    return {p.name for p in settings.jobs_dir.iterdir()}


@pytest.mark.parametrize("outcome, status", [("raise", 500), ("empty", 400)])
def test_live_finalize_failure_leaves_no_folder(live_session, monkeypatch, outcome, status):
    alice, session_id = live_session

    async def finalize(sid, job_dir):
        (job_dir / "audio.wav").write_bytes(b"partial")
        if outcome == "raise":
            raise RuntimeError("recorder crashed")
        return {"text": "   ", "segments": []}
    monkeypatch.setattr(live_service, "finalize_session", finalize)
    before = job_dirs()
    r = alice.post(f"/api/live/{session_id}/finalize", data={"language": "en"})
    assert r.status_code == status
    assert job_dirs() == before
