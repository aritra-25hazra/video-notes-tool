"""Authentication service with JWT tokens.

Provides user registration, login, and JWT token management.
"""
import base64
import hashlib
import hmac
import json
import logging
import os
import secrets
import time
import sqlite3
from pathlib import Path
from config import settings
from typing import Optional

logger = logging.getLogger(__name__)

DB_PATH = settings.data_dir / "videonotes.db"
_SECRET_FILE = settings.data_dir / ".jwt_secret"
_PLACEHOLDER_SECRETS = ("", "generate_a_random_secret_string_here")


def _load_secret() -> str:
    """Signing key that survives restarts.

    A fresh random key on every boot would log every user out whenever the
    server restarts, so prefer JWT_SECRET from the environment and otherwise
    persist a generated key next to the database.
    """
    env = os.getenv("JWT_SECRET", "").strip()
    if env not in _PLACEHOLDER_SECRETS:
        return env
    try:
        if _SECRET_FILE.exists():
            stored = _SECRET_FILE.read_text().strip()
            if stored:
                return stored
        _SECRET_FILE.parent.mkdir(parents=True, exist_ok=True)
        key = secrets.token_hex(32)
        _SECRET_FILE.write_text(key)
        os.chmod(str(_SECRET_FILE), 0o600)
        return key
    except OSError as e:
        logger.warning(f"Could not persist JWT secret ({e}); sessions will not survive a restart")
        return secrets.token_hex(32)


JWT_SECRET = _load_secret()
TOKEN_EXPIRY = 86400 * 7  # 7 days


USERNAME_MIN, USERNAME_MAX = 3, 32
PASSWORD_MIN = 8
API_KEY_PREFIX = "vnai_"


def _get_conn():
    conn = sqlite3.connect(str(DB_PATH), timeout=10)
    conn.row_factory = sqlite3.Row
    return conn


def init_auth_tables():
    """Create auth tables if they don't exist."""
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = _get_conn()
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            username TEXT UNIQUE NOT NULL,
            email TEXT UNIQUE,
            password_hash TEXT NOT NULL,
            role TEXT DEFAULT 'user',
            created_at REAL NOT NULL,
            last_login REAL
        );

        CREATE TABLE IF NOT EXISTS api_keys (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER REFERENCES users(id),
            key_hash TEXT NOT NULL,
            name TEXT DEFAULT 'default',
            created_at REAL NOT NULL,
            last_used REAL,
            active INTEGER DEFAULT 1
        );

        CREATE TABLE IF NOT EXISTS audit_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER,
            action TEXT NOT NULL,
            resource TEXT,
            details TEXT,
            ip_address TEXT,
            created_at REAL NOT NULL
        );

        CREATE INDEX IF NOT EXISTS idx_api_keys_hash ON api_keys(key_hash);

        -- One row per signed-in browser. A session token names its row, so
        -- deleting the row (sign out) ends the token before it expires.
        CREATE TABLE IF NOT EXISTS sessions (
            id TEXT PRIMARY KEY,
            user_id INTEGER NOT NULL,
            created_at REAL NOT NULL,
            expires_at REAL NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_sessions_user ON sessions(user_id);
    """)
    conn.commit()
    conn.close()


def hash_password(password: str) -> str:
    salt = secrets.token_hex(16)
    h = hashlib.pbkdf2_hmac('sha256', password.encode(), salt.encode(), 100000)
    return f"{salt}:{h.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        salt, hash_hex = stored.split(":")
    except (AttributeError, ValueError):
        return False
    h = hashlib.pbkdf2_hmac('sha256', password.encode(), salt.encode(), 100000)
    return hmac.compare_digest(h.hex(), hash_hex)


def _validate_credentials(username: str, password: str) -> str:
    username = (username or "").strip()
    if not (USERNAME_MIN <= len(username) <= USERNAME_MAX):
        raise ValueError(f"Username must be {USERNAME_MIN}-{USERNAME_MAX} characters")
    if not all(c.isalnum() or c in "._-" for c in username):
        raise ValueError("Username may only contain letters, digits, '.', '_' and '-'")
    if len(password or "") < PASSWORD_MIN:
        raise ValueError(f"Password must be at least {PASSWORD_MIN} characters")
    return username


def _claim_orphaned_data(conn, user_id: int) -> None:
    """Give data created before accounts existed to the first (admin) user.

    Each table is optional: it may not exist yet on a fresh install.
    """
    for table in ("jobs", "srs_cards", "share_links"):
        try:
            conn.execute(f"UPDATE {table} SET user_id = ? WHERE user_id IS NULL", (user_id,))
        except sqlite3.OperationalError:
            pass


def register_user(username: str, password: str, email: str = None) -> dict:
    """Create an account. The very first account becomes the admin."""
    username = _validate_credentials(username, password)
    email = (email or "").strip() or None
    conn = _get_conn()
    try:
        # IMMEDIATE takes the write lock up front, so two simultaneous first
        # sign-ups cannot both see an empty table and both become admin.
        conn.execute("BEGIN IMMEDIATE")
        first = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0] == 0
        role = "admin" if first else "user"
        cur = conn.execute(
            "INSERT INTO users (username, email, password_hash, role, created_at) VALUES (?, ?, ?, ?, ?)",
            (username, email, hash_password(password), role, time.time())
        )
        user_id = cur.lastrowid
        if first:
            _claim_orphaned_data(conn, user_id)
        conn.commit()
        return {"id": user_id, "username": username, "role": role}
    except sqlite3.IntegrityError:
        conn.rollback()
        raise ValueError("Username or email already exists")
    finally:
        conn.close()


def login_user(username: str, password: str) -> Optional[dict]:
    conn = _get_conn()
    try:
        row = conn.execute("SELECT * FROM users WHERE username = ?", ((username or "").strip(),)).fetchone()
        if not row or not verify_password(password or "", row["password_hash"]):
            return None
        conn.execute("UPDATE users SET last_login = ? WHERE id = ?", (time.time(), row["id"]))
        conn.commit()
    finally:
        conn.close()
    token = create_token(row["id"], row["username"], row["role"])
    return {"token": token, "user": {"id": row["id"], "username": row["username"], "role": row["role"]}}


def get_user(user_id: int) -> Optional[dict]:
    conn = _get_conn()
    try:
        row = conn.execute(
            "SELECT id, username, email, role, created_at, last_login FROM users WHERE id = ?",
            (user_id,),
        ).fetchone()
    finally:
        conn.close()
    return dict(row) if row else None


def check_password(user_id: int, password: str) -> bool:
    conn = _get_conn()
    try:
        row = conn.execute("SELECT password_hash FROM users WHERE id = ?", (user_id,)).fetchone()
    finally:
        conn.close()
    return bool(row) and verify_password(password or "", row["password_hash"])


def sole_admin(user_id: int) -> bool:
    """True when this user is the only admin and other accounts exist, so
    deleting it would leave nobody able to administer the server."""
    conn = _get_conn()
    try:
        role = conn.execute("SELECT role FROM users WHERE id = ?", (user_id,)).fetchone()
        if not role or role["role"] != "admin":
            return False
        admins = conn.execute("SELECT COUNT(*) FROM users WHERE role = 'admin'").fetchone()[0]
        others = conn.execute("SELECT COUNT(*) FROM users WHERE id != ?", (user_id,)).fetchone()[0]
    finally:
        conn.close()
    return admins == 1 and others > 0


def delete_user(user_id: int) -> None:
    """Remove an account: its row, API keys and audit entries (they hold IP
    addresses). The caller deletes the account's videos and other data first."""
    conn = _get_conn()
    try:
        conn.execute("DELETE FROM api_keys WHERE user_id = ?", (user_id,))
        conn.execute("DELETE FROM sessions WHERE user_id = ?", (user_id,))
        conn.execute("DELETE FROM audit_log WHERE user_id = ?", (user_id,))
        conn.execute("DELETE FROM users WHERE id = ?", (user_id,))
        conn.commit()
    finally:
        conn.close()


def create_token(user_id: int, username: str, role: str) -> str:
    """Start a session and return its signed token."""
    now = time.time()
    sid = secrets.token_urlsafe(24)
    conn = _get_conn()
    try:
        conn.execute("DELETE FROM sessions WHERE expires_at < ?", (now,))
        conn.execute("INSERT INTO sessions (id, user_id, created_at, expires_at) VALUES (?,?,?,?)",
                     (sid, user_id, now, now + TOKEN_EXPIRY))
        conn.commit()
    finally:
        conn.close()
    payload = {
        "user_id": user_id,
        "username": username,
        "role": role,
        "sid": sid,
        "exp": now + TOKEN_EXPIRY,
    }
    data = json.dumps(payload).encode()
    sig = hmac.new(JWT_SECRET.encode(), data, hashlib.sha256).hexdigest()
    return base64.urlsafe_b64encode(data).decode() + "." + sig


def verify_token(token: str) -> Optional[dict]:
    try:
        parts = token.split(".")
        if len(parts) != 2:
            return None
        data = base64.urlsafe_b64decode(parts[0])
        sig = hmac.new(JWT_SECRET.encode(), data, hashlib.sha256).hexdigest()
        if not hmac.compare_digest(sig, parts[1]):
            return None
        payload = json.loads(data)
        if payload.get("exp", 0) < time.time():
            return None
        return payload
    except Exception:
        return None


def session_active(payload: dict) -> bool:
    """A verified token's session still exists and its account too. Tokens
    from before sessions were stored have no sid and are refused."""
    sid = payload.get("sid")
    if not isinstance(sid, str) or not sid:
        return False
    conn = _get_conn()
    try:
        row = conn.execute(
            "SELECT 1 FROM sessions s JOIN users u ON u.id = s.user_id "
            "WHERE s.id = ? AND s.user_id = ? AND s.expires_at > ?",
            (sid, payload.get("user_id"), time.time())).fetchone()
    finally:
        conn.close()
    return row is not None


def end_session(token: str) -> bool:
    """Sign out: delete the session a (validly signed) token names."""
    payload = verify_token(token or "")
    if not payload or not payload.get("sid"):
        return False
    conn = _get_conn()
    try:
        n = conn.execute("DELETE FROM sessions WHERE id = ?", (payload["sid"],)).rowcount
        conn.commit()
    finally:
        conn.close()
    return n > 0


def end_all_sessions(user_id: int) -> int:
    """Sign out everywhere. API keys are separate and keep working."""
    conn = _get_conn()
    try:
        n = conn.execute("DELETE FROM sessions WHERE user_id = ?", (user_id,)).rowcount
        conn.commit()
    finally:
        conn.close()
    return n


def count_sessions(user_id: int) -> int:
    conn = _get_conn()
    try:
        return conn.execute("SELECT COUNT(*) FROM sessions WHERE user_id = ? AND expires_at > ?",
                            (user_id, time.time())).fetchone()[0]
    finally:
        conn.close()


def _hash_key(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


def generate_api_key(user_id: int, name: str = "default") -> dict:
    """Create an API key. The plain key is returned once and never stored."""
    key = f"{API_KEY_PREFIX}{secrets.token_hex(24)}"
    name = (name or "default").strip()[:60] or "default"
    conn = _get_conn()
    try:
        cur = conn.execute(
            "INSERT INTO api_keys (user_id, key_hash, name, created_at) VALUES (?, ?, ?, ?)",
            (user_id, _hash_key(key), name, time.time())
        )
        conn.commit()
        key_id = cur.lastrowid
    finally:
        conn.close()
    return {"id": key_id, "name": name, "key": key}


def list_api_keys(user_id: int) -> list[dict]:
    conn = _get_conn()
    try:
        rows = conn.execute(
            "SELECT id, name, created_at, last_used FROM api_keys "
            "WHERE user_id = ? AND active = 1 ORDER BY created_at DESC",
            (user_id,),
        ).fetchall()
    finally:
        conn.close()
    return [dict(r) for r in rows]


def revoke_api_key(user_id: int, key_id: int) -> bool:
    conn = _get_conn()
    try:
        cur = conn.execute(
            "UPDATE api_keys SET active = 0 WHERE id = ? AND user_id = ? AND active = 1",
            (key_id, user_id),
        )
        conn.commit()
        return cur.rowcount > 0
    finally:
        conn.close()


def verify_api_key(key: str) -> Optional[dict]:
    """Resolve an API key to the same payload shape verify_token returns."""
    if not key or not key.startswith(API_KEY_PREFIX):
        return None
    conn = _get_conn()
    try:
        row = conn.execute(
            "SELECT k.id AS key_id, u.id AS user_id, u.username, u.role "
            "FROM api_keys k JOIN users u ON u.id = k.user_id "
            "WHERE k.key_hash = ? AND k.active = 1",
            (_hash_key(key),),
        ).fetchone()
        if not row:
            return None
        conn.execute("UPDATE api_keys SET last_used = ? WHERE id = ?", (time.time(), row["key_id"]))
        conn.commit()
    finally:
        conn.close()
    return {"user_id": row["user_id"], "username": row["username"], "role": row["role"], "via": "api_key"}


def log_action(user_id: Optional[int], action: str, resource: str = None,
               details: str = None, ip: str = None):
    conn = _get_conn()
    try:
        conn.execute(
            "INSERT INTO audit_log (user_id, action, resource, details, ip_address, created_at) VALUES (?,?,?,?,?,?)",
            (user_id, action, resource, details, ip, time.time())
        )
        conn.commit()
    finally:
        conn.close()


def get_audit_log(limit: int = 100) -> list[dict]:
    conn = _get_conn()
    try:
        rows = conn.execute(
            "SELECT * FROM audit_log ORDER BY created_at DESC LIMIT ?", (limit,)
        ).fetchall()
    finally:
        conn.close()
    return [dict(r) for r in rows]


def get_all_users() -> list[dict]:
    conn = _get_conn()
    try:
        rows = conn.execute("SELECT id, username, email, role, created_at, last_login FROM users").fetchall()
    finally:
        conn.close()
    return [dict(r) for r in rows]


# Init on import
try:
    init_auth_tables()
except Exception as e:
    logger.error(f"Could not initialise auth tables: {e}")


def claim_orphans_for_admin() -> None:
    """Hand ownerless data (e.g. made while AUTH_DISABLED=1) to the first admin."""
    conn = _get_conn()
    try:
        row = conn.execute("SELECT id FROM users WHERE role = 'admin' ORDER BY id LIMIT 1").fetchone()
        if row:
            _claim_orphaned_data(conn, row["id"])
            conn.commit()
    finally:
        conn.close()
