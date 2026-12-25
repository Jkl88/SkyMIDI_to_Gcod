"""Веб-интерфейс: MIDI -> G-code для Flashforge Adventurer 5M (Z-Mod).

Запуск для разработки:  python web_app.py  (порт 8000)
Продакшн:               gunicorn -b 0.0.0.0:8000 web_app:app

Файлы не сохраняются на диск: MIDI читается из памяти, G-code уходит клиенту.
"""

from __future__ import annotations

import dataclasses
import json
import math
import os
from typing import Any, Dict

from flask import Flask, Response, jsonify, request, send_from_directory
from werkzeug.exceptions import RequestEntityTooLarge

from midi2gcode import Config, convert_bytes

STATIC_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "web")

# Лимит загрузки MIDI, байт. Типичный MIDI весит десятки КБ.
MAX_UPLOAD_BYTES = int(os.environ.get("MAX_UPLOAD_BYTES", 2 * 1024 * 1024))

app = Flask(__name__, static_folder=None)
app.config["MAX_CONTENT_LENGTH"] = MAX_UPLOAD_BYTES

_FIELDS = {f.name: f for f in dataclasses.fields(Config)}


def config_from_form(raw: str | None) -> Config:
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


@app.post("/api/convert")
def convert():
    upload = request.files.get("midi")
    if upload is None or not upload.filename:
        return jsonify(error="Выберите MIDI-файл"), 400
    try:
        cfg = config_from_form(request.form.get("config"))
        gcode, stats = convert_bytes(upload.read(), cfg)
    except ValueError as exc:
        return jsonify(error=str(exc)), 400
    except Exception:  # noqa: BLE001 - не отдаём клиенту внутренности
        app.logger.exception("Ошибка конвертации")
        return jsonify(error="Не удалось конвертировать файл"), 500

    base = os.path.splitext(os.path.basename(upload.filename))[0] or "melody"
    safe = "".join(c if c.isalnum() or c in "-_" else "_" for c in base)
    resp = Response(gcode, mimetype="text/plain")
    resp.headers["Content-Disposition"] = f'attachment; filename="{safe}.gcode"'
    resp.headers["X-Notes"] = str(stats.notes)
    resp.headers["X-Lines"] = str(stats.lines)
    resp.headers["X-Moves"] = str(stats.moves)
    resp.headers["X-Duration"] = f"{stats.duration:.1f}"
    resp.headers["X-Low-Max"] = str(stats.low_max)
    resp.headers["X-Mid-Max"] = str(stats.mid_max)
    resp.headers["Access-Control-Expose-Headers"] = (
        "X-Notes, X-Lines, X-Moves, X-Duration, X-Low-Max, X-Mid-Max, Content-Disposition"
    )
    return resp


@app.get("/api/defaults")
def defaults():
    return jsonify(dataclasses.asdict(Config()))


if __name__ == "__main__":
    app.run(host="127.0.0.1", port=int(os.environ.get("PORT", 8000)), debug=False)
