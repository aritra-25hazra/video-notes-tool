"""Sessions end on the server when the user signs out."""
import base64
import hashlib
import hmac
import json
import sqlite3
import time

from fastapi.testclient import TestClient

import main
import security
from services import auth_service

PASSWORD = "correct-horse"


def sign_in(username, password=PASSWORD):
    c = TestClient(main.app)
    r = c.post("/api/auth/login", data={"username": username, "password": password})
    assert r.status_code == 200, r.text
    return c


def with_cookie(token):
    c = TestClient(main.app)
    c.cookies.set(security.COOKIE_NAME, token)
    return c


def sid_of(client):
    token = client.cookies.get(security.COOKIE_NAME).strip('"')  # quoted: base64 has "="
    return auth_service.verify_token(token)["sid"]


def signed(payload):
    data = json.dumps(payload).encode()
    sig = hmac.new(auth_service.JWT_SECRET.encode(), data, hashlib.sha256).hexdigest()
    return base64.urlsafe_b64encode(data).decode() + "." + sig


def sql(query, *params):
    conn = sqlite3.connect(str(auth_service.DB_PATH))
    try:
        rows = conn.execute(query, params).fetchall()
        conn.commit()
        return rows
    finally:
        conn.close()


def test_login_keeps_the_token_out_of_page_scripts(make_user):
    alice = make_user()
    c = TestClient(main.app)
    r = c.post("/api/auth/login", data={"username": alice.user["username"], "password": PASSWORD})
    assert "token" not in r.json() and r.json()["user"]["username"] == alice.user["username"]
    assert c.cookies.get(security.COOKIE_NAME)


def test_a_signed_out_token_stops_working(make_user):
    alice = make_user()
    token = alice.cookies.get(security.COOKIE_NAME)
    assert with_cookie(token).get("/api/auth/me").status_code == 200
    assert alice.post("/api/auth/logout").status_code == 200
    assert with_cookie(token).get("/api/auth/me").status_code == 401  # a copied cookie is dead too
    assert with_cookie(token).get("/api/history").status_code == 401


def test_signing_out_ends_only_that_session(make_user):
    alice = make_user()
    laptop = sign_in(alice.user["username"])
    alice.post("/api/auth/logout")
    assert laptop.get("/api/auth/me").status_code == 200


def test_sign_out_everywhere(make_user):
    alice, bob = make_user(), make_user()
    laptop = sign_in(alice.user["username"])
    key = alice.post("/api/auth/api-keys", data={"name": "ext"}).json()["key"]
    assert auth_service.count_sessions(alice.user["id"]) == 2
    r = laptop.post("/api/auth/logout-all")
    assert r.status_code == 200 and r.json()["ended"] == 2
    assert alice.get("/api/auth/me").status_code == 401
    assert laptop.get("/api/auth/me").status_code == 401
    assert bob.get("/api/auth/me").status_code == 200  # nobody else's
    api = TestClient(main.app)
    assert api.get("/api/auth/me", headers={"Authorization": f"Bearer {key}"}).status_code == 200
    assert any(e["action"] == "logout_all" for e in auth_service.get_audit_log(50))


def test_sign_out_everywhere_needs_a_session():
    assert TestClient(main.app).post("/api/auth/logout-all").status_code == 401


def test_tokens_without_a_session_are_refused(make_user):
    alice = make_user()
    legacy = signed({"user_id": alice.user["id"], "username": alice.user["username"], "role": "user",
                     "exp": time.time() + 3600})  # issued before sessions were stored
    assert with_cookie(legacy).get("/api/auth/me").status_code == 401


def test_a_session_belongs_to_one_account(make_user):
    alice, bob = make_user(), make_user()
    bob_sid = sid_of(bob)
    mixed = signed({"user_id": alice.user["id"], "username": "x", "role": "user", "sid": bob_sid,
                    "exp": time.time() + 3600})
    assert with_cookie(mixed).get("/api/auth/me").status_code == 401


def test_expired_sessions_are_refused_and_cleared(make_user):
    alice = make_user()
    sid = sid_of(alice)
    sql("UPDATE sessions SET expires_at = ? WHERE id = ?", time.time() - 1, sid)
    assert alice.get("/api/auth/me").status_code == 401
    make_user()  # signing anyone in sweeps expired rows
    assert sql("SELECT COUNT(*) FROM sessions WHERE id = ?", sid) == [(0,)]


def test_unsigned_tokens_cannot_end_sessions(make_user):
    alice = make_user()
    sid = sid_of(alice)
    forged = base64.urlsafe_b64encode(json.dumps({"sid": sid}).encode()).decode() + ".bad"
    assert auth_service.end_session(forged) is False
    with_cookie(forged).post("/api/auth/logout")
    assert alice.get("/api/auth/me").status_code == 200


def test_logout_without_a_session_is_fine():
    assert TestClient(main.app).post("/api/auth/logout").status_code == 200


def test_deleting_the_account_removes_its_sessions(make_user):
    alice = make_user()
    uid = alice.user["id"]
    sign_in(alice.user["username"])
    auth_service.delete_user(uid)
    assert auth_service.count_sessions(uid) == 0
    assert alice.get("/api/auth/me").status_code == 401


def test_a_session_without_its_account_is_refused(make_user):
    alice = make_user()
    sql("DELETE FROM users WHERE id = ?", alice.user["id"])  # gone some other way than delete_user
    assert alice.get("/api/auth/me").status_code == 401
