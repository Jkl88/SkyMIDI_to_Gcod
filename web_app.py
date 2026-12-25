"""Веб-интерфейс: MIDI -> G-code для Flashforge Adventurer 5M (Z-Mod).

Запуск для разработки:  python web_app.py  (порт 8000)
Продакшн:               waitress (см. deploy/skymidi.service)

Доступ:
- Конвертер открыт всем: свой MIDI с компьютера, без сохранения на сервере.
- Вход через OAuthSky (skymidi_auth.py). Вошедшие видят вкладку «MIDI-файлы»,
  загружают и удаляют свои файлы и сохраняют настройки (skymidi_db.py).
- Библиотека (library.py): общие файлы из папки и папки пользователей.
- Готовый G-code держится в памяти задания до скачивания (не дольше 30 мин).
"""

from __future__ import annotations

import dataclasses
from datetime import datetime, timezone
import hashlib
import hmac
import ipaddress
import json
import logging
import math
import os
import re
import threading
import time
import uuid
from contextlib import contextmanager
from typing import Any, Dict, Optional, Tuple
from urllib.parse import urlencode, urlsplit

from flask import Flask, Response, g, jsonify, redirect, request, send_from_directory
from psycopg.types.json import Jsonb
from werkzeug.exceptions import RequestEntityTooLarge

import library
import skymidi_auth as auth
import skymidi_db as db
from midi2gcode import (
    CONVERT_DEADLINE_S, MAX_CUSTOM_GCODE_CHARS, _CUSTOM_GCODE_RE,
    Config, ConvertTimeout, Stats, convert_bytes, parse_midi,
)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
STATIC_DIR = os.path.join(BASE_DIR, "web")

# Лимит загрузки MIDI, байт. Типичный MIDI весит единицы-десятки КБ.
MAX_UPLOAD_BYTES = int(os.environ.get("MAX_UPLOAD_BYTES", 256 * 1024))
# Готовый G-code живёт в памяти не дольше этого срока (с)
RESULT_TTL_S = int(os.environ.get("SKYMIDI_TTL_S", 30 * 60))
# Общий предел памяти под готовый G-code
MAX_RESULTS_BYTES = int(os.environ.get("SKYMIDI_MAX_RESULTS_BYTES", 64 * 1024 * 1024))
# Память готовых результатов на одного клиента: один клиент не занимает всё
MAX_RESULTS_PER_CLIENT_BYTES = int(os.environ.get("SKYMIDI_MAX_RESULTS_PER_CLIENT_BYTES", 16 * 1024 * 1024))
# Загрузки в библиотеку на одного пользователя за окно UPLOAD_WINDOW_S
UPLOAD_WINDOW_S = 3600
MAX_UPLOADS_PER_CLIENT = int(os.environ.get("SKYMIDI_MAX_UPLOADS_PER_CLIENT", 30))
MAX_UPLOAD_BYTES_PER_CLIENT = int(os.environ.get("SKYMIDI_MAX_UPLOAD_BYTES_PER_CLIENT", 4 * 1024 * 1024))
# Один G-code больше этого не сохраняем (защита от огромных мелодий)
MAX_GCODE_BYTES = int(os.environ.get("SKYMIDI_MAX_GCODE_BYTES", 8 * 1024 * 1024))
# В проде за HTTPS cookie помечаются Secure; локально (http) выключаем переменной
COOKIE_SECURE = os.environ.get("SKYMIDI_COOKIE_SECURE", "1") == "1"
# Сколько конвертаций одновременно держат память (G-code строится целиком)
_CONVERT_SLOTS = threading.BoundedSemaphore(int(os.environ.get("SKYMIDI_CONVERT_SLOTS", 2)))
# Клиенты, у которых сейчас идёт тяжёлая работа: не больше одной на клиента
_INFLIGHT: set = set()
_INFLIGHT_LOCK = threading.Lock()

log = logging.getLogger("skymidi")


class _Busy(Exception):
    def __init__(self, msg: str, code: int):
        super().__init__(msg)
        self.msg = msg
        self.code = code


def _acquire_work(owner: str) -> None:
    """Занимает слот и отмечает клиента как занятого. Иначе _Busy."""
    with _INFLIGHT_LOCK:
        if owner in _INFLIGHT:
            raise _Busy("Предыдущая операция ещё идёт", 429)
        if not _CONVERT_SLOTS.acquire(blocking=False):
            raise _Busy("Сервер занят, попробуйте через минуту", 503)
        _INFLIGHT.add(owner)


def _release_work(owner: str) -> None:
    with _INFLIGHT_LOCK:
        _INFLIGHT.discard(owner)
    _CONVERT_SLOTS.release()


@contextmanager
def _work_slot(owner: str):
    """Общий шлюз для разбора MIDI: слот + один запрос на клиента."""
    _acquire_work(owner)
    try:
        yield
    finally:
        _release_work(owner)


# Фоновые задания конвертации: id -> состояние. Только в памяти.
_JOBS: Dict[str, Dict[str, Any]] = {}
_JOBS_LOCK = threading.Lock()
# Лимиты реестра: ошибки живут недолго, готовые результаты — RESULT_TTL_S
MAX_JOBS = 200
MAX_JOBS_PER_CLIENT = 10
FINISHED_JOB_TTL_S = 120
# Секрет для хеширования владельцев: ID клиентов в памяти не видны и не обратимы
_OWNER_KEY = os.urandom(32)
_JOB_ID_RE = re.compile(r"^[0-9a-f]{32}$")

app = Flask(__name__, static_folder=None)
app.config["MAX_CONTENT_LENGTH"] = MAX_UPLOAD_BYTES

_FIELDS = {f.name: f for f in dataclasses.fields(Config)}
_DEFAULT_CFG = Config()
# Поля настроек: типы берём из Config, чтобы не дублировать список
_NUMERIC_KEYS = {n for n in _FIELDS if isinstance(getattr(_DEFAULT_CFG, n), (int, float))
                 and not isinstance(getattr(_DEFAULT_CFG, n), bool)}
_BOOL_KEYS = {n for n in _FIELDS if isinstance(getattr(_DEFAULT_CFG, n), bool)}
_TEXT_KEYS = {n for n in _FIELDS if isinstance(getattr(_DEFAULT_CFG, n), str)}


# ---------- Work-задания и результаты в памяти ----------

def _prune_jobs(now: float) -> None:
    """Вызывать под _JOBS_LOCK: убирает устаревшие задания и результаты."""
    for job_id, job in list(_JOBS.items()):
        age = now - job["created"]
        status = job["status"]
        if status == "error" and age > FINISHED_JOB_TTL_S:
            del _JOBS[job_id]
        elif status in ("done", "running") and age > RESULT_TTL_S:
            del _JOBS[job_id]


def _results_bytes_locked(owner: Optional[str] = None) -> int:
    """Вызывать под _JOBS_LOCK: память готовых G-code (всего или одного клиента)."""
    return sum(len(j["result"]["payload"]) for j in _JOBS.values()
               if j.get("result") and (owner is None or j["owner"] == owner))


# Загрузки в библиотеку по пользователям: ключ -> [(время, байты), ...]. В памяти, сбрасывается при рестарте.
_UPLOADS: Dict[str, list] = {}
_UPLOADS_LOCK = threading.Lock()


def _upload_budget_error(key: str, size: int) -> Optional[Tuple[str, int]]:
    """Не даёт одному пользователю заливать библиотеку без предела. Учитывает успешную загрузку."""
    now = time.time()
    with _UPLOADS_LOCK:
        recent = [(t, b) for t, b in _UPLOADS.get(key, []) if now - t < UPLOAD_WINDOW_S]
        _UPLOADS[key] = recent
        if len(recent) >= MAX_UPLOADS_PER_CLIENT or sum(b for _, b in recent) + size > MAX_UPLOAD_BYTES_PER_CLIENT:
            return "Слишком много загрузок, попробуйте позже", 429
    return None


def _record_upload(key: str, size: int) -> None:
    with _UPLOADS_LOCK:
        _UPLOADS.setdefault(key, []).append((time.time(), size))


def _reserve_job(job_id: str, owner: str) -> Optional[Tuple[str, int]]:
    """Регистрирует задание, если есть место. Возвращает ошибку (текст, код) или None."""
    now = time.time()
    with _JOBS_LOCK:
        _prune_jobs(now)
        if len(_JOBS) >= MAX_JOBS:
            return "Слишком много заданий, попробуйте позже", 503
        if sum(1 for v in _JOBS.values() if v["owner"] == owner) >= MAX_JOBS_PER_CLIENT:
            return "Слишком много заданий от вас, дождитесь готовых", 429
        _JOBS[job_id] = {"owner": owner, "status": "running", "progress": 0.0,
                         "created": now, "result": None, "error": None}
    return None


def cleanup_expired() -> None:
    with _JOBS_LOCK:
        _prune_jobs(time.time())


# ---------- Клиенты и пользователи ----------

def _normalize_ip(raw: str) -> str:
    """Приводит адрес к ключу клиента: IPv4-mapped -> IPv4, IPv6 -> /64."""
    try:
        ip = ipaddress.ip_address(raw.strip())
    except ValueError:
        return "unknown"
    if ip.version == 6:
        if ip.ipv4_mapped is not None:
            return str(ip.ipv4_mapped)
        # Один провайдер выдаёт целый /64: считаем всё /64 одним клиентом
        return str(ipaddress.ip_network(f"{ip}/64", strict=False).network_address)
    return str(ip)


def _client_ip() -> str:
    """Адрес клиента. За Caddy берём X-Real-IP, но только от локального прокси."""
    ip = request.remote_addr or ""
    if ip in ("127.0.0.1", "::1"):
        ip = request.headers.get("X-Real-IP", ip)
    return ip


def _client_key() -> str:
    """Хеш клиента для заданий и слотов (без привязки к логину)."""
    key = _normalize_ip(_client_ip())
    return hmac.new(_OWNER_KEY, key.encode(), hashlib.sha256).hexdigest()[:24]


def current_user() -> Optional[Dict[str, Any]]:
    """Вошедший пользователь или None. Истёкшую сессию обновляем по refresh-cookie."""
    if "user" in g:
        return g.user
    g.user = None
    if db.db_url() is None:
        return None
    session = request.cookies.get(auth.COOKIE_SESSION, "")
    refresh = request.cookies.get(auth.COOKIE_REFRESH, "")
    if not session and not refresh:
        return None
    ua = request.headers.get("User-Agent", "")
    try:
        with db.connect() as conn:
            user = auth.user_by_session(conn, session) if session else None
            if user is None and refresh:
                rotated = auth.rotate_refresh(conn, refresh, ua, _client_ip())
                if rotated is not None:
                    user, new_session, new_refresh = rotated
                    g.new_tokens = (new_session, new_refresh)
    except Exception:  # noqa: BLE001 - база недоступна: работаем как для анонима
        log.exception("Ошибка проверки сессии")
        user = None
    g.user = user
    return user


def _require_user():
    """(пользователь, None) или (None, ответ 401)."""
    user = current_user()
    if user is None:
        return None, (jsonify(error="Войдите через SkyKraft, чтобы пользоваться этим"), 401)
    return user, None


def _set_session_cookies(resp: Response, session: str, refresh: str) -> None:
    resp.set_cookie(auth.COOKIE_SESSION, session, max_age=auth.SESSION_TTL_S, httponly=True,
                    samesite="Lax", secure=COOKIE_SECURE, path="/")
    resp.set_cookie(auth.COOKIE_REFRESH, refresh, max_age=auth.REFRESH_TTL_S, httponly=True,
                    samesite="Lax", secure=COOKIE_SECURE, path="/")


def _clear_auth_cookies(resp: Response) -> None:
    resp.delete_cookie(auth.COOKIE_SESSION, path="/")
    resp.delete_cookie(auth.COOKIE_REFRESH, path="/")
    resp.delete_cookie(auth.COOKIE_STATE, path=auth.COOKIE_PATH_STATE)


# ---------- Параметры ----------

def config_from_form(raw: Optional[str]) -> Config:
    """Собирает Config из JSON-строки формы, отбрасывая неизвестные поля."""
    if not raw:
        return Config()
    try:
        data: Dict[str, Any] = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError("Параметры переданы не в формате JSON") from exc
    if not isinstance(data, dict):
        raise ValueError("Параметры должны быть объектом JSON")

    values: Dict[str, Any] = {}
    for name, value in data.items():
        if name not in _FIELDS:
            raise ValueError(f"Неизвестный параметр: {name}")
        default = getattr(Config(), name)
        if isinstance(default, str):
            if not isinstance(value, str):
                raise ValueError(f"Параметр {name} должен быть текстом")
            values[name] = value
        elif isinstance(default, bool):
            if not isinstance(value, bool):
                raise ValueError(f"Параметр {name} должен быть true или false")
            values[name] = value
        else:
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ValueError(f"Параметр {name} должен быть числом")
            try:
                num = float(value)
            except OverflowError as exc:
                raise ValueError(f"Параметр {name} слишком большой") from exc
            if not math.isfinite(num):
                raise ValueError(f"Параметр {name} должен быть конечным числом")
            values[name] = num
    cfg = Config(**values)
    cfg.validate()
    return cfg


def clean_settings(raw: Any) -> Dict[str, Any]:
    """Проверяет типы настроек для сохранения. Диапазоны проверяются при конвертации."""
    if not isinstance(raw, dict):
        raise ValueError("Настройки должны быть объектом JSON")
    out: Dict[str, Any] = {}
    for name, value in raw.items():
        if name in _NUMERIC_KEYS:
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(float(value)):
                raise ValueError(f"Параметр {name} должен быть конечным числом")
            out[name] = float(value)
        elif name in _BOOL_KEYS:
            if not isinstance(value, bool):
                raise ValueError(f"Параметр {name} должен быть true или false")
            out[name] = value
        elif name in _TEXT_KEYS:
            if not isinstance(value, str) or len(value) > MAX_CUSTOM_GCODE_CHARS:
                raise ValueError(f"Поле {name} слишком длинное или не текст")
            if not _CUSTOM_GCODE_RE.match(value):
                raise ValueError(f"Поле {name}: только латиница, цифры и знаки ASCII")
            out[name] = value
        else:
            raise ValueError(f"Неизвестный параметр: {name}")
    return out


# ---------- Страницы и служебное ----------

@app.before_request
def _before():
    if request.path.startswith("/api/"):
        cleanup_expired()


@app.after_request
def _apply_cookies(resp: Response) -> Response:
    tokens = g.get("new_tokens")
    if tokens:
        _set_session_cookies(resp, *tokens)
    return resp


@app.errorhandler(RequestEntityTooLarge)
def _too_large(_exc):
    return jsonify(error=f"Файл больше {MAX_UPLOAD_BYTES // 1024} КБ"), 413


@app.get("/")
def index():
    return send_from_directory(STATIC_DIR, "index.html")


@app.get("/<path:filename>")
def static_files(filename: str):
    return send_from_directory(STATIC_DIR, filename)


@app.get("/healthz")
def healthz():
    return jsonify(status="ok")


@app.get("/api/defaults")
def defaults():
    return jsonify(dataclasses.asdict(Config()))


# ---------- Вход через OAuthSky ----------

@app.get("/api/auth/config")
def auth_config():
    cfg = auth.oauth_config()
    enabled = cfg is not None and db.db_url() is not None
    # Выход закрывает и сессию OAuthSky, иначе следующий вход войдёт под тем же пользователем.
    # Возврат на наш сайт OAuthSky разрешит только если origin добавлен в service_public_origins.
    logout_url = None
    if enabled:
        origin = urlsplit(cfg["redirect_uri"])
        back = f"{origin.scheme}://{origin.netloc}/"
        logout_url = f"{cfg['url']}/logout?{urlencode({'return_to': back})}"
    return jsonify(enabled=enabled, logout_url=logout_url)


@app.get("/api/auth/oauthsky/start")
def oauthsky_start():
    cfg = auth.oauth_config()
    if cfg is None:
        return jsonify(error="Вход через SkyKraft не настроен"), 503
    return_to = auth.safe_return_to(request.args.get("return_to"))
    state = auth.new_token()
    resp = redirect(auth.authorize_url(cfg, state), code=302)
    # State и адрес возврата в одной HTTP-only cookie, живёт STATE_TTL_S
    resp.set_cookie(auth.COOKIE_STATE, json.dumps({"s": state, "rt": return_to}),
                    max_age=auth.STATE_TTL_S, httponly=True, samesite="Lax",
                    secure=COOKIE_SECURE, path=auth.COOKIE_PATH_STATE)
    return resp


def _login_failed(code: str):
    """Возврат на главную с кодом ошибки; cookie входа сбрасываем."""
    resp = redirect(f"/?oauthsky_error={code}", code=302)
    resp.delete_cookie(auth.COOKIE_STATE, path=auth.COOKIE_PATH_STATE)
    return resp


@app.get("/api/auth/oauthsky/callback")
def oauthsky_callback():
    cfg = auth.oauth_config()
    if cfg is None or db.db_url() is None:
        return _login_failed("disabled")
    if request.args.get("error"):
        return _login_failed("denied")
    try:
        saved = json.loads(request.cookies.get(auth.COOKIE_STATE, "") or "{}")
    except ValueError:
        return _login_failed("invalid_state")
    received = request.args.get("state", "")
    # QR-вход: устройство B без cookie, достаточно подписанного state от нашего сервера
    qr_payload = auth.read_qr_state(cfg, received)
    if qr_payload is not None:
        # Одноразовый state: повторное использование отклоняем
        if not auth.consume_nonce(str(qr_payload.get("n", "")), int(qr_payload.get("exp") or 0)):
            return _login_failed("invalid_state")
        return_to_raw = qr_payload.get("rt")
    else:
        # Обычный вход: state из cookie и из запроса должны совпадать, иначе code можно подсунуть чужой
        expected = saved.get("s") if isinstance(saved, dict) else None
        if (not isinstance(expected, str) or not expected or not received
                or not hmac.compare_digest(expected.encode("utf-8"), received.encode("utf-8"))):
            return _login_failed("invalid_state")
        return_to_raw = saved.get("rt")
    code = request.args.get("code", "")
    if not code:
        return _login_failed("no_code")
    try:
        oauth_user = auth.exchange_code(cfg, code)
    except auth.AuthError as exc:
        log.warning("Обмен кода OAuthSky не удался: %s", exc)
        return _login_failed("exchange_failed")
    if qr_payload is not None:
        # QR должен отсканировать тот же аккаунт, который его создал
        if int(oauth_user["id"]) != qr_payload["uid"]:
            return _login_failed("invalid_state")
        # Cookie не ставим: вход завершит страница подтверждения на этом устройстве
        token = auth.make_confirm_token(cfg, oauth_user, return_to_raw or "/")
        # Токен уходит в HttpOnly-cookie этого браузера, а не в URL: в логах и истории его нет
        resp = redirect("/?qr_confirm=1", code=302)
        resp.delete_cookie(auth.COOKIE_STATE, path=auth.COOKIE_PATH_STATE)
        resp.set_cookie(auth.COOKIE_QR, token, max_age=auth.CONFIRM_TTL_S, httponly=True,
                        samesite="Lax", secure=COOKIE_SECURE, path=auth.COOKIE_PATH_QR)
        return resp
    try:
        with db.connect() as conn:
            user = auth.upsert_user(conn, oauth_user)
            session, refresh = auth.issue_session(conn, user["id"], request.headers.get("User-Agent", ""), _client_ip(),
                                                    is_admin=user["is_admin"])
    except Exception:  # noqa: BLE001
        log.exception("Не удалось сохранить вход")
        return _login_failed("server_error")
    return_to = auth.safe_return_to(return_to_raw)
    sep = "&" if "?" in return_to else "?"
    resp = redirect(f"{return_to}{sep}oauthsky=1", code=302)
    _set_session_cookies(resp, session, refresh)
    resp.delete_cookie(auth.COOKIE_STATE, path=auth.COOKIE_PATH_STATE)
    return resp


def _qr_token_from_cookie():
    """Токен подтверждения из cookie этого браузера (в URL и в JS он не попадает)."""
    cfg = auth.oauth_config()
    if cfg is None:
        return None, None
    return cfg, auth.read_confirm_token(cfg, request.cookies.get(auth.COOKIE_QR, ""))


def _clear_qr_cookie(resp):
    resp.delete_cookie(auth.COOKIE_QR, path=auth.COOKIE_PATH_QR)
    return resp


@app.get("/api/auth/qr/pending")
def auth_qr_pending():
    """Логин, за который ждём подтверждения. Токен отдаём только как логин, без самого токена."""
    cfg, payload = _qr_token_from_cookie()
    if payload is None:
        return jsonify(error="Запрос входа не найден или устарел"), 404
    return jsonify(login=payload["login"])


@app.post("/api/auth/qr/confirm")
def auth_qr_confirm():
    """Подтверждение входа по QR на устройстве, куда пришёл QR. Только JSON и cookie этого браузера."""
    if request.get_json(silent=True) is None:
        return jsonify(error="Некорректный запрос"), 400
    cfg, payload = _qr_token_from_cookie()
    if cfg is None or db.db_url() is None:
        return jsonify(error="Вход недоступен"), 503
    if payload is None or not auth.consume_nonce(str(payload.get("n", "")), int(payload.get("exp") or 0)):
        return _clear_qr_cookie(jsonify(error="Запрос входа устарел. Отсканируйте QR ещё раз")), 400
    identity = {"id": payload["id"], "login": payload["login"], "role": payload["role"]}
    try:
        with db.connect() as conn:
            user = auth.upsert_user(conn, identity)
            session, refresh = auth.issue_session(conn, user["id"], request.headers.get("User-Agent", ""),
                                                  _client_ip(), is_admin=user["is_admin"])
    except Exception:  # noqa: BLE001
        log.exception("Не удалось завершить вход по QR")
        return _clear_qr_cookie(jsonify(error="Не удалось войти")), 500
    resp = jsonify(ok=True, login=user["login"], return_to=auth.safe_return_to(payload.get("rt")))
    _set_session_cookies(resp, session, refresh)
    return _clear_qr_cookie(resp)


@app.post("/api/auth/qr/cancel")
def auth_qr_cancel():
    """Отмена: токен аннулируем, чтобы его нельзя было подтвердить позже."""
    if request.get_json(silent=True) is None:
        return jsonify(error="Некорректный запрос"), 400
    _, payload = _qr_token_from_cookie()
    if payload is not None:
        auth.consume_nonce(str(payload.get("n", "")), int(payload.get("exp") or 0))
    return _clear_qr_cookie(jsonify(ok=True))


@app.get("/api/auth/me")
def auth_me():
    user, err = _require_user()
    if err:
        return err
    return jsonify(login=user["login"], role=user["role"], is_admin=user["is_admin"])


@app.post("/api/auth/logout")
def auth_logout():
    for name in (auth.COOKIE_SESSION, auth.COOKIE_REFRESH):
        token = request.cookies.get(name, "")
        if token and db.db_url():
            with db.connect() as conn:
                auth.revoke(conn, token)
    resp = jsonify(ok=True)
    _clear_auth_cookies(resp)
    return resp


# ---------- Личный кабинет ----------

def _oauthsky_user_id(user_id: int) -> Optional[int]:
    with db.connect() as conn:
        row = conn.execute("SELECT oauthsky_user_id FROM users WHERE id = %s", (user_id,)).fetchone()
    return row["oauthsky_user_id"] if row else None


# Не больше QR_CREATE_LIMIT создаваний за QR_CREATE_WINDOW_S на пользователя
QR_CREATE_LIMIT = 10
QR_CREATE_WINDOW_S = 600
_QR_CREATES: Dict[int, list] = {}


def _qr_create_allowed(user_id: int) -> bool:
    now = time.time()
    with _JOBS_LOCK:
        times = [t for t in _QR_CREATES.get(user_id, []) if now - t < QR_CREATE_WINDOW_S]
        if len(times) >= QR_CREATE_LIMIT:
            _QR_CREATES[user_id] = times
            return False
        times.append(now)
        _QR_CREATES[user_id] = times
        return True


@app.post("/api/account/qr")
def account_qr_create():
    """QR для входа на другом устройстве. Картинку показываем в кабинете, без перехода на портал."""
    user, err = _require_user()
    if err:
        return err
    cfg = auth.oauth_config()
    if cfg is None or not cfg["service_secret"] or not cfg["service_url"]:
        return jsonify(error="QR-вход пока недоступен"), 503
    if not _qr_create_allowed(user["id"]):
        return jsonify(error="Слишком много QR-кодов. Подождите немного"), 429
    oid = _oauthsky_user_id(user["id"])
    if not oid:
        return jsonify(error="Аккаунт не связан с SkyKraft"), 409
    try:
        link = auth.create_qr_link(cfg, oid, auth.make_qr_state(cfg, oid, "/"))
    except auth.AuthError as exc:
        log.warning("Не удалось создать QR: %s", exc)
        return jsonify(error="Не удалось создать QR, попробуйте позже"), 502
    # login_url (с токеном в открытом виде) наружу не отдаём: в картинке он уже есть
    return jsonify(id=link.get("id"), qr_image_data_url=link.get("qr_image_data_url"),
                   expires_at=_utc_iso(link.get("expires_at")), ttl_seconds=link.get("ttl_seconds"))


def _utc_iso(value: Any) -> Optional[str]:
    """Срок в UTC с суффиксом Z. OAuthSky отдаёт наивное UTC-время, браузер прочитал бы его как местное."""
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


@app.get("/api/account/qr/<int:link_id>")
def account_qr_status(link_id: int):
    user, err = _require_user()
    if err:
        return err
    cfg = auth.oauth_config()
    oid = _oauthsky_user_id(user["id"]) if cfg else None
    if cfg is None or not oid or not cfg["service_secret"]:
        return jsonify(error="QR-вход пока недоступен"), 503
    try:
        status = auth.qr_link_status(cfg, oid, link_id)
    except auth.AuthError as exc:
        log.warning("Не удалось проверить QR: %s", exc)
        return jsonify(error="Не удалось проверить QR"), 502
    return jsonify(status=status)

def _current_session_hash() -> str:
    """Хеш сессии текущего браузера. После обновления берём новую пару из g.new_tokens."""
    token = g.new_tokens[0] if "new_tokens" in g else request.cookies.get(auth.COOKIE_SESSION, "")
    return auth.token_hash(token) if token else ""


def _portal_url() -> Optional[str]:
    cfg = auth.oauth_config()
    return f"{cfg['url']}/lk" if cfg else None


def _session_out(row: Dict[str, Any]) -> Dict[str, Any]:
    def iso(v):
        return v.isoformat() if v else None
    return {
        "id": row["id"],
        "user_agent": row["user_agent"] or "",
        "ip": row["ip"] or "",
        "created_at": iso(row["created_at"]),
        "last_seen_at": iso(row["last_seen_at"]),
        "expires_at": iso(row["refresh_expires_at"]),
        "current": bool(row["current"]),
    }


@app.get("/api/account")
def account_get():
    user, err = _require_user()
    if err:
        return err
    with db.connect() as conn:
        profile = conn.execute(
            "SELECT login, role, created_at, last_login_at FROM users WHERE id = %s", (user["id"],)
        ).fetchone()
        rows = auth.list_sessions(conn, user["id"], _current_session_hash())
    return jsonify(
        profile={
            "login": profile["login"],
            "role": profile["role"],
            "is_admin": user["is_admin"],
            "created_at": profile["created_at"].isoformat(),
            "last_login_at": profile["last_login_at"].isoformat() if profile["last_login_at"] else None,
        },
        sessions=[_session_out(r) for r in rows],
        # QR-вход и портальные сессии управляются на портале OAuthSky
        portal_url=_portal_url(),
    )


@app.delete("/api/account/sessions/<int:session_id>")
def account_revoke_session(session_id: int):
    user, err = _require_user()
    if err:
        return err
    keep = _current_session_hash()
    with db.connect() as conn:
        row = conn.execute(
            "SELECT session_hash FROM sessions WHERE id = %s AND user_id = %s", (session_id, user["id"])
        ).fetchone()
        if row is None or not auth.revoke_session(conn, user["id"], session_id):
            return jsonify(error="Сессия не найдена"), 404
    resp = jsonify(ok=True, current=row["session_hash"] == keep)
    # Завершили сессию этого браузера: сбрасываем его cookie, как при выходе
    if row["session_hash"] == keep:
        _clear_auth_cookies(resp)
    return resp


@app.post("/api/account/sessions/revoke-others")
def account_revoke_others():
    user, err = _require_user()
    if err:
        return err
    with db.connect() as conn:
        count = auth.revoke_other_sessions(conn, user["id"], _current_session_hash())
    return jsonify(revoked=count)


# ---------- Настройки пользователя ----------

@app.get("/api/settings")
def settings_get():
    user, err = _require_user()
    if err:
        return err
    with db.connect() as conn:
        row = conn.execute("SELECT data FROM user_settings WHERE user_id = %s", (user["id"],)).fetchone()
    return jsonify(data=row["data"] if row else {})


@app.put("/api/settings")
def settings_put():
    user, err = _require_user()
    if err:
        return err
    try:
        data = clean_settings(request.get_json(silent=True))
    except ValueError as exc:
        return jsonify(error=str(exc)), 400
    with db.connect() as conn:
        # Частичное обновление: новые поля добавляем к сохранённым, остальные не трогаем
        conn.execute(
            """
            INSERT INTO user_settings (user_id, data) VALUES (%s, %s)
            ON CONFLICT (user_id) DO UPDATE
                SET data = user_settings.data || EXCLUDED.data, updated_at = now()
            """,
            (user["id"], Jsonb(data)),
        )
    return jsonify(ok=True)


# ---------- Библиотека MIDI ----------

@app.get("/api/library")
def library_list():
    user, err = _require_user()
    if err:
        return err
    return jsonify(files=library.list_for(user["id"], user["is_admin"]))


@app.post("/api/library")
def library_upload():
    user, err = _require_user()
    if err:
        return err
    upload = request.files.get("midi")
    if upload is None or not upload.filename:
        return jsonify(error="Выберите MIDI-файл"), 400
    data = upload.read()
    if not data.startswith(b"MThd"):
        return jsonify(error="Файл не похож на MIDI"), 400
    budget_key = f"user:{user['id']}"
    budget = _upload_budget_error(budget_key, len(data))
    if budget:
        return jsonify(error=budget[0]), budget[1]
    quota = library.quota_error(len(data), user["id"])
    if quota:
        return jsonify(error=quota[0]), quota[1]
    owner = _client_key()
    try:
        with _work_slot(owner):
            try:  # полная проверка до записи: мусор в библиотеку не пишем
                parse_midi(data, time.monotonic() + CONVERT_DEADLINE_S)
            except ConvertTimeout as exc:
                return jsonify(error=str(exc)), 400
            except Exception:  # noqa: BLE001 - любой сбой разбора = не MIDI
                return jsonify(error="Не удалось разобрать MIDI-файл"), 400
    except _Busy as busy:
        return jsonify(error=busy.msg), busy.code
    try:
        name = library.write_upload(user["id"], upload.filename, data)
    except library.QuotaExceeded as exc:
        return jsonify(error=exc.msg), exc.code
    except ValueError as exc:
        return jsonify(error=str(exc)), 409
    _record_upload(budget_key, len(data))
    return jsonify(id=f"mine/{name}", name=name, scope=library.MINE, size=len(data)), 201


@app.delete("/api/library")
def library_delete():
    user, err = _require_user()
    if err:
        return err
    result = library.delete_item(request.args.get("id", ""), user["id"], user["is_admin"])
    if result == "forbidden":
        return jsonify(error="Общие файлы может удалить только администратор"), 403
    if result == "missing":
        return jsonify(error="Файл не найден"), 404
    return jsonify(ok=True)


# ---------- Конвертация и скачивание ----------

def _stats_dict(stats: Stats) -> Dict[str, Any]:
    return {
        "notes": stats.notes,
        "lines": stats.lines,
        "moves": stats.moves,
        "duration": round(stats.duration, 1),
        "low_max": stats.low_max,
        "mid_max": stats.mid_max,
    }


@app.post("/api/convert")
def convert():
    """Запускает конвертацию в фоне и сразу отвечает job_id (202).

    Файл берётся из библиотеки (поле library = "shared/имя" или "mine/имя",
    только для вошедших) или присылается в поле midi. На диск он не пишется.
    """
    owner = _client_key()
    lib_id = request.form.get("library")
    user = None
    if lib_id:
        user, err = _require_user()
        if err:
            return err
    try:
        _acquire_work(owner)
    except _Busy as busy:
        return jsonify(error=busy.msg), busy.code
    try:
        cfg = config_from_form(request.form.get("config"))
        if lib_id:
            found = library.read_item(lib_id, user["id"])
            if found is None:
                raise ValueError("Файл не найден в библиотеке. Обновите список.")
            data, midi_name = found
        else:
            upload = request.files.get("midi")
            if upload is None or not upload.filename:
                _release_work(owner)
                return jsonify(error="Выберите MIDI-файл"), 400
            data, midi_name = upload.read(), upload.filename
    except ValueError as exc:
        _release_work(owner)
        return jsonify(error=str(exc)), 400
    except Exception:  # noqa: BLE001 - не отдаём клиенту внутренности
        _release_work(owner)
        app.logger.exception("Ошибка подготовки конвертации")
        return jsonify(error="Не удалось конвертировать файл"), 500

    job_id = uuid.uuid4().hex
    busy = _reserve_job(job_id, owner)
    if busy:
        _release_work(owner)
        return jsonify(error=busy[0]), busy[1]
    worker = threading.Thread(target=_run_job, args=(job_id, owner, data, midi_name, cfg), daemon=True)
    try:
        worker.start()
    except RuntimeError:
        _release_work(owner)
        with _JOBS_LOCK:
            _JOBS.pop(job_id, None)
        return jsonify(error="Не удалось запустить конвертацию"), 500
    return jsonify(job_id=job_id), 202


def _run_job(job_id: str, owner: str, data: bytes, midi_name: str, cfg: Config) -> None:
    """Фоновая конвертация. Слот освобождается до того, как задание помечается готовым."""
    outcome: Tuple[str, Any] = ("error", "Не удалось конвертировать файл")
    try:
        def progress(f: float) -> None:
            with _JOBS_LOCK:
                if job_id in _JOBS:
                    _JOBS[job_id]["progress"] = round(f, 3)

        gcode, stats = convert_bytes(data, cfg, progress)
        payload = gcode.encode("ascii")
        if len(payload) > MAX_GCODE_BYTES:
            outcome = ("error", "Мелодия слишком длинная для конвертации")
        else:
            outcome = ("done", {"name": library.safe_name(midi_name) + ".gcode",
                                "stats": _stats_dict(stats), "payload": payload})
    except ValueError as exc:
        outcome = ("error", str(exc))
    except Exception:  # noqa: BLE001 - внутренности в ответ не отдаём
        app.logger.exception("Ошибка конвертации")
    finally:
        _release_work(owner)

    with _JOBS_LOCK:
        job = _JOBS.get(job_id)
        if job is None:
            return
        if outcome[0] == "done":
            size = len(outcome[1]["payload"])
            if _results_bytes_locked(owner) + size > MAX_RESULTS_PER_CLIENT_BYTES:
                job.update(status="error", error="Слишком много готовых файлов от вас. Скачайте их или подождите")
            elif _results_bytes_locked() + size > MAX_RESULTS_BYTES:
                job.update(status="error", error="Сервер занят готовыми файлами, попробуйте позже")
            else:
                job.update(status="done", progress=1.0, result=outcome[1])
        else:
            job.update(status="error", error=outcome[1])


@app.get("/api/jobs/<job_id>")
def job_status(job_id: str):
    """Состояние задания. Видно только владельцу (тот же клиент)."""
    if not _JOB_ID_RE.match(job_id):
        return jsonify(error="Задание не найдено"), 404
    owner = _client_key()
    with _JOBS_LOCK:
        job = _JOBS.get(job_id)
        if job is None or job["owner"] != owner:
            return jsonify(error="Задание не найдено или истекло"), 404
        view: Dict[str, Any] = {"status": job["status"], "progress": job["progress"]}
        if job["status"] == "done":
            view["name"] = job["result"]["name"]
            view["stats"] = job["result"]["stats"]
        elif job["status"] == "error":
            view["error"] = job["error"]
    return jsonify(view)


@app.get("/api/jobs/<job_id>/gcode")
def download_gcode(job_id: str):
    """Отдаёт готовый G-code и сразу удаляет его из памяти сервера."""
    if not _JOB_ID_RE.match(job_id):
        return jsonify(error="Файл не найден или истёк"), 404
    owner = _client_key()
    with _JOBS_LOCK:
        job = _JOBS.get(job_id)
        if job is None or job["owner"] != owner or job["status"] != "done":
            return jsonify(error="Файл не найден или истёк"), 404
        del _JOBS[job_id]
    result = job["result"]
    resp = Response(result["payload"], mimetype="text/plain")
    resp.headers["Content-Disposition"] = f'attachment; filename="{result["name"]}"'
    return resp


@app.delete("/api/jobs/<job_id>")
def discard_job(job_id: str):
    """Отбрасывает задание и его результат (например, после смены параметров)."""
    if not _JOB_ID_RE.match(job_id):
        return jsonify(ok=True)
    owner = _client_key()
    with _JOBS_LOCK:
        job = _JOBS.get(job_id)
        if job is not None and job["owner"] == owner:
            del _JOBS[job_id]
    return jsonify(ok=True)


if __name__ == "__main__":
    app.run(host="127.0.0.1", port=int(os.environ.get("PORT", 8000)), debug=False)
