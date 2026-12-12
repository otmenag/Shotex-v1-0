"""Локальная база SQLite: схема, хелперы, пароли (PBKDF2), сессии."""
from __future__ import annotations

import hashlib
import hmac
import json
import secrets
import sqlite3
import threading
import time
from typing import Any, Iterable

from app import config

_lock = threading.RLock()
_conn: sqlite3.Connection | None = None

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    name        TEXT NOT NULL,
    username    TEXT NOT NULL UNIQUE COLLATE NOCASE,
    pw_hash     TEXT NOT NULL,
    pw_salt     TEXT NOT NULL,
    created_at  REAL NOT NULL,
    parent_id   INTEGER,
    profile     TEXT NOT NULL DEFAULT '{}',
    plan        TEXT NOT NULL DEFAULT 'free',
    clan_id     INTEGER
);
CREATE TABLE IF NOT EXISTS sessions (
    token_hash  TEXT PRIMARY KEY,
    user_id     INTEGER NOT NULL,
    created_at  REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS folders (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id     INTEGER NOT NULL,
    name        TEXT NOT NULL,
    color       TEXT NOT NULL DEFAULT '',
    created_at  REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS chats (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id     INTEGER NOT NULL,
    title       TEXT NOT NULL DEFAULT 'Новый чат',
    color       TEXT NOT NULL DEFAULT '',
    pinned      INTEGER NOT NULL DEFAULT 0,
    folder_id   INTEGER,
    created_at  REAL NOT NULL,
    updated_at  REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_chats_user ON chats(user_id, updated_at);
CREATE TABLE IF NOT EXISTS messages (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id     INTEGER NOT NULL,
    role        TEXT NOT NULL,
    content     TEXT NOT NULL,
    attachments TEXT NOT NULL DEFAULT '[]',
    tokens      INTEGER NOT NULL DEFAULT 0,
    created_at  REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_messages_chat ON messages(chat_id, id);
CREATE TABLE IF NOT EXISTS settings (
    user_id     INTEGER NOT NULL,
    key         TEXT NOT NULL,
    value       TEXT NOT NULL,
    PRIMARY KEY (user_id, key)
);
CREATE TABLE IF NOT EXISTS connections (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id     INTEGER NOT NULL,
    name        TEXT NOT NULL,
    kind        TEXT NOT NULL,
    config      TEXT NOT NULL DEFAULT '{}',
    is_active   INTEGER NOT NULL DEFAULT 0,
    created_at  REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS tokens (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id     INTEGER NOT NULL,
    chat_id     INTEGER,
    conn_name   TEXT NOT NULL DEFAULT '',
    model       TEXT NOT NULL DEFAULT '',
    prompt      INTEGER NOT NULL DEFAULT 0,
    completion  INTEGER NOT NULL DEFAULT 0,
    total       INTEGER NOT NULL DEFAULT 0,
    estimated   INTEGER NOT NULL DEFAULT 0,
    created_at  REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_tokens_user ON tokens(user_id, created_at);
CREATE TABLE IF NOT EXISTS friends (
    user_id     INTEGER NOT NULL,
    friend_id   INTEGER NOT NULL,
    created_at  REAL NOT NULL,
    PRIMARY KEY (user_id, friend_id)
);
CREATE TABLE IF NOT EXISTS dms (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    from_id     INTEGER NOT NULL,
    to_id       INTEGER NOT NULL,
    text        TEXT NOT NULL,
    created_at  REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_dms_pair ON dms(from_id, to_id);
CREATE TABLE IF NOT EXISTS clans (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    name        TEXT NOT NULL UNIQUE COLLATE NOCASE,
    tag         TEXT NOT NULL DEFAULT '',
    owner_id    INTEGER NOT NULL,
    created_at  REAL NOT NULL
);
"""


def now() -> float:
    return time.time()


def _connect() -> sqlite3.Connection:
    global _conn
    if _conn is None:
        config.ensure_dirs()
        c = sqlite3.connect(str(config.DB_PATH), check_same_thread=False, timeout=30)
        c.row_factory = sqlite3.Row
        c.execute("PRAGMA journal_mode=WAL")
        c.execute("PRAGMA foreign_keys=OFF")
        c.execute("PRAGMA synchronous=NORMAL")
        _conn = c
    return _conn


def init() -> None:
    with _lock:
        c = _connect()
        c.executescript(SCHEMA)
        c.commit()


def close() -> None:
    global _conn
    with _lock:
        if _conn is not None:
            try:
                _conn.commit()
                _conn.close()
            finally:
                _conn = None


# ------------------------------------------------------------------ запросы
def query(sql: str, args: Iterable[Any] = ()) -> list[dict]:
    with _lock:
        cur = _connect().execute(sql, tuple(args))
        return [dict(r) for r in cur.fetchall()]


def one(sql: str, args: Iterable[Any] = ()) -> dict | None:
    rows = query(sql, args)
    return rows[0] if rows else None


def scalar(sql: str, args: Iterable[Any] = (), default: Any = 0) -> Any:
    with _lock:
        row = _connect().execute(sql, tuple(args)).fetchone()
        if row is None or row[0] is None:
            return default
        return row[0]


def execute(sql: str, args: Iterable[Any] = ()) -> int:
    with _lock:
        c = _connect()
        cur = c.execute(sql, tuple(args))
        c.commit()
        return cur.lastrowid or 0


def execute_many(statements: list[tuple[str, tuple]]) -> None:
    """Несколько запросов одной транзакцией."""
    with _lock:
        c = _connect()
        try:
            for sql, args in statements:
                c.execute(sql, tuple(args))
            c.commit()
        except Exception:
            c.rollback()
            raise


# ------------------------------------------------------------------ пароли
_ITER = 200_000


def hash_password(password: str, salt: bytes | None = None) -> tuple[str, str]:
    salt = salt or secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, _ITER)
    return digest.hex(), salt.hex()


def verify_password(password: str, pw_hash: str, pw_salt: str) -> bool:
    try:
        digest, _ = hash_password(password, bytes.fromhex(pw_salt))
    except ValueError:
        return False
    return hmac.compare_digest(digest, pw_hash)


# ------------------------------------------------------------------ сессии
def _th(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def create_session(user_id: int) -> str:
    token = secrets.token_urlsafe(32)
    execute("INSERT INTO sessions(token_hash, user_id, created_at) VALUES (?,?,?)", (_th(token), user_id, now()))
    return token


def user_by_token(token: str) -> dict | None:
    if not token:
        return None
    return one(
        "SELECT u.* FROM sessions s JOIN users u ON u.id = s.user_id WHERE s.token_hash = ?",
        (_th(token),),
    )


def drop_session(token: str) -> None:
    execute("DELETE FROM sessions WHERE token_hash = ?", (_th(token),))


# ------------------------------------------------------------------ настройки
def get_settings(user_id: int) -> dict:
    out: dict = {}
    for row in query("SELECT key, value FROM settings WHERE user_id = ?", (user_id,)):
        try:
            out[row["key"]] = json.loads(row["value"])
        except (TypeError, ValueError):
            out[row["key"]] = None
    return out


def set_setting(user_id: int, key: str, value: Any) -> None:
    execute(
        "INSERT INTO settings(user_id, key, value) VALUES (?,?,?) "
        "ON CONFLICT(user_id, key) DO UPDATE SET value = excluded.value",
        (user_id, key, json.dumps(value, ensure_ascii=False)),
    )
