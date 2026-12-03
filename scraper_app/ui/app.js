const TOKEN = new URLSearchParams(location.search).get("token") || "";
const $ = (id) => document.getElementById(id);

async function api(path, opts = {}) {
  const sep = path.includes("?") ? "&" : "?";
  const res = await fetch(path + sep + "token=" + encodeURIComponent(TOKEN), opts);
  if (!res.ok) {
    let msg = res.statusText;
    try { msg = (await res.json()).error || msg; } catch (_) {}
    throw new Error(msg);
  }
  const ct = res.headers.get("content-type") || "";
  return ct.includes("application/json") ? res.json() : res;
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

async function refreshStatus() {
  try {
    const [st, br, ch] = await Promise.all([api("/api/status"), api("/api/browser/state"), api("/api/browser/challenge")]);
    const cur = st.current;
    const pill = $("browserPill");
    const starting = cur && cur.active && cur.phase === "browser";
    pill.textContent = br.alive ? "Chrome программы открыт"
      : starting ? "Запускаю Chrome…" : "Chrome не открыт";
    pill.className = "pill " + (br.alive || starting ? "on" : "off");
    $("btnOpen").disabled = false;
    if (ch.challenge) {
      pill.textContent = "Авито: пройдите проверку";
      pill.className = "pill warn";
    }

    // «Стоп» активна, пока сервер ЗАПУСКАЕТ сбор (даже если фоновый поток ещё не стартовал)
    const stopBusy = pendingStart || (cur && (cur.active || cur.phase === "browser"));
    $("btnStop").disabled = !stopBusy;
    if (!stopBusy) pendingStart = false;

    if (cur) {
      window._active = cur.active;
      $("stage").textContent = cur.message || cur.phase;
      $("cList").textContent = cur.list_done;
      $("cCards").textContent = cur.cards_done;
      $("cCardsTotal").textContent = cur.cards_total || 0;
      let pct = 0;
      if (cur.phase === "list") pct = 35;
      else if (cur.phase === "cards") pct = 40 + (cur.cards_total ? cur.cards_done / cur.cards_total : 1) * 55;
      else if (["export", "done", "stopped", "error"].includes(cur.phase)) pct = cur.phase === "export" ? 97 : 100;
      $("barFill").style.width = pct + "%";
      $("btnStart").disabled = !!cur.active;

      const f = $("files"); f.innerHTML = "";
      for (const [k, url] of Object.entries(cur.files || {})) {
        const a = document.createElement("a");
        a.href = url + "&token=" + encodeURIComponent(TOKEN);
        a.innerHTML = `<span class="btn">Скачать ${k.toUpperCase()}</span>`;
        f.appendChild(a);
      }
      if (cur.phase === "error" && !cur._shown) { cur._shown = 1; toast(cur.error || "Ошибка", true); loadHistory(); }
      if (["done", "stopped"].includes(cur.phase) && !cur.active && !cur._shown) { cur._shown = 1; loadHistory(); }
      if (cur.active || cur.phase === "error") loadLog();
    } else {
      $("btnStart").disabled = false;
    }
  } catch (e) { /* сервер перезапускается */ }
}

async function loadLog() {
  try {
    const r = await api("/api/log?since=" + logSince);
    if (r.text) {
      const log = $("log");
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

refreshStatus();
loadHistory();
loadProfileInfo();
setInterval(refreshStatus, 1200);
