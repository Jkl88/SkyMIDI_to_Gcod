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
  const TEXT = ["start_gcode", "end_gcode"];
  const MAX_UPLOAD = 256 * 1024;
  const POLL_MS = 300;
  const SAVE_DELAY_MS = 600;
  const SVG_NS = "http://www.w3.org/2000/svg";
  // Понятные тексты для кодов ошибок, которые приходят после входа
  const LOGIN_ERRORS = {
    disabled: "Вход через SkyKraft временно недоступен",
    denied: "Вход отменён",
    invalid_state: "Вход не завершён. Нажмите «Войти» ещё раз",
    no_code: "Вход не завершён. Нажмите «Войти» ещё раз",
    exchange_failed: "Не удалось подтвердить вход в SkyKraft",
    server_error: "Ошибка сервера при входе",
  };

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
    user: null,     // вошедший пользователь: { login, role, is_admin } или null
    library: [],    // файлы библиотеки для вошедших: { id, name, scope, size, modified, can_delete }
    midi: null,     // выбранный файл: { source: "library", id, name } или { source: "file", name, file }
    gcode: null,    // готовый результат: { job_id, name }
    busy: false,    // идёт конвертация или скачивание
    job: null,      // { id, cfgKey } — текущее фоновое задание
    kind: "",       // последний тип сообщения: "", "ok", "error"
    saveTimer: null,
  };

  // ---------- Вкладки ----------
  document.querySelectorAll(".nav-btn").forEach((btn) => {
    btn.addEventListener("click", () => showTab(btn.dataset.tab));
  });
  function showTab(name) {
    // Вкладки MIDI-файлов и кабинета существуют только для вошедших
    if ((name === "files" || name === "account") && !state.user) name = "converter";
    document.querySelectorAll(".nav-btn").forEach((b) => b.classList.toggle("active", b.dataset.tab === name));
    document.querySelectorAll(".tab").forEach((t) => t.classList.toggle("active", t.id === "tab-" + name));
    closeTip();
    if (name === "account") loadAccount();
    else stopQr();
  }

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

  // ---------- Вход: кнопка в шапке, вкладка и библиотека только для вошедших ----------
  // Проверяем сессию всегда: cookie могли выдать до того, как вход отключили
  async function loadSession() {
    try {
      const resp = await fetch("/api/auth/me");
      if (resp.ok) state.user = await resp.json();
    } catch (_) { /* без входа работаем как аноним */ }
  }

  function renderAuth(enabled) {
    const box = $("#authBox");
    box.textContent = "";
    if (state.user) {
      const login = el("span", { className: "login", textContent: state.user.login, title: "Личный кабинет" });
      login.style.cursor = "pointer";
      login.addEventListener("click", () => showTab("account"));
      const who = el("span", { className: "auth-user" }, [
        login,
        state.user.is_admin ? el("span", { className: "role", textContent: "админ" }) : null,
      ].filter(Boolean));
      const logout = el("button", { type: "button", className: "btn-link", textContent: "Выйти" });
      logout.addEventListener("click", logoutUser);
      box.append(who, logout);
    } else if (enabled) {
      box.append(el("a", { className: "btn btn-blue btn-login", href: "/api/auth/oauthsky/start?return_to=/",
        textContent: "Войти через SkyKraft" }));
    }
    $("#navFiles").hidden = !state.user;
    $("#navAccount").hidden = !state.user;
    const active = document.querySelector(".nav-btn.active")?.dataset.tab;
    if (!state.user && (active === "files" || active === "account")) showTab("converter");
    const hint = $("#saveHint");
    hint.textContent = state.user ? "" : "Войдите, чтобы настройки сохранялись";
  }

  // Выход: отзываем нашу сессию и закрываем сессию OAuthSky, иначе вход войдёт под тем же пользователем
  let logoutUrl = null;
  async function logoutUser() {
    try { await fetch("/api/auth/logout", { method: "POST" }); } catch (_) { /* всё равно выходим в интерфейсе */ }
    location.href = logoutUrl || "/";
  }

  // Сессия истекла на сервере: переключаем интерфейс в режим гостя
  function sessionLost() {
    if (!state.user) return;
    state.user = null;
    state.library = [];
    state.midi = state.midi && state.midi.source === "file" ? state.midi : null;
    renderAuth(true);
    renderList();
    renderConverter();
    message("Сессия истекла. Войдите снова, чтобы работать с библиотекой и сохранять настройки", "error");
  }

  // ---------- Подтверждение входа по QR ----------
  // Токен лежит в HttpOnly-cookie этого браузера: в JS и в адресной строке его нет
  async function showQrConfirm() {
    const dlg = $("#qrConfirm");
    const errBox = $("#qrConfirmError");
    errBox.hidden = true;
    let login = "";
    try {
      const resp = await fetch("/api/auth/qr/pending");
      const data = await resp.json().catch(() => ({}));
      if (!resp.ok) {
        message(data.error || "Запрос входа не найден", "error");
        return;
      }
      login = data.login;
    } catch (_) {
      message("Нет связи с сервером", "error");
      return;
    }
    $("#qrConfirmText").textContent = `Вход по QR-коду как «${login}». Если это не вы, нажмите «Отмена».`;
    dlg.hidden = false;
    $("#qrConfirmYes").onclick = async () => {
      $("#qrConfirmYes").disabled = true;
      try {
        const resp = await fetch("/api/auth/qr/confirm", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: "{}",
        });
        const data = await resp.json().catch(() => ({}));
        if (!resp.ok) throw new Error(data.error || `Ошибка сервера (${resp.status})`);
        const back = data.return_to || "/";
        location.replace(back + (back.includes("?") ? "&" : "?") + "oauthsky=1");
      } catch (err) {
        errBox.textContent = err.message;
        errBox.hidden = false;
        $("#qrConfirmYes").disabled = false;
      }
    };
    $("#qrConfirmNo").onclick = async () => {
      dlg.hidden = true;
      try {
        await fetch("/api/auth/qr/cancel", { method: "POST", headers: { "Content-Type": "application/json" }, body: "{}" });
      } catch (_) { /* токен истечёт сам */ }
      message("Вход по QR отменён");
    };
  }

  // Возврат со входа: ?oauthsky=1 или ?oauthsky_error=...
  function handleLoginReturn() {
    const params = new URLSearchParams(location.search);
    if (params.has("qr_confirm")) {
      history.replaceState(null, "", "/");
      showQrConfirm();
      return;
    }
    if (params.has("oauthsky") || params.has("oauthsky_error")) {
      const code = params.get("oauthsky_error");
      if (code) message(LOGIN_ERRORS[code] || "Не удалось войти", "error");
      else if (state.user) message(`Вы вошли как ${state.user.login}`, "ok");
      history.replaceState(null, "", "/");
    }
  }

  // ---------- Личный кабинет (только для вошедших) ----------
  const fmtDate = (iso) => (iso ? new Date(iso).toLocaleString("ru-RU", { day: "2-digit", month: "2-digit", year: "numeric", hour: "2-digit", minute: "2-digit" }) : "—");

  // Короткое описание браузера: «Chrome · Windows» вместо полной строки User-Agent
  function deviceName(ua) {
    if (!ua) return "Неизвестное устройство";
    const browser = /Edg\//.test(ua) ? "Edge" : /Chrome\//.test(ua) ? "Chrome" : /Firefox\//.test(ua) ? "Firefox" : /Safari\//.test(ua) ? "Safari" : "Браузер";
    const os = /Windows/.test(ua) ? "Windows" : /Android/.test(ua) ? "Android" : /iPhone|iPad/.test(ua) ? "iOS" : /Mac OS/.test(ua) ? "macOS" : /Linux/.test(ua) ? "Linux" : "";
    return os ? `${browser} · ${os}` : browser;
  }

  async function loadAccount() {
    if (!state.user) return;
    let data;
    try {
      const resp = await fetch("/api/account");
      if (resp.status === 401) return sessionLost();
      if (!resp.ok) throw new Error(`Ошибка сервера (${resp.status})`);
      data = await resp.json();
    } catch (err) {
      message(err.message, "error");
      return;
    }
    const p = data.profile;
    $("#accLogin").textContent = p.login;
    $("#accRole").textContent = p.is_admin ? "администратор" : "пользователь";
    $("#accSince").textContent = fmtDate(p.created_at);
    $("#accLastLogin").textContent = fmtDate(p.last_login_at);
    const portal = $("#accPortal");
    portal.closest("p").hidden = !data.portal_url;
    if (data.portal_url) portal.href = data.portal_url;
    renderSessions(data.sessions);
  }

  function renderSessions(sessions) {
    const ul = $("#accSessions");
    ul.textContent = "";
    $("#accRevokeOthers").hidden = sessions.filter((s) => !s.current).length === 0;
    for (const s of sessions) {
      const name = el("span", { className: "midi-name", textContent: deviceName(s.user_agent) });
      if (s.current) name.append(el("span", { className: "sess-current", textContent: "этот браузер" }));
      const meta = el("span", { className: "sess-meta",
        textContent: `IP ${s.ip || "—"} · вход ${fmtDate(s.created_at)} · активность ${fmtDate(s.last_seen_at)}` });
      const info = el("span", { className: "acc-session" }, [name, el("span", { className: "midi-tags" }, [meta])]);
      const end = el("button", { type: "button", className: "btn-danger", textContent: "×",
        title: s.current ? "Выйти" : "Завершить сессию", "aria-label": "Завершить сессию" });
      end.addEventListener("click", () => revokeSession(s));
      ul.append(el("li", {}, [info, end]));
    }
  }

  async function revokeSession(s) {
    const msg = s.current ? "Выйти из SkyMIDI на этом устройстве?" : "Завершить вход на этом устройстве?";
    if (!window.confirm(msg)) return;
    try {
      const resp = await fetch(`/api/account/sessions/${s.id}`, { method: "DELETE" });
      if (resp.status === 401) return sessionLost();
      if (!resp.ok) throw new Error(`Ошибка сервера (${resp.status})`);
      const data = await resp.json();
      if (data.current) {
        // Это текущий браузер: интерфейс переводим в режим гостя
        state.user = null;
        location.href = "/";
        return;
      }
      message("Сессия завершена", "ok");
      await loadAccount();
    } catch (err) {
      message(err.message, "error");
    }
  }

  // ---------- QR-вход на другом устройстве (картинка и статус приходят из нашего сервера) ----------
  let qrTimer = null;
  let qrLinkId = null;
  let qrExpires = 0;

  function stopQr() {
    clearTimeout(qrTimer);
    qrTimer = null;
    qrLinkId = null;
  }

  function setQrStatus(text) {
    $("#accQrStatus").textContent = text;
  }

  async function createQr() {
    stopQr();
    const btn = $("#accQrBtn");
    btn.disabled = true;
    try {
      const resp = await fetch("/api/account/qr", { method: "POST" });
      if (resp.status === 401) return sessionLost();
      const data = await resp.json().catch(() => ({}));
      if (!resp.ok) throw new Error(data.error || `Ошибка сервера (${resp.status})`);
      qrLinkId = data.id;
      // Отсчитываем по ttl от момента ответа: не зависим ни от часового пояса, ни от часов устройства
      qrExpires = Date.now() + (Number(data.ttl_seconds) || 30) * 1000;
      $("#accQrImg").src = data.qr_image_data_url;
      $("#accQrPanel").hidden = false;
      btn.textContent = "Новый QR";
      qrPoll();
    } catch (err) {
      message(err.message, "error");
    } finally {
      btn.disabled = false;
    }
  }

  async function qrPoll() {
    if (qrLinkId === null) return;
    const left = Math.max(0, Math.round((qrExpires - Date.now()) / 1000));
    try {
      const resp = await fetch(`/api/account/qr/${qrLinkId}`);
      if (resp.status === 401) return sessionLost();
      const data = await resp.json().catch(() => ({}));
      if (!resp.ok) throw new Error(data.error || `Ошибка сервера (${resp.status})`);
      if (data.status === "missing") {
        setQrStatus("Вход выполнен на другом устройстве");
        stopQr();
        return;
      }
      if (data.status === "expired" || left === 0) {
        setQrStatus("QR истёк. Создайте новый");
        stopQr();
        return;
      }
      setQrStatus(`Ожидание сканирования… осталось ${left} с`);
    } catch (err) {
      setQrStatus(err.message);
      stopQr();
      return;
    }
    qrTimer = setTimeout(qrPoll, 2000);
  }

  $("#accQrBtn").addEventListener("click", createQr);

  $("#accRevokeOthers").addEventListener("click", async () => {
    if (!window.confirm("Завершить вход на всех остальных устройствах?")) return;
    try {
      const resp = await fetch("/api/account/sessions/revoke-others", { method: "POST" });
      if (resp.status === 401) return sessionLost();
      if (!resp.ok) throw new Error(`Ошибка сервера (${resp.status})`);
      const data = await resp.json();
      message(`Завершено сессий: ${data.revoked}`, "ok");
      await loadAccount();
    } catch (err) {
      message(err.message, "error");
    }
  });

  // ---------- Библиотека (только для вошедших) ----------
  async function loadLibrary() {
    if (!state.user) return;
    try {
      const resp = await fetch("/api/library");
      if (resp.status === 401) return sessionLost();
      if (!resp.ok) throw new Error(`Ошибка сервера (${resp.status})`);
      const data = await resp.json();
      state.library = data.files || [];
    } catch (err) {
      message(err.message, "error");
    }
    renderList();
  }

  // Загрузка на вкладке «MIDI-файлы»: файл сохраняется в папку пользователя на сервере
  async function uploadToLibrary(file) {
    if (!file || !state.user) return;
    if (file.size > MAX_UPLOAD) {
      message(`Файл больше ${MAX_UPLOAD / 1024} КБ`, "error");
      return;
    }
    const body = new FormData();
    body.append("midi", file, file.name);
    message("Загружаем файл…");
    try {
      const resp = await fetch("/api/library", { method: "POST", body });
      if (resp.status === 401) return sessionLost();
      const data = await resp.json().catch(() => ({}));
      if (!resp.ok) throw new Error(data.error || `Ошибка сервера (${resp.status})`);
      message(`Добавлено в ваши файлы: ${data.name}`, "ok");
    } catch (err) {
      message(err.message, "error");
    }
    await loadLibrary();
  }

  // Удаление своего файла или общего (для администратора)
  async function deleteLibraryItem(item) {
    if (!window.confirm(`Удалить файл «${item.name}»?`)) return;
    try {
      const resp = await fetch(`/api/library?id=${encodeURIComponent(item.id)}`, { method: "DELETE" });
      if (resp.status === 401) return sessionLost();
      const data = await resp.json().catch(() => ({}));
      if (!resp.ok) throw new Error(data.error || `Ошибка сервера (${resp.status})`);
      if (state.midi && state.midi.id === item.id) {
        state.midi = null;
        await dropGcode();
      }
      message(`Удалено: ${item.name}`, "ok");
    } catch (err) {
      message(err.message, "error");
    }
    await loadLibrary();
    renderConverter();
  }

  // ---------- Выбор файла для конвертации ----------
  async function selectLibrary(item) {
    if (state.busy) {
      message("Дождитесь окончания конвертации", "error");
      return;
    }
    await dropGcode();
    state.midi = { source: "library", id: item.id, name: item.name };
    message("");
    renderConverter();
  }

  // Файл с компьютера не загружается на сервер: он хранится только в браузере до конвертации
  async function selectLocalFile(file) {
    if (state.busy) {
      message("Дождитесь окончания конвертации", "error");
      return;
    }
    if (file.size > MAX_UPLOAD) {
      message(`Файл больше ${MAX_UPLOAD / 1024} КБ`, "error");
      return;
    }
    await dropGcode();
    state.midi = { source: "file", name: file.name, file };
    message("");
    renderConverter();
  }

  // Удаляем результат на сервере, если он больше не нужен
  async function dropGcode() {
    if (!state.gcode) return;
    const id = state.gcode.job_id;
    state.gcode = null;
    try { await fetch(`/api/jobs/${id}`, { method: "DELETE" }); } catch (_) { /* истечёт сам */ }
  }

  // Параметры или файл изменились: готовый G-code больше не актуален
  function resetConversion() {
    if (state.busy || !state.gcode) return;
    dropGcode();
    message("");
    renderConverter();
  }

  // Любое изменение формы: сбрасываем результат и откладываем сохранение настроек
  function onFormChange() {
    resetConversion();
    scheduleSave();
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

  // ---------- Список библиотеки на вкладке «MIDI-файлы» ----------
  function renderList() {
    const ul = $("#midiList");
    ul.textContent = "";
    $("#midiEmpty").hidden = state.library.length > 0;
    for (const item of state.library) {
      const when = new Date(item.modified * 1000).toLocaleString("ru-RU", { day: "2-digit", month: "2-digit", hour: "2-digit", minute: "2-digit" });
      const meta = el("span", { className: "midi-meta", textContent: `${(item.size / 1024).toFixed(1)} КБ · ${when}` });
      const badge = el("span", { className: "scope " + item.scope, textContent: item.scope === "shared" ? "общий" : "мой" });
      const convert = el("button", { type: "button", className: "btn btn-blue btn-small", textContent: "Конвертировать" });
      convert.addEventListener("click", async () => {
        await selectLibrary(item);
        if (state.midi && state.midi.id === item.id) showTab("converter");
      });
      const actions = [convert];
      if (item.can_delete) {
        const del = el("button", { type: "button", className: "btn-danger", textContent: "×", title: "Удалить файл",
          "aria-label": "Удалить " + item.name });
        del.addEventListener("click", () => deleteLibraryItem(item));
        actions.push(del);
      }
      ul.append(el("li", {}, [
        el("span", { className: "midi-name", textContent: item.name, title: item.name }),
        el("span", { className: "midi-tags" }, [badge, meta]),
        ...actions,
      ]));
    }
  }

  // ---------- Параметры ----------
  function paramRow(f) {
    const input = el("input", { type: "number", step: "any", id: "p-" + f.key, name: f.key });
    input.addEventListener("input", () => { input.classList.remove("invalid"); onFormChange(); });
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
    cb.addEventListener("change", onFormChange);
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

  // ---------- Сохранение настроек вошедшего пользователя ----------
  // Сохраняем только корректные числа: недописанное поле не портит сохранённое значение
  function collectSettings() {
    const data = {};
    for (const key of NUMERIC) {
      const num = Number($("#p-" + key).value.trim().replace(",", "."));
      if ($("#p-" + key).value.trim() !== "" && Number.isFinite(num)) data[key] = num;
    }
    for (const key of BOOL) data[key] = $("#o-" + key).checked;
    for (const key of TEXT) data[key] = $("#" + (key === "start_gcode" ? "startGcode" : "endGcode")).value;
    return data;
  }

  function scheduleSave() {
    if (!state.user) return;
    clearTimeout(state.saveTimer);
    $("#saveHint").textContent = "Сохранение…";
    state.saveTimer = setTimeout(saveSettings, SAVE_DELAY_MS);
  }

  async function saveSettings() {
    if (!state.user) return;
    try {
      const resp = await fetch("/api/settings", {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(collectSettings()),
      });
      if (resp.status === 401) return sessionLost();
      if (!resp.ok) {
        const data = await resp.json().catch(() => ({}));
        throw new Error(data.error || `Ошибка сохранения (${resp.status})`);
      }
      $("#saveHint").textContent = "Сохранено";
    } catch (err) {
      $("#saveHint").textContent = "";
      message(err.message, "error");
    }
  }

  async function loadSettings() {
    if (!state.user) return;
    try {
      const resp = await fetch("/api/settings");
      if (resp.status === 401) return sessionLost();
      if (!resp.ok) return;
      const { data } = await resp.json();
      if (data && Object.keys(data).length) {
        fillForm(state.defaults);
        fillForm(data);
      }
      $("#saveHint").textContent = "Сохранено";
    } catch (_) { /* оставляем значения по умолчанию */ }
  }

  $("#resetBtn").addEventListener("click", () => {
    fillForm(state.defaults);
    onFormChange();
    message("Значения сброшены к умолчаниям");
  });
  $("#startGcode").addEventListener("input", onFormChange);
  $("#endGcode").addEventListener("input", onFormChange);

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

  // ---------- Выбор файла на вкладке «Конвертер» (только в браузере) ----------
  $("#pickBtn").addEventListener("click", () => $("#midiInput").click());
  $("#midiInput").addEventListener("change", async (e) => {
    const file = e.target.files[0];
    e.target.value = "";
    if (file) await selectLocalFile(file);
  });

  // ---------- Загрузка на вкладке «MIDI-файлы» ----------
  $("#uploadBtn").addEventListener("click", () => $("#uploadInput").click());
  $("#uploadInput").addEventListener("change", async (e) => {
    const file = e.target.files[0];
    e.target.value = "";
    await uploadToLibrary(file);
  });
  const zone = $("#uploadZone");
  ["dragenter", "dragover"].forEach((ev) => zone.addEventListener(ev, (e) => { e.preventDefault(); zone.classList.add("dragover"); }));
  ["dragleave", "drop"].forEach((ev) => zone.addEventListener(ev, (e) => { e.preventDefault(); zone.classList.remove("dragover"); }));
  zone.addEventListener("drop", async (e) => {
    await uploadToLibrary(e.dataTransfer.files[0]);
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
    body.append("config", JSON.stringify(config));
    if (state.midi.source === "library") {
      body.append("library", state.midi.id);
    } else {
      body.append("midi", state.midi.file, state.midi.name);
    }

    state.busy = true;
    setProgress(0);
    message("Конвертация запущена");
    renderConverter();
    try {
      const resp = await fetch("/api/convert", { method: "POST", body });
      if (resp.status === 401) {
        sessionLost();
        throw new Error("Войдите, чтобы конвертировать файлы из библиотеки");
      }
      const data = await resp.json().catch(() => ({}));
      if (resp.status !== 202) {
        if (state.midi.source === "library" && /библиотек/.test(data.error || "")) {
          // Файла уже нет в папке: обновляем список
          state.midi = null;
          await loadLibrary();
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
      await dropGcodeById(job.id);
      return;
    }
    state.gcode = { job_id: job.id, name: view.name };
    const s = view.stats;
    message(`Готово: нот ${s.notes}, строк ${s.lines}, движений ${s.moves}, длительность ${s.duration} с. ` +
            "Нажмите «Скачать G-code».", "ok");
    renderConverter();
  }

  async function dropGcodeById(jobId) {
    try { await fetch(`/api/jobs/${jobId}`, { method: "DELETE" }); } catch (_) { /* истечёт сам */ }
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
      const resp = await fetch(`/api/jobs/${gc.job_id}/gcode`);
      if (!resp.ok) {
        state.gcode = null;
        throw new Error("Файл уже скачан или истёк. Конвертируйте заново.");
      }
      const blob = await resp.blob();
      triggerDownload(blob, gc.name);
      state.gcode = null;
      message(`Скачано: ${gc.name}`, "ok");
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
    let enabled = false;
    try {
      const cfg = await (await fetch("/api/auth/config")).json();
      enabled = !!cfg.enabled;
      logoutUrl = cfg.logout_url || null;
    } catch (_) { /* вход недоступен: остаётся конвертер для всех */ }
    try {
      state.defaults = await (await fetch("/api/defaults")).json();
    } catch (_) {
      message("Нет связи с сервером", "error");
    }
    await loadSession();
    buildForm();
    renderAuth(enabled);
    handleLoginReturn();
    renderConverter();
    if (state.user) {
      await loadSettings();
      await loadLibrary();
    }
    renderList();
  }
  init();
})();
