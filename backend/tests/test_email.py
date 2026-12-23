"""Emailing notes: configuration, address checks, safe content, TLS, limits."""
import smtplib
import ssl

import pytest

from services import auth_service, mailer

NOTES = ("# Recursion\n\nNeeds a **base case**. <script>alert(1)</script>\n\n"
         "- [Docs](https://docs.python.org/3/)\n- [Click me](javascript:alert(1))\n")


class FakeSMTP:
    """Stands in for smtplib.SMTP and SMTP_SSL; records what was done."""
    made = []
    fail = None  # an exception to raise from send_message

    def __init__(self, host, port, timeout=None, context=None):
        self.host, self.port, self.timeout, self.context = host, port, timeout, context
        self.tls_context, self.login_args, self.sent = None, None, []
        FakeSMTP.made.append(self)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def starttls(self, context=None):
        self.tls_context = context

    def login(self, user, password):
        self.login_args = (user, password)

    def send_message(self, msg):
        if FakeSMTP.fail:
            raise FakeSMTP.fail
        self.sent.append(msg)


class FakeSSL(FakeSMTP):
    pass


@pytest.fixture
def smtp(monkeypatch):
    for key, value in {"SMTP_HOST": "smtp.example.com", "SMTP_PORT": "587",
                       "SMTP_USER": "notes@example.com", "SMTP_PASS": "app-password"}.items():
        monkeypatch.setenv(key, value)
    for key in ("SMTP_FROM", "EMAIL_DAILY_LIMIT"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(mailer, "limits", mailer.SendLimits())
    monkeypatch.setattr(mailer.smtplib, "SMTP", FakeSMTP)
    monkeypatch.setattr(mailer.smtplib, "SMTP_SSL", FakeSSL)
    FakeSMTP.made, FakeSMTP.fail = [], None
    yield FakeSMTP
    FakeSMTP.made, FakeSMTP.fail = [], None


def sent_messages():
    return [m for s in FakeSMTP.made for m in s.sent]


def send(client, job, to="friend@example.org"):
    return client.post(f"/api/export/email/{job}", data={"to_email": to})


def test_not_configured_is_a_clear_503(make_user, make_job, smtp, monkeypatch):
    monkeypatch.delenv("SMTP_HOST")
    alice = make_user()
    r = send(alice, make_job(alice.user["id"]))
    assert r.status_code == 503 and "SMTP_HOST" in r.json()["detail"]
    assert FakeSMTP.made == []


def test_placeholder_user_counts_as_not_configured(monkeypatch, smtp):
    monkeypatch.setenv("SMTP_USER", "your_email@gmail.com")
    assert mailer.smtp_settings() is None


@pytest.mark.parametrize("address", [
    "", "nope", "a@b", "a@b.", "@example.com", "a@-bad.com", "a..b@example.com", ".a@example.com",
    "a@example.com, b@example.com", "a@example.com b@example.com", "Ann <a@example.com>",
    "a@example.com\r\nBcc: victim@example.net", "a@example.com\nBcc: victim@example.net",
    "x" * 65 + "@example.com", "a@" + ".".join(["b" * 60] * 5) + ".com",  # 310 > 254
])
def test_bad_addresses_are_refused(make_user, make_job, smtp, address):
    alice = make_user()
    r = send(alice, make_job(alice.user["id"]), to=address)
    assert r.status_code in (400, 422), address  # 422: empty form field
    assert FakeSMTP.made == []


@pytest.mark.parametrize("address", [
    "a@example.com", "first.last+notes@mail.example.co.in", "o'neil@example.org", "x_1-2@sub-domain.example.io",
])
def test_good_addresses_pass(address):
    assert mailer.valid_address(address)


def test_sends_escaped_html_and_plain_text_naming_the_sender(make_user, make_job, smtp):
    alice = make_user()
    job = make_job(alice.user["id"], title="Evil\r\nBcc: victim@example.net", notes=NOTES)
    r = send(alice, job)
    assert r.status_code == 200 and r.json() == {"sent": True}
    [msg] = sent_messages()
    assert msg["To"] == "friend@example.org" and msg["Bcc"] is None
    assert msg["Subject"] == "Notes: Evil Bcc: victim@example.net"  # one line
    assert msg["From"] == "notes@example.com" and msg["Message-ID"]

    html = msg.get_body(("html",)).get_content()
    assert "<script>" not in html and "&lt;script&gt;" in html
    assert 'href="https://docs.python.org/3/"' in html
    assert "javascript:" not in html
    text = msg.get_body(("plain",)).get_content()
    assert "Needs a base case." in text and "Docs (https://docs.python.org/3/)" in text
    for body in (html, text):
        assert f"{alice.user['username']} sent you these notes" in body
        assert "ignore this email" in body


def test_tls_is_verified_and_login_used(make_user, make_job, smtp, monkeypatch):
    monkeypatch.setenv("SMTP_FROM", "VideoNotes <hello@example.com>")
    alice = make_user()
    assert send(alice, make_job(alice.user["id"])).status_code == 200
    [server] = FakeSMTP.made
    assert type(server) is FakeSMTP and (server.host, server.port) == ("smtp.example.com", 587)
    assert server.timeout == mailer.SMTP_TIMEOUT_S
    ctx = server.tls_context
    assert isinstance(ctx, ssl.SSLContext)
    assert ctx.verify_mode == ssl.CERT_REQUIRED and ctx.check_hostname
    assert server.login_args == ("notes@example.com", "app-password")
    assert sent_messages()[0]["From"] == "VideoNotes <hello@example.com>"


def test_port_465_uses_implicit_tls(make_user, make_job, smtp, monkeypatch):
    monkeypatch.setenv("SMTP_PORT", "465")
    alice = make_user()
    assert send(alice, make_job(alice.user["id"])).status_code == 200
    [server] = FakeSMTP.made
    assert type(server) is FakeSSL and server.tls_context is None  # no STARTTLS on top
    assert server.context.verify_mode == ssl.CERT_REQUIRED and server.context.check_hostname


def test_someone_elses_job_cannot_be_emailed(make_user, make_job, smtp):
    alice, bob = make_user(), make_user()
    assert send(bob, make_job(alice.user["id"])).status_code == 404
    assert FakeSMTP.made == []


def test_per_sender_hourly_limit(make_user, make_job, smtp):
    alice, bob = make_user(), make_user()
    job = make_job(alice.user["id"])
    for _ in range(mailer.PER_SENDER_HOUR):
        assert send(alice, job).status_code == 200
    r = send(alice, job)
    assert r.status_code == 429 and "an hour" in r.json()["detail"]
    assert send(bob, make_job(bob.user["id"])).status_code == 200  # others are unaffected
    assert len(sent_messages()) == mailer.PER_SENDER_HOUR + 1


def test_server_daily_limit(make_user, make_job, smtp, monkeypatch):
    monkeypatch.setenv("EMAIL_DAILY_LIMIT", "2")
    users = [make_user() for _ in range(3)]
    codes = [send(u, make_job(u.user["id"])).status_code for u in users]
    assert codes == [200, 200, 429]


def test_windows_slide(monkeypatch):
    now = [1_000_000.0]
    monkeypatch.setattr(mailer.time, "time", lambda: now[0])
    limits = mailer.SendLimits(per_hour=2, per_day=3)
    assert limits.take("a", 100) is None and limits.take("a", 100) is None
    assert "an hour" in limits.take("a", 100)
    now[0] += 3601
    assert limits.take("a", 100) is None
    now[0] += 3601
    assert "a day" in limits.take("a", 100)  # 3 in the last 24 hours
    now[0] += 86400
    assert limits.take("a", 100) is None


def test_daily_limit_setting():
    assert mailer.daily_limit() == mailer.DEFAULT_DAILY_LIMIT


@pytest.mark.parametrize("error, words", [
    (smtplib.SMTPAuthenticationError(535, b"bad"), "refused this server's login"),
    (smtplib.SMTPRecipientsRefused({"friend@example.org": (550, b"no")}), "would not accept that address"),
    (smtplib.SMTPServerDisconnected("gone"), "Could not send"),
    (TimeoutError("slow"), "Could not send"),
])
def test_send_failures_are_502_and_audited(make_user, make_job, smtp, error, words):
    alice = make_user()
    job = make_job(alice.user["id"])
    FakeSMTP.fail = error
    r = send(alice, job)
    assert r.status_code == 502 and words in r.json()["detail"]
    rows = [e for e in auth_service.get_audit_log(500)
            if e.get("action") == "email_export" and e.get("resource") == job]
    assert rows and rows[0]["details"] == "failed, to @example.org"


def test_audit_keeps_only_the_domain(make_user, make_job, smtp):
    alice = make_user()
    job = make_job(alice.user["id"])
    assert send(alice, job, to="Someone.Private@Example.ORG").status_code == 200
    rows = [e for e in auth_service.get_audit_log(500)
            if e.get("action") == "email_export" and e.get("resource") == job]
    assert rows[0]["details"] == "sent, to @example.org"
    assert "private" not in str(rows).lower()
