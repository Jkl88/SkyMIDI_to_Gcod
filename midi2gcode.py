"""MIDI -> G-code для Flashforge Adventurer 5M с прошивкой Z-Mod (Klipper).

Схема голосов. Все ноты файла делятся на три равные по количеству группы
(низкие, средние, высокие), границы берутся из самого файла, а не из заданной ноты:
  Z - стол: самая низкая нота из низкой группы;
  B - средний голос: мотор B (CoreXY: X-Y), самая высокая нота из средней группы;
  A - верхний голос: мотор A (CoreXY: X+Y), самая высокая нота из высокой группы.
Движение по X/Y колеблется вокруг центра стола (center_x, center_y).

Каждый голос - треугольная вибрация мотора вокруг центра стола. Частота
вибрации равна частоте ноты. Размах колебания задан в Config. Если скорость
мотора получается больше лимита, частота сдвигается на октаву вниз.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple

import mido

VOICES = ("Z", "A", "B")
Point = Tuple[float, float, float, float]  # (время с, x, y, z)


@dataclass
class Config:
    # Стартовая позиция (центр стола), мм
    center_x: float = 110.0
    center_y: float = 110.0
    center_z: float = 100.0
    # Границы движения, мм
    x_min: float = 30.0
    x_max: float = 190.0
    y_min: float = 30.0
    y_max: float = 190.0
    z_min: float = 30.0
    z_max: float = 180.0
    # Шагов на мм (микрошаг 16)
    steps_ab: float = 80.0
    steps_z: float = 400.0
    # Лимиты скорости мотора, мм/с
    max_xy_speed: float = 100.0
    max_z_speed: float = 20.0
    # Размах колебания (пик-пик), мм. Увеличен, чтобы движение было заметно.
    # Чем больше размах, тем ниже максимальная частота при лимите скорости.
    swing_xy: float = 1.0
    swing_z: float = 0.2
    # Диапазон частот, Гц
    freq_min: float = 40.0
    freq_max: float = 800.0
    # Пропускать канал ударных (MIDI канал 10, индекс 9)
    skip_drums: bool = True
    # На время мелодии включать SpreadCycle (громко), в конце вернуть StealthChop
    spreadcycle: bool = True
    # Начинать с G28
    home: bool = True

    def validate(self) -> None:
        if min(self.steps_ab, self.steps_z) <= 0:
            raise ValueError("Шагов на мм должно быть больше 0")
        if min(self.max_xy_speed, self.max_z_speed) <= 0:
            raise ValueError("Лимиты скорости должны быть больше 0")
        if min(self.swing_xy, self.swing_z) <= 0:
            raise ValueError("Размах колебания должен быть больше 0")
        if self.freq_min <= 0 or self.freq_max < self.freq_min:
            raise ValueError("Неверный диапазон частот")
        if self.swing_xy * self.steps_ab < 8 or self.swing_z * self.steps_z < 8:
            raise ValueError("Размах слишком мал: нужно минимум 8 шагов на полупериод")
        checks = (
            ("X", self.center_x, self.swing_xy / 2, self.x_min, self.x_max),
            ("Y", self.center_y, self.swing_xy / 2, self.y_min, self.y_max),
            ("Z", self.center_z, self.swing_z / 2, self.z_min, self.z_max),
        )
        for axis, c, half, lo, hi in checks:
            if c - half < lo or c + half > hi:
                raise ValueError(f"Размах по оси {axis} выходит за границы стола")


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


def triangle(phase: float) -> float:
    """Треугольная волна в диапазоне [-1, 1]; экстремумы при phase = k/2."""
    p = phase - math.floor(phase)
    return 1.0 - 4.0 * abs(p - 0.5)


def fit_frequency(freq: float, swing: float, vmax: float, cfg: Config) -> float:
    """Приводит частоту в допустимый диапазон и к лимиту скорости мотора.

    За полупериод мотор проходит swing, значит скорость = 2 * swing * f.
    """
    f = freq
    while f > cfg.freq_max:
        f /= 2
    while f < cfg.freq_min:
        f *= 2
    while 2 * swing * f > vmax:
        f /= 2
    return f


def note_bands(pitches: List[int]) -> Tuple[int, int]:
    """Границы групп по распределению нот файла: (верх низкой, верх средней).

    Ноты сортируются, и каждая треть по количеству нот образует группу.
    Ноты с одинаковым номером всегда попадают в одну группу.
    """
    if not pitches:
        raise ValueError("В MIDI-файле нет нот (с учётом фильтра ударных)")
    s = sorted(pitches)
    n = len(s)
    low_max = s[max(0, math.ceil(n / 3) - 1)]
    mid_max = s[max(0, math.ceil(2 * n / 3) - 1)]
    return low_max, max(low_max, mid_max)


def assign_voices(sounding: List[int], bands: Tuple[int, int]) -> Dict[str, int]:
    """Распределяет звучащие ноты по голосам по группам.

    Z: самая низкая нота из низкой группы.
    B: самая высокая нота из средней группы.
    A: самая высокая нота из высокой группы.
    Пустая группа - голос молчит.
    """
    low_max, mid_max = bands
    low = [n for n in sounding if n <= low_max]
    mid = [n for n in sounding if low_max < n <= mid_max]
    high = [n for n in sounding if n > mid_max]
    voices: Dict[str, int] = {}
    if low:
        voices["Z"] = min(low)
    if mid:
        voices["B"] = max(mid)
    if high:
        voices["A"] = max(high)
    return voices


class _Synth:
    """Пошаговое моделирование движения. Между точками путь линейный."""

    def __init__(self, cfg: Config, bands: Tuple[int, int]) -> None:
        self.cfg = cfg
        self.bands = bands
        # Фаза 0.25 даёт нулевое смещение: старт точно в центре
        self.phase = {v: 0.25 for v in VOICES}
        self.freq = {v: 0.0 for v in VOICES}
        self.swing = {"Z": cfg.swing_z, "A": cfg.swing_xy, "B": cfg.swing_xy}
        self.vmax = {"Z": cfg.max_z_speed, "A": cfg.max_xy_speed, "B": cfg.max_xy_speed}
        self.now = 0.0
        self.points: List[Point] = []
        self.emit()

    def position(self) -> Tuple[float, float, float]:
        cfg = self.cfg
        da = cfg.swing_xy / 2 * triangle(self.phase["A"])
        db = cfg.swing_xy / 2 * triangle(self.phase["B"])
        dz = cfg.swing_z / 2 * triangle(self.phase["Z"])
        # CoreXY: мотор A = X+Y, мотор B = X-Y
        x = cfg.center_x + (da + db) / 2
        y = cfg.center_y + (da - db) / 2
        z = cfg.center_z + dz
        return x, y, z

    def emit(self) -> None:
        x, y, z = self.position()
        self.points.append((self.now, x, y, z))

    def advance(self, to: float) -> None:
        dt = to - self.now
        if dt <= 0:
            return
        for v in VOICES:
            self.phase[v] += self.freq[v] * dt
        self.now = to

    def _next_extreme_dt(self) -> Optional[float]:
        best: Optional[float] = None
        for v in VOICES:
            f = self.freq[v]
            if f <= 0:
                continue
            ph = self.phase[v]
            k = math.floor(2 * ph + 1e-9) + 1
            dt = (k / 2 - ph) / f
            if best is None or dt < best:
                best = dt
        return best

    def run_until(self, t: float) -> None:
        """Ставит точки на всех экстремумах до момента t (не включая его)."""
        while True:
            dt = self._next_extreme_dt()
            if dt is None or self.now + dt >= t:
                break
            self.advance(self.now + dt)
            self.emit()

    def set_sounding(self, sounding: List[int]) -> None:
        assign = assign_voices(sounding, self.bands)
        for v in VOICES:
            if v in assign:
                f = fit_frequency(note_to_freq(assign[v]), self.swing[v], self.vmax[v], self.cfg)
                self.freq[v] = f
            else:
                self.freq[v] = 0.0


def read_events(path: str, cfg: Config) -> Tuple[List[tuple], int]:
    """Возвращает список (время, 'on'|'off', нота, канал) и число нот."""
    events: List[tuple] = []
    t = 0.0
    for msg in mido.MidiFile(path):
        t += msg.time  # время в секундах, mido учитывает темп
        if cfg.skip_drums and getattr(msg, "channel", None) == 9:
            continue
        if msg.type == "note_on" and msg.velocity > 0:
            events.append((t, "on", msg.note, msg.channel))
        elif msg.type == "note_off" or (msg.type == "note_on" and msg.velocity == 0):
            events.append((t, "off", msg.note, msg.channel))
    notes = sum(1 for e in events if e[1] == "on")
    return events, notes


def simulate(events: List[tuple], cfg: Config, bands: Tuple[int, int]) -> List[Point]:
    synth = _Synth(cfg, bands)
    active: List[Tuple[int, int]] = []  # (нота, канал) звучащих нот
    for t, kind, note, ch in events:
        synth.run_until(t)
        synth.advance(t)
        synth.emit()
        if kind == "on":
            active.append((note, ch))
        elif (note, ch) in active:
            active.remove((note, ch))
        synth.set_sounding([n for n, _ in active])
    # Незакрытые ноты останавливаем в конце
    synth.set_sounding([])
    synth.emit()
    return synth.points


def build_gcode(points: List[Point], cfg: Config) -> List[str]:
    lines = [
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
    for (t0, x0, y0, z0), (t1, x1, y1, z1) in zip(points, points[1:]):
        dt = t1 - t0
        if dt <= 1e-9:
            continue
        dist = math.sqrt((x1 - x0) ** 2 + (y1 - y0) ** 2 + (z1 - z0) ** 2)
        if dist < 1e-6:
            lines.append(f"G4 P{round(dt * 1000)}")
        else:
            feed = max(dist / dt * 60.0, 1.0)
            lines.append(f"G1 X{x1:.3f} Y{y1:.3f} Z{z1:.3f} F{feed:.1f}")
    if cfg.spreadcycle:
        lines += [s.format(0) for s in tmc]
    return lines


def convert_file(in_path: str, out_path: str, cfg: Optional[Config] = None) -> Stats:
    cfg = cfg or Config()
    cfg.validate()
    events, notes = read_events(in_path, cfg)
    pitches = [e[2] for e in events if e[1] == "on"]
    bands = note_bands(pitches)
    points = simulate(events, cfg, bands)
    lines = build_gcode(points, cfg)
    with open(out_path, "w", encoding="ascii", newline="\n") as f:
        f.write("\n".join(lines) + "\n")
    moves = sum(1 for line in lines if line.startswith("G1 X"))
    return Stats(lines=len(lines), moves=moves, duration=points[-1][0], notes=notes,
                 low_max=bands[0], mid_max=bands[1])
