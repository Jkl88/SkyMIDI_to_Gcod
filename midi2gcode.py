"""MIDI -> G-code для Flashforge Adventurer 5M с прошивкой Z-Mod (Klipper).

Принцип (как в mid2cnc и gCodeMusic): звук даёт шаговый мотор, и его тон равен
частоте шагов. Поэтому нота задаёт постоянную скорость мотора:
    скорость (мм/с) = частота (Гц) / шагов на мм.
Мотор идёт с постоянной скоростью и разворачивается только на границе стола.
Колебаний туда-сюда нет, поэтому планировщик Klipper не дёргает мотор.

Схема осей по количеству звучащих в этот момент нот:
  1 нота   - ось X: оба мотора (A и B) играют одну ноту;
  2 ноты   - мотор A играет более высокую, мотор B более низкую;
  3+ ноты  - A: самая высокая, B: средняя по высоте, Z: самая низкая.
Моторы CoreXY: A = X+Y, B = X-Y.
"""

from __future__ import annotations

import dataclasses
import io
import math
import re
import time
from dataclasses import dataclass
from typing import Callable, Dict, List, Optional, Tuple

import mido

Point = Tuple[float, float, float, float]  # (время с, x, y, z)

# Защитные лимиты: на сервере конвертация не должна уходить в бесконечную работу
MAX_EVENTS = 200_000       # событий note_on/note_off
MAX_DURATION_S = 30 * 60   # длительность мелодии, с
MAX_POINTS = 200_000       # точек траектории (~8 МБ G-code, строка ~40 байт)
MAX_OUTPUT_CHARS = 8 * 1024 * 1024  # накопительный лимит текста G-code
MAX_COORD_MM = 1000.0      # модуль любой координаты стола/центра, мм
MAX_CUSTOM_GCODE_CHARS = 4000
_CUSTOM_GCODE_RE = re.compile(r"^[\x20-\x7e\r\n\t]*$")
CONVERT_DEADLINE_S = 10.0  # жёсткий предел времени одной конвертации
MAX_MESSAGES = 100_000     # MIDI-сообщений во всех дорожках
MAX_POLYPHONY = 16         # одновременно звучащих разных нот (голосов)


@dataclass
class Config:
    # Стартовая позиция (центр стола), мм
    # X/Y: нулевая точка - центр стола (координаты симметричны относительно 0)
    center_x: float = 0.0
    center_y: float = 0.0
    center_z: float = 100.0
    # Границы движения, мм
    x_min: float = -80.0
    x_max: float = 80.0
    y_min: float = -80.0
    y_max: float = 80.0
    z_min: float = 30.0
    z_max: float = 180.0
    # Шагов на мм (микрошаг 16)
    steps_ab: float = 80.0
    steps_z: float = 400.0
    # Лимит скорости мотора A/B, мм/с (15000 мм/мин = 250 мм/с)
    max_xy_speed: float = 250.0
    # Лимит скорости Z, мм/с
    max_z_speed: float = 20.0
    # Скорость X/Y, мм/мин: ноты укладываются в этот диапазон октавами
    feed_min: float = 5000.0
    feed_max: float = 15000.0
    # Диапазон частот для Z (шагов в секунду), Гц
    freq_min: float = 40.0
    freq_max: float = 4000.0
    # Пропускать канал ударных (MIDI канал 10, индекс 9)
    skip_drums: bool = True
    # На время мелодии включать SpreadCycle (громко), в конце вернуть StealthChop
    spreadcycle: bool = True
    # Начинать с G28
    home: bool = True
    # Свой G-code: вставляется в самое начало и в самый конец файла как есть
    start_gcode: str = ""
    end_gcode: str = ""

    def validate(self) -> None:
        for f in dataclasses.fields(self):
            v = getattr(self, f.name)
            if isinstance(v, float) and not math.isfinite(v):
                raise ValueError(f"Параметр {f.name} должен быть конечным числом")
        for name in ("start_gcode", "end_gcode"):
            text = getattr(self, name)
            if not isinstance(text, str) or len(text) > MAX_CUSTOM_GCODE_CHARS:
                raise ValueError(f"Поле {name}: не больше {MAX_CUSTOM_GCODE_CHARS} символов")
            if not _CUSTOM_GCODE_RE.match(text):
                raise ValueError(f"Поле {name}: только латиница, цифры и знаки, без спецсимволов")
        # Нижние границы нужны: иначе скорость мотора может стать 0,
        # и сдвиг на октаву (while v < lo: v *= 2) не завершится
        if not (1 <= self.steps_ab <= 10_000 and 1 <= self.steps_z <= 10_000):
            raise ValueError("Шагов на мм: допустимо от 1 до 10000")
        if not (1 <= self.freq_min <= self.freq_max <= 100_000):
            raise ValueError("Частота Z: допустимо от 1 до 100000 Гц")
        if not (0.1 <= self.max_xy_speed <= 1000 and 0.1 <= self.max_z_speed <= 1000):
            raise ValueError("Лимиты скорости: допустимо от 0.1 до 1000 мм/с")
        for name in ("x_min", "x_max", "y_min", "y_max", "z_min", "z_max",
                     "center_x", "center_y", "center_z"):
            if abs(getattr(self, name)) > MAX_COORD_MM:
                raise ValueError(f"Координата {name} вне ±{MAX_COORD_MM:.0f} мм")
        if self.feed_max > 100_000:
            raise ValueError("Скорость X/Y (feed_max) не может быть больше 100000 мм/мин")
        if min(self.steps_ab, self.steps_z) <= 0:
            raise ValueError("Шагов на мм должно быть больше 0")
        if min(self.max_xy_speed, self.max_z_speed) <= 0:
            raise ValueError("Лимиты скорости должны быть больше 0")
        if self.freq_min <= 0 or self.freq_max < self.freq_min:
            raise ValueError("Неверный диапазон частот")
        if self.feed_min < 1 or self.feed_max < self.feed_min:
            raise ValueError("Неверный диапазон скорости X/Y")
        if self.feed_max / 60.0 > self.max_xy_speed:
            raise ValueError("Скорость X/Y (feed_max) выше лимита мотора A/B")
        checks = (
            ("X", self.center_x, self.x_min, self.x_max),
            ("Y", self.center_y, self.y_min, self.y_max),
            ("Z", self.center_z, self.z_min, self.z_max),
        )
        for axis, c, lo, hi in checks:
            if not lo < hi:
                raise ValueError(f"Границы оси {axis}: минимум должен быть меньше максимума")
            if hi - lo < 10:
                raise ValueError(f"Границы оси {axis}: диапазон должен быть не меньше 10 мм")
            if not lo <= c <= hi:
                raise ValueError(f"Центр по оси {axis} вне границ стола")


@dataclass
class Stats:
    lines: int
    moves: int
    duration: float
    notes: int
    low_max: int  # верхняя граница низкой группы (MIDI номер)
    mid_max: int  # верхняя граница средней группы (MIDI номер)


def note_to_freq(note: int) -> float:
    return 440.0 * 2.0 ** ((note - 69) / 12.0)


def motor_speed(freq: float, steps: float, vmax: float, cfg: Config) -> float:
    """Скорость мотора (мм/с), при которой шаговая частота равна freq.

    Если скорость выше лимита, частота сдвигается на октаву вниз.
    """
    f = freq
    while f > cfg.freq_max:
        f /= 2
    while f < cfg.freq_min:
        f *= 2
    while f / steps > vmax:
        f /= 2
    return f / steps


def xy_speed(note: int, cfg: Config) -> float:
    """Скорость мотора A/B (мм/с) для ноты.

    Пропорциональна частоте (интервалы сохраняются), но октавами приводится
    в диапазон feed_min..feed_max мм/мин. Так скорость всегда 5000–15000 мм/мин.
    """
    v = note_to_freq(note) / cfg.steps_ab
    lo = cfg.feed_min / 60.0
    hi = cfg.feed_max / 60.0
    while v > hi:
        v /= 2
    while v < lo:
        v *= 2
    return v


def note_bands(pitches: List[int]) -> Tuple[int, int]:
    """Границы групп по распределению нот файла: (верх низкой, верх средней).

    Ноты сортируются, и каждая треть по количеству нот образует группу.
    Используется для журнала GUI.
    """
    if not pitches:
        raise ValueError("В MIDI-файле нет нот (с учётом фильтра ударных)")
    s = sorted(pitches)
    n = len(s)
    low_max = s[max(0, math.ceil(n / 3) - 1)]
    mid_max = s[max(0, math.ceil(2 * n / 3) - 1)]
    return low_max, max(low_max, mid_max)


def assign_voices(sounding: List[int]) -> Dict[str, int]:
    """Распределяет звучащие ноты по моторам.

    1 нота: A и B играют её (движение по X).
    2 ноты: A - более высокая, B - более низкая.
    3+ ноты: A - самая высокая, B - средняя, Z - самая низкая.
    """
    s = sorted(sounding, reverse=True)  # от высокой к низкой
    k = len(s)
    if k == 0:
        return {}
    if k == 1:
        return {"A": s[0], "B": s[0]}
    if k == 2:
        return {"A": s[0], "B": s[1]}
    return {"A": s[0], "B": s[k // 2], "Z": s[-1]}


def _sgn(v: float) -> float:
    return -1.0 if v < 0 else 1.0


class _Motion:
    """Положение головы и постоянные скорости моторов между событиями.

    Скорости моторов va (A) и vb (B) и vz (Z) со знаком. X = (va+vb)/2,
    Y = (va-vb)/2. На границе стола скорость отражается, модуль скорости
    каждого мотора сохраняется, поэтому тон не меняется.
    """

    def __init__(self, cfg: Config, deadline: Optional[float] = None) -> None:
        self.deadline = deadline if deadline is not None else time.monotonic() + CONVERT_DEADLINE_S
        self.cfg = cfg
        self.x, self.y, self.z = cfg.center_x, cfg.center_y, cfg.center_z
        self.va = self.vb = self.vz = 0.0
        # Направление каждого мотора; меняется на каждой новой ноте
        self.da = self.db = self.dz = 1.0
        self.now = 0.0
        self.points: List[Point] = [(0.0, self.x, self.y, self.z)]

    def _vel_xy(self) -> Tuple[float, float]:
        return (self.va + self.vb) / 2, (self.va - self.vb) / 2

    def _time_to_bound(self) -> Optional[float]:
        cfg = self.cfg
        vx, vy = self._vel_xy()
        best: Optional[float] = None
        for pos, v, lo, hi in (
            (self.x, vx, cfg.x_min, cfg.x_max),
            (self.y, vy, cfg.y_min, cfg.y_max),
            (self.z, self.vz, cfg.z_min, cfg.z_max),
        ):
            if v > 1e-12:
                t = (hi - pos) / v
            elif v < -1e-12:
                t = (lo - pos) / v
            else:
                continue
            if t > 1e-9 and (best is None or t < best):
                best = t
        return best

    def _reflect(self) -> None:
        cfg = self.cfg
        eps = 1e-6
        vx, vy = self._vel_xy()
        self.x = min(max(self.x, cfg.x_min), cfg.x_max)
        self.y = min(max(self.y, cfg.y_min), cfg.y_max)
        self.z = min(max(self.z, cfg.z_min), cfg.z_max)
        # Отражение по X: (va, vb) -> (-vb, -va); по Y: (va, vb) -> (vb, va)
        if (self.x >= cfg.x_max - eps and vx > 0) or (self.x <= cfg.x_min + eps and vx < 0):
            self.va, self.vb = -self.vb, -self.va
        if (self.y >= cfg.y_max - eps and vy > 0) or (self.y <= cfg.y_min + eps and vy < 0):
            self.va, self.vb = self.vb, self.va
        if (self.z >= cfg.z_max - eps and self.vz > 0) or (self.z <= cfg.z_min + eps and self.vz < 0):
            self.vz = -self.vz
        # Направление после отражения: знак текущей скорости
        if self.va:
            self.da = _sgn(self.va)
        if self.vb:
            self.db = _sgn(self.vb)
        if self.vz:
            self.dz = _sgn(self.vz)

    def _record(self) -> None:
        if len(self.points) > MAX_POINTS:
            raise ValueError("Траектория слишком длинная для конвертации")
        if not len(self.points) & 1023 and time.monotonic() > self.deadline:
            raise ValueError("Конвертация заняла слишком много времени")
        point = (self.now, self.x, self.y, self.z)
        if self.points and abs(self.points[-1][0] - self.now) < 1e-12:
            self.points[-1] = point
        else:
            self.points.append(point)

    def advance(self, to: float) -> None:
        """Двигает голову с постоянными скоростями до момента to."""
        while to - self.now > 1e-12:
            # Голова может стоять на границе со скоростью наружу (новая нота
            # на краю стола): сначала отражаем, иначе время до границы 0
            self._reflect()
            tb = self._time_to_bound()
            step = to - self.now
            hit = tb is not None and tb <= step
            dt = tb if hit else step
            vx, vy = self._vel_xy()
            self.x += vx * dt
            self.y += vy * dt
            self.z += self.vz * dt
            self.now += dt
            if hit:
                self._reflect()
            self._record()

    def set_speeds(self, sounding: List[int], flip: bool) -> None:
        cfg = self.cfg
        voices = assign_voices(sounding)
        if flip:
            self.da, self.db, self.dz = -self.da, -self.db, -self.dz
        if len(sounding) == 1:
            self.db = self.da  # одна нота: оба мотора в одну сторону, движение по X
        ma = xy_speed(voices["A"], cfg) if "A" in voices else 0.0
        mb = xy_speed(voices["B"], cfg) if "B" in voices else 0.0
        mz = motor_speed(note_to_freq(voices["Z"]), cfg.steps_z, cfg.max_z_speed, cfg) if "Z" in voices else 0.0
        self.va = self.da * ma
        self.vb = self.db * mb
        self.vz = self.dz * mz


def read_events(source, cfg: Config) -> Tuple[List[tuple], int]:
    """Возвращает список (время, 'on'|'off', нота, канал) и число нот.

    source: путь к файлу или объект mido.MidiFile.
    """
    events: List[tuple] = []
    t = 0.0
    mid = source if isinstance(source, mido.MidiFile) else mido.MidiFile(source)
    total = sum(len(track) for track in mid.tracks)
    if total > MAX_MESSAGES:
        raise ValueError(f"Слишком много MIDI-сообщений (максимум {MAX_MESSAGES})")
    for msg in mid:
        t += msg.time  # время в секундах, mido учитывает темп
        if cfg.skip_drums and getattr(msg, "channel", None) == 9:
            continue
        if msg.type == "note_on" and msg.velocity > 0:
            events.append((t, "on", msg.note, msg.channel))
        elif msg.type == "note_off" or (msg.type == "note_on" and msg.velocity == 0):
            events.append((t, "off", msg.note, msg.channel))
        if t > MAX_DURATION_S:
            raise ValueError(f"Мелодия длиннее {MAX_DURATION_S // 60} минут")
        if len(events) > MAX_EVENTS:
            raise ValueError(f"Слишком много нот в файле (максимум {MAX_EVENTS} событий)")
    notes = sum(1 for e in events if e[1] == "on")
    return events, notes


def simulate(events: List[tuple], cfg: Config, deadline: Optional[float] = None,
             progress: Optional[Callable[[float], None]] = None) -> List[Point]:
    motion = _Motion(cfg, deadline)
    active: List[Tuple[int, int]] = []  # (нота, канал) звучащих нот
    last_on: Optional[float] = None
    for i, (t, kind, note, ch) in enumerate(events):
        if not i & 1023:
            if time.monotonic() > motion.deadline:
                raise ValueError("Конвертация заняла слишком много времени")
            if progress is not None:
                progress(i / len(events))
        motion.advance(t)
        flip = False
        if kind == "on":
            # Повторный note_on той же ноты не добавляет голос
            if (note, ch) not in active:
                active.append((note, ch))
                if len(active) > MAX_POLYPHONY:
                    raise ValueError(f"Слишком много одновременных нот (максимум {MAX_POLYPHONY})")
            # Каждая новая нота разворачивает движение; аккорд в один момент - один разворот
            if last_on != t:
                flip = True
                last_on = t
        elif (note, ch) in active:
            active.remove((note, ch))
        motion.set_speeds([n for n, _ in active], flip)
    return motion.points


def _custom_lines(text: str) -> List[str]:
    return [ln.rstrip() for ln in text.splitlines() if ln.strip()]


def build_gcode(points: List[Point], cfg: Config,
                progress: Optional[Callable[[float], None]] = None) -> List[str]:
    lines = _custom_lines(cfg.start_gcode) + [
        "; Generated by midi2gcode (MIDI -> G-code for Adventurer 5M / Z-Mod)",
        "G21",
        "G90",
        # Не греть и не ждать нагрева: без M109/M190 печать стартует сразу
        "M104 S0",
        "M140 S0",
    ]
    if cfg.home:
        lines.append("G28")
    lines.append(f"G1 X{cfg.center_x:.3f} Y{cfg.center_y:.3f} Z{cfg.center_z:.3f} F3000")
    tmc = [f"SET_TMC_FIELD STEPPER=stepper_{a} FIELD=en_spreadcycle VALUE={{}}" for a in ("x", "y", "z")]
    if cfg.spreadcycle:
        lines += [s.format(1) for s in tmc]
    eps = 1e-3
    total = sum(len(line) + 1 for line in lines)  # накопительный размер текста
    for _, x, y, z in points:
        if not (cfg.x_min - eps <= x <= cfg.x_max + eps
                and cfg.y_min - eps <= y <= cfg.y_max + eps
                and cfg.z_min - eps <= z <= cfg.z_max + eps):
            raise RuntimeError(f"Точка ({x:.3f}, {y:.3f}, {z:.3f}) вышла за границы стола")
    for idx, ((t0, x0, y0, z0), (t1, x1, y1, z1)) in enumerate(zip(points, points[1:])):
        if progress is not None and not idx & 4095:
            progress(idx / len(points))
        dt = t1 - t0
        if dt <= 1e-9:
            continue
        dist = math.sqrt((x1 - x0) ** 2 + (y1 - y0) ** 2 + (z1 - z0) ** 2)
        if dist < 1e-6:
            line = f"G4 P{round(dt * 1000)}"
        else:
            feed = max(dist / dt * 60.0, 1.0)
            line = f"G1 X{x1:.3f} Y{y1:.3f} Z{z1:.3f} F{feed:.1f}"
        lines.append(line)
        total += len(line) + 1
        if total > MAX_OUTPUT_CHARS:
            raise ValueError("G-code получился слишком большим")
    if cfg.spreadcycle:
        lines += [s.format(0) for s in tmc]
    lines += _custom_lines(cfg.end_gcode)
    return lines


def _convert(source, cfg: Optional[Config], deadline: Optional[float] = None,
             progress: Optional[Callable[[float], None]] = None) -> Tuple[List[str], Stats]:
    cfg = cfg or Config()
    cfg.validate()
    report = progress or (lambda _f: None)
    events, notes = read_events(source, cfg)
    if not events:
        raise ValueError("В MIDI-файле нет нот (с учётом фильтра ударных)")
    pitches = [e[2] for e in events if e[1] == "on"]
    low_max, mid_max = note_bands(pitches)
    # Стадии: симуляция 5–85 %, построение текста 85–98 %
    points = simulate(events, cfg, deadline, lambda f: report(0.05 + 0.80 * f))
    lines = build_gcode(points, cfg, lambda f: report(0.85 + 0.13 * f))
    moves = sum(1 for line in lines if line.startswith("G1 X"))
    stats = Stats(lines=len(lines), moves=moves, duration=points[-1][0], notes=notes,
                  low_max=low_max, mid_max=mid_max)
    return lines, stats


def convert_file(in_path: str, out_path: str, cfg: Optional[Config] = None) -> Stats:
    lines, stats = _convert(in_path, cfg)
    with open(out_path, "w", encoding="ascii", newline="\n") as f:
        f.write("\n".join(lines) + "\n")
    return stats


class ConvertTimeout(ValueError):
    """Превышен дедлайн конвертации (в том числе во время разбора MIDI)."""


class _DeadlineIO(io.BytesIO):
    """BytesIO, чтение которого прерывается после дедлайна.

    mido читает файл через read(), поэтому разбор останавливается на ближайшем
    чтении, а не после полного прохода.
    """

    def __init__(self, data: bytes, deadline: float) -> None:
        super().__init__(data)
        self._deadline = deadline

    def read(self, size: Optional[int] = -1) -> bytes:
        if time.monotonic() > self._deadline:
            raise ConvertTimeout("Конвертация заняла слишком много времени")
        return super().read(size)


def _read_vlq(buf: bytes, i: int) -> Tuple[int, int]:
    """Переменная длина MIDI: не длиннее 4 байт по спецификации."""
    value = 0
    for _ in range(4):
        if i >= len(buf):
            raise ValueError("Обрыв MIDI-файла")
        b = buf[i]
        i += 1
        value = (value << 7) | (b & 0x7F)
        if not b & 0x80:
            return value, i
    raise ValueError("Некорректная переменная длина в MIDI")


def _check_track(buf: bytes, deadline: float) -> None:
    """Линейный проход по событиям дорожки: проверяет структуру, не разбирая смысл.

    Текст мета-событий и sysex пропускаются по длине, поэтому кириллица в
    именах дорожек не мешает. Все переменные длины проверяются на 4 байта.
    """
    i = 0
    running: Optional[int] = None
    count = 0
    while i < len(buf):
        count += 1
        if not count & 1023 and time.monotonic() > deadline:
            raise ConvertTimeout("Конвертация заняла слишком много времени")
        _, i = _read_vlq(buf, i)  # дельта-время
        if i >= len(buf):
            raise ValueError("Обрыв дорожки MIDI")
        b = buf[i]
        if b == 0xFF:  # мета-событие
            if i + 1 >= len(buf):
                raise ValueError("Обрыв дорожки MIDI")
            mtype = buf[i + 1]
            length, i = _read_vlq(buf, i + 2)
            i += length
            running = None
        elif b in (0xF0, 0xF7):  # sysex
            length, i = _read_vlq(buf, i + 1)
            i += length
            running = None
        else:
            if b & 0x80:
                status = b
                i += 1
            else:
                if running is None:
                    raise ValueError("Некорректный MIDI: нет статуса")
                status = running
            if status >= 0xF0:  # системные сообщения без running status
                running = None
                i += {0xF1: 1, 0xF2: 2, 0xF3: 1}.get(status, 0)
            else:
                running = status
                i += 1 if (status & 0xF0) in (0xC0, 0xD0) else 2
        if i > len(buf):
            raise ValueError("Обрыв дорожки MIDI")
        # Проходим весь блок до конца, даже после FF 2F: mido читает дорожку
        # до границы блока и не останавливается на End of Track.


def check_midi_structure(data: bytes, deadline: float) -> None:
    """Проверяет структуру MIDI до mido: заголовок, длины блоков, переменные длины."""
    if len(data) < 14 or data[:4] != b"MThd":
        raise ValueError("Файл не похож на MIDI")
    pos = 8 + int.from_bytes(data[4:8], "big")
    while pos + 8 <= len(data):
        chunk = data[pos:pos + 4]
        size = int.from_bytes(data[pos + 4:pos + 8], "big")
        pos += 8
        if chunk == b"MTrk":
            _check_track(data[pos:pos + size], deadline)
        pos += size


def parse_midi(data: bytes, deadline: float) -> mido.MidiFile:
    """Разбирает MIDI с дедлайном: сначала структура, потом mido. Ошибки -> ValueError."""
    try:
        check_midi_structure(data, deadline)
        return mido.MidiFile(file=_DeadlineIO(data, deadline))
    except ConvertTimeout:
        raise
    except (OSError, EOFError, ValueError, KeyError, IndexError) as exc:
        raise ValueError(f"Не удалось разобрать MIDI-файл: {exc}") from exc


def convert_bytes(data: bytes, cfg: Optional[Config] = None,
                  progress: Optional[Callable[[float], None]] = None) -> Tuple[str, Stats]:
    """Конвертирует содержимое MIDI-файла в текст G-code без записи на диск.

    Дедлайн отсчитывается от начала, то есть включает разбор MIDI.
    progress(0..1) вызывается по ходу работы.
    """
    report = progress or (lambda _f: None)
    report(0.0)
    deadline = time.monotonic() + CONVERT_DEADLINE_S
    mid = parse_midi(data, deadline)
    if time.monotonic() > deadline:
        raise ConvertTimeout("Конвертация заняла слишком много времени")
    lines, stats = _convert(mid, cfg, deadline, report)
    report(1.0)
    return "\n".join(lines) + "\n", stats
