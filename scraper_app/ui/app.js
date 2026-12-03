const TOKEN = new URLSearchParams(location.search).get("token") || "";
const $ = (id) => document.getElementById(id);

async function api(path, opts = {}) {
  const sep = path.includes("?") ? "&" : "?";
  const res = await fetch(path + sep + "token=" + encodeURIComponent(TOKEN), { cache: "no-store", ...opts });
  if (!res.ok) {
    let msg = res.statusText || ("HTTP " + res.status);
    try { msg = (await res.json()).error || msg; } catch (_) { msg = (await res.text().catch(() => msg)).slice(0, 120) || msg; }
    throw new Error(msg);
  }
  const ct = res.headers.get("content-type") || "";
  return ct.includes("application/json") ? res.json() : res;
}

// опрос статуса: каждая часть отдельно и с защитой — сбой одной не гасит весь прогресс
async function apiSafe(path) {
  try { return await api(path); } catch (e) { return { __error: String(e.message || e) }; }
}

function toast(text, err = false) {
  const t = $("toast");
  t.textContent = text; t.className = "toast show" + (err ? " err" : "");
  clearTimeout(t._h); t._h = setTimeout(() => (t.className = "toast"), 5000);
}


// «Все страницы» снимает ограничение; иначе — только первые N страниц
function syncPages() {
  $("pages").disabled = $("allPages").checked;
}
$("allPages").onchange = syncPages;
syncPages();

function settings() {
  return {
    pages: $("allPages").checked ? 0 : Math.max(1, +$("pages").value || 1),
    fetch_cards: $("fetchCards").checked,
  };
}

let logSince = 0;
let pendingStart = false; // отправлен /api/start — ждём появления сбора в статусе

const PHASE_RU = {
  idle: "Ожидание", browser: "Подключение к Chrome", list: "Сбор страниц выдачи",
  cards: "Открываю карточки", export: "Готовлю файлы", done: "Готово",
  stopped: "Остановлено", error: "Ошибка",
};

function money(p) {
  if (p === null || p === undefined || p === "") return "";
  return Number(p).toLocaleString("ru-RU") + " ₽";
}

function setChk(id, state, text) {
  const el = $(id);
  el.classList.remove("on", "warn");
  if (state) el.classList.add(state);  // "on" | "warn" | null
  if (text) el.querySelector("span").textContent = text;
}

function renderFeed(items) {
  const box = $("feed");
  if (!items || !items.length) {
    if (!box.dataset.done) box.innerHTML = '<p class="muted small">Пока ничего — нажмите «Начать сбор».</p>';
    return;
  }
  box.innerHTML = items.slice().reverse().map(x => `
    <div class="feed-item"><a href="${x.url}" target="_blank" title="${x.title}">${x.title}</a>
      <span class="price">${money(x.price)}</span><span class="tag">${x.where === "карточка" ? "карточка" : "выдача"}</span></div>`).join("");
}

async function refreshStatus() {
  try { await _refreshStatus(); } catch (e) { console.error("refresh:", e); }
}

async function _refreshStatus() {
  const [st, br, ch, mon] = await Promise.all([
    apiSafe("/api/status"), apiSafe("/api/browser/state"),
    apiSafe("/api/browser/challenge"), apiSafe("/api/monitor"),
  ]);

  const cur = st && st.current;
  const phase = cur ? cur.phase : null;
  const active = !!(cur && cur.active);
  const starting = active && phase === "browser";

  // индикатор браузера в шапке
  const pill = $("browserPill");
  const alive = !!(br && br.alive) || starting || (cur && cur.active && ["list", "cards"].includes(phase));
  pill.textContent = alive ? "Chrome программы открыт" : starting ? "Запускаю Chrome…" : "Chrome не открыт";
  pill.className = "pill " + (alive || starting ? "on" : "off");
  if (ch && ch.challenge) {
    pill.textContent = "Авито: пройдите проверку";
    pill.className = "pill warn";
  }

  // шаги до/во время сбора
  setChk("chkBrowser", alive ? "on" : null);
  setChk("chkSearch", (alive && mon && mon.search) ? "on" : null,
         (alive && mon && mon.search) ? "Поиск Авито найден в Chrome" : "Поиск Авито в Chrome ещё не открыт");
  const chal = !!(ch && ch.challenge);
  setChk("chkChallenge", chal ? "warn" : (alive ? "on" : null),
         chal ? "Проверка Авито — пройдите её в окне Chrome" : "Проверки Авито нет");

  // кнопки
  $("btnStart").disabled = active || pendingStart;
  const stopBusy = pendingStart || active;
  $("btnStop").disabled = !stopBusy;
  if (!stopBusy) pendingStart = false;

  // заголовок и прогресс
  if (cur) {
    $("stage").textContent = cur.message || PHASE_RU[phase] || phase;
    $("cList").textContent = cur.list_done || 0;
    $("cCards").textContent = cur.cards_done || 0;
    $("cCardsTotal").textContent = cur.cards_total || 0;
    $("cFound").textContent = cur.found || 0;
    let pct = 0;
    if (phase === "list") pct = cur.list_done ? Math.min(30, 5 + cur.list_done * 3) : 3;
    else if (phase === "cards") pct = 30 + (cur.cards_total ? cur.cards_done / cur.cards_total : 0) * 65;
    else if (phase === "export") pct = 97;
    else if (["done", "stopped"].includes(phase)) pct = 100;
    else if (phase === "error") pct = 0;
    $("barFill").style.width = pct + "%";
    $("pct").textContent = Math.round(pct) + "%";

    const f = $("files");
    const keys = Object.keys(cur.files || {});
    f.innerHTML = keys.length ? "" : '<p class="muted small">Файлы появятся после сбора или остановки.</p>';
    for (const k of keys) {
      const a = document.createElement("a");
      a.href = cur.files[k] + "&token=" + encodeURIComponent(TOKEN);
      a.innerHTML = `<span class="btn">Скачать ${k.toUpperCase()}</span>`;
      f.appendChild(a);
    }
    renderFeed(cur.feed || (window._feed || []));
    if (cur.feed) window._feed = cur.feed;

    if (active) loadLog();
    if (cur.phase === "error" && !cur._shown) { cur._shown = 1; toast(cur.error || "Ошибка", true); loadHistory(); }
    if (["done", "stopped"].includes(cur.phase) && !active && !cur._shown) { cur._shown = 1; loadHistory(); }
  } else {
    $("stage").textContent = alive ? "Готов к сбору" : "Нажмите «1. Открыть браузер»";
    $("barFill").style.width = "0%";
    $("pct").textContent = "0%";
  }
}

async function loadLog() {
  try {
    const r = await api("/api/log?since=" + logSince);
    if (r.text) {
      const log = $("log");
      if (!logSince) log.textContent = "";  // первый опрос — начинаем с чистого листа
      log.textContent += r.text;
      log.scrollTop = log.scrollHeight;
    }
    logSince = r.next;
  } catch (_) {}
}

async function loadHistory() {
  try {
    const r = await api("/api/jobs");
    const box = $("history"); box.innerHTML = "";
    if (!r.jobs.length) { box.innerHTML = '<p class="muted small">Пока нет запусков.</p>'; return; }
    for (const j of r.jobs) {
      const el = document.createElement("div");
      el.className = "hitem";
      const links = j.has_result
        ? ["csv", "xlsx", "json"].map(k => `<a class="btn ghost" style="padding:6px 10px" href="/api/jobs/${encodeURIComponent(j.id)}/download/${k}?token=${encodeURIComponent(TOKEN)}">${k.toUpperCase()}</a>`).join("")
        : '<span class="muted small">без файлов</span>';
      el.innerHTML = `<span><b>${j.id}</b><br><span class="muted small">${j.rows} карточек</span></span><span class="links">${links}</span>`;
      box.appendChild(el);
    }
  } catch (_) {}
}

$("btnOpen").onclick = async () => {
  $("btnOpen").disabled = true;
  $("stage").textContent = "Открываю Chrome программы…";
  try {
    const body = JSON.stringify({ ...settings(), allow_close_other: !!($("profilePicker") && $("profilePicker").checked) });
    const r = await api("/api/browser/open", { method: "POST", headers: { "Content-Type": "application/json" }, body }).catch(e => ({ error: e.message }));
    if (r.error) toast(r.error, true);
    else if (r.note) toast(r.note);
    else toast("Chrome программы открыт. Настройте поиск на Авито.");
  } catch (e) { toast("Не удалось открыть браузер: " + e.message, true); }
  $("btnOpen").disabled = false;
  refreshStatus();
};

$("btnStart").onclick = async () => {
  const s = settings();
  logSince = 0; $("log").textContent = ""; $("files").innerHTML = "";
  pendingStart = true;
  $("btnStop").disabled = false;  // сразу можно остановить, пока сбор стартует
  try {
    await api("/api/start", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(s) });
    toast("Сбор запущен");
  } catch (e) { pendingStart = false; toast(e.message, true); }
};
$("btnStop").onclick = async () => {
  $("btnStop").disabled = true;
  $("stage").textContent = "Останавливаю и сохраняю собранное…";
  try {
    await Promise.race([
      api("/api/stop", { method: "POST" }),
      new Promise((_, rej) => setTimeout(() => rej(new Error("Сервер не ответил, но остановка уже отправлена")), 15000)),
    ]);
  } catch (e) {
    toast(e.message, true);
  }
  // дождёмся, пока сбор действительно завершится и сохранит файлы
  for (let i = 0; i < 60; i++) {
    await new Promise(r => setTimeout(r, 1000));
    try {
      const st = await api("/api/status");
      const c = st.current;
      if (!c || (!c.active && ["stopped", "done", "error"].includes(c.phase))) break;
    } catch (_) {}
  }
  refreshStatus();
};
$("btnQuit").onclick = async () => {
  if (!confirm("Закрыть программу? Текущий сбор будет остановлен.")) return;
  try { await api("/api/shutdown", { method: "POST" }); } catch (_) {}
  document.body.innerHTML = '<div class="app"><div class="card"><h2>Программа закрыта</h2><p class="muted">Можно закрыть эту вкладку.</p></div></div>';
};
$("btnExportProfile").onclick = async () => {
  $("btnExportProfile").disabled = true;
  toast("Готовлю архив профиля — Chrome закроется на пару секунд…");
  try {
    const res = await api("/api/profile/export", { method: "POST" });
    const blob = await res.blob();
    const a = document.createElement("a");
    a.href = URL.createObjectURL(blob); a.download = "avito_profile.zip"; a.click();
    toast("Архив профиля сохранён в папку «Загрузки»");
  } catch (e) { toast("Экспорт не удался: " + e.message, true); }
  $("btnExportProfile").disabled = false;
};
$("fileProfile").onchange = async (ev) => {
  const f = ev.target.files[0];
  if (!f) return;
  const fd = new FormData(); fd.append("file", f);
  try {
    await api("/api/profile/import", { method: "POST", body: fd });
    toast("Профиль импортирован. Нажмите «1. Открыть браузер».");
    loadProfileInfo();
  }
  catch (e) { toast("Импорт не удался: " + e.message, true); }
  ev.target.value = "";
};

async function loadProfileInfo() {
  try {
    const r = await api("/api/profile/info");
    $("profileDir").textContent = r.dir;
    $("programDir").textContent = r.program_dir;
    $("portableProfile").checked = !!r.portable;
  } catch (_) {}
}
$("portableProfile").onchange = async () => {
  try {
    const r = await api("/api/profile/portable", { method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ enable: $("portableProfile").checked }) });
    $("portableNote").textContent = r.note;
    toast(r.note);
  } catch (e) { toast(e.message, true); }
};

function reportUiError(msg, src) {
  try {
    navigator.sendBeacon("/api/ui-error?token=" + encodeURIComponent(TOKEN),
      new Blob([JSON.stringify({ message: String(msg), where: src, url: location.href })], { type: "application/json" }));
  } catch (_) {}
}
window.addEventListener("error", (e) => { console.error("UI error:", e.message); reportUiError(e.message, e.filename + ":" + e.lineno); });
window.addEventListener("unhandledrejection", (e) => { console.error("UI rej:", e.reason); reportUiError("rejection: " + (e.reason && e.reason.message || e.reason), "promise"); });
refreshStatus();
loadHistory();
loadProfileInfo();
setInterval(() => refreshStatus().catch(e => console.error("refresh:", e)), 1200);
