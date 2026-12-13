"""The gate on a sensitive read: a nonce, and the audit log.

A nonce proves that the read was asked for, and that the person who will answer it is the one who asked:
it is bound to the tool, the exact arguments and the user, it is single-use, and it expires. The
acknowledgment — that the person saw what they were about to read and agreed it would be logged — is
context, not proof: it is the host's word, written to the log as such. The proof is the fresh token,
which the server checks against the issuer's keys as it checks any token.
"""
from __future__ import annotations

import contextlib
import contextvars
import hashlib
import json
import secrets
import sqlite3
import threading
import time
from collections.abc import Callable
from pathlib import Path

# How long a nonce stays valid
NONCE_TTL = 300
# A token's iat is the issuer's clock, not this server's: how far behind the nonce it may be
LEEWAY_SECONDS = 30

_record: contextvars.ContextVar[str | None] = contextvars.ContextVar("elevation_record", default=None)
# The call's elevation headers, taken by the server's middleware for the gate to read
ELEVATION_NONCE: contextvars.ContextVar[str | None] = contextvars.ContextVar("elevation_nonce", default=None)
ELEVATION_ACK: contextvars.ContextVar[float | None] = contextvars.ContextVar("elevation_acknowledged", default=None)


def middleware():
    """The server's middleware: takes the call's Elevation-Nonce and Elevation-Acknowledged headers, cleared when
    the call ends. The client and the host send them; the agent sees the nonce in the elevation result and cannot
    use it, the retry needing the user's elevated token."""
    async def elevation_middleware(ctx, call_next):
        headers = getattr(getattr(ctx, "request", None), "headers", None) or {}
        text = headers.get("Elevation-Acknowledged")
        acknowledged = None
        if text is not None:
            with contextlib.suppress(ValueError):
                acknowledged = float(text)
        nonce, ack = ELEVATION_NONCE.set(headers.get("Elevation-Nonce")), ELEVATION_ACK.set(acknowledged)
        try:
            return await call_next(ctx)
        finally:
            ELEVATION_NONCE.reset(nonce)
            ELEVATION_ACK.reset(ack)
    return elevation_middleware


def name_record(record: str) -> None:
    """The owner's query code names the record it is about to read, for the audit log."""
    _record.set(record)


def take_record() -> str | None:
    """The named record, taken once: the gate writes it to the log and clears it."""
    record = _record.get()
    _record.set(None)
    return record


def arg_hash(arguments: dict) -> str:
    """The call's arguments as one value: SHA-256 hex of their canonical JSON."""
    return hashlib.sha256(json.dumps(arguments, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


class Gate:
    """The nonces: issued for a call, verified once, against the same tool, arguments and user."""

    def __init__(self, ttl: float = NONCE_TTL, now: Callable[[], float] = time.time):
        self._ttl, self._now = ttl, now
        # nonce -> (tool, arg_hash, user, scope, classification, issued_at)
        self._issued: dict[str, tuple] = {}
        self._lock = threading.Lock()

    def issue(self, tool: str, arg_hash: str, user: str, scope: str,  # pylint: disable=redefined-outer-name
              classification: str) -> dict:
        """A nonce for this call of this tool by this user; the answer must carry `scope`. Issuing drops the
        nonces that have expired, so the gate does not grow without bound."""
        nonce = secrets.token_urlsafe(16)
        issued_at = self._now()
        with self._lock:
            expired = [name for name, entry in self._issued.items() if issued_at > entry[5] + self._ttl]
            for name in expired:
                del self._issued[name]
            self._issued[nonce] = (tool, arg_hash, user, scope, classification, issued_at)
        return {"nonce": nonce, "expires": issued_at + self._ttl}

    def verify(self, nonce: str, tool: str, arg_hash: str, user: str,  # pylint: disable=redefined-outer-name
               token_iat: float | None = None) -> dict | None:
        """The nonce's scope and classification, or None. Any presentation consumes the nonce, and a
        `token_iat` earlier than the nonce's issue minus the leeway is refused: the token must have been
        asked for after the read was."""
        with self._lock:
            entry = self._issued.pop(nonce, None)
        if entry is None or self._now() > entry[5] + self._ttl:
            return None
        if entry[:3] != (tool, arg_hash, user):
            return None
        if token_iat is not None and token_iat < entry[5] - LEEWAY_SECONDS:
            return None
        return {"scope": entry[3], "classification": entry[4]}


class AuditLog:
    """The log of the sensitive reads: one row per read or refusal, committed before the caller returns."""

    def __init__(self, path: Path):
        self._path = Path(path)
        with self._connect() as db:
            db.execute("CREATE TABLE IF NOT EXISTS reads (user TEXT, client_id TEXT, tool TEXT, "
                       "arg_hash TEXT, record TEXT, version TEXT, classification TEXT, scope TEXT, "
                       "nonce TEXT, token_iat REAL, acknowledged_at REAL, outcome TEXT)")

    def _connect(self) -> sqlite3.Connection:
        """One connection per call: the log is written from worker threads."""
        return sqlite3.connect(self._path)

    # pylint: disable-next=too-many-arguments,redefined-outer-name
    def record(self, *, user: str, client_id: str, tool: str, arg_hash: str, record: str,
               version: str | None, classification: str, scope: str, nonce: str | None,
               token_iat: float | None, acknowledged_at: float | None, outcome: str) -> None:
        """One row for the read or the refusal, committed before the caller returns the answer."""
        with self._connect() as db:
            db.execute("INSERT INTO reads VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                       (user, client_id, tool, arg_hash, record, version, classification, scope, nonce,
                        token_iat, acknowledged_at, outcome))
            db.commit()
