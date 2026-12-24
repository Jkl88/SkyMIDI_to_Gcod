"""Графический интерфейс: MIDI -> G-code для Flashforge Adventurer 5M (Z-Mod)."""

import os
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

from midi2gcode import Config, convert_file

NUMERIC_FIELDS = [
    ("Стол: X min, мм", "x_min"),
    ("Стол: X max, мм", "x_max"),
    ("Стол: Y min, мм", "y_min"),
    ("Стол: Y max, мм", "y_max"),
    ("Стол: Z min, мм", "z_min"),
    ("Стол: Z max, мм", "z_max"),
    ("Центр X, мм", "center_x"),
    ("Центр Y, мм", "center_y"),
    ("Центр Z, мм", "center_z"),
    ("Макс. скорость A/B, мм/с", "max_xy_speed"),
    ("Макс. скорость Z, мм/с", "max_z_speed"),
    ("Скорость X/Y min, мм/мин", "feed_min"),
    ("Скорость X/Y max, мм/мин", "feed_max"),
    ("Частота Z min, Гц", "freq_min"),
    ("Частота Z max, Гц", "freq_max"),
    ("Шагов/мм A/B", "steps_ab"),
    ("Шагов/мм Z", "steps_z"),
]

BOOL_FIELDS = [
    ("Тихий режим выключать на время мелодии (SpreadCycle)", "spreadcycle"),
    ("Начинать с G28 (домашняя позиция)", "home"),
    ("Пропускать ударные (канал 10)", "skip_drums"),
]


class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("MIDI -> G-code (Adventurer 5M, Z-Mod)")
        self.resizable(False, False)
        defaults = Config()

        self.in_var = tk.StringVar()
        self.out_var = tk.StringVar()
        self.entries = {}
        self.bool_vars = {}

        pad = {"padx": 6, "pady": 3}
        files = ttk.LabelFrame(self, text="Файлы")
        files.grid(row=0, column=0, sticky="ew", padx=8, pady=6)
        ttk.Label(files, text="MIDI:").grid(row=0, column=0, sticky="w", **pad)
        ttk.Entry(files, textvariable=self.in_var, width=50).grid(row=0, column=1, **pad)
        ttk.Button(files, text="Выбрать...", command=self.pick_input).grid(row=0, column=2, **pad)
        ttk.Label(files, text="G-code:").grid(row=1, column=0, sticky="w", **pad)
        ttk.Entry(files, textvariable=self.out_var, width=50).grid(row=1, column=1, **pad)
        ttk.Button(files, text="Куда...", command=self.pick_output).grid(row=1, column=2, **pad)

        params = ttk.LabelFrame(self, text="Параметры стола, скорости и звука")
        params.grid(row=1, column=0, sticky="ew", padx=8, pady=6)
        for i, (label, attr) in enumerate(NUMERIC_FIELDS):
            row, col = i % 9, (i // 9) * 2
            ttk.Label(params, text=label).grid(row=row, column=col, sticky="w", **pad)
            entry = ttk.Entry(params, width=10)
            entry.insert(0, str(getattr(defaults, attr)))
            entry.grid(row=row, column=col + 1, **pad)
            self.entries[attr] = entry

        flags = ttk.LabelFrame(self, text="Опции")
        flags.grid(row=2, column=0, sticky="ew", padx=8, pady=6)
        for i, (label, attr) in enumerate(BOOL_FIELDS):
            var = tk.BooleanVar(value=getattr(defaults, attr))
            ttk.Checkbutton(flags, text=label, variable=var).grid(row=i, column=0, sticky="w", **pad)
            self.bool_vars[attr] = var

        ttk.Button(self, text="Конвертировать", command=self.convert).grid(row=3, column=0, pady=6)
        self.log = tk.Text(self, height=8, width=90, state="disabled")
        self.log.grid(row=4, column=0, padx=8, pady=6)

    def pick_input(self):
        path = filedialog.askopenfilename(filetypes=[("MIDI", "*.mid *.midi"), ("Все файлы", "*.*")])
        if path:
            self.in_var.set(path)
            self.out_var.set(os.path.splitext(path)[0] + ".gcode")

    def pick_output(self):
        path = filedialog.asksaveasfilename(defaultextension=".gcode",
                                            filetypes=[("G-code", "*.gcode"), ("Все файлы", "*.*")])
        if path:
            self.out_var.set(path)

    def build_config(self) -> Config:
        values = {}
        for attr, entry in self.entries.items():
            values[attr] = float(entry.get().replace(",", "."))
        for attr, var in self.bool_vars.items():
            values[attr] = bool(var.get())
        return Config(**values)

    def write_log(self, text):
        self.log.configure(state="normal")
        self.log.insert("end", text + "\n")
        self.log.see("end")
        self.log.configure(state="disabled")

    def convert(self):
        in_path = self.in_var.get().strip()
        out_path = self.out_var.get().strip()
        if not in_path or not out_path:
            messagebox.showerror("Ошибка", "Выберите MIDI-файл и путь для G-code.")
            return
        try:
            cfg = self.build_config()
            stats = convert_file(in_path, out_path, cfg)
        except ValueError as exc:
            messagebox.showerror("Ошибка параметров или файла", str(exc))
            return
        except Exception as exc:  # noqa: BLE001 - показываем любую ошибку разбора MIDI
            messagebox.showerror("Ошибка", f"Не удалось конвертировать: {exc}")
            return
        self.write_log(
            f"Готово: {out_path}\n"
            f"  нот: {stats.notes}, строк: {stats.lines}, движений: {stats.moves}, "
            f"длительность: {stats.duration:.1f} с\n"
            f"  группы нот: низкие <= {stats.low_max}, средние <= {stats.mid_max}, высокие выше"
        )


if __name__ == "__main__":
    App().mainloop()
