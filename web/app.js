(() => {
  "use strict";

  const NUMERIC_FIELDS = [
    ["x_min", "Стол: X min, мм", "→"],
    ["x_max", "Стол: X max, мм", "↔"],
    ["y_min", "Стол: Y min, мм", "←"],
    ["y_max", "Стол: Y max, мм", "↕"],
    ["z_min", "Стол: Z min, мм", "⇣"],
    ["z_max", "Стол: Z max, мм", "⇡"],
    ["center_x", "Центр X, мм", "◎"],
    ["center_y", "Центр Y, мм", "◎"],
    ["center_z", "Центр Z, мм", "◎"],
    ["max_xy_speed", "Макс. скорость A/B, мм/с", "◔"],
    ["max_z_speed", "Макс. скорость Z, мм/с", "◔"],
    ["feed_min", "Скорость X/Y min, мм/мин", "◔"],
    ["feed_max", "Скорость X/Y max, мм/мин", "◔"],
    ["freq_min", "Частота Z min, Гц", "∿"],
    ["freq_max", "Частота Z max, Гц", "∿"],
    ["steps_ab", "Шагов/мм A/B", "⦀"],
    ["steps_z", "Шагов/мм Z", "⦀"],
  ];

  const BOOL_FIELDS = [
    ["spreadcycle", "Тихий режим выключать на время мелодии (SpreadCycle)"],
    ["home", "Начинать с G28 (домашняя позиция)"],
    ["skip_drums", "Пропускать ударные (канал 10)"],
  ];

  const MAX_UPLOAD = 2 * 1024 * 1024;

  const $ = (sel) => document.querySelector(sel);
  const form = $("#form");
  const fileInput = $("#midiInput");
  const fileName = $("#fileName");
  const outName = $("#outName");
  const drop = $("#drop");
  const convertBtn = $("#convertBtn");
  const result = $("#result");
  const topStatus = $("#topStatus");

  let defaults = {};
  let selectedFile = null;

  // ---------- Вкладки ----------
  document.querySelectorAll(".nav-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      document.querySelectorAll(".nav-btn").forEach((b) => b.classList.toggle("active", b === btn));
      document.querySelectorAll(".tab").forEach((t) =>
        t.classList.toggle("active", t.id === "tab-" + btn.dataset.tab));
    });
  });

  // ---------- Состояние ----------
  function setStatus(state, title, text) {
    result.classList.remove("error", "busy");
    topStatus.classList.remove("busy", "error");
    if (state === "error") { result.classList.add("error"); topStatus.classList.add("error"); }
    if (state === "busy") { result.classList.add("busy"); topStatus.classList.add("busy"); }
    $("#resultIcon").textContent = state === "error" ? "!" : state === "busy" ? "…" : "✓";
    $("#resultTitle").textContent = title;
    $("#resultText").textContent = text;
    topStatus.lastChild.textContent = state === "error" ? "Ошибка" :
      state === "busy" ? "Конвертация…" : "Готов к работе";
  }

  // ---------- Файл ----------
  function acceptFile(file) {
    if (!file) return;
    if (file.size > MAX_UPLOAD) {
      setStatus("error", "Файл слишком большой", `Максимум ${MAX_UPLOAD / 1024 / 1024} МБ`);
      return;
    }
    selectedFile = file;
    fileName.textContent = file.name;
    fileName.classList.remove("placeholder");
    outName.textContent = file.name.replace(/\.[^.]+$/, "") + ".gcode";
    outName.classList.remove("placeholder");
    setStatus("ok", "Файл выбран", "Проверьте параметры и нажмите «Конвертировать»");
  }

  fileInput.addEventListener("change", () => acceptFile(fileInput.files[0]));
  ["dragenter", "dragover"].forEach((ev) =>
    drop.addEventListener(ev, (e) => { e.preventDefault(); drop.classList.add("dragover"); }));
  ["dragleave", "drop"].forEach((ev) =>
    drop.addEventListener(ev, (e) => { e.preventDefault(); drop.classList.remove("dragover"); }));
  drop.addEventListener("drop", (e) => acceptFile(e.dataTransfer.files[0]));

  // ---------- Параметры ----------
  function buildParams() {
    const wrap = $("#params");
    wrap.innerHTML = "";
    for (const [key, label, icon] of NUMERIC_FIELDS) {
      const row = document.createElement("div");
      row.className = "param";
      row.innerHTML = `<label for="p-${key}"><span aria-hidden="true">${icon}</span> ${label}</label>
        <input type="number" step="any" id="p-${key}" name="${key}">`;
      wrap.appendChild(row);
    }
    const opts = $("#options");
    opts.innerHTML = "";
    for (const [key, label] of BOOL_FIELDS) {
      const row = document.createElement("label");
      row.className = "option";
      row.innerHTML = `<input type="checkbox" id="o-${key}" name="${key}"> <span>${label}</span>`;
      opts.appendChild(row);
    }
    fillForm(defaults);
  }

  function fillForm(values) {
    for (const [key] of NUMERIC_FIELDS) {
      const el = $("#p-" + key);
      if (el && values[key] !== undefined) el.value = values[key];
    }
    for (const [key] of BOOL_FIELDS) {
      const el = $("#o-" + key);
      if (el && values[key] !== undefined) el.checked = !!values[key];
    }
  }

  function collectConfig() {
    const cfg = {};
    for (const [key] of NUMERIC_FIELDS) {
      const el = $("#p-" + key);
      const raw = el.value.trim().replace(",", ".");
      const num = Number(raw);
      el.classList.toggle("invalid", raw === "" || !Number.isFinite(num));
      if (raw === "" || !Number.isFinite(num)) throw new Error(`Проверьте поле: ${key}`);
      cfg[key] = num;
    }
    for (const [key] of BOOL_FIELDS) cfg[key] = $("#o-" + key).checked;
    return cfg;
  }

  $("#resetBtn").addEventListener("click", () => {
    fillForm(defaults);
    document.querySelectorAll(".invalid").forEach((el) => el.classList.remove("invalid"));
    setStatus("ok", "Значения сброшены", "Восстановлены параметры по умолчанию");
  });

  // ---------- Конвертация ----------
  form.addEventListener("submit", async (e) => {
    e.preventDefault();
    if (!selectedFile) {
      setStatus("error", "Файл не выбран", "Выберите MIDI-файл");
      return;
    }
    let config;
    try {
      config = collectConfig();
    } catch (err) {
      setStatus("error", "Ошибка параметров", err.message);
      return;
    }

    const body = new FormData();
    body.append("midi", selectedFile, selectedFile.name);
    body.append("config", JSON.stringify(config));

    convertBtn.disabled = true;
    setStatus("busy", "Конвертация…", "Это занимает несколько секунд");
    try {
      const resp = await fetch("/api/convert", { method: "POST", body });
      if (!resp.ok) {
        let msg = `Ошибка сервера (${resp.status})`;
        try { msg = (await resp.json()).error || msg; } catch (_) { /* не JSON */ }
        throw new Error(msg);
      }
      const blob = await resp.blob();
      const name = outName.textContent || "melody.gcode";
      download(blob, name);
      const h = (k) => resp.headers.get(k);
      setStatus("ok", "Готово: " + name,
        `нот: ${h("X-Notes")}, строк: ${h("X-Lines")}, движений: ${h("X-Moves")}, ` +
        `длительность: ${h("X-Duration")} с · группы: низкие ≤ ${h("X-Low-Max")}, средние ≤ ${h("X-Mid-Max")}`);
    } catch (err) {
      setStatus("error", "Не удалось конвертировать", err.message);
    } finally {
      convertBtn.disabled = false;
    }
  });

  function download(blob, name) {
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = name;
    document.body.appendChild(a);
    a.click();
    a.remove();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  }

  // ---------- Старт ----------
  fetch("/api/defaults")
    .then((r) => r.json())
    .then((d) => { defaults = d; buildParams(); })
    .catch(() => {
      buildParams();
      setStatus("error", "Нет связи с сервером", "Не удалось загрузить значения по умолчанию");
    });
})();
