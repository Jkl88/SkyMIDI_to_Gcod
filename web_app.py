"""Веб-интерфейс: MIDI -> G-code для Flashforge Adventurer 5M (Z-Mod).

Запуск для разработки:  python web_app.py  (порт 8000)
Продакшн:               waitress (см. deploy/skymidi.service)

Хранение:
- Библиотека: папка SKYMIDI_LIBRARY_DIR с MIDI-файлами. Список берётся с диска
  при каждом открытии вкладки, поэтому файл, положенный в папку вручную, сразу
  виден. Удаляется только вручную (rm на сервере), автоматической очистки нет.
- Конвертер: MIDI, который не лежит в библиотеке, хранится только в памяти
  запроса и на диск не пишется. Готовый G-code держится в памяти задания до
  скачивания (или 30 мин), затем удаляется.
"""

from __future__ import annotations

import dataclasses
import hashlib
import hmac
import ipaddress
import json
import math
import os
import re
import stat
import threading
import time
import uuid
from contextlib import contextmanager
from typing import Any, Dict, Optional, Tuple

from flask import Flask, Response, jsonify, request, send_from_directory
from werkzeug.exceptions import RequestEntityTooLarge

from midi2gcode import CONVERT_DEADLINE_S, Config, ConvertTimeout, Stats, convert_bytes, parse_midi

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
STATIC_DIR = os.path.join(BASE_DIR, "web")

# Лимит загрузки MIDI, байт. Типичный MIDI весит единицы-десятки КБ.
MAX_UPLOAD_BYTES = int(os.environ.get("MAX_UPLOAD_BYTES", 256 * 1024))
# Папка библиотеки: сюда кладут MIDI вручную или через вкладку «MIDI-файлы»
LIBRARY_DIR = os.environ.get("SKYMIDI_LIBRARY_DIR") or os.path.join(BASE_DIR, "midi_library")
# Предел библиотеки: защита диска от заполнения (файлы сами не удаляются)
MAX_LIBRARY_FILES = int(os.environ.get("SKYMIDI_LIBRARY_MAX_FILES", 500))
MAX_LIBRARY_BYTES = int(os.environ.get("SKYMIDI_LIBRARY_MAX_BYTES", 200 * 1024 * 1024))
# Готовый G-code живёт в памяти не дольше этого срока (с)
RESULT_TTL_S = int(os.environ.get("SKYMIDI_TTL_S", 30 * 60))
# Общий предел памяти под готовый G-code
MAX_RESULTS_BYTES = int(os.environ.get("SKYMIDI_MAX_RESULTS_BYTES", 64 * 1024 * 1024))
# Память готовых результатов на одного клиента: один клиент не занимает всё
MAX_RESULTS_PER_CLIENT_BYTES = int(os.environ.get("SKYMIDI_MAX_RESULTS_PER_CLIENT_BYTES", 16 * 1024 * 1024))
# Загрузки в библиотеку на одного клиента за окно UPLOAD_WINDOW_S
UPLOAD_WINDOW_S = 3600
MAX_UPLOADS_PER_CLIENT = int(os.environ.get("SKYMIDI_MAX_UPLOADS_PER_CLIENT", 30))
MAX_UPLOAD_BYTES_PER_CLIENT = int(os.environ.get("SKYMIDI_MAX_UPLOAD_BYTES_PER_CLIENT", 4 * 1024 * 1024))
# Один G-code больше этого не сохраняем (защита от огромных мелодий)
MAX_GCODE_BYTES = int(os.environ.get("SKYMIDI_MAX_GCODE_BYTES", 8 * 1024 * 1024))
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


# Фоновые задания конвертации: id -> состояние. Только в памяти.
_JOBS: Dict[str, Dict[str, Any]] = {}
_JOBS_LOCK = threading.Lock()
# Лимиты реестра: ошибки живут недолго, готовые результаты — RESULT_TTL_S
MAX_JOBS = 200
MAX_JOBS_PER_CLIENT = 10
FINISHED_JOB_TTL_S = 120
# Секрет для хеширования владельцев: ID клиентов в памяти не видны и не обратимы
_OWNER_KEY = os.urandom(32)
_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_JOB_ID_RE = re.compile(r"^[0-9a-f]{32}$")
# Имя файла библиотеки: без путей, без скрытых файлов, с расширением MIDI
_LIB_EXTS = (".mid", ".midi")

app = Flask(__name__, static_folder=None)
app.config["MAX_CONTENT_LENGTH"] = MAX_UPLOAD_BYTES

_FIELDS = {f.name: f for f in dataclasses.fields(Config)}


# ---------- Задания и результаты в памяти ----------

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


# Загрузки в библиотеку по клиентам: owner -> [(время, байты), ...]. В памяти, сбрасывается при рестарте.
_UPLOADS: Dict[str, list] = {}
_UPLOADS_LOCK = threading.Lock()


def _upload_budget_error(owner: str, size: int) -> Optional[Tuple[str, int]]:
    """Не даёт одному клиенту заливать библиотеку без предела. Учитывает успешную загрузку."""
    now = time.time()
    with _UPLOADS_LOCK:
        recent = [(t, b) for t, b in _UPLOADS.get(owner, []) if now - t < UPLOAD_WINDOW_S]
        _UPLOADS[owner] = recent
        if len(recent) >= MAX_UPLOADS_PER_CLIENT or sum(b for _, b in recent) + size > MAX_UPLOAD_BYTES_PER_CLIENT:
            return "Слишком много загрузок с вашего адреса, попробуйте позже", 429
    return None


def _record_upload(owner: str, size: int) -> None:
    with _UPLOADS_LOCK:
        _UPLOADS.setdefault(owner, []).append((time.time(), size))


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


# ---------- Библиотека на диске ----------

def _ensure_library() -> None:
    """Папка библиотеки должна быть настоящей папкой, а не symlink."""
    os.makedirs(LIBRARY_DIR, mode=0o700, exist_ok=True)
    if not stat.S_ISDIR(os.lstat(LIBRARY_DIR).st_mode):
        raise RuntimeError("Папка библиотеки не является каталогом")


def _library_name_ok(name: str) -> bool:
    return (
        0 < len(name) <= 160
        and not name.startswith(".")
        and name == os.path.basename(name)
        and not any(ord(c) < 32 for c in name)
        and name.lower().endswith(_LIB_EXTS)
    )


def _library_list() -> list:
    _ensure_library()
    files = []
    with os.scandir(LIBRARY_DIR) as it:
        for entry in it:
            if not _library_name_ok(entry.name):
                continue
            try:
                st = os.lstat(entry.path)
            except OSError:
                continue
            if not stat.S_ISREG(st.st_mode):
                continue  # симлинки и каталоги не показываем
            files.append({"id": entry.name, "name": entry.name,
                          "size": st.st_size, "modified": int(st.st_mtime)})
    files.sort(key=lambda f: f["name"].lower())
    return files


def _library_read(name: str) -> Optional[bytes]:
    """Читает файл библиотеки. None — нет такого файла; ValueError — слишком большой."""
    if not _library_name_ok(name):
        return None
    path = os.path.join(LIBRARY_DIR, name)
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(st.st_mode):
        return None
    if st.st_size > MAX_UPLOAD_BYTES:
        raise ValueError("Файл в библиотеке больше допустимого размера")
    fd = os.open(path, os.O_RDONLY | _NOFOLLOW)
    with os.fdopen(fd, "rb") as f:
        return f.read()


def _library_write(raw_name: str, data: bytes) -> str:
    """Сохраняет MIDI в библиотеку под уникальным именем. Возвращает имя файла."""
    _ensure_library()
    base = _safe_name(raw_name, "midi")
    for i in range(1, 1000):
        name = f"{base}.mid" if i == 1 else f"{base}-{i}.mid"
        try:
            # O_EXCL: существующий файл не перезаписываем; O_NOFOLLOW: не пишем через symlink
            fd = os.open(os.path.join(LIBRARY_DIR, name),
                         os.O_WRONLY | os.O_CREAT | os.O_EXCL | _NOFOLLOW, 0o644)
        except FileExistsError:
            continue
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        return name
    raise ValueError("Слишком много файлов с таким именем")


def _library_quota_error(new_bytes: int):
    files = _library_list()
    used = sum(f["size"] for f in files)
    if len(files) >= MAX_LIBRARY_FILES or used + new_bytes > MAX_LIBRARY_BYTES:
        return "Библиотека заполнена. Удалите ненужные файлы в папке на сервере.", 507
    return None


def _safe_name(raw: str, fallback: str = "melody") -> str:
    base = os.path.splitext(os.path.basename(raw or ""))[0]
    cleaned = "".join(c if c.isalnum() or c in "-_" else "_" for c in base)
    return cleaned[:80] or fallback


# ---------- Клиенты ----------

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

@app.before_request
def _before():
    if request.path.startswith("/api/"):
        cleanup_expired()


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


# ---------- Библиотека MIDI ----------

@app.get("/api/library")
def library_list():
    return jsonify(files=_library_list())


@app.post("/api/library")
def library_upload():
    upload = request.files.get("midi")
    if upload is None or not upload.filename:
        return jsonify(error="Выберите MIDI-файл"), 400
    data = upload.read()
    if not data.startswith(b"MThd"):
        return jsonify(error="Файл не похож на MIDI"), 400
    quota = _library_quota_error(len(data))
    if quota:
        return jsonify(error=quota[0]), quota[1]
    owner = _client_key()
    budget = _upload_budget_error(owner, len(data))
    if budget:
        return jsonify(error=budget[0]), budget[1]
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
        name = _library_write(upload.filename, data)
    except ValueError as exc:
        return jsonify(error=str(exc)), 409
    _record_upload(owner, len(data))
    return jsonify(id=name, name=name, size=len(data)), 201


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

    Файл берётся из библиотеки (поле library = имя файла) или присылается в
    поле midi прямо в запросе. В обоих случаях на диск он не пишется.
    """
    owner = _client_key()
    try:
        _acquire_work(owner)
    except _Busy as busy:
        return jsonify(error=busy.msg), busy.code
    try:
        cfg = config_from_form(request.form.get("config"))
        lib_name = request.form.get("library")
        if lib_name:
            data = _library_read(lib_name)
            if data is None:
                raise ValueError("Файл не найден в библиотеке. Обновите список.")
            midi_name = lib_name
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
            outcome = ("done", {"name": _safe_name(midi_name) + ".gcode",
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
