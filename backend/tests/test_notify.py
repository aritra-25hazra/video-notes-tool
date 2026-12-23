"""'Email me when it's ready': subscribe, one email when done or failed."""
import asyncio
import uuid

import pytest

import database as db
import main
from models import ProcessingStage
from services import auth_service, mailer
from tests.test_email import FakeSMTP, smtp  # noqa: F401  (fixture)

DONE = ProcessingStage.COMPLETED


@pytest.fixture(autouse=True)
def clean(monkeypatch):
    monkeypatch.setattr(main.settings, "gemini_api_key", "test-key")
    monkeypatch.delenv("APP_URL", raising=False)
    monkeypatch.setattr(main, "_schedule", lambda job_id: None)
    before = set(main.jobs)
    yield
    for job_id in set(main.jobs) - before:
        main.jobs.pop(job_id, None)
    for row in db.queue_all():
        db.queue_remove(row["job_id"])


def start(client, url="https://youtu.be/abc"):
    return client.post("/api/process", data={"url": url}).json()["job_id"]


def sent():
    return [m for s in FakeSMTP.made for m in s.sent]


def finish(job_id, monkeypatch, fail=None, title="Graph algorithms"):
    async def pipeline(jid, *a, **kw):
        if fail:
            await main._on_job_failed(jid, fail)
            return
        main.jobs[jid]["result"] = {"title": title}
        db.queue_remove(jid)
        main.update_job(jid, DONE)
    monkeypatch.setattr(main, "_process_pipeline", pipeline)
    asyncio.run(main._run_job(job_id))


def test_subscribe_and_unsubscribe(make_user, smtp):
    alice = make_user()
    job = start(alice)
    r = alice.post(f"/api/jobs/{job}/notify", data={"email": "me@example.org"})
    assert r.status_code == 200 and r.json() == {"email_when_done": True}
    assert alice.get(f"/api/status-poll/{job}").json()["email_when_done"] is True
    assert db.queue_get(job)["notify_email"] == "me@example.org"
    assert alice.delete(f"/api/jobs/{job}/notify").json() == {"email_when_done": False}
    assert db.queue_get(job)["notify_email"] is None
    assert alice.get(f"/api/status-poll/{job}").json()["email_when_done"] is False


def test_subscribe_is_checked(make_user, make_job, smtp, monkeypatch):
    alice, bob = make_user(), make_user()
    job = start(alice)
    assert alice.post(f"/api/jobs/{job}/notify", data={"email": "a@b.com\nBcc: x@y.com"}).status_code == 400
    assert bob.post(f"/api/jobs/{job}/notify", data={"email": "bob@example.org"}).status_code == 404
    done = make_job(alice.user["id"])
    assert alice.post(f"/api/jobs/{done}/notify", data={"email": "me@example.org"}).status_code == 409
    monkeypatch.delenv("SMTP_HOST")
    assert alice.post(f"/api/jobs/{job}/notify", data={"email": "me@example.org"}).status_code == 503


def test_limits_say_whether_email_works(make_user, smtp, monkeypatch):
    alice = make_user()
    assert alice.get("/api/limits").json()["email"] is True
    monkeypatch.delenv("SMTP_HOST")
    assert alice.get("/api/limits").json()["email"] is False


def test_one_email_when_ready_without_a_host_based_link(make_user, smtp, monkeypatch):
    alice = make_user()
    job = start(alice)
    alice.post(f"/api/jobs/{job}/notify", data={"email": "me@example.org"},
               headers={"Host": "evil.example"})
    finish(job, monkeypatch, title="Graph <b>algorithms</b>\nBcc: x@y.com")
    [msg] = sent()
    assert msg["To"] == "me@example.org" and msg["Bcc"] is None
    assert msg["Subject"] == "Your notes are ready: Graph <b>algorithms</b> Bcc: x@y.com"
    html = msg.get_body(("html",)).get_content()
    text = msg.get_body(("plain",)).get_content()
    assert "&lt;b&gt;algorithms&lt;/b&gt;" in html and "<b>" not in html
    assert "evil.example" not in html + text and "href" not in html
    assert "Open VideoNotes AI to read them." in text
    asyncio.run(main._notify_finished(job))  # only once
    assert len(sent()) == 1
    log = [e for e in auth_service.get_audit_log(50) if e["action"] == "email_notify" and e["resource"] == job]
    assert log and log[0]["details"] == "sent, to @example.org"


def test_link_comes_from_app_url(make_user, smtp, monkeypatch):
    monkeypatch.setenv("APP_URL", "https://notes.example.com/")
    alice = make_user()
    job = start(alice)
    alice.post(f"/api/jobs/{job}/notify", data={"email": "me@example.org"})
    finish(job, monkeypatch)
    [msg] = sent()
    assert f'href="https://notes.example.com/app?job={job}"' in msg.get_body(("html",)).get_content()
    assert f"https://notes.example.com/app?job={job}" in msg.get_body(("plain",)).get_content()


def test_failure_email_explains_and_offers_retry(make_user, smtp, monkeypatch):
    alice = make_user()
    job = start(alice, url="https://youtu.be/nocaptions")
    alice.post(f"/api/jobs/{job}/notify", data={"email": "me@example.org"})
    finish(job, monkeypatch, fail="This video has no captions.")
    [msg] = sent()
    assert msg["Subject"] == "Processing failed: https://youtu.be/nocaptions"
    text = msg.get_body(("plain",)).get_content()
    assert "This video has no captions." in text and "try again from the History page" in text


def test_no_subscription_no_email(make_user, smtp, monkeypatch):
    alice = make_user()
    finish(start(alice), monkeypatch)
    assert sent() == []


def test_the_sending_limit_applies(make_user, smtp, monkeypatch):
    alice = make_user()
    for _ in range(mailer.PER_SENDER_HOUR):
        assert mailer.limits.take(str(alice.user["id"]), 100) is None
    job = start(alice)
    alice.post(f"/api/jobs/{job}/notify", data={"email": "me@example.org"})
    finish(job, monkeypatch)
    assert sent() == []


def test_subscription_survives_a_restart(make_user, smtp):
    job_id = uuid.uuid4().hex[:8]
    db.queue_add(job_id, None, "en", "standard", "v", url="https://youtu.be/x")
    db.queue_set_notify(job_id, "me@example.org")
    asyncio.run(main._resume_queue())
    assert main.jobs[job_id]["notify_email"] == "me@example.org"


def test_a_cancelled_video_sends_nothing(make_user, smtp, monkeypatch):
    alice = make_user()
    job = start(alice)
    alice.post(f"/api/jobs/{job}/notify", data={"email": "me@example.org"})
    assert alice.post(f"/api/jobs/{job}/cancel").status_code == 200
    asyncio.run(main._notify_finished(job))
    assert sent() == []


def test_a_failed_job_forgets_the_address(make_user, smtp, monkeypatch):
    alice = make_user()
    job = start(alice)
    alice.post(f"/api/jobs/{job}/notify", data={"email": "me@example.org"})
    finish(job, monkeypatch, fail="boom")
    assert db.queue_get(job)["notify_email"] is None  # kept row, no address


def test_no_subscribing_once_finished_in_memory(make_user, smtp):
    alice = make_user()
    for stage in (ProcessingStage.COMPLETED, ProcessingStage.FAILED):
        job = start(alice)
        main.update_job(job, stage)
        assert alice.post(f"/api/jobs/{job}/notify", data={"email": "me@example.org"}).status_code == 409


@pytest.mark.parametrize("value", ["javascript:alert(1)", "notes.example.com", "https://a b.com"])
def test_odd_app_urls_give_no_link(monkeypatch, value):
    monkeypatch.setenv("APP_URL", value)
    assert main.settings.app_url is None
