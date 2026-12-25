"""Веб-интерфейс: MIDI -> G-code для Flashforge Adventurer 5M (Z-Mod).

Запуск для разработки:  python web_app.py  (порт 8000)
Продакшн:               waitress (см. deploy/skymidi.service)

Хранение: загруженные MIDI и готовый G-code лежат во временном каталоге
SKYMIDI_DATA_DIR со случайными ID. Файлы старше TTL (30 мин) удаляются при
каждом запросе к API; G-code удаляется сразу после скачивания.
"""

from __future__ import annotations

import dataclasses
import hashlib
import hmac
import io
import json
import math
import os
import re
import stat
import tempfile
import time
import uuid

import mido
from typing import Any, Dict, Optional, Tuple

from flask import Flask, Response, jsonify, request, send_from_directory
from werkzeug.exceptions import RequestEntityTooLarge

from midi2gcode import Config, Stats, convert_bytes

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
STATIC_DIR = os.path.join(BASE_DIR, "web")

# Лимит загрузки MIDI, байт. Типичный MIDI весит единицы-десятки КБ.
MAX_UPLOAD_BYTES = int(os.environ.get("MAX_UPLOAD_BYTES", 256 * 1024))
# Файлы старше этого возраста (с) удаляются
FILE_TTL_S = int(os.environ.get("SKYMIDI_TTL_S", 30 * 60))
# Общий предел хранимых файлов: защита диска от заполнения
MAX_STORED_FILES = int(os.environ.get("SKYMIDI_MAX_FILES", 500))
# Общий предел байт на диске и предел файлов на одного клиента
MAX_STORED_BYTES = int(os.environ.get("SKYMIDI_MAX_BYTES", 200 * 1024 * 1024))
MAX_FILES_PER_CLIENT = int(os.environ.get("SKYMIDI_MAX_PER_CLIENT", 20))
# Секрет для хеширования владельцев: ID клиентов в хранилище не видны и не обратимы
_OWNER_KEY = os.urandom(32)
# В проде задаётся systemd (StateDirectory). Без переменной берём случайный
# приватный каталог, а не предсказуемый путь в общем /tmp.
DATA_DIR = os.environ.get("SKYMIDI_DATA_DIR") or tempfile.mkdtemp(prefix="skymidi-")
_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)

_ID_RE = re.compile(r"^[0-9a-f]{32}$")

app = Flask(__name__, static_folder=None)
app.config["MAX_CONTENT_LENGTH"] = MAX_UPLOAD_BYTES

_FIELDS = {f.name: f for f in dataclasses.fields(Config)}


# ---------- Хранилище ----------

def _ensure_dir() -> None:
    """Проверяет, что каталог хранения принадлежит нам и не открыт другим."""
    os.makedirs(DATA_DIR, mode=0o700, exist_ok=True)
    st = os.lstat(DATA_DIR)  # lstat: symlink не пройдём
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o077:
        raise RuntimeError("Небезопасный каталог хранения (владелец или права)")


def _read_private(path: str) -> bytes:
    fd = os.open(path, os.O_RDONLY | _NOFOLLOW)
    with os.fdopen(fd, "rb") as f:
        return f.read()


def cleanup_expired() -> int:
    """Удаляет файлы старше FILE_TTL_S. Возвращает число удалённых."""
    _ensure_dir()
    now = time.time()
    removed = 0
    for name in os.listdir(DATA_DIR):
        path = os.path.join(DATA_DIR, name)
        try:
            if now - os.path.getmtime(path) > FILE_TTL_S:
                os.remove(path)
                removed += 1
        except FileNotFoundError:
            pass  # уже удалён параллельным запросом
    return removed


def _stored_bytes() -> int:
    total = 0
    for name in os.listdir(DATA_DIR):
        try:
            total += os.path.getsize(os.path.join(DATA_DIR, name))
        except FileNotFoundError:
            pass
    return total


def _client_key() -> str:
    """Хеш клиента. За Caddy берём X-Real-IP, но только от локального прокси."""
    ip = request.remote_addr or ""
    if ip in ("127.0.0.1", "::1"):
        ip = request.headers.get("X-Real-IP", ip)
    return hmac.new(_OWNER_KEY, ip.encode(), hashlib.sha256).hexdigest()[:24]


def _owned_count(owner: str) -> int:
    count = 0
    for name in os.listdir(DATA_DIR):
        if not name.endswith(".json"):
            continue
        try:
            with open(os.path.join(DATA_DIR, name), "rb") as f:
                if json.loads(f.read().decode("utf-8")).get("owner") == owner:
                    count += 1
        except (OSError, ValueError):
            pass
    return count


def _quota_error(new_bytes: int, owner: str):
    """Возвращает (текст, код) если сохранение нельзя, иначе None."""
    _ensure_dir()
    if len(os.listdir(DATA_DIR)) >= MAX_STORED_FILES or _stored_bytes() + new_bytes > MAX_STORED_BYTES:
        return "Сервер занят, попробуйте через несколько минут", 503
    if _owned_count(owner) >= MAX_FILES_PER_CLIENT:
        return "Слишком много файлов с вашего адреса, подождите до 30 минут", 429
    return None


def _valid_id(item_id: str) -> bool:
    return bool(_ID_RE.match(item_id))


def _write_private(path: str, data: bytes) -> None:
    # O_EXCL: файл создаётся заново; O_NOFOLLOW: не пишем через symlink
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _NOFOLLOW, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(data)


def _write_meta(item_id: str, meta: Dict[str, Any]) -> None:
    _write_private(os.path.join(DATA_DIR, item_id + ".json"),
                   json.dumps(meta, ensure_ascii=False).encode("utf-8"))


def _read_meta(item_id: str) -> Optional[Dict[str, Any]]:
    try:
        return json.loads(_read_private(os.path.join(DATA_DIR, item_id + ".json")).decode("utf-8"))
    except FileNotFoundError:
        return None


def _remove_item(item_id: str, ext: str) -> None:
    for suffix in (ext, ".json"):
        try:
            os.remove(os.path.join(DATA_DIR, item_id + suffix))
        except FileNotFoundError:
            pass


def _safe_name(raw: str, fallback: str = "melody") -> str:
    base = os.path.splitext(os.path.basename(raw or ""))[0]
    cleaned = "".join(c if c.isalnum() or c in "-_" else "_" for c in base)
    return cleaned[:80] or fallback


@app.before_request
def _before():
    if request.path.startswith("/api/"):
        cleanup_expired()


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
        if isinstance(default, bool):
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


# ---------- Страницы и служебное ----------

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


# ---------- MIDI ----------

@app.post("/api/midi")
def upload_midi():
    upload = request.files.get("midi")
    if upload is None or not upload.filename:
        return jsonify(error="Выберите MIDI-файл"), 400
    data = upload.read()
    if not data.startswith(b"MThd"):
        return jsonify(error="Файл не похож на MIDI"), 400
    try:  # полная проверка до сохранения: мусор на диск не пишем
        mido.MidiFile(file=io.BytesIO(data))
    except Exception:  # noqa: BLE001 - любой сбой разбора = не MIDI
        return jsonify(error="Не удалось разобрать MIDI-файл"), 400
    owner = _client_key()
    quota = _quota_error(len(data), owner)
    if quota:
        return jsonify(error=quota[0]), quota[1]

    item_id = uuid.uuid4().hex
    name = _safe_name(upload.filename, "midi") + ".mid"
    _write_private(os.path.join(DATA_DIR, item_id + ".mid"), data)
    _write_meta(item_id, {"name": name, "size": len(data), "created": time.time(), "owner": owner})
    return jsonify(id=item_id, name=name, size=len(data)), 201


@app.get("/api/midi/<item_id>")
def get_midi(item_id: str):
    meta = _read_meta(item_id) if _valid_id(item_id) else None
    if meta is None or not os.path.exists(os.path.join(DATA_DIR, item_id + ".mid")):
        return jsonify(error="Файл не найден или истёк"), 404
    return jsonify(id=item_id, name=meta["name"], size=meta["size"])


@app.delete("/api/midi/<item_id>")
def delete_midi(item_id: str):
    if _valid_id(item_id):
        _remove_item(item_id, ".mid")
    return jsonify(ok=True)


# ---------- Конвертация и скачивание ----------

def _load_midi(item_id: str) -> Tuple[bytes, str]:
    """Возвращает (данные, имя) загруженного ранее MIDI."""
    meta = _read_meta(item_id) if _valid_id(item_id) else None
    path = os.path.join(DATA_DIR, item_id + ".mid")
    if meta is None or not os.path.exists(path):
        raise ValueError("Файл не найден или истёк. Загрузите MIDI заново.")
    return _read_private(path), meta["name"]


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
    try:
        cfg = config_from_form(request.form.get("config"))
        midi_id = request.form.get("midi_id")
        if midi_id:
            data, midi_name = _load_midi(midi_id)
        else:
            upload = request.files.get("midi")
            if upload is None or not upload.filename:
                return jsonify(error="Выберите MIDI-файл"), 400
            data, midi_name = upload.read(), upload.filename
        gcode, stats = convert_bytes(data, cfg)
    except ValueError as exc:
        return jsonify(error=str(exc)), 400
    except Exception:  # noqa: BLE001 - не отдаём клиенту внутренности
        app.logger.exception("Ошибка конвертации")
        return jsonify(error="Не удалось конвертировать файл"), 500

    owner = _client_key()
    payload = gcode.encode("ascii")
    quota = _quota_error(len(payload), owner)
    if quota:
        return jsonify(error=quota[0]), quota[1]
    gid = uuid.uuid4().hex
    out_name = _safe_name(midi_name) + ".gcode"
    _write_private(os.path.join(DATA_DIR, gid + ".gcode"), payload)
    _write_meta(gid, {"name": out_name, "created": time.time(), "owner": owner})
    return jsonify(id=gid, name=out_name, stats=_stats_dict(stats)), 201


@app.get("/api/gcode/<item_id>")
def download_gcode(item_id: str):
    """Отдаёт G-code и сразу удаляет его с сервера."""
    meta = _read_meta(item_id) if _valid_id(item_id) else None
    path = os.path.join(DATA_DIR, item_id + ".gcode")
    if meta is None or not os.path.exists(path):
        return jsonify(error="Файл не найден или истёк"), 404
    body = _read_private(path)
    _remove_item(item_id, ".gcode")
    resp = Response(body, mimetype="text/plain")
    resp.headers["Content-Disposition"] = f'attachment; filename="{meta["name"]}"'
    return resp


@app.delete("/api/gcode/<item_id>")
def delete_gcode(item_id: str):
    if _valid_id(item_id):
        _remove_item(item_id, ".gcode")
    return jsonify(ok=True)


if __name__ == "__main__":
    app.run(host="127.0.0.1", port=int(os.environ.get("PORT", 8000)), debug=False)
