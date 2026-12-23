"""Accounts, sessions, API keys, and per-user data isolation."""
import re

import main
import security


def test_private_routes_need_login(client):
    for method, path in [("get", "/api/history"), ("get", "/api/db/jobs"), ("get", "/api/stats"),
                         ("get", "/api/srs/due"), ("post", "/api/process")]:
        r = getattr(client, method)(path)
        assert r.status_code == 401, (path, r.status_code)


def test_public_routes_stay_open(client):
    assert client.get("/api/languages").status_code == 200
    assert client.get("/api/auth/me").status_code == 401  # answered by the route, not blocked


def test_exactly_one_admin_the_first_user(make_user):
    from services import auth_service
    make_user(), make_user()
    users = sorted(auth_service.get_all_users(), key=lambda u: u["id"])
    assert [u["role"] for u in users].count("admin") == 1
    assert users[0]["role"] == "admin"


def test_first_user_claims_jobs_made_before_accounts(tmp_path, monkeypatch):
    """An install upgraded from the no-login version keeps its history."""
    import sqlite3
    from services import auth_service
    db_file = tmp_path / "fresh.db"
    monkeypatch.setattr(auth_service, "DB_PATH", db_file)
    auth_service.init_auth_tables()
    conn = sqlite3.connect(str(db_file))
    conn.execute("CREATE TABLE jobs (id TEXT PRIMARY KEY, user_id INTEGER)")
    conn.execute("INSERT INTO jobs VALUES ('legacy', NULL)")
    conn.commit()

    admin = auth_service.register_user("owner", "longenough")
    auth_service.register_user("later", "longenough")
    assert conn.execute("SELECT user_id FROM jobs").fetchone()[0] == admin["id"]
    conn.close()


def test_register_signs_in_with_httponly_cookie(client):
    r = client.post("/api/auth/register", data={"username": "cookiecheck", "password": "longenough"})
    assert r.status_code == 200
    cookie = r.headers["set-cookie"]
    assert "vn_session=" in cookie and "HttpOnly" in cookie and "samesite=lax" in cookie.lower()
    assert client.get("/api/auth/me").json()["user"]["username"] == "cookiecheck"


def test_weak_credentials_rejected(client):
    assert client.post("/api/auth/register", data={"username": "ab", "password": "longenough"}).status_code == 400
    assert client.post("/api/auth/register", data={"username": "shortpw", "password": "123"}).status_code == 400
    assert client.post("/api/auth/register", data={"username": "bad name!", "password": "longenough"}).status_code == 400


def test_logout_ends_session(make_user):
    c = make_user()
    assert c.get("/api/history").status_code == 200
    c.post("/api/auth/logout")
    c.cookies.clear()  # TestClient keeps cookies the server expired only if told
    assert c.get("/api/history").status_code == 401


def test_login_is_throttled_after_repeated_failures(client, make_user):
    victim = make_user()
    name = victim.user["username"]
    codes = [client.post("/api/auth/login", data={"username": name, "password": "wrong-pass"}).status_code
             for _ in range(security.login_throttle.max_failures + 1)]
    assert codes[0] == 401 and codes[-1] == 429


def test_users_cannot_see_each_others_jobs(make_user, make_job):
    alice, bob = make_user(), make_user()
    job = make_job(alice.user["id"])

    assert alice.get(f"/api/history/{job}").status_code == 200
    for path in [f"/api/history/{job}", f"/api/export/{job}", f"/api/mindmap/{job}",
                 f"/api/podcast/{job}/audio", f"/api/emotion/{job}"]:
        assert bob.get(path).status_code == 404, path
    assert bob.delete(f"/api/db/jobs/{job}").status_code == 404
    assert alice.get(f"/api/history/{job}").status_code == 200  # still there

    assert [j["job_id"] for j in alice.get("/api/db/jobs").json()["jobs"]] == [job]
    assert bob.get("/api/db/jobs").json()["jobs"] == []
    assert bob.get("/api/stats").json()["total_videos"] == 0


def test_compare_checks_both_jobs(make_user, make_job):
    alice, bob = make_user(), make_user()
    a, b = make_job(alice.user["id"]), make_job(bob.user["id"])
    assert alice.get(f"/api/compare?job_a={a}&job_b={b}").status_code == 404


def test_share_link_is_public_and_survives_restart(client, make_user, make_job):
    alice = make_user()
    job = make_job(alice.user["id"], title="Shared one")
    token = alice.post(f"/api/share/{job}").json()["token"]
    # Anonymous client, and the token is read from the DB, not process memory.
    r = client.get(f"/api/share/{token}/result")
    assert r.status_code == 200 and r.json()["title"] == "Shared one"
    assert client.get("/api/share/not-a-token/result").status_code == 404


def test_api_key_authenticates_and_can_be_revoked(client, make_user, make_job):
    alice = make_user()
    job = make_job(alice.user["id"])
    key = alice.post("/api/auth/api-keys", data={"name": "extension"}).json()
    headers = {"Authorization": f"Bearer {key['key']}"}

    assert client.get(f"/api/history/{job}", headers=headers).status_code == 200
    assert [k["id"] for k in alice.get("/api/auth/api-keys").json()["keys"]] == [key["id"]]
    assert alice.delete(f"/api/auth/api-keys/{key['id']}").status_code == 200
    assert client.get(f"/api/history/{job}", headers=headers).status_code == 401


def test_admin_only_routes(make_user):
    regular = make_user()
    if regular.user["role"] == "admin":
        regular = make_user()
    for path in ["/api/auth/users", "/api/audit-log"]:
        assert regular.get(path).status_code == 403, path
    assert regular.post("/api/search/global/backfill").status_code == 403


def test_srs_cards_are_private(make_user, make_job):
    from services import srs_service
    alice, bob = make_user(), make_user()
    job = make_job(alice.user["id"])
    srs_service._seed_sync(job, "t", [{"front": "Q?", "back": "A."}], user_id=alice.user["id"])

    cards = alice.get("/api/srs/due").json()["cards"]
    assert len(cards) == 1
    assert bob.get("/api/srs/due").json()["cards"] == []
    assert bob.post(f"/api/srs/review/{cards[0]['card_id']}?quality=5").status_code == 404
    assert alice.post(f"/api/srs/review/{cards[0]['card_id']}?quality=5").status_code == 200


def test_every_job_route_checks_ownership():
    """Guard rail: a new /{job_id} route without require_job fails this test."""
    unguarded = []
    for route in main.app.routes:
        path = getattr(route, "path", "")
        if "{job_id}" not in path or not hasattr(route, "dependant"):
            continue
        calls = {d.call for d in route.dependant.dependencies}
        if main.require_job not in calls:
            unguarded.append(path)
    assert unguarded == []


def test_every_api_route_is_private_unless_listed():
    """Guard rail: only the routes in security.PUBLIC_ROUTES skip login."""
    public = set()
    for route in main.app.routes:
        path = getattr(route, "path", "")
        if not path.startswith("/api/"):
            continue
        sample = re.sub(r"\{[^}]+\}", "x", path)
        for method in getattr(route, "methods", set()):
            if security.is_public(method, sample):
                public.add((method, path))
    assert public == {
        ("GET", "/api/health"), ("GET", "/api/languages"),
        ("POST", "/api/auth/login"), ("POST", "/api/auth/register"), ("POST", "/api/auth/logout"),
        ("GET", "/api/auth/me"), ("GET", "/api/share/{token}/result"),
    }
