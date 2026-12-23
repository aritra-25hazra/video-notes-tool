"""Delete all my data, and optionally the account."""
import pytest
from fastapi.testclient import TestClient

import database as db
import main
import security
from config import settings
from services import auth_service, srs_service

PASSWORD = "correct-horse"  # make_user's default


def fill(client, make_job):
    """Two videos with a bit of everything, owned by client's user."""
    uid = client.user["id"]
    jobs = [make_job(uid, title="Recursion", actions=[{"task": "Practice", "priority": "high"}]),
            make_job(uid, title="Sorting")]
    for job in jobs:
        (settings.jobs_dir / job).mkdir(parents=True, exist_ok=True)
        (settings.jobs_dir / job / "source.mp4").write_bytes(b"video")
    assert client.get(f"/api/tasks/{jobs[0]}").status_code == 200  # seeds 1 task
    assert client.post(f"/api/annotations/{jobs[0]}", json={"seconds": 3, "text": "mine"}).status_code == 200
    assert client.post(f"/api/share/{jobs[1]}").status_code == 200
    srs_service._seed_sync(jobs[0], "Recursion", [{"front": "Q?", "back": "A."}], user_id=uid)
    db.save_integration(uid, "notion", "sealed", {"parent": {"type": "page"}})
    return jobs


def rows(sql, *params):
    with db.get_db() as conn:
        return conn.execute(sql, params).fetchone()[0]


def test_summary_lists_what_is_stored(make_user, make_job):
    alice, bob = make_user(), make_user()
    fill(alice, make_job)
    make_job(bob.user["id"])
    data = alice.get("/api/account/data").json()
    assert data["counts"] == {"videos": 2, "tasks": 1, "pinned_notes": 1, "share_links": 1,
                              "exams": 0, "processing": 0, "study_cards": 1}
    assert data["notion_connected"] is True and data["single_user"] is False
    assert data["account"]["username"] == alice.user["username"]
    assert bob.get("/api/account/data").json()["counts"]["videos"] == 1


def test_wrong_password_deletes_nothing(make_user, make_job):
    alice = make_user()
    jobs = fill(alice, make_job)
    r = alice.post("/api/account/erase", json={"password": "nope"})
    assert r.status_code == 403  # not 401: that would bounce the page to sign-in
    r = alice.post("/api/account/erase", json={})
    assert r.status_code == 403
    assert alice.get("/api/account/data").json()["counts"]["videos"] == 2
    assert (settings.jobs_dir / jobs[0]).exists()


def test_wrong_passwords_are_throttled(make_user):
    alice = make_user()
    for _ in range(security.login_throttle.max_failures):
        alice.post("/api/account/erase", json={"password": "nope"})
    r = alice.post("/api/account/erase", json={"password": PASSWORD})
    assert r.status_code == 429


def test_erase_removes_every_trace_but_keeps_the_account(make_user, make_job):
    alice, bob = make_user(), make_user()
    jobs = fill(alice, make_job)
    bob_job = make_job(bob.user["id"])
    uid = alice.user["id"]

    r = alice.post("/api/account/erase", json={"password": PASSWORD})
    assert r.status_code == 200, r.text
    assert r.json() == {"deleted": {"videos": 2, "study_cards": 1, "failed": 0}, "account_deleted": False}

    assert alice.get("/api/db/jobs").json()["jobs"] == []
    for job in jobs:
        assert not (settings.jobs_dir / job).exists()
        for table in ("jobs", "tasks", "annotations", "share_links", "tags", "exam_attempts"):
            col = "id" if table == "jobs" else "job_id"
            assert rows(f"SELECT COUNT(*) FROM {table} WHERE {col} = ?", job) == 0, table
    assert srs_service.count_user_cards(uid) == 0
    assert db.get_integration(uid, "notion") is None
    # Still signed in, still usable
    assert alice.get("/api/auth/me").status_code == 200
    assert alice.get("/api/account/data").json()["counts"]["videos"] == 0
    # Bob is untouched
    assert bob.get(f"/api/history/{bob_job}").status_code == 200


def test_delete_account_signs_out_everywhere(client, make_user, make_job):
    alice, bob = make_user(), make_user()
    if alice.user["role"] == "admin":  # the session's first user; keep it simple
        alice = make_user()
    fill(alice, make_job)
    bob_job = make_job(bob.user["id"])
    session = alice.cookies.get(security.COOKIE_NAME)
    key = alice.post("/api/auth/api-keys", data={"name": "ext"}).json()["key"]

    r = alice.post("/api/account/erase", json={"password": PASSWORD, "delete_account": True})
    assert r.status_code == 200 and r.json()["account_deleted"] is True
    assert security.COOKIE_NAME not in r.cookies or not r.cookies.get(security.COOKIE_NAME)

    # The old session and API key no longer work, even though the token is still signed
    stale = TestClient(main.app)
    stale.cookies.set(security.COOKIE_NAME, session)
    assert stale.get("/api/auth/me").status_code == 401
    assert stale.get("/api/db/jobs").status_code == 401
    assert client.get("/api/db/jobs", headers={"Authorization": f"Bearer {key}"}).status_code == 401
    assert client.post("/api/auth/login", data={"username": alice.user["username"],
                                                "password": PASSWORD}).status_code == 401
    assert auth_service.get_user(alice.user["id"]) is None
    assert rows("SELECT COUNT(*) FROM api_keys WHERE user_id = ?", alice.user["id"]) == 0
    # The name is free again, and Bob still has his video
    assert client.post("/api/auth/register", data={"username": alice.user["username"],
                                                   "password": PASSWORD}).status_code == 200
    assert bob.get(f"/api/history/{bob_job}").status_code == 200


@pytest.fixture
def sole_admin(make_user):
    """A user who is, for this test, the only admin while others exist."""
    others = [u["id"] for u in auth_service.get_all_users() if u["role"] == "admin"]
    admin = make_user()
    make_user()
    conn = auth_service._get_conn()
    conn.execute("UPDATE users SET role = 'user' WHERE role = 'admin'")
    conn.execute("UPDATE users SET role = 'admin' WHERE id = ?", (admin.user["id"],))
    conn.commit()
    yield admin
    conn.execute("UPDATE users SET role = 'user' WHERE id = ?", (admin.user["id"],))
    conn.executemany("UPDATE users SET role = 'admin' WHERE id = ?", [(i,) for i in others])
    conn.commit()
    conn.close()


def test_the_only_admin_keeps_the_account(sole_admin, make_job):
    make_job(sole_admin.user["id"])
    data = sole_admin.get("/api/account/data").json()["account"]
    assert data["can_delete"] is False and "only admin" in data["reason"]
    r = sole_admin.post("/api/account/erase", json={"password": PASSWORD, "delete_account": True})
    assert r.status_code == 400 and "only admin" in r.json()["detail"]
    assert sole_admin.get("/api/account/data").json()["counts"]["videos"] == 1  # nothing deleted
    r = sole_admin.post("/api/account/erase", json={"password": PASSWORD})
    assert r.status_code == 200 and r.json()["deleted"]["videos"] == 1


def test_unsaved_jobs_and_live_recordings_go_too(make_user, monkeypatch):
    from services import live_service
    alice, bob = make_user(), make_user()
    job_dir = settings.jobs_dir / "procjob1"
    job_dir.mkdir(parents=True, exist_ok=True)
    main.jobs["procjob1"] = {"status": None, "result": None, "error": None, "user_id": alice.user["id"]}
    main.jobs["procjob2"] = {"status": None, "result": None, "error": None, "user_id": bob.user["id"]}
    main._live_owners.update({"live-a": alice.user["id"], "live-b": bob.user["id"]})
    closed = []
    monkeypatch.setattr(live_service, "close_session", closed.append)
    try:
        assert alice.get("/api/account/data").json()["counts"]["processing"] == 1
        assert alice.post("/api/account/erase", json={"password": PASSWORD}).status_code == 200
        assert "procjob1" not in main.jobs and not job_dir.exists()
        assert "procjob2" in main.jobs
        assert closed == ["live-a"] and "live-b" in main._live_owners
    finally:
        main.jobs.pop("procjob2", None)
        main._live_owners.pop("live-b", None)


def test_a_failed_video_keeps_the_account(make_user, make_job, monkeypatch):
    alice = make_user()
    if alice.user["role"] == "admin":
        alice = make_user()
    make_job(alice.user["id"])

    async def broken(job_id):
        raise RuntimeError("disk on fire")

    monkeypatch.setattr(main, "_delete_job_everywhere", broken)
    r = alice.post("/api/account/erase", json={"password": PASSWORD, "delete_account": True})
    assert r.status_code == 500 and "account was kept" in r.json()["detail"]
    assert auth_service.get_user(alice.user["id"]) is not None


def test_single_user_mode_confirms_by_typing(client, make_job, monkeypatch):
    monkeypatch.setenv("AUTH_DISABLED", "1")
    job = make_job(None)
    data = client.get("/api/account/data").json()
    assert data["single_user"] is True and data["account"] is None
    assert client.post("/api/account/erase", json={}).status_code == 400
    assert client.post("/api/account/erase", json={"confirm": "DELETE", "delete_account": True}).status_code == 400
    r = client.post("/api/account/erase", json={"confirm": "DELETE"})
    assert r.status_code == 200
    assert db.get_job(job) is None
