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
    fit_frequency,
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
    """Список (dt, pos_prev, pos_new, feed) для каждого G1/G4 после стартовой позиции."""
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
            dt = dist * 60.0 / f
            out.append((dt, pos, new))
            pos = new
            continue
        g = re.match(r"G4 P(\d+)", line)
        if g and pos is not None:
            out.append((int(g.group(1)) / 1000.0, pos, pos))
    return out


def sign_changes(values):
    count = 0
    prev = 0
    for v in values:
        if abs(v) < 1e-6:
            continue
        s = 1 if v > 0 else -1
        if prev and s != prev:
            count += 1
        prev = s
    return count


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

    def test_bass_note_frequency_on_z(self):
        # Три ноты одновременно: самая низкая (33) уходит на Z, 1 секунда
        text = self.convert([(0.0, 1.0, 33, 0), (0.0, 1.0, 57, 0), (0.0, 1.0, 69, 0)])
        dz = [b[2][2] - b[1][2] for b in trajectory(text)]
        # За 1 с: 2 * f разворотов, f после лимита скорости Z
        f = fit_frequency(note_to_freq(33), self.cfg.swing_z, self.cfg.max_z_speed, self.cfg)
        self.assertAlmostEqual(sign_changes(dz), 2 * f, delta=3)

    def test_single_note_only_x_axis(self):
        # Одна нота -> только ось X: Y и Z стоят на месте, X качается
        text = self.convert([(0.0, 1.0, 69, 0)])
        moves = trajectory(text)
        for _, _, new in moves:
            self.assertAlmostEqual(new[1], self.cfg.center_y, delta=0.002)
            self.assertAlmostEqual(new[2], self.cfg.center_z, delta=0.002)
        dx = [m[2][0] - m[1][0] for m in moves]
        f = fit_frequency(note_to_freq(69), self.cfg.swing_xy, self.cfg.max_xy_speed, self.cfg)
        self.assertAlmostEqual(sign_changes(dx), 2 * f, delta=4)

    def test_two_notes_use_x_and_y_not_z(self):
        text = self.convert([(0.0, 1.0, 57, 0), (0.0, 1.0, 69, 0)])
        moves = trajectory(text)
        for _, _, new in moves:
            self.assertAlmostEqual(new[2], self.cfg.center_z, delta=0.002)
        dx = [m[2][0] - m[1][0] for m in moves]
        dy = [m[2][1] - m[1][1] for m in moves]
        self.assertGreater(sign_changes(dx), 0)
        self.assertGreater(sign_changes(dy), 0)

    def test_voice_split_by_note_count(self):
        self.assertEqual(assign_voices([69]), {"X": 69})
        self.assertEqual(assign_voices([69, 33]), {"X": 69, "Y": 33})
        self.assertEqual(assign_voices([33, 57, 69]), {"X": 69, "Y": 57, "Z": 33})
        self.assertEqual(assign_voices([]), {})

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
        # Одни и те же 60 и 64 в разных файлах попадают в разные группы
        low_file = note_bands([60, 62, 64, 65, 66, 67])
        high_file = note_bands([40, 50, 60, 70, 80, 90])
        self.assertNotEqual(low_file, high_file)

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
            self.assertTrue(c.x_min <= x <= c.x_max, x)
            self.assertTrue(c.y_min <= y <= c.y_max, y)
            self.assertTrue(c.z_min <= z <= c.z_max, z)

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
            dx = new[0] - old[0]
            dy = new[1] - old[1]
            dz = new[2] - old[2]
            self.assertLessEqual((abs(dz) - eps) / dt, c.max_z_speed * 1.001)
            self.assertLessEqual((abs(dx + dy) - eps) / dt, c.max_xy_speed * 1.001)
            self.assertLessEqual((abs(dx - dy) - eps) / dt, c.max_xy_speed * 1.001)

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

    def test_z_only_with_three_or_more_notes(self):
        self.assertNotIn("Z", assign_voices([88, 90]))
        self.assertIn("Z", assign_voices([40, 88, 90]))

    def test_three_notes_table_moves(self):
        # Три ноты: самая низкая на Z, стол качается
        text = self.convert([(0.0, 1.0, 33, 0), (0.0, 1.0, 57, 0), (0.0, 1.0, 69, 0)])
        moves = trajectory(text)
        dz = [m[2][2] - m[1][2] for m in moves]
        self.assertGreater(sign_changes(dz), 20)

    def test_axis_swing_is_visible_and_centered(self):
        text = self.convert([(0.0, 1.0, 33, 0), (0.0, 1.0, 57, 0), (0.0, 1.0, 69, 0)])
        xs = [m[2][0] for m in trajectory(text)]
        c, s = self.cfg.center_x, self.cfg.swing_xy
        # x = центр + swing/2 * треугольная волна: |x - c| <= swing/2
        self.assertLessEqual(max(xs) - c, s / 2 + 0.01)
        self.assertLessEqual(c - min(xs), s / 2 + 0.01)
        self.assertGreater(max(xs) - min(xs), s / 4)  # движение заметно
        self.assertGreaterEqual(self.cfg.swing_xy, 1.0)

    def test_no_preheat_wait(self):
        text = self.convert([(0.0, 0.5, 60, 0)])
        self.assertNotIn("M109", text)
        self.assertNotIn("M190", text)
        self.assertIn("M104 S0", text)
        self.assertIn("M140 S0", text)

    def test_no_notes_raises(self):
        with self.assertRaises(ValueError):
            self.convert([])

    def test_invalid_config_raises(self):
        bad = Config(swing_xy=500.0)  # размах выходит за стол
        with self.assertRaises(ValueError):
            bad.validate()


if __name__ == "__main__":
    unittest.main()
