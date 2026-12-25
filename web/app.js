(() => {
  "use strict";

  // ---------- Описание параметров (порядок и подписи как в референсе) ----------
  // key: имя поля Config; label: подпись; icon: иконка; help: пояснение по «?»
  const LEFT = [
    { key: "x_min", label: "Стол: X min, мм", icon: "i-arrow-r", help: "Левая граница стола по оси X (мм). Нулевая точка — центр стола. Должна совпадать с position_min по X в printer.cfg." },
    { key: "x_max", label: "Стол: X max, мм", icon: "i-arrows-h", help: "Правая граница стола по оси X (мм). Головка не выйдет за неё: на границе мотор разворачивается." },
    { key: "y_min", label: "Стол: Y min, мм", icon: "i-arrow-l", help: "Нижняя граница стола по оси Y (мм). Должна совпадать с position_min по Y в printer.cfg." },
    { key: "y_max", label: "Стол: Y max, мм", icon: "i-arrows-v", help: "Верхняя граница стола по оси Y (мм)." },
    { key: "z_min", label: "Стол: Z min, мм", icon: "i-z-low", help: "Нижняя граница стола по Z (мм). Стол по Z двигается только для басовых нот, при трёх и более звучащих нотах." },
    { key: "z_max", label: "Стол: Z max, мм", icon: "i-z-high", help: "Верхняя граница стола по Z (мм). Не выше max_z в printer.cfg." },
    { key: "center_x", label: "Центр X, мм", icon: "i-target", help: "Стартовая позиция головы по X (мм). Мелодия начинается отсюда." },
    { key: "center_y", label: "Центр Y, мм", icon: "i-target", help: "Стартовая позиция головы по Y (мм)." },
    { key: "center_z", label: "Центр Z, мм", icon: "i-target", help: "Стартовая высота стола по Z (мм)." },
  ];

  const RIGHT = [
    { key: "max_xy_speed", label: "Макс. скорость A/B, мм/с", icon: "i-gauge", help: "Лимит скорости моторов A и B (мм/с). Должен быть не меньше max_velocity в printer.cfg; по умолчанию 250." },
    { key: "max_z_speed", label: "Макс. скорость Z, мм/с", icon: "i-gauge", help: "Лимит скорости стола по Z (мм/с). По умолчанию 20. Должен быть не меньше max_z_velocity в printer.cfg." },
    { key: "feed_min", label: "Скорость X/Y min, мм/мин", icon: "i-gauge", help: "Нижняя граница скорости X/Y (мм/мин). Ноты, которые выходят за окно, сдвигаются на октаву, интервалы внутри окна сохраняются." },
    { key: "feed_max", label: "Скорость X/Y max, мм/мин", icon: "i-gauge", help: "Верхняя граница скорости X/Y (мм/мин). Должна укладываться в лимит мотора A/B: 15000 мм/мин = 250 мм/с." },
    { key: "freq_min", label: "Частота Z min, Гц", icon: "i-wave", help: "Минимальная частота шагов для оси Z (Гц). Более низкие ноты сдвигаются вверх на октаву." },
    { key: "freq_max", label: "Частота Z max, Гц", icon: "i-wave", help: "Максимальная частота шагов для оси Z (Гц). Более высокие ноты сдвигаются вниз на октаву." },
    { key: "steps_ab", label: "Шагов/мм A/B", icon: "i-steps", help: "Шагов на миллиметр для моторов A и B (CoreXY). По умолчанию 80 при микрошаге 16. Проверьте по своей конфигурации." },
    { key: "steps_z", label: "Шагов/мм Z", icon: "i-steps", help: "Шагов на миллиметр для оси Z. По умолчанию 400 при микрошаге 16." },
  ];

  const OPTIONS = [
    { key: "spreadcycle", label: "Тихий режим выключать на время мелодии (SpreadCycle)",
      help: "В начале мелодии драйверы X, Y, Z переключаются в громкий режим SpreadCycle, в конце возвращаются в StealthChop. Если печать остановлена посередине, драйверы останутся громкими до FIRMWARE_RESTART." },
    { key: "home", label: "Начинать с G28 (домашняя позиция)",
      help: "Добавляет G28 в начало файла: принтер сначала уходит в домашнюю позицию. Выключайте, только если принтер уже в нуле." },
    { key: "skip_drums", label: "Пропускать ударные (канал 10)",
      help: "Пропускает канал 10 (ударные). У ударных нет определённой высоты тона, поэтому они обычно только мешают." },
  ];

  const NUMERIC = [...LEFT, ...RIGHT].map((f) => f.key);
  const BOOL = OPTIONS.map((o) => o.key);
  const MAX_UPLOAD = 256 * 1024;
  const LIST_KEY = "skymidi.midis";
  const LIST_LIMIT = 20;
  const POLL_MS = 300;
  const SVG_NS = "http://www.w3.org/2000/svg";

  const $ = (sel) => document.querySelector(sel);
  const el = (tag, props = {}, children = []) => {
    const node = document.createElement(tag);
    Object.assign(node, props);
    for (const c of children) node.append(c);
    return node;
  };
  // Иконки — ссылки на константные <symbol> из index.html, пользовательского ввода здесь нет
  const icon = (id, cls = "") => {
    const svg = document.createElementNS(SVG_NS, "svg");
    svg.setAttribute("viewBox", "0 0 24 24");
    if (cls) svg.setAttribute("class", cls);
    svg.setAttribute("aria-hidden", "true");
    const use = document.createElementNS(SVG_NS, "use");
    use.setAttribute("href", "#" + id);
    svg.append(use);
    return svg;
  };
  const setIcon = (svg, id) => svg.querySelector("use").setAttribute("href", "#" + id);

  // ---------- Состояние ----------
  const state = {
    defaults: {},
    midi: null,     // { id, name, size } — выбранный файл
    gcode: null,    // { id, name } — готовый файл на сервере
    busy: false,    // идёт конвертация или скачивание
    job: null,      // { id, cfgKey } — текущее фоновое задание
    kind: "",       // последний тип сообщения: "", "ok", "error"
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
  $("#gearBtn").addEventListener("click", () => {
    showTab("converter");
    document.querySelector(".params-card").scrollIntoView({ behavior: "smooth", block: "start" });
  });

  // ---------- Сообщения и статус ----------
  function message(text, kind = "") {
    const box = $("#message");
    box.textContent = text;
    box.className = "message " + kind;
    box.hidden = !text;
    state.kind = kind;
    setPill();
  }
  function setPill() {
    const pill = $("#topStatus");
    const error = state.kind === "error";
    pill.className = "status-pill " + (error ? "error" : state.busy ? "busy" : "");
    pill.lastElementChild.textContent = error ? "Ошибка" : state.busy ? "Конвертация…" : "Готов к работе";
  }

  // ---------- Список MIDI (хранится в браузере, сами файлы — на сервере) ----------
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

  // Файлы старше 30 мин удаляются на сервере: убираем их и из списка
  async function pruneList() {
    const list = loadList();
    const alive = [];
    for (const item of list) {
      try {
        const r = await fetch(`/api/midi/${item.id}`);
        if (r.status !== 404) alive.push(item);
      } catch (_) {
        alive.push(item);
      }
    }
    if (alive.length !== list.length) saveList(alive);
    if (state.midi && !alive.some((x) => x.id === state.midi.id)) state.midi = null;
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
    if (state.busy) {
      message("Дождитесь окончания конвертации", "error");
      return;
    }
    await dropGcode();
    state.midi = item;
    message("");
    renderConverter();
    renderList();
  }

  async function dropGcode() {
    if (!state.gcode) return;
    const id = state.gcode.id;
    state.gcode = null;
    try { await fetch(`/api/gcode/${id}`, { method: "DELETE" }); } catch (_) { /* истечёт сам */ }
  }

  // Параметры или файл изменились: готовый G-code больше не актуален
  function resetConversion() {
    if (state.busy || !state.gcode) return;
    dropGcode();
    message("");
    renderConverter();
  }

  // ---------- Рендер конвертера ----------
  function renderConverter() {
    const field = $("#midiField");
    field.textContent = "";
    if (state.midi) {
      field.append(el("span", { textContent: state.midi.name, title: state.midi.name }));
    } else {
      field.append(el("span", { className: "placeholder", textContent: "Выберите MIDI файл..." }));
    }
    $("#pickBtn").disabled = state.busy;

    const btn = $("#actionBtn");
    const label = $("#actionLabel");
    const ico = $("#actionIcon");
    btn.classList.toggle("progress", state.busy);
    btn.classList.toggle("download", !state.busy && !!state.gcode);
    btn.disabled = state.busy;
    if (state.busy && state.job) {
      label.textContent = `Конвертация… ${Math.round(Number(btn.dataset.pct || 0))}%`;
      setIcon(ico, "i-refresh");
    } else if (state.gcode) {
      label.textContent = "Скачать G-code";
      setIcon(ico, "i-download");
    } else {
      label.textContent = "Конвертировать";
      setIcon(ico, "i-refresh");
    }
    if (!state.busy) setProgress(0);
  }

  function setProgress(pct) {
    const btn = $("#actionBtn");
    const v = Math.max(0, Math.min(100, Math.round(pct)));
    btn.dataset.pct = String(v);
    btn.style.setProperty("--p", String(v));
  }

  // ---------- Список MIDI-файлов ----------
  function renderList() {
    const ul = $("#midiList");
    ul.textContent = "";
    const list = loadList();
    $("#midiEmpty").hidden = list.length > 0;
    for (const item of list) {
      const when = new Date(item.added).toLocaleTimeString("ru-RU", { hour: "2-digit", minute: "2-digit" });
      const convert = el("button", { type: "button", className: "btn btn-blue btn-small", textContent: "Конвертировать", disabled: state.busy });
      convert.addEventListener("click", async () => {
        await selectMidi(item);
        if (state.midi && state.midi.id === item.id) showTab("converter");
      });
      const del = el("button", { type: "button", className: "btn-danger", textContent: "×", title: "Удалить с сервера", "aria-label": "Удалить " + item.name });
      del.addEventListener("click", async () => {
        try { await fetch(`/api/midi/${item.id}`, { method: "DELETE" }); } catch (_) { /* не критично */ }
        removeFromList(item.id);
        if (state.midi && state.midi.id === item.id) {
          state.midi = null;
          await dropGcode();
        }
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
  function paramRow(f) {
    const input = el("input", { type: "number", step: "any", id: "p-" + f.key, name: f.key });
    input.addEventListener("input", () => { input.classList.remove("invalid"); resetConversion(); });
    const info = helpButton(f.label, f.help);
    return el("div", { className: "prow" }, [
      icon(f.icon, "pico"),
      el("label", { htmlFor: input.id, textContent: f.label, title: f.label }),
      input,
      info,
    ]);
  }

  function optionRow(o) {
    const cb = el("input", { type: "checkbox", id: "o-" + o.key, name: o.key });
    cb.addEventListener("change", resetConversion);
    return el("label", { className: "option" }, [cb, el("span", { textContent: o.label }), helpButton(o.label, o.help)]);
  }

  function helpButton(label, text) {
    const info = el("button", { type: "button", className: "info", "aria-label": "Пояснение: " + label, "aria-expanded": "false" },
      [icon("i-info")]);
    info.addEventListener("click", (e) => { e.preventDefault(); e.stopPropagation(); toggleTip(info, text); });
    return info;
  }

  // Цвета эквалайзера: от голубого к фиолетовому
  function mix(a, b, t) {
    const pa = [1, 3, 5].map((i) => parseInt(a.slice(i, i + 2), 16));
    const pb = [1, 3, 5].map((i) => parseInt(b.slice(i, i + 2), 16));
    return "#" + pa.map((v, i) => Math.round(v + (pb[i] - v) * t).toString(16).padStart(2, "0")).join("");
  }

  function buildEqualizer(target, heights) {
    const n = heights.length;
    target.replaceChildren(...heights.map((h, i) => {
      const t = n > 1 ? i / (n - 1) : 0;
      const top = mix("#7fb8ff", "#b58cff", t);
      const bottom = mix("#2a5fe0", "#6d3fe0", t);
      return el("span", { style: `height:${h}%; background: linear-gradient(180deg, ${top}, ${bottom});` });
    }));
  }

  function buildForm() {
    $("#paramsLeft").replaceChildren(...LEFT.map(paramRow));
    $("#paramsRight").replaceChildren(...RIGHT.map(paramRow));
    $("#options").replaceChildren(...OPTIONS.map(optionRow));
    buildEqualizer($("#eq"), [22, 38, 30, 56, 44, 70, 52, 88, 64, 40, 78, 96, 58, 36, 62, 84, 50, 30, 44, 72, 90, 60, 34, 52, 80, 46, 28, 66, 42, 24, 58, 74]);
    buildEqualizer($("#sidebarEq"), [40, 62, 34, 78, 52, 96, 60, 44, 84, 30, 70, 50, 90, 38]);
    fillForm(state.defaults);
  }

  // Значения показываем с одним знаком после запятой: -80.0, 250.0
  function formatNum(v) {
    return Number.isInteger(v) ? v.toFixed(1) : String(v);
  }

  function fillForm(values) {
    for (const key of NUMERIC) {
      const input = $("#p-" + key);
      if (input && values[key] !== undefined) {
        input.value = formatNum(values[key]);
        input.classList.remove("invalid");
      }
    }
    for (const key of BOOL) {
      const cb = $("#o-" + key);
      if (cb && values[key] !== undefined) cb.checked = !!values[key];
    }
    if (values.start_gcode !== undefined) $("#startGcode").value = values.start_gcode;
    if (values.end_gcode !== undefined) $("#endGcode").value = values.end_gcode;
  }

  function collectConfig() {
    const cfg = {};
    for (const key of NUMERIC) {
      const input = $("#p-" + key);
      const raw = input.value.trim().replace(",", ".");
      const num = Number(raw);
      const bad = raw === "" || !Number.isFinite(num);
      input.classList.toggle("invalid", bad);
      if (bad) throw new Error(`Проверьте поле: ${input.closest(".prow").querySelector("label").textContent}`);
      cfg[key] = num;
    }
    for (const key of BOOL) cfg[key] = $("#o-" + key).checked;
    cfg.start_gcode = $("#startGcode").value;
    cfg.end_gcode = $("#endGcode").value;
    return cfg;
  }

  $("#resetBtn").addEventListener("click", () => {
    fillForm(state.defaults);
    resetConversion();
    message("Значения сброшены к умолчаниям");
  });
  $("#startGcode").addEventListener("input", resetConversion);
  $("#endGcode").addEventListener("input", resetConversion);

  // ---------- Пояснения по «?» (одна плашка на страницу) ----------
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
    const left = Math.max(12, Math.min(r.left + r.width / 2 - width / 2, window.innerWidth - width - 12));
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

  // ---------- Выбор файла на вкладке «Конвертер» ----------
  $("#pickBtn").addEventListener("click", () => $("#midiInput").click());
  $("#midiInput").addEventListener("change", async (e) => {
    const item = await uploadMidi(e.target.files[0]);
    e.target.value = "";
    if (item) {
      renderList();
      await selectMidi(item);
    }
  });

  // ---------- Загрузка на вкладке «MIDI-файлы» ----------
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

  // ---------- Конвертация: кнопка-прогресс → «Скачать G-code» ----------
  $("#actionBtn").addEventListener("click", () => {
    if (state.busy) return;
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
    setProgress(0);
    message("Конвертация запущена");
    renderConverter();
    try {
      const resp = await fetch("/api/convert", { method: "POST", body });
      const data = await resp.json().catch(() => ({}));
      if (resp.status !== 202) {
        if (resp.status === 404 || /истёк/.test(data.error || "")) {
          // Файл уже удалён сервером: убираем его из списка
          removeFromList(state.midi.id);
          state.midi = null;
          renderList();
        }
        throw new Error(data.error || `Ошибка сервера (${resp.status})`);
      }
      state.job = { id: data.job_id, cfgKey: JSON.stringify(config) };
      poll();
    } catch (err) {
      finishBusy();
      message(err.message, "error");
    }
  }

  async function poll() {
    const job = state.job;
    if (!job) return;
    let view;
    try {
      const resp = await fetch(`/api/jobs/${job.id}`);
      view = await resp.json().catch(() => ({}));
      if (!resp.ok) throw new Error(view.error || `Ошибка сервера (${resp.status})`);
    } catch (err) {
      state.job = null;
      finishBusy();
      message(err.message, "error");
      return;
    }
    if (view.status === "running") {
      setProgress((view.progress || 0) * 100);
      renderConverter();
      setTimeout(poll, POLL_MS);
      return;
    }
    state.job = null;
    finishBusy();
    if (view.status === "error") {
      message(view.error || "Не удалось конвертировать файл", "error");
      return;
    }
    // Параметры могли измениться, пока шла конвертация: такой результат не отдаём
    let current = null;
    try { current = JSON.stringify(collectConfig()); } catch (_) { current = null; }
    if (current !== job.cfgKey) {
      message("Параметры изменились во время конвертации. Нажмите «Конвертировать» ещё раз.", "error");
      return;
    }
    state.gcode = { id: view.id, name: view.name };
    const s = view.stats;
    message(`Готово: нот ${s.notes}, строк ${s.lines}, движений ${s.moves}, длительность ${s.duration} с. ` +
            "Нажмите «Скачать G-code».", "ok");
    renderConverter();
  }

  function finishBusy() {
    state.busy = false;
    renderConverter();
    setPill();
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
      finishBusy();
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
    buildForm();
    renderConverter();
    renderList();
    pruneList();
  }
  init();
})();
