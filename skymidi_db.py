"""Подключение к PostgreSQL и схема таблиц SkyMIDI.

URL берётся из SKYMIDI_DB_URL (в проде — /etc/skymidi/skymidi.env). Если переменной
нет, вход и сохранение настроек отключены, а конвертер работает как раньше.
Соединение открывается на запрос: нагрузка маленькая, пул не нужен.
"""

from __future__ import annotations

import os
import threading
from contextlib import contextmanager
from typing import Iterator, Optional

import psycopg
from psycopg.rows import dict_row

# Таблицы создаются один раз на процесс и на каждый URL базы
_SCHEMA = [
    """
    CREATE TABLE IF NOT EXISTS users (
        id               BIGSERIAL PRIMARY KEY,
        oauthsky_user_id BIGINT UNIQUE NOT NULL,
        login            TEXT NOT NULL,
        role             TEXT NOT NULL DEFAULT 'user',
        created_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
        last_login_at    TIMESTAMPTZ
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS sessions (
        id                 BIGSERIAL PRIMARY KEY,
        user_id            BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        session_hash       TEXT UNIQUE NOT NULL,
        refresh_hash       TEXT UNIQUE NOT NULL,
        expires_at         TIMESTAMPTZ NOT NULL,
        refresh_expires_at TIMESTAMPTZ NOT NULL,
        revoked            BOOLEAN NOT NULL DEFAULT false,
        created_at         TIMESTAMPTZ NOT NULL DEFAULT now(),
        last_seen_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
        user_agent         TEXT,
        ip                 TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS user_settings (
        user_id    BIGINT PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
        data       JSONB NOT NULL,
        updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
    )
    """,
]

_ready: set = set()
_ready_lock = threading.Lock()


def db_url() -> Optional[str]:
    """Текущий URL базы из окружения или None, если вход не настроен."""
    return os.environ.get("SKYMIDI_DB_URL") or None


def _ensure_schema(url: str) -> None:
    """Создаёт таблицы, если их ещё нет. Повторные вызовы для того же URL ничего не делают."""
    with _ready_lock:
        if url in _ready:
            return
        with psycopg.connect(url, autocommit=True, connect_timeout=5) as conn:
            for stmt in _SCHEMA:
                conn.execute(stmt)
        _ready.add(url)


@contextmanager
def connect() -> Iterator[psycopg.Connection]:
    """Соединение на время блока: строки — словари, транзакция фиксируется на выходе."""
    url = db_url()
    if not url:
        raise RuntimeError("База не настроена (SKYMIDI_DB_URL)")
    _ensure_schema(url)
    conn = psycopg.connect(url, row_factory=dict_row, connect_timeout=5)
    try:
        with conn.transaction():
            yield conn
    finally:
        conn.close()
