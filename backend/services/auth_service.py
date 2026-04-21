"""Authentication service with JWT tokens.

Provides user registration, login, and JWT token management.
"""
import hashlib
import hmac
import json
import logging
import secrets
import time
import sqlite3
from pathlib import Path
from config import settings
from typing import Optional

logger = logging.getLogger(__name__)

JWT_SECRET = secrets.token_hex(32)
TOKEN_EXPIRY = 86400 * 7  # 7 days
DB_PATH = settings.data_dir / "videonotes.db"


def _get_conn():
    conn = sqlite3.connect(str(DB_PATH), timeout=10)
    conn.row_factory = sqlite3.Row
    return conn


def init_auth_tables():
    """Create auth tables if they don't exist."""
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
    """)
    conn.commit()
    conn.close()


def hash_password(password: str) -> str:
    salt = secrets.token_hex(16)
    h = hashlib.pbkdf2_hmac('sha256', password.encode(), salt.encode(), 100000)
    return f"{salt}:{h.hex()}"


def verify_password(password: str, stored: str) -> bool:
    salt, hash_hex = stored.split(":")
    h = hashlib.pbkdf2_hmac('sha256', password.encode(), salt.encode(), 100000)
    return hmac.compare_digest(h.hex(), hash_hex)


def register_user(username: str, password: str, email: str = None, role: str = "user") -> dict:
    conn = _get_conn()
    try:
        conn.execute(
            "INSERT INTO users (username, email, password_hash, role, created_at) VALUES (?, ?, ?, ?, ?)",
            (username, email, hash_password(password), role, time.time())
        )
        conn.commit()
        user_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        return {"id": user_id, "username": username, "role": role}
    except sqlite3.IntegrityError:
        raise ValueError("Username already exists")
    finally:
        conn.close()


def login_user(username: str, password: str) -> Optional[dict]:
    conn = _get_conn()
    row = conn.execute("SELECT * FROM users WHERE username = ?", (username,)).fetchone()
    if not row:
        conn.close()
        return None
    if not verify_password(password, row["password_hash"]):
        conn.close()
        return None
    conn.execute("UPDATE users SET last_login = ? WHERE id = ?", (time.time(), row["id"]))
    conn.commit()
    conn.close()
    token = create_token(row["id"], row["username"], row["role"])
    return {"token": token, "user": {"id": row["id"], "username": row["username"], "role": row["role"]}}


def create_token(user_id: int, username: str, role: str) -> str:
    payload = {
        "user_id": user_id,
        "username": username,
        "role": role,
        "exp": time.time() + TOKEN_EXPIRY,
    }
    data = json.dumps(payload).encode()
    sig = hmac.new(JWT_SECRET.encode(), data, hashlib.sha256).hexdigest()
    import base64
    token = base64.urlsafe_b64encode(data).decode() + "." + sig
    return token


def verify_token(token: str) -> Optional[dict]:
    try:
        import base64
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


def generate_api_key(user_id: int, name: str = "default") -> str:
    key = f"vnai_{secrets.token_hex(24)}"
    key_hash = hashlib.sha256(key.encode()).hexdigest()
    conn = _get_conn()
    conn.execute(
        "INSERT INTO api_keys (user_id, key_hash, name, created_at) VALUES (?, ?, ?, ?)",
        (user_id, key_hash, name, time.time())
    )
    conn.commit()
    conn.close()
    return key


def log_action(user_id: Optional[int], action: str, resource: str = None,
               details: str = None, ip: str = None):
    conn = _get_conn()
    conn.execute(
        "INSERT INTO audit_log (user_id, action, resource, details, ip_address, created_at) VALUES (?,?,?,?,?,?)",
        (user_id, action, resource, details, ip, time.time())
    )
    conn.commit()
    conn.close()


def get_audit_log(limit: int = 100) -> list[dict]:
    conn = _get_conn()
    rows = conn.execute(
        "SELECT * FROM audit_log ORDER BY created_at DESC LIMIT ?", (limit,)
    ).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def get_all_users() -> list[dict]:
    conn = _get_conn()
    rows = conn.execute("SELECT id, username, email, role, created_at, last_login FROM users").fetchall()
    conn.close()
    return [dict(r) for r in rows]


# Init on import
try:
    init_auth_tables()
except Exception:
    pass
