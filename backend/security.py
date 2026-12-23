"""Request authentication: who is calling, and may they call this route.

Default-deny: every /api/* path needs a signed-in user unless it is listed in
PUBLIC_ROUTES, so a newly added endpoint is private until someone decides
otherwise. Per-job ownership is checked separately (main.require_job), because
it needs the in-memory job store.

A caller proves who they are with any one of:
  * the ``vn_session`` cookie set by /api/auth/login (the web app; also covers
    <audio>/<video>/<img> tags and WebSockets, which cannot send headers),
  * ``Authorization: Bearer <session token or vnai_ API key>`` (extension, scripts),
  * ``X-API-Key: vnai_...``.
"""
import re
import threading
import time
from typing import Optional

from fastapi import HTTPException, Request
from starlette.requests import HTTPConnection

from config import settings
from services import auth_service

COOKIE_NAME = "vn_session"

# Stand-in user when AUTH_DISABLED=1. user_id None means "no owner filter"
# everywhere in the data layer, which reproduces the old single-user behaviour.
LOCAL_USER = {"user_id": None, "username": "local", "role": "admin", "local": True}

# (method or "*", path regex) pairs reachable without signing in.
PUBLIC_ROUTES = [
    ("*", re.compile(r"^/api/health$")),
    ("*", re.compile(r"^/api/languages$")),
    ("POST", re.compile(r"^/api/auth/(login|register|logout)$")),
    ("GET", re.compile(r"^/api/auth/me$")),  # answers 401 itself; the UI uses it to decide
    ("GET", re.compile(r"^/api/share/[^/]+/result$")),  # read-only share links
]


def is_public(method: str, path: str) -> bool:
    if not path.startswith("/api/"):
        return True  # static frontend pages and assets
    for m, pattern in PUBLIC_ROUTES:
        if (m == "*" or m == method) and pattern.match(path):
            return True
    return False


def _credential(conn: HTTPConnection) -> Optional[str]:
    auth = conn.headers.get("authorization", "")
    if auth.lower().startswith("bearer "):
        return auth[7:].strip() or None
    return conn.headers.get("x-api-key") or conn.cookies.get(COOKIE_NAME)


def resolve_user(conn: HTTPConnection) -> Optional[dict]:
    """The calling user, or None. Works for HTTP requests and WebSockets."""
    if settings.auth_disabled:
        return LOCAL_USER
    token = _credential(conn)
    if not token:
        return None
    if token.startswith(auth_service.API_KEY_PREFIX):
        return auth_service.verify_api_key(token)  # joins users: deleted accounts fail
    payload = auth_service.verify_token(token)
    if payload is None or not auth_service.session_active(payload):  # signed out, or account gone
        return None
    return payload


def current_user(request: Request) -> dict:
    """FastAPI dependency: the signed-in user (the middleware already ran)."""
    user = getattr(request.state, "user", None)
    if user is None:
        raise HTTPException(401, "Login required")
    return user


def require_admin(request: Request) -> dict:
    user = current_user(request)
    if user.get("role") != "admin":
        raise HTTPException(403, "Admin only")
    return user


def owner_of(user: dict) -> Optional[int]:
    """The id to stamp on / filter data by. None in single-user mode."""
    return user.get("user_id")


def may_access(user: dict, owner_id: Optional[int]) -> bool:
    if user.get("local"):
        return True
    return owner_id is not None and owner_id == user.get("user_id")


# ─── Cookies ──────────────────────────────────────────────────────

def _is_https(request: Request) -> bool:
    proto = request.headers.get("x-forwarded-proto", request.url.scheme)
    return proto.split(",")[0].strip() == "https"


def set_session_cookie(response, request: Request, token: str) -> None:
    response.set_cookie(
        COOKIE_NAME, token,
        max_age=auth_service.TOKEN_EXPIRY,
        httponly=True,          # page scripts (and any XSS) cannot read it
        samesite="lax",         # not sent on cross-site POSTs: blocks CSRF
        secure=_is_https(request),
        path="/",
    )


def clear_session_cookie(response) -> None:
    response.delete_cookie(COOKIE_NAME, path="/")


# ─── Login throttling ─────────────────────────────────────────────

class LoginThrottle:
    """Refuse further attempts after too many failures from one IP+username.

    In-memory and per-process, which is enough to stop password guessing
    against a single-instance deployment.
    """

    def __init__(self, max_failures: int = 8, window_s: float = 900.0):
        self.max_failures = max_failures
        self.window_s = window_s
        self._fails = {}
        self._lock = threading.Lock()

    def _key(self, ip: str, username: str) -> str:
        return f"{ip}|{(username or '').strip().lower()}"

    def _recent(self, key: str, now: float) -> list:
        recent = [t for t in self._fails.get(key, []) if now - t < self.window_s]
        if recent:
            self._fails[key] = recent
        else:
            self._fails.pop(key, None)
        return recent

    def blocked(self, ip: str, username: str) -> bool:
        with self._lock:
            return len(self._recent(self._key(ip, username), time.time())) >= self.max_failures

    def fail(self, ip: str, username: str) -> None:
        with self._lock:
            key = self._key(ip, username)
            self._recent(key, time.time())
            self._fails.setdefault(key, []).append(time.time())

    def reset(self, ip: str, username: str) -> None:
        with self._lock:
            self._fails.pop(self._key(ip, username), None)


login_throttle = LoginThrottle()
