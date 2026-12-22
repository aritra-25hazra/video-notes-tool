"""Upload size limits, enforced before a body is read in full."""
import pytest

import main
from config import settings

MB = 1024 * 1024


@pytest.fixture
def pipeline(monkeypatch):
    """Stand-in for the processing pipeline: records what it was given."""
    calls = []

    async def fake(job_id, url, upload_path, language, job_dir, note_style="standard", **kw):
        calls.append({"job_id": job_id, "upload_path": upload_path, "job_dir": job_dir})

    monkeypatch.setattr(main, "_process_pipeline", fake)
    monkeypatch.setattr(main.settings, "gemini_api_key", "test-key")
    yield calls
    for c in calls:
        main.jobs.pop(c["job_id"], None)


def job_dirs():
    return set(settings.jobs_dir.iterdir()) if settings.jobs_dir.exists() else set()


def test_upload_is_saved_before_the_response(make_user, pipeline):
    alice = make_user()
    data = b"\x00\x00\x00\x18ftypmp42" + b"x" * 300_000
    r = alice.post("/api/process", data={"language": "en"},
                   files={"file": ("../../../etc/Lecture 1.MP4", data, "video/mp4")})
    assert r.status_code == 200, r.text
    saved = pipeline[0]["upload_path"]
    # Our name, inside the job dir, whatever the client called it
    assert saved == settings.jobs_dir / r.json()["job_id"] / "source.mp4"
    assert saved.read_bytes() == data


@pytest.mark.parametrize("name,saved", [
    ("Lecture.MOV", "source.mov"), ("talk.m4a", "source.m4a"), ("clip.mp4;.sh", "source"),
    ("page.html", "source"), ("noextension", "source"), ("..", "source"),
])
def test_only_media_extensions_are_kept(make_user, pipeline, name, saved):
    alice = make_user()
    r = alice.post("/api/process", files={"file": (name, b"y" * 2000, "video/mp4")})
    assert r.status_code == 200
    assert pipeline[0]["upload_path"].name == saved


def test_empty_upload_is_refused_and_cleaned_up(make_user, pipeline):
    alice = make_user()
    before = job_dirs()
    r = alice.post("/api/process", files={"file": ("empty.mp4", b"", "video/mp4")})
    assert r.status_code == 400 and "empty" in r.json()["detail"]
    assert job_dirs() == before and pipeline == []


def test_upload_over_the_limit_is_refused_before_reading(make_user, pipeline, monkeypatch):
    monkeypatch.setenv("MAX_UPLOAD_MB", "1")
    alice = make_user()
    before = job_dirs()
    r = alice.post("/api/process", files={"file": ("big.mp4", b"z" * (2 * MB + 10), "video/mp4")})
    assert r.status_code == 413
    assert "1 MB" in r.json()["detail"]
    assert job_dirs() == before and pipeline == []


def test_file_just_over_the_limit_is_caught_in_the_route(make_user, pipeline, monkeypatch):
    """The middleware allows 1 MB for form fields; the file itself is checked exactly."""
    monkeypatch.setenv("MAX_UPLOAD_MB", "1")
    alice = make_user()
    before = job_dirs()
    r = alice.post("/api/process", files={"file": ("big.mp4", b"z" * (MB + 5000), "video/mp4")})
    assert r.status_code == 413
    assert job_dirs() == before and pipeline == []


def test_chunked_upload_without_length_is_counted(make_user, monkeypatch):
    monkeypatch.setenv("MAX_UPLOAD_MB", "1")
    alice = make_user()

    def body():  # a valid multipart body, sent with no Content-Length
        yield (b'--xyz\r\nContent-Disposition: form-data; name="file"; filename="big.mp4"\r\n'
               b"Content-Type: video/mp4\r\n\r\n")
        for _ in range(4):
            yield b"w" * MB
        yield b"\r\n--xyz--\r\n"

    r = alice.post("/api/process", content=body(),
                   headers={"Content-Type": "multipart/form-data; boundary=xyz"})
    assert r.status_code == 413


def test_other_routes_take_small_bodies_only(client, make_user, make_job):
    alice = make_user()
    job = make_job(alice.user["id"])
    huge = "n" * (3 * MB)
    assert alice.put(f"/api/notes/{job}", json={"notes": huge}).status_code == 413
    # Even public form routes: a file part can't be smuggled into sign-up.
    r = client.post("/api/auth/register", data={"username": "zz_big", "password": "long-enough-pw"},
                    files={"x": ("a.bin", b"a" * (3 * MB), "application/octet-stream")})
    assert r.status_code == 413
    # Normal-sized requests are untouched
    assert alice.put(f"/api/notes/{job}", json={"notes": "short"}).status_code == 200


def test_voice_clips_have_their_own_limit(make_user):
    alice = make_user()
    r = alice.post("/api/transcribe-audio", files={"file": ("v.webm", b"v" * (27 * MB), "audio/webm")})
    assert r.status_code == 413 and "25 MB" in r.json()["detail"]


def test_limits_endpoint(make_user, monkeypatch):
    alice = make_user()
    assert alice.get("/api/limits").json() == {"max_upload_mb": 500}
    monkeypatch.setenv("MAX_UPLOAD_MB", "1200")
    assert alice.get("/api/limits").json() == {"max_upload_mb": 1200}
    monkeypatch.setenv("MAX_UPLOAD_MB", "lots")
    assert alice.get("/api/limits").json() == {"max_upload_mb": 500}


def test_chunked_json_is_counted_too(make_user, make_job):
    """No Content-Length and no route-level check: only the byte count stops it."""
    alice = make_user()
    job = make_job(alice.user["id"])

    def body():
        yield b'{"notes": "'
        for _ in range(3):
            yield b"n" * MB
        yield b'"}'

    r = alice.put(f"/api/notes/{job}", content=body(), headers={"Content-Type": "application/json"})
    assert r.status_code == 413
    assert r.json()["detail"] == "Request too large."
