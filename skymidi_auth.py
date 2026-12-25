"""Вход через OAuthSky: обмен кода, пользователи и сессии SkyMIDI.

Схема по docs/INTEGRATION.md из OAuthSky:
- браузер проходит /authorize на oauth.skykraft.su;
- сервер SkyMIDI меняет code на профиль (server-to-server, с client_secret);
- SkyMIDI выдаёт собственные HTTP-only cookie: короткую сессию и refresh.

Токены в базе лежат только хешами SHA-256. При каждом обновлении refresh
меняется, старый перестаёт работать.
"""

from __future__ import annotations

import hashlib
import os
import secrets
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlencode

import requests

# Имена cookie и сроки жизни
COOKIE_SESSION = "skymidi_session"
COOKIE_REFRESH = "skymidi_refresh"
COOKIE_STATE = "skymidi_oauth"
COOKIE_PATH_STATE = "/api/auth/oauthsky"
SESSION_TTL_S = 15 * 60
# Обновление сессии не проверяет блокировку и роль в OAuthSky, поэтому срок ограничен:
# заблокированный пользователь потеряет доступ не позже чем через REFRESH_TTL_S,
# а админ с понижённой ролью - через ADMIN_REFRESH_TTL_S (роль перечитывается при новом входе).
REFRESH_TTL_S = int(os.environ.get("SKYMIDI_REFRESH_TTL_S", 7 * 24 * 3600))
ADMIN_REFRESH_TTL_S = int(os.environ.get("SKYMIDI_ADMIN_REFRESH_TTL_S", 24 * 3600))
STATE_TTL_S = 600
# Запрос к OAuthSky не должен висеть дольше этого
HTTP_TIMEOUT_S = 10


class AuthError(Exception):
    """Ошибка обмена кода или ответа OAuthSky. Текст только для лога."""


def oauth_config() -> Optional[Dict[str, str]]:
    """Настройки клиента из окружения или None, если вход не настроен полностью."""
    env = os.environ
    url = (env.get("SKYMIDI_OAUTHSKY_URL") or "").rstrip("/")
    client_id = env.get("SKYMIDI_OAUTHSKY_CLIENT_ID") or ""
    secret = env.get("SKYMIDI_OAUTHSKY_CLIENT_SECRET") or ""
    redirect = env.get("SKYMIDI_OAUTHSKY_REDIRECT_URI") or ""
    if not (url and client_id and secret and redirect):
        return None
    return {
        "url": url,
        # Для обмена кода можно ходить во внутренний адрес, минуя Caddy
        "internal_url": (env.get("SKYMIDI_OAUTHSKY_INTERNAL_URL") or url).rstrip("/"),
        "client_id": client_id,
        "client_secret": secret,
        "redirect_uri": redirect,
    }


def new_token() -> str:
    """Случайный токен для state, сессии и refresh."""
    return secrets.token_urlsafe(32)


def _hash(token: str) -> str:
    """Хеш токена для хранения в базе: сам токен в БД не попадает."""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def safe_return_to(raw: Optional[str]) -> str:
    """Куда вернуть пользователя после входа: только путь внутри сайта."""
    if not raw or len(raw) > 200:
        return "/"
    # Запрещаем «//host», обратные слеши и управляющие символы: иначе будет open redirect
    if not raw.startswith("/") or raw.startswith("//") or "\\" in raw or any(ord(c) < 32 for c in raw):
        return "/"
    return raw


def authorize_url(cfg: Dict[str, str], state: str) -> str:
    """Адрес /authorize на OAuthSky, куда отправляем браузер."""
    query = urlencode({
        "client_id": cfg["client_id"],
        "redirect_uri": cfg["redirect_uri"],
        "response_type": "code",
        "state": state,
    })
    return f"{cfg['url']}/authorize?{query}"


def exchange_code(cfg: Dict[str, str], code: str) -> Dict[str, Any]:
    """Меняет code на профиль пользователя. Бросает AuthError при любом сбое."""
    payload = {
        "grant_type": "authorization_code",
        "code": code,
        "client_id": cfg["client_id"],
        "client_secret": cfg["client_secret"],
        "redirect_uri": cfg["redirect_uri"],
    }
    try:
        resp = requests.post(f"{cfg['internal_url']}/api/auth/token", json=payload, timeout=HTTP_TIMEOUT_S)
    except requests.RequestException as exc:
        raise AuthError(f"нет связи с OAuthSky: {exc.__class__.__name__}") from exc
    if resp.status_code != 200:
        raise AuthError(f"OAuthSky ответил {resp.status_code}")
    try:
        user = resp.json().get("user") or {}
    except ValueError as exc:
        raise AuthError("ответ OAuthSky не JSON") from exc
    if not isinstance(user.get("id"), int) or user.get("blocked"):
        raise AuthError("пользователь не получен или заблокирован")
    return user


def _public(row: Dict[str, Any]) -> Dict[str, Any]:
    """Пользователь для кода приложения: внутренний id, логин, роль."""
    return {"id": row["id"], "login": row["login"], "role": row["role"], "is_admin": row["role"] == "admin"}


def upsert_user(conn, oauth_user: Dict[str, Any]) -> Dict[str, Any]:
    """Создаёт или обновляет пользователя по его id в OAuthSky. Роль берётся оттуда."""
    row = conn.execute(
        """
        INSERT INTO users (oauthsky_user_id, login, role, last_login_at)
        VALUES (%s, %s, %s, now())
        ON CONFLICT (oauthsky_user_id) DO UPDATE
            SET login = EXCLUDED.login, role = EXCLUDED.role, last_login_at = now()
        RETURNING id, login, role
        """,
        (oauth_user["id"], str(oauth_user.get("login") or "user")[:64], str(oauth_user.get("role") or "user")[:32]),
    ).fetchone()
    return _public(row)


def issue_session(conn, user_id: int, user_agent: str, ip: str, is_admin: bool = False) -> Tuple[str, str]:
    """Новая пара сессия + refresh для устройства. Остальные устройства не трогаем."""
    session, refresh = new_token(), new_token()
    refresh_ttl = ADMIN_REFRESH_TTL_S if is_admin else REFRESH_TTL_S
    conn.execute(
        """
        INSERT INTO sessions (user_id, session_hash, refresh_hash, expires_at, refresh_expires_at, user_agent, ip)
        VALUES (%s, %s, %s, now() + make_interval(secs => %s), now() + make_interval(secs => %s), %s, %s)
        """,
        (user_id, _hash(session), _hash(refresh), SESSION_TTL_S, refresh_ttl,
         user_agent[:300], ip[:64]),
    )
    return session, refresh


def user_by_session(conn, session: str) -> Optional[Dict[str, Any]]:
    """Пользователь по действующей сессии или None."""
    row = conn.execute(
        """
        SELECT u.id, u.login, u.role FROM sessions s JOIN users u ON u.id = s.user_id
        WHERE s.session_hash = %s AND NOT s.revoked AND s.expires_at > now()
        """,
        (_hash(session),),
    ).fetchone()
    if row is None:
        return None
    conn.execute("UPDATE sessions SET last_seen_at = now() WHERE session_hash = %s", (_hash(session),))
    return _public(row)


def rotate_refresh(conn, refresh: str, user_agent: str, ip: str) -> Optional[Tuple[Dict[str, Any], str, str]]:
    """Меняет refresh на новую пару. Возвращает (пользователь, сессия, refresh) или None."""
    row = conn.execute(
        """
        SELECT s.id, u.id AS uid, u.login, u.role FROM sessions s JOIN users u ON u.id = s.user_id
        WHERE s.refresh_hash = %s AND NOT s.revoked AND s.refresh_expires_at > now()
          AND s.created_at + make_interval(secs => CASE WHEN u.role = 'admin' THEN %s ELSE %s END) > now()
        FOR UPDATE OF s
        """,
        (_hash(refresh), ADMIN_REFRESH_TTL_S, REFRESH_TTL_S),
    ).fetchone()
    if row is None:
        return None
    session, new_refresh = new_token(), new_token()
    conn.execute(
        """
        UPDATE sessions SET session_hash = %s, refresh_hash = %s,
            expires_at = now() + make_interval(secs => %s), last_seen_at = now(),
            user_agent = %s, ip = %s
        WHERE id = %s
        """,
        (_hash(session), _hash(new_refresh), SESSION_TTL_S, user_agent[:300], ip[:64], row["id"]),
    )
    user = _public({"id": row["uid"], "login": row["login"], "role": row["role"]})
    return user, session, new_refresh


def revoke(conn, token: str) -> None:
    """Отзывает сессию по любому из её токенов (сессия или refresh)."""
    conn.execute(
        "UPDATE sessions SET revoked = true WHERE session_hash = %s OR refresh_hash = %s",
        (_hash(token), _hash(token)),
    )


def token_hash(token: str) -> str:
    """Публичный хеш токена: нужен, чтобы сравнить текущую сессию браузера со строкой в базе."""
    return _hash(token)


def list_sessions(conn, user_id: int, keep_hash: str) -> List[Dict[str, Any]]:
    """Активные устройства пользователя. current = True для сессии, с которой открыт кабинет."""
    rows = conn.execute(
        """
        SELECT id, user_agent, ip, created_at, last_seen_at, refresh_expires_at,
               (session_hash = %s) AS current
        FROM sessions
        WHERE user_id = %s AND NOT revoked AND refresh_expires_at > now()
        ORDER BY last_seen_at DESC
        """,
        (keep_hash, user_id),
    ).fetchall()
    return [dict(r) for r in rows]


def revoke_session(conn, user_id: int, session_id: int) -> bool:
    """Отзывает одно устройство. Чужие сессии не трогает: user_id обязателен в условии."""
    cur = conn.execute(
        "UPDATE sessions SET revoked = true WHERE id = %s AND user_id = %s AND NOT revoked",
        (session_id, user_id),
    )
    return cur.rowcount == 1


def revoke_other_sessions(conn, user_id: int, keep_hash: str) -> int:
    """Отзывает все устройства пользователя, кроме текущего. Возвращает число отозванных."""
    cur = conn.execute(
        "UPDATE sessions SET revoked = true WHERE user_id = %s AND NOT revoked AND session_hash <> %s",
        (user_id, keep_hash),
    )
    return cur.rowcount
