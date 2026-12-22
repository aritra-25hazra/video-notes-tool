"""Test setup: an isolated data dir, auth ON, and a client per test.

DATA_DIR must be set before `config` is first imported, because the settings
object (and every DB path derived from it) is built at import time.
"""
import os
import tempfile
import uuid

os.environ["DATA_DIR"] = tempfile.mkdtemp(prefix="videonotes-test-")
os.environ.pop("AUTH_DISABLED", None)
os.environ["JWT_SECRET"] = "test-secret-not-for-production"

import pytest
from fastapi.testclient import TestClient

import database as db
import main


@pytest.fixture
def client():
    # Not used as a context manager: startup hooks (retention loop) stay off.
    return TestClient(main.app)


@pytest.fixture
def make_user():
    """Register a fresh user and return a client signed in as them."""
    def _make(username=None, password="correct-horse"):
        username = username or f"u{uuid.uuid4().hex[:10]}"
        c = TestClient(main.app)
        r = c.post("/api/auth/register", data={"username": username, "password": password})
        assert r.status_code == 200, r.text
        c.user = r.json()["user"]
        return c
    return _make


@pytest.fixture
def make_job():
    """Store a completed job owned by `user_id` and return its id."""
    def _make(user_id, title="Test video", actions=None, url="", **extra):
        job_id = uuid.uuid4().hex[:8]
        result = {"job_id": job_id, "title": title, "notes": "Some notes about recursion.",
                  "timestamps": [], "actions": actions or [], "language": "en", "url": url, **extra}
        db.save_job(job_id=job_id, title=title, url=url, language="en", duration="1:00",
                    word_count=4, result=result, analytics={}, content={},
                    transcript="Some notes about recursion.", user_id=user_id)
        return job_id
    return _make
