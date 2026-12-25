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
import ipaddress
import json
import math
import os
import re
import stat
import tempfile
import threading
from contextlib import contextmanager
import time
import uuid

from typing import Any, Dict, Optional, Tuple

from flask import Flask, Response, jsonify, request, send_from_directory
from werkzeug.exceptions import RequestEntityTooLarge

from midi2gcode import CONVERT_DEADLINE_S, Config, ConvertTimeout, Stats, convert_bytes, parse_midi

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
MAX_BYTES_PER_CLIENT = int(os.environ.get("SKYMIDI_MAX_BYTES_PER_CLIENT", 30 * 1024 * 1024))
# Один G-code больше этого не сохраняем (защита от огромных мелодий)
MAX_GCODE_BYTES = int(os.environ.get("SKYMIDI_MAX_GCODE_BYTES", 8 * 1024 * 1024))
_KIND_EXT = {"midi": ".mid", "gcode": ".gcode"}
# Сколько конвертаций одновременно держат память (G-code строится целиком)
_CONVERT_SLOTS = threading.BoundedSemaphore(int(os.environ.get("SKYMIDI_CONVERT_SLOTS", 2)))
# Клиенты, у которых сейчас идёт тяжёлая работа: не больше одной на клиента
_INFLIGHT: set = set()
_INFLIGHT_LOCK = threading.Lock()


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


# Фоновые задания конвертации: id -> состояние. Только в памяти, истекают по TTL.
_JOBS: Dict[str, Dict[str, Any]] = {}
_JOBS_LOCK = threading.Lock()
# Лимиты реестра: завершённые задания живут недолго, их число ограничено
MAX_JOBS = 200
MAX_JOBS_PER_CLIENT = 10
FINISHED_JOB_TTL_S = 120


def _prune_jobs(now: float) -> None:
    """Вызывать под _JOBS_LOCK: убирает завершённые задания старше FINISHED_JOB_TTL_S."""
    for job_id in [j for j, v in _JOBS.items()
                   if v["status"] != "running" and now - v["created"] > FINISHED_JOB_TTL_S]:
        del _JOBS[job_id]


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
    """Удаляет файлы старше FILE_TTL_S и старые задания. Возвращает число файлов."""
    _ensure_dir()
    now = time.time()
    with _JOBS_LOCK:
        _prune_jobs(now)
        for job_id in [j for j, v in _JOBS.items() if now - v["created"] > FILE_TTL_S]:
            del _JOBS[job_id]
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


def _client_key() -> str:
    """Хеш клиента. За Caddy берём X-Real-IP, но только от локального прокси."""
    ip = request.remote_addr or ""
    if ip in ("127.0.0.1", "::1"):
        ip = request.headers.get("X-Real-IP", ip)
    key = _normalize_ip(ip)
    return hmac.new(_OWNER_KEY, key.encode(), hashlib.sha256).hexdigest()[:24]


def _owned_stats(owner: str) -> Tuple[int, int]:
    """(число элементов, сумма размеров) клиента по метаданным."""
    count = total = 0
    for name in os.listdir(DATA_DIR):
        if not name.endswith(".json"):
            continue
        try:
            meta = json.loads(_read_private(os.path.join(DATA_DIR, name)).decode("utf-8"))
        except (OSError, ValueError):
            continue
        if meta.get("owner") == owner:
            count += 1
            total += int(meta.get("size", 0))
    return count, total


def _quota_error(new_bytes: int, owner: str):
    """Возвращает (текст, код) если сохранение нельзя, иначе None."""
    _ensure_dir()
    if len(os.listdir(DATA_DIR)) >= MAX_STORED_FILES or _stored_bytes() + new_bytes > MAX_STORED_BYTES:
        return "Сервер занят, попробуйте через несколько минут", 503
    count, used = _owned_stats(owner)
    if count >= MAX_FILES_PER_CLIENT or used + new_bytes > MAX_BYTES_PER_CLIENT:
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


def _get_item(item_id: str, kind: str) -> Optional[Dict[str, Any]]:
    """Метаданные элемента нужного типа, если его полезная нагрузка на месте."""
    if not _valid_id(item_id):
        return None
    try:
        meta = json.loads(_read_private(os.path.join(DATA_DIR, item_id + ".json")).decode("utf-8"))
    except (OSError, ValueError):
        return None
    if meta.get("kind") != kind:
        return None  # MIDI-ID нельзя использовать как G-code и наоборот
    if not os.path.exists(os.path.join(DATA_DIR, item_id + _KIND_EXT[kind])):
        return None
    return meta


def _remove_item(item_id: str, kind: str) -> None:
    """Удаляет элемент только если его тип совпадает. Чужой тип не трогаем."""
    if _get_item(item_id, kind) is None:
        return
    for suffix in (_KIND_EXT[kind], ".json"):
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
    owner = _client_key()
    quota = _quota_error(len(data), owner)
    if quota:
        return jsonify(error=quota[0]), quota[1]
    try:
        with _work_slot(owner):
            try:  # полная проверка до сохранения: мусор на диск не пишем
                parse_midi(data, time.monotonic() + CONVERT_DEADLINE_S)
            except ConvertTimeout as exc:
                return jsonify(error=str(exc)), 400
            except Exception:  # noqa: BLE001 - любой сбой разбора = не MIDI
                return jsonify(error="Не удалось разобрать MIDI-файл"), 400
    except _Busy as busy:
        return jsonify(error=busy.msg), busy.code

    item_id = uuid.uuid4().hex
    name = _safe_name(upload.filename, "midi") + ".mid"
    _write_private(os.path.join(DATA_DIR, item_id + ".mid"), data)
    _write_meta(item_id, {"kind": "midi", "name": name, "size": len(data),
                          "created": time.time(), "owner": owner})
    return jsonify(id=item_id, name=name, size=len(data)), 201


@app.get("/api/midi/<item_id>")
def get_midi(item_id: str):
    meta = _get_item(item_id, "midi")
    if meta is None:
        return jsonify(error="Файл не найден или истёк"), 404
    return jsonify(id=item_id, name=meta["name"], size=meta["size"])


@app.delete("/api/midi/<item_id>")
def delete_midi(item_id: str):
    _remove_item(item_id, "midi")
    return jsonify(ok=True)


# ---------- Конвертация и скачивание ----------

def _load_midi(item_id: str) -> Tuple[bytes, str]:
    """Возвращает (данные, имя) загруженного ранее MIDI."""
    meta = _get_item(item_id, "midi")
    if meta is None:
        raise ValueError("Файл не найден или истёк. Загрузите MIDI заново.")
    return _read_private(os.path.join(DATA_DIR, item_id + ".mid")), meta["name"]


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
    """Запускает конвертацию в фоне и сразу отвечает job_id (202)."""
    owner = _client_key()
    # Квоту проверяем до тяжёлой работы: переполненный клиент не грузит конвертер
    quota = _quota_error(0, owner)
    if quota:
        return jsonify(error=quota[0]), quota[1]
    try:
        _acquire_work(owner)
    except _Busy as busy:
        return jsonify(error=busy.msg), busy.code
    try:
        cfg = config_from_form(request.form.get("config"))
        midi_id = request.form.get("midi_id")
        if midi_id:
            data, midi_name = _load_midi(midi_id)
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
            quota = _quota_error(len(payload), owner)
            if quota:
                outcome = ("error", quota[0])
            else:
                gid = uuid.uuid4().hex
                out_name = _safe_name(midi_name) + ".gcode"
                _write_private(os.path.join(DATA_DIR, gid + ".gcode"), payload)
                _write_meta(gid, {"kind": "gcode", "name": out_name, "size": len(payload),
                                  "created": time.time(), "owner": owner})
                outcome = ("done", {"id": gid, "name": out_name, "stats": _stats_dict(stats)})
    except ValueError as exc:
        outcome = ("error", str(exc))
    except Exception:  # noqa: BLE001 - внутренности в ответ не отдаём
        app.logger.exception("Ошибка конвертации")
    finally:
        _release_work(owner)

    with _JOBS_LOCK:
        job = _JOBS.get(job_id)
        if job is not None:
            if outcome[0] == "done":
                job.update(status="done", progress=1.0, result=outcome[1])
            else:
                job.update(status="error", error=outcome[1])


@app.get("/api/jobs/<job_id>")
def job_status(job_id: str):
    """Состояние задания. Видно только владельцу (тот же клиент)."""
    if not _valid_id(job_id):
        return jsonify(error="Задание не найдено"), 404
    owner = _client_key()
    with _JOBS_LOCK:
        job = _JOBS.get(job_id)
        if job is None or job["owner"] != owner:
            return jsonify(error="Задание не найдено или истекло"), 404
        view = {"status": job["status"], "progress": job["progress"]}
        if job["status"] == "done":
            view.update(job["result"])
        elif job["status"] == "error":
            view["error"] = job["error"]
    return jsonify(view)


@app.get("/api/gcode/<item_id>")
def download_gcode(item_id: str):
    """Отдаёт G-code и сразу удаляет его с сервера."""
    meta = _get_item(item_id, "gcode")
    if meta is None:
        return jsonify(error="Файл не найден или истёк"), 404
    body = _read_private(os.path.join(DATA_DIR, item_id + ".gcode"))
    _remove_item(item_id, "gcode")
    resp = Response(body, mimetype="text/plain")
    resp.headers["Content-Disposition"] = f'attachment; filename="{meta["name"]}"'
    return resp


@app.delete("/api/gcode/<item_id>")
def delete_gcode(item_id: str):
    _remove_item(item_id, "gcode")
    return jsonify(ok=True)


if __name__ == "__main__":
    app.run(host="127.0.0.1", port=int(os.environ.get("PORT", 8000)), debug=False)
