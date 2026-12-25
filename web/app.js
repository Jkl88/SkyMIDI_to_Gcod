(() => {
  "use strict";

  // ---------- Описание параметров ----------
  // key: имя поля Config; label: подпись; help: пояснение (всплывает по «?»)
  const GROUPS_LEFT = [
    { title: "Стол", fields: [
      { key: "x_min", label: "X min, мм", help: "Левая граница стола по оси X (мм). Нулевая точка — центр стола. Должна совпадать с position_min по X в printer.cfg." },
      { key: "x_max", label: "X max, мм", help: "Правая граница стола по оси X (мм). Головка не выйдет за неё: на границе мотор разворачивается." },
      { key: "y_min", label: "Y min, мм", help: "Нижняя граница стола по оси Y (мм). Должна совпадать с position_min по Y в printer.cfg." },
      { key: "y_max", label: "Y max, мм", help: "Верхняя граница стола по оси Y (мм)." },
      { key: "z_min", label: "Z min, мм", help: "Нижняя граница стола по Z (мм). Стол по Z двигается только для басовых нот, при трёх и более звучащих нотах." },
      { key: "z_max", label: "Z max, мм", help: "Верхняя граница стола по Z (мм). Не выше max_z в printer.cfg." },
    ]},
    { title: "Центр (старт головы)", fields: [
      { key: "center_x", label: "Центр X, мм", help: "Стартовая позиция головы по X (мм). Мелодия начинается отсюда." },
      { key: "center_y", label: "Центр Y, мм", help: "Стартовая позиция головы по Y (мм)." },
      { key: "center_z", label: "Центр Z, мм", help: "Стартовая высота стола по Z (мм)." },
    ]},
  ];

  const GROUPS_RIGHT = [
    { title: "Скорость X/Y", fields: [
      { key: "feed_min", label: "min, мм/мин", help: "Нижняя граница скорости X/Y (мм/мин). Ноты, которые выходят за окно, сдвигаются на октаву, интервалы внутри окна сохраняются." },
      { key: "feed_max", label: "max, мм/мин", help: "Верхняя граница скорости X/Y (мм/мин). Должна укладываться в лимит мотора A/B: 15000 мм/мин = 250 мм/с." },
    ]},
    { title: "Лимиты моторов", fields: [
      { key: "max_xy_speed", label: "Макс. A/B, мм/с", help: "Лимит скорости моторов A и B (мм/с). Должен быть не меньше max_velocity в printer.cfg; по умолчанию 250." },
      { key: "max_z_speed", label: "Макс. Z, мм/с", help: "Лимит скорости стола по Z (мм/с). По умолчанию 20. Должен быть не меньше max_z_velocity в printer.cfg." },
    ]},
    { title: "Частота Z", fields: [
      { key: "freq_min", label: "min, Гц", help: "Минимальная частота шагов для оси Z (Гц). Более низкие ноты сдвигаются вверх на октаву." },
      { key: "freq_max", label: "max, Гц", help: "Максимальная частота шагов для оси Z (Гц). Более высокие ноты сдвигаются вниз на октаву." },
    ]},
    { title: "Шаги на мм", fields: [
      { key: "steps_ab", label: "A/B", help: "Шагов на миллиметр для моторов A и B (CoreXY). По умолчанию 80 при микрошаге 16. Проверьте по своей конфигурации." },
      { key: "steps_z", label: "Z", help: "Шагов на миллиметр для оси Z. По умолчанию 400 при микрошаге 16." },
    ]},
  ];

  const OPTIONS = [
    { key: "spreadcycle", label: "Тихий режим выключать на время мелодии (SpreadCycle)",
      help: "В начале мелодии драйверы X, Y, Z переключаются в громкий режим SpreadCycle, в конце возвращаются в StealthChop. Если печать остановлена посередине, драйверы останутся громкими до FIRMWARE_RESTART." },
    { key: "home", label: "Начинать с G28 (домашняя позиция)",
      help: "Добавляет G28 в начало файла: принтер сначала уходит в домашнюю позицию. Выключайте, только если принтер уже в нуле." },
    { key: "skip_drums", label: "Пропускать ударные (канал 10)",
      help: "Пропускает канал 10 (ударные). У ударных нет определённой высоты тона, поэтому они обычно только мешают." },
  ];

  const ALL_NUMERIC = [...GROUPS_LEFT, ...GROUPS_RIGHT].flatMap((g) => g.fields.map((f) => f.key));
  const ALL_BOOL = OPTIONS.map((o) => o.key);
  const MAX_UPLOAD = 256 * 1024;
  const LIST_KEY = "skymidi.midis";
  const LIST_LIMIT = 20;

  const $ = (sel) => document.querySelector(sel);
  const el = (tag, props = {}, children = []) => {
    const node = document.createElement(tag);
    Object.assign(node, props);
    for (const c of children) node.append(c);
    return node;
  };

  // ---------- Состояние ----------
  const state = {
    defaults: {},
    midi: null,          // { id, name, size } — выбранный MIDI
    gcode: null,         // { id, name } — готовый G-code на сервере
    busy: false,
  };

  // ---------- Вкладки ----------
  document.querySelectorAll(".nav-btn").forEach((btn) => {
    btn.addEventListener("click", () => showTab(btn.dataset.tab));
  });
  function showTab(name) {
    document.querySelectorAll(".nav-btn").forEach((b) => b.classList.toggle("active", b.dataset.tab === name));
    document.querySelectorAll(".tab").forEach((t) => t.classList.toggle("active", t.id === "tab-" + name));
    closeTip();
  }

  // ---------- Сообщения и статус ----------
  function message(text, kind = "") {
    const box = $("#message");
    box.textContent = text;
    box.className = "message " + kind;
    box.hidden = !text;
    state.lastKind = kind;
    setPill(kind);
  }
  function setPill(kind) {
    const pill = $("#topStatus");
    pill.className = "status-pill " + (kind === "error" ? "error" : state.busy ? "busy" : "");
    pill.lastElementChild.textContent = kind === "error" ? "Ошибка" : state.busy ? "Конвертация…" : "Готов к работе";
  }
  function endBusy() {
    state.busy = false;
    setPill(state.lastKind || "");
    renderConverter();
  }

  // ---------- Список MIDI (локально в браузере) ----------
  function loadList() {
    try { return JSON.parse(localStorage.getItem(LIST_KEY) || "[]"); } catch (_) { return []; }
  }
  function saveList(list) {
    localStorage.setItem(LIST_KEY, JSON.stringify(list.slice(0, LIST_LIMIT)));
  }
  function addToList(item) {
    const list = loadList().filter((x) => x.id !== item.id);
    list.unshift({ id: item.id, name: item.name, size: item.size, added: Date.now() });
    saveList(list);
  }
  function removeFromList(id) {
    saveList(loadList().filter((x) => x.id !== id));
  }

  // Проверяем, что файлы из списка ещё живы на сервере (старше 30 мин — удалены)
  async function pruneList() {
    const list = loadList();
    const alive = [];
    for (const item of list) {
      try {
        const r = await fetch(`/api/midi/${item.id}`);
        if (r.ok) alive.push(item);
      } catch (_) { alive.push(item); } // сеть недоступна: не трогаем список
    }
    if (alive.length !== list.length) saveList(alive);
    if (state.midi && !alive.some((x) => x.id === state.midi.id)) {
      state.midi = null;
    }
    renderList();
    renderConverter();
  }

  // ---------- Загрузка MIDI ----------
  async function uploadMidi(file) {
    if (!file) return null;
    if (file.size > MAX_UPLOAD) {
      message(`Файл больше ${MAX_UPLOAD / 1024} КБ`, "error");
      return null;
    }
    const body = new FormData();
    body.append("midi", file, file.name);
    message("Загружаем файл…");
    try {
      const resp = await fetch("/api/midi", { method: "POST", body });
      const data = await resp.json().catch(() => ({}));
      if (!resp.ok) throw new Error(data.error || `Ошибка сервера (${resp.status})`);
      const item = { id: data.id, name: data.name, size: data.size };
      addToList(item);
      message("");
      return item;
    } catch (err) {
      message(err.message, "error");
      return null;
    }
  }

  async function selectMidi(item) {
    await dropGcode();
    state.midi = item;
    renderConverter();
    renderList();
    message("");
  }

  // ---------- G-code: состояние «готов к скачиванию» ----------
  async function dropGcode() {
    if (!state.gcode) return;
    const id = state.gcode.id;
    state.gcode = null;
    try { await fetch(`/api/gcode/${id}`, { method: "DELETE" }); } catch (_) { /* истечёт сам */ }
  }

  function resetConversion() {
    // Параметры или файл изменились — готовый G-code больше не актуален
    if (state.gcode) { dropGcode(); renderConverter(); message(""); }
  }

  // ---------- Рендер конвертера ----------
  function renderConverter() {
    const field = $("#midiField");
    field.textContent = "";
    if (state.midi) {
      field.append(el("span", { textContent: state.midi.name }));
    } else {
      field.append(el("span", { className: "placeholder", textContent: "Выберите MIDI файл…" }));
    }

    const gRow = $("#gcodeRow");
    gRow.hidden = !!state.gcode;
    const gField = $("#gcodeField");
    gField.textContent = "";
    gField.append(el("span", {
      className: state.midi ? "" : "placeholder",
      textContent: state.midi ? state.midi.name.replace(/\.[^.]+$/, "") + ".gcode" : "—",
    }));

    const btn = $("#actionBtn");
    if (state.gcode) {
      btn.textContent = "Скачать G-code";
      btn.classList.add("download");
    } else {
      btn.textContent = "Конвертировать";
      btn.classList.remove("download");
    }
    btn.disabled = state.busy;
  }

  // ---------- Рендер списка MIDI ----------
  function renderList() {
    const ul = $("#midiList");
    ul.textContent = "";
    const list = loadList();
    $("#midiEmpty").hidden = list.length > 0;
    for (const item of list) {
      const when = new Date(item.added).toLocaleTimeString("ru-RU", { hour: "2-digit", minute: "2-digit" });
      const convert = el("button", { type: "button", className: "btn btn-primary btn-small", textContent: "Конвертировать" });
      convert.addEventListener("click", async () => {
        await selectMidi(item);
        showTab("converter");
      });
      const del = el("button", { type: "button", className: "btn btn-danger", textContent: "×", title: "Удалить с сервера" });
      del.addEventListener("click", async () => {
        try { await fetch(`/api/midi/${item.id}`, { method: "DELETE" }); } catch (_) { /* не критично */ }
        removeFromList(item.id);
        if (state.midi && state.midi.id === item.id) { state.midi = null; await dropGcode(); }
        renderList();
        renderConverter();
      });
      ul.append(el("li", {}, [
        el("span", { className: "midi-name", textContent: item.name, title: item.name }),
        el("span", { className: "midi-meta", textContent: `${(item.size / 1024).toFixed(1)} КБ · ${when}` }),
        convert,
        del,
      ]));
    }
  }

  // ---------- Параметры ----------
  function fieldRow(f) {
    const input = el("input", { type: "number", step: "any", id: "p-" + f.key, name: f.key });
    const info = el("button", { type: "button", className: "info", textContent: "?", "aria-label": "Пояснение: " + f.label, "aria-expanded": "false" });
    info.addEventListener("click", (e) => { e.stopPropagation(); toggleTip(info, f.help); });
    input.addEventListener("input", () => { input.classList.remove("invalid"); resetConversion(); });
    return el("div", { className: "param" }, [
      el("label", { htmlFor: input.id, textContent: f.label }),
      input,
      info,
    ]);
  }

  function groupBox(g) {
    return el("div", { className: "group" }, [
      el("h3", { className: "group-title", textContent: g.title }),
      ...g.fields.map(fieldRow),
    ]);
  }

  function buildParams() {
    const left = el("div", { className: "group-col" }, GROUPS_LEFT.map(groupBox));
    const right = el("div", { className: "group-col" }, GROUPS_RIGHT.map(groupBox));
    $("#params").replaceChildren(left, right);
    $("#options").replaceChildren(...OPTIONS.map((o) => {
      const cb = el("input", { type: "checkbox", id: "o-" + o.key, name: o.key });
      cb.addEventListener("change", resetConversion);
      const info = el("button", { type: "button", className: "info", textContent: "?", "aria-label": "Пояснение: " + o.label, "aria-expanded": "false" });
      info.addEventListener("click", (e) => { e.stopPropagation(); toggleTip(info, o.help); });
      return el("label", { className: "option" }, [cb, el("span", { textContent: o.label }), info]);
    }));
    // Эквалайзер — статичный, как в макете
    const heights = [22, 38, 30, 56, 44, 70, 52, 88, 64, 40, 78, 96, 58, 36, 62, 84, 50, 30, 44, 72, 90, 60, 34, 52, 80, 46, 28, 66, 42, 24];
    $("#eq").replaceChildren(...heights.map((h, i) => el("span", { className: i % 3 === 2 ? "v" : "", style: `height:${h}%` })));
    fillForm(state.defaults);
  }

  function fillForm(values) {
    for (const key of ALL_NUMERIC) {
      const input = $("#p-" + key);
      if (input && values[key] !== undefined) {
        input.value = values[key];
        input.classList.remove("invalid");
      }
    }
    for (const key of ALL_BOOL) {
      const cb = $("#o-" + key);
      if (cb && values[key] !== undefined) cb.checked = !!values[key];
    }
  }

  function collectConfig() {
    const cfg = {};
    for (const key of ALL_NUMERIC) {
      const input = $("#p-" + key);
      const raw = input.value.trim().replace(",", ".");
      const num = Number(raw);
      const bad = raw === "" || !Number.isFinite(num);
      input.classList.toggle("invalid", bad);
      if (bad) throw new Error(`Проверьте поле: ${key}`);
      cfg[key] = num;
    }
    for (const key of ALL_BOOL) cfg[key] = $("#o-" + key).checked;
    return cfg;
  }

  $("#resetBtn").addEventListener("click", () => {
    fillForm(state.defaults);
    resetConversion();
    message("Значения сброшены к умолчаниям");
  });

  // ---------- Подсказки «?» ----------
  const tip = $("#tip");
  let tipOwner = null;
  function toggleTip(owner, text) {
    if (tipOwner === owner) { closeTip(); return; }
    closeTip();
    tipOwner = owner;
    owner.setAttribute("aria-expanded", "true");
    tip.textContent = text;
    tip.hidden = false;
    const r = owner.getBoundingClientRect();
    const width = Math.min(320, window.innerWidth - 24);
    tip.style.width = width + "px";
    let left = r.left + r.width / 2 - width / 2;
    left = Math.max(12, Math.min(left, window.innerWidth - width - 12));
    let top = r.bottom + 8;
    if (top + tip.offsetHeight > window.innerHeight - 12) top = r.top - tip.offsetHeight - 8;
    tip.style.left = left + "px";
    tip.style.top = Math.max(12, top) + "px";
  }
  function closeTip() {
    if (tipOwner) tipOwner.setAttribute("aria-expanded", "false");
    tipOwner = null;
    tip.hidden = true;
  }
  document.addEventListener("click", (e) => { if (!tip.contains(e.target)) closeTip(); });
  document.addEventListener("keydown", (e) => { if (e.key === "Escape") closeTip(); });
  window.addEventListener("resize", closeTip);

  // ---------- Выбор файла на конвертере ----------
  $("#pickBtn").addEventListener("click", () => $("#midiInput").click());
  $("#midiInput").addEventListener("change", async (e) => {
    const item = await uploadMidi(e.target.files[0]);
    e.target.value = "";
    if (item) await selectMidi(item);
  });

  // ---------- Загрузка во вкладке MIDI ----------
  $("#uploadBtn").addEventListener("click", () => $("#uploadInput").click());
  $("#uploadInput").addEventListener("change", async (e) => {
    await uploadMidi(e.target.files[0]);
    e.target.value = "";
    renderList();
  });
  const zone = $("#uploadZone");
  ["dragenter", "dragover"].forEach((ev) => zone.addEventListener(ev, (e) => { e.preventDefault(); zone.classList.add("dragover"); }));
  ["dragleave", "drop"].forEach((ev) => zone.addEventListener(ev, (e) => { e.preventDefault(); zone.classList.remove("dragover"); }));
  zone.addEventListener("drop", async (e) => {
    await uploadMidi(e.dataTransfer.files[0]);
    renderList();
  });

  // ---------- Конвертация и скачивание ----------
  $("#actionBtn").addEventListener("click", async () => {
    if (state.gcode) return download();
    return convert();
  });

  async function convert() {
    if (!state.midi) { message("Сначала выберите MIDI-файл", "error"); return; }
    let config;
    try {
      config = collectConfig();
    } catch (err) {
      message(err.message, "error");
      return;
    }
    const body = new FormData();
    body.append("midi_id", state.midi.id);
    body.append("config", JSON.stringify(config));

    state.busy = true;
    renderConverter();
    message("Конвертация… это занимает несколько секунд");
    try {
      const resp = await fetch("/api/convert", { method: "POST", body });
      const data = await resp.json().catch(() => ({}));
      if (!resp.ok) {
        if (resp.status === 400 && /истёк/.test(data.error || "")) {
          removeFromList(state.midi.id);
          state.midi = null;
          renderList();
        }
        throw new Error(data.error || `Ошибка сервера (${resp.status})`);
      }
      state.gcode = { id: data.id, name: data.name };
      const s = data.stats;
      message(`Готово: нот ${s.notes}, строк ${s.lines}, движений ${s.moves}, ` +
              `длительность ${s.duration} с. Нажмите «Скачать G-code».`, "ok");
    } catch (err) {
      message(err.message, "error");
    } finally {
      endBusy();
    }
  }

  async function download() {
    const gc = state.gcode;
    state.busy = true;
    renderConverter();
    try {
      const resp = await fetch(`/api/gcode/${gc.id}`);
      if (!resp.ok) {
        state.gcode = null;
        throw new Error("Файл уже скачан или истёк. Конвертируйте заново.");
      }
      const blob = await resp.blob();
      triggerDownload(blob, gc.name);
      state.gcode = null;
      message(`Скачано: ${gc.name}. Файл удалён с сервера.`, "ok");
    } catch (err) {
      message(err.message, "error");
    } finally {
      endBusy();
    }
  }

  function triggerDownload(blob, name) {
    const url = URL.createObjectURL(blob);
    const a = el("a", { href: url, download: name });
    document.body.append(a);
    a.click();
    a.remove();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  }

  // ---------- Старт ----------
  async function init() {
    try {
      state.defaults = await (await fetch("/api/defaults")).json();
    } catch (_) {
      message("Нет связи с сервером", "error");
    }
    buildParams();
    renderConverter();
    renderList();
    pruneList();
  }
  init();
})();
