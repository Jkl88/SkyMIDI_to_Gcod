import time
import math
import os
import re
import random
import tempfile
import unittest

import mido

from midi2gcode import (
    Config,
    assign_voices,
    convert_file,
    motor_speed,
    xy_speed,
    note_bands,
    note_to_freq,
)

TICKS_PER_SEC = 960  # ticks_per_beat=480, темп 120 BPM


def write_midi(path, notes):
    """notes: список (начало_с, конец_с, нота, канал)."""
    mid = mido.MidiFile(ticks_per_beat=480)
    track = mido.MidiTrack()
    mid.tracks.append(track)
    track.append(mido.MetaMessage("set_tempo", tempo=500000, time=0))
    events = []
    for start, end, pitch, ch in notes:
        events.append((start, 1, mido.Message("note_on", note=pitch, velocity=80, channel=ch)))
        events.append((end, 0, mido.Message("note_off", note=pitch, velocity=0, channel=ch)))
    events.sort(key=lambda e: (e[0], e[1]))
    last = 0
    for sec, _, msg in events:
        ticks = int(round(sec * TICKS_PER_SEC))
        msg.time = ticks - last
        last = ticks
        track.append(msg)
    mid.save(path)


def trajectory(text):
    """Список (dt, pos_prev, pos_new) для каждого G1/G4 после стартовой позиции."""
    pos = None
    out = []
    for line in text.splitlines():
        m = re.match(r"G1 X(\S+) Y(\S+) Z(\S+) F(\S+)", line)
        if m:
            x, y, z, f = map(float, m.groups())
            if pos is None:  # стартовая G1 в центр
                pos = (x, y, z)
                continue
            new = (x, y, z)
            dist = math.dist(pos, new)
            dt = dist * 60.0 / f if dist > 0 else 0.0
            out.append((dt, pos, new))
            pos = new
            continue
        g = re.match(r"G4 P(\d+)", line)
        if g and pos is not None:
            out.append((int(g.group(1)) / 1000.0, pos, pos))
    return out


def motor_paths(text):
    """Пути моторов A (X+Y), B (X-Y) и Z в мм по G-code."""
    a = b = z = 0.0
    for _, old, new in trajectory(text):
        a += abs((new[0] + new[1]) - (old[0] + old[1]))
        b += abs((new[0] - new[1]) - (old[0] - old[1]))
        z += abs(new[2] - old[2])
    return a, b, z


class StructureCheckTests(unittest.TestCase):
    def _mk(self, track):
        import struct
        return (b"MThd" + struct.pack(">IHHH", 6, 0, 1, 480)
                + b"MTrk" + struct.pack(">I", len(track)) + track)

    def test_long_variable_length_rejected_fast(self):
        import time
        from midi2gcode import parse_midi
        data = self._mk(b"\xff" * 200_000 + b"\x7f\x90\x40\x40")
        t = time.monotonic()
        with self.assertRaises(ValueError):
            parse_midi(data, time.monotonic() + 10)
        self.assertLess(time.monotonic() - t, 1.0)

    def test_cyrillic_track_name_is_accepted(self):
        from midi2gcode import parse_midi
        name = "Мелодия".encode("cp1251")  # байты со старшим битом
        track = (b"\x00\xff\x03" + bytes([len(name)]) + name
                 + b"\x00\x90\x40\x40\x60\x80\x40\x00" + b"\x00\xff\x2f\x00")
        mid = parse_midi(self._mk(track), time.monotonic() + 10)
        self.assertEqual(len(mid.tracks), 1)

    def test_bytes_after_end_of_track_checked(self):
        from midi2gcode import parse_midi
        # Хвост 0xFF после FF 2F 00: mido читает его до границы блока, значит валидатор
        # обязан пройти его так же. Длинный VLQ в хвосте должен отклоняться быстро.
        track = b"\x00\x90\x40\x40\x60\x80\x40\x00\x00\xff\x2f\x00" + b"\xff\xff\xff\xff\x7f" * 2000
        t0 = time.monotonic()
        with self.assertRaises(ValueError):
            parse_midi(self._mk(track), time.monotonic() + 10)
        self.assertLess(time.monotonic() - t0, 2.0)

    def test_empty_track_accepted(self):
        from midi2gcode import parse_midi
        parse_midi(self._mk(b""), time.monotonic() + 10)

    def test_junk_rejected(self):
        import os
        from midi2gcode import parse_midi
        with self.assertRaises(ValueError):
            parse_midi(b"MThd" + b"\x00" * 10 + os.urandom(4000), time.monotonic() + 10)


class ConverterTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.cfg = Config()

    def convert(self, notes, cfg=None):
        mid_path = os.path.join(self.tmp, "in.mid")
        out_path = os.path.join(self.tmp, "out.gcode")
        write_midi(mid_path, notes)
        convert_file(mid_path, out_path, cfg or self.cfg)
        with open(out_path, encoding="ascii") as f:
            return f.read()

    def test_single_note_moves_x_at_step_rate(self):
        # A4 = 440 Гц, 80 шагов/мм -> 5.5 мм/с на каждом моторе за 1 с
        text = self.convert([(0.0, 1.0, 69, 0)])
        a, b, z = motor_paths(text)
        expected = xy_speed(69, self.cfg)
        self.assertAlmostEqual(a, expected, delta=0.02)
        self.assertAlmostEqual(b, expected, delta=0.02)
        self.assertAlmostEqual(z, 0.0, delta=0.002)
        # Чистое движение по X: Y не меняется
        for _, _, new in trajectory(text):
            self.assertAlmostEqual(new[1], self.cfg.center_y, delta=0.002)

    def test_two_notes_use_motor_a_and_b(self):
        # 69 (440 Гц) на A, 57 (220 Гц) на B, Z стоит
        text = self.convert([(0.0, 1.0, 57, 0), (0.0, 1.0, 69, 0)])
        a, b, z = motor_paths(text)
        self.assertAlmostEqual(a, xy_speed(69, self.cfg), delta=0.02)
        self.assertAlmostEqual(b, xy_speed(57, self.cfg), delta=0.02)
        self.assertAlmostEqual(z, 0.0, delta=0.002)

    def test_three_notes_bass_on_z(self):
        # 33 (55 Гц) на Z, 57 на B, 69 на A
        text = self.convert([(0.0, 1.0, 33, 0), (0.0, 1.0, 57, 0), (0.0, 1.0, 69, 0)])
        a, b, z = motor_paths(text)
        self.assertAlmostEqual(a, xy_speed(69, self.cfg), delta=0.02)
        self.assertAlmostEqual(b, xy_speed(57, self.cfg), delta=0.02)
        self.assertAlmostEqual(z, 55.0 / self.cfg.steps_z, delta=0.002)

    def test_long_note_bounces_inside_table(self):
        # 40 с одной ноты: мотор проходит больше стола, разворот на границе
        text = self.convert([(0.0, 40.0, 69, 0)])
        c = self.cfg
        for _, _, new in trajectory(text):
            x, y, z = new
            self.assertTrue(c.x_min - 0.002 <= x <= c.x_max + 0.002, x)
            self.assertTrue(c.y_min - 0.002 <= y <= c.y_max + 0.002, y)
        a, b, _ = motor_paths(text)
        # Суммарный путь моторов = скорость * время, разворот его не меняет
        self.assertAlmostEqual(a + b, xy_speed(69, c) * 2 * 40.0, delta=0.5)

    def test_positions_stay_inside_table(self):
        rnd = random.Random(1)
        notes = []
        for _ in range(60):
            start = rnd.uniform(0, 4)
            notes.append((start, start + rnd.uniform(0.1, 0.8), rnd.randint(28, 84), 0))
        text = self.convert(notes)
        c = self.cfg
        for _, _, new in trajectory(text):
            x, y, z = new
            self.assertTrue(c.x_min - 0.002 <= x <= c.x_max + 0.002, x)
            self.assertTrue(c.y_min - 0.002 <= y <= c.y_max + 0.002, y)
            self.assertTrue(c.z_min - 0.002 <= z <= c.z_max + 0.002, z)

    def test_speed_limits_respected(self):
        rnd = random.Random(2)
        notes = []
        for _ in range(60):
            start = rnd.uniform(0, 4)
            notes.append((start, start + rnd.uniform(0.1, 0.8), rnd.randint(28, 96), 0))
        text = self.convert(notes)
        c = self.cfg
        eps = 0.002  # округление координат до 0.001 мм
        for dt, old, new in trajectory(text):
            if dt <= 0:
                continue
            dz = new[2] - old[2]
            da = (new[0] + new[1]) - (old[0] + old[1])
            db = (new[0] - new[1]) - (old[0] - old[1])
            self.assertLessEqual((abs(dz) - eps) / dt, c.max_z_speed * 1.001)
            self.assertLessEqual((abs(da) - eps) / dt, c.max_xy_speed * 1.001)
            self.assertLessEqual((abs(db) - eps) / dt, c.max_xy_speed * 1.001)

    def test_stealth_mode_on_and_off(self):
        text = self.convert([(0.0, 0.5, 60, 0)])
        lines = text.splitlines()
        first_move = next(i for i, l in enumerate(lines) if l.startswith("G1 X") and "F3000" not in l)
        on = [i for i, l in enumerate(lines) if "en_spreadcycle VALUE=1" in l]
        off = [i for i, l in enumerate(lines) if "en_spreadcycle VALUE=0" in l]
        self.assertEqual(len(on), 3)
        self.assertEqual(len(off), 3)
        self.assertTrue(max(on) < first_move)
        self.assertTrue(min(off) > first_move)

    def test_no_preheat_wait(self):
        text = self.convert([(0.0, 0.5, 60, 0)])
        self.assertNotIn("M109", text)
        self.assertNotIn("M190", text)
        self.assertIn("M104 S0", text)
        self.assertIn("M140 S0", text)

    def test_voice_split_by_note_count(self):
        self.assertEqual(assign_voices([69]), {"A": 69, "B": 69})
        self.assertEqual(assign_voices([69, 33]), {"A": 69, "B": 33})
        self.assertEqual(assign_voices([33, 57, 69]), {"A": 69, "B": 57, "Z": 33})
        self.assertEqual(assign_voices([]), {})

    def test_z_only_with_three_or_more_notes(self):
        self.assertNotIn("Z", assign_voices([88, 90]))
        self.assertIn("Z", assign_voices([40, 88, 90]))

    def test_motor_speed_folds_octave_above_limit(self):
        # 440 Гц при лимите 100 мм/с и 80 шагов/мм: 440/80 = 5.5 мм/с, в лимите
        self.assertAlmostEqual(motor_speed(440.0, 80.0, 100.0, self.cfg), 5.5)
        # 4000 Гц дало бы 50 мм/с, при лимите 20 мм/с сдвигается на октаву
        self.assertLessEqual(motor_speed(4000.0, 80.0, 20.0, self.cfg), 20.0)

    def test_bands_split_notes_into_thirds(self):
        pitches = list(range(40, 70))  # 30 нот
        low_max, mid_max = note_bands(pitches)
        low = [p for p in pitches if p <= low_max]
        mid = [p for p in pitches if low_max < p <= mid_max]
        high = [p for p in pitches if p > mid_max]
        self.assertEqual(len(low), 10)
        self.assertEqual(len(mid), 10)
        self.assertEqual(len(high), 10)

    def test_bands_depend_on_file_not_fixed_note(self):
        low_file = note_bands([60, 62, 64, 65, 66, 67])
        high_file = note_bands([40, 50, 60, 70, 80, 90])
        self.assertNotEqual(low_file, high_file)

    def test_no_notes_raises(self):
        with self.assertRaises(ValueError):
            self.convert([])

    def test_note_starts_on_edge_stays_inside(self):
        # Центр ровно на границе: нота с движением наружу не должна уйти за стол
        cfg = Config(center_x=190.0, x_max=190.0)
        text = self.convert([(0.0, 5.0, 69, 0)], cfg)
        for _, _, new in trajectory(text):
            self.assertLessEqual(new[0], 190.0 + 0.002)
        a, b, _ = motor_paths(text)
        self.assertAlmostEqual(a + b, 2 * xy_speed(69, cfg) * 5.0, delta=0.1)

    def test_note_starts_on_corner_stays_inside(self):
        cfg = Config(center_x=190.0, x_max=190.0, center_y=190.0, y_max=190.0)
        text = self.convert([(0.0, 3.0, 69, 0), (0.0, 3.0, 57, 0)], cfg)
        for _, _, new in trajectory(text):
            self.assertLessEqual(new[0], 190.0 + 0.002)
            self.assertLessEqual(new[1], 190.0 + 0.002)

    def test_feedrate_in_window_for_xy(self):
        # Одна нота на X: все подачи движения в окне 5000..15000 мм/мин
        text = self.convert([(0.0, 2.0, 57, 0)])
        feeds = [f for f in re.findall(r"G1 X\S+ Y\S+ Z\S+ F(\S+)", text) if f not in ("3000", "3000.0")]
        self.assertGreater(len(feeds), 0)
        for f in feeds:
            self.assertGreaterEqual(float(f), 5000.0 - 0.5)
            self.assertLessEqual(float(f), 15000.0 + 0.5)

    def test_xy_speed_octave_window(self):
        for note in range(20, 110):
            v = xy_speed(note, self.cfg)
            self.assertGreaterEqual(v * 60, self.cfg.feed_min - 1e-6)
            self.assertLessEqual(v * 60, self.cfg.feed_max + 1e-6)

    def test_each_new_note_reverses_direction(self):
        # Две ноты подряд: вторая начинается через 1 с и должна развернуть ход
        # Короткие ноты: голова не доходит до края, отражения нет
        text = self.convert([(0.0, 0.2, 69, 0), (0.2, 0.4, 69, 0)])
        t = 0.0
        first, second = 0.0, 0.0
        for dt, old, new in trajectory(text):
            start, t = t, t + dt
            dx = new[0] - old[0]
            if t <= 0.2 + 1e-9:
                first += dx
            elif start >= 0.2 - 1e-9:
                second += dx
        self.assertNotEqual(first, 0.0)
        self.assertNotEqual(second, 0.0)
        # Знак движения у второй ноты противоположен первой
        self.assertLess(first * second, 0.0)

    def test_chord_reverses_once(self):
        # Аккорд из двух нот в один момент: один разворот, ход в минус
        text = self.convert([(0.0, 1.0, 57, 0), (0.0, 1.0, 69, 0)])
        dxs = [new[0] - old[0] for _, old, new in trajectory(text)]
        self.assertLess(sum(dxs), 0.0)

    def test_invalid_bounds_raise(self):
        with self.assertRaises(ValueError):
            Config(x_min=190.0, x_max=190.0).validate()

    def test_invalid_config_raises(self):
        with self.assertRaises(ValueError):
            Config(max_xy_speed=-1.0).validate()
        with self.assertRaises(ValueError):
            Config(center_x=500.0).validate()


if __name__ == "__main__":
    unittest.main()
