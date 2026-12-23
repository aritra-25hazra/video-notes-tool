"""Emailing notes over SMTP, without becoming a spam relay.

Any signed-in user can type any address, and the notes (title included) are
editable, so the server's mail account could carry anyone's text to anyone.
That is bounded by: one checked address per message, a per-sender and a
server-wide sending limit, content rendered from the escaped export document
(no raw HTML), and a footer naming who sent it.

Settings (environment): SMTP_HOST, SMTP_PORT (587 STARTTLS, 465 TLS),
SMTP_USER, SMTP_PASS, optional SMTP_FROM, and EMAIL_DAILY_LIMIT (server-wide
messages per 24 hours, default 100).
"""
import logging
import os
import re
import smtplib
import ssl
import threading
import time
from email.message import EmailMessage
from email.utils import make_msgid
from typing import Optional

logger = logging.getLogger(__name__)

PER_SENDER_HOUR = 5
PER_SENDER_DAY = 20
DEFAULT_DAILY_LIMIT = 100
SMTP_TIMEOUT_S = 20

# One plain address: no display name, no list, no comments, no line breaks.
_LABEL = r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
_ADDRESS = re.compile(r"[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]{1,64}@" + _LABEL + r"(?:\." + _LABEL + r")+")


class MailError(Exception):
    """Sending failed; the message is safe to show the user."""


def valid_address(address: str) -> bool:
    return (isinstance(address, str) and len(address) <= 254
            and _ADDRESS.fullmatch(address) is not None
            and ".." not in address and not address.startswith("."))


def smtp_settings() -> Optional[dict]:
    """The SMTP settings, or None when email is not set up."""
    host = os.getenv("SMTP_HOST", "").strip()
    user = os.getenv("SMTP_USER", "").strip()
    if not host or not user or user == "your_email@gmail.com":
        return None
    try:
        port = int(os.getenv("SMTP_PORT", "587"))
    except ValueError:
        port = 587
    return {"host": host, "port": port, "user": user, "password": os.getenv("SMTP_PASS", ""),
            "sender": os.getenv("SMTP_FROM", "").strip() or user}


def daily_limit() -> int:
    try:
        return max(0, int(os.getenv("EMAIL_DAILY_LIMIT", "").strip() or DEFAULT_DAILY_LIMIT))
    except ValueError:
        return DEFAULT_DAILY_LIMIT


class SendLimits:
    """Sliding-window limits, per sender and for the whole server.

    In memory and per process, like the sign-in throttle: enough for one
    server, and a restart is not something a user can trigger.
    """
    HOUR, DAY = 3600.0, 86400.0

    def __init__(self, per_hour: int = PER_SENDER_HOUR, per_day: int = PER_SENDER_DAY):
        self.per_hour = per_hour
        self.per_day = per_day
        self._by_sender = {}
        self._all = []
        self._lock = threading.Lock()

    def take(self, sender: str, server_daily: int) -> Optional[str]:
        """Claim one send for this sender. None if allowed, else the reason."""
        with self._lock:
            now = time.time()
            mine = [t for t in self._by_sender.get(sender, []) if now - t < self.DAY]
            self._all = [t for t in self._all if now - t < self.DAY]
            if len(self._all) >= server_daily:
                return "This server has sent as many emails as it may today. Try again tomorrow."
            if sum(1 for t in mine if now - t < self.HOUR) >= self.per_hour:
                return f"You can send {self.per_hour} emails an hour. Try again later."
            if len(mine) >= self.per_day:
                return f"You can send {self.per_day} emails a day. Try again tomorrow."
            mine.append(now)
            self._by_sender[sender] = mine
            self._all.append(now)
            return None


limits = SendLimits()


def _one_line(text: str, limit: int) -> str:
    return " ".join(str(text or "").split())[:limit]


def build_message(cfg: dict, to: str, subject: str, text: str, html: str) -> EmailMessage:
    msg = EmailMessage()
    msg["Subject"] = _one_line(subject, 150)
    msg["From"] = cfg["sender"]
    msg["To"] = to
    msg["Message-ID"] = make_msgid(domain=cfg["sender"].rsplit("@", 1)[-1] or None)
    msg.set_content(text)
    msg.add_alternative(html, subtype="html")
    return msg


def _tls_context() -> ssl.SSLContext:
    # certifi's roots: the python.org macOS build ships with an empty store.
    try:
        import certifi
        return ssl.create_default_context(cafile=certifi.where())
    except ImportError:
        return ssl.create_default_context()


def send(cfg: dict, msg: EmailMessage) -> None:
    """Deliver one message. Blocking: call it from a worker thread.

    TLS certificates are verified (smtplib's starttls() does not do that on
    its own), so the SMTP password never goes to an impostor server.
    """
    context = _tls_context()
    try:
        if cfg["port"] == 465:
            server = smtplib.SMTP_SSL(cfg["host"], cfg["port"], timeout=SMTP_TIMEOUT_S, context=context)
        else:
            server = smtplib.SMTP(cfg["host"], cfg["port"], timeout=SMTP_TIMEOUT_S)
        with server:
            if cfg["port"] != 465:
                server.starttls(context=context)
            if cfg["password"]:
                server.login(cfg["user"], cfg["password"])
            server.send_message(msg)
    except smtplib.SMTPAuthenticationError as e:
        logger.error(f"SMTP login refused: {e}")
        raise MailError("The mail server refused this server's login. Ask the admin to check SMTP_USER and SMTP_PASS.")
    except smtplib.SMTPRecipientsRefused as e:
        logger.warning(f"SMTP refused the recipient: {e}")
        raise MailError("The mail server would not accept that address.")
    except (OSError, smtplib.SMTPException) as e:  # timeouts, refused connections, TLS errors
        logger.error(f"Email send failed: {e}")
        raise MailError("Could not send the email right now. Try again later.")
