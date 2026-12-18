/* Kracht — mobiele logger. Vanilla JS, geen build-stap.
 *
 * Principes:
 * - Elke tik voelt direct: een set verschijnt meteen (optimistisch) en gaat via
 *   een wachtrij naar de server; die wachtrij overleeft een herlaad en een
 *   slechte verbinding (client_id maakt opnieuw versturen veilig).
 * - De server is de bron van waarheid voor rondes, kanten en "klaar"; na elk
 *   antwoord wordt de toestand vervangen.
 * - Tijdens een open sessie blijft het scherm aan (Wake Lock) en lopen er twee
 *   timers: totale sessieduur en rust sinds de laatste set.
 */
"use strict";

// ------------------------------------------------------------------ helpers --
const $ = (sel, el = document) => el.querySelector(sel);
function h(tag, attrs, ...kids) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v == null || v === false) continue;
    if (k.startsWith("on")) el.addEventListener(k.slice(2), v);
    else if (k === "class") el.className = v;
    else if (k === "html") el.innerHTML = v;
    else if (k === "value" || k === "checked" || k === "disabled") el[k] = v;
    else el.setAttribute(k, v === true ? "" : v);
  }
  for (const kid of kids.flat(Infinity)) {
    if (kid == null || kid === false) continue;
    el.append(kid.nodeType ? kid : document.createTextNode(String(kid)));
  }
  return el;
}
const nl = (v, d = 2) => (v == null || v === "" || isNaN(v)) ? "–"
  : (Math.round(Number(v) * 10 ** d) / 10 ** d).toString().replace(".", ",");
const kg = v => `${nl(v)} kg`;
const parseNum = s => { const n = parseFloat(String(s).replace(",", ".")); return isNaN(n) ? null : n; };
const pad = n => String(n).padStart(2, "0");
function clock(sec) {
  sec = Math.max(0, Math.floor(sec));
  const hh = Math.floor(sec / 3600), mm = Math.floor(sec % 3600 / 60), ss = sec % 60;
  return hh ? `${hh}:${pad(mm)}:${pad(ss)}` : `${mm}:${pad(ss)}`;
}
const toDate = iso => iso ? new Date(iso) : null;   // naïeve ISO = lokale tijd
// Servertijden zijn naïef lokaal (Europe/Amsterdam). Door ook "nu" van de server
// zo te lezen en het verschil met de telefoonklok te onthouden, kloppen de
// timers ook bij een afwijkende tijdzone of een scheve telefoonklok.
let skew = 0;
const serverNow = () => Date.now() - skew;
const dagNL = iso => toDate(iso).toLocaleDateString("nl-NL", { weekday: "short", day: "numeric", month: "short" });
const datumKort = iso => toDate(iso).toLocaleDateString("nl-NL", { day: "numeric", month: "short" });
const tijdNL = iso => toDate(iso).toLocaleTimeString("nl-NL", { hour: "2-digit", minute: "2-digit" });
function geleden(iso) {
  const d = Math.round((serverNow() - toDate(iso)) / 86400000);
  return d <= 0 ? "vandaag" : d === 1 ? "gisteren" : `${d} dagen geleden`;
}
const todayISO = () => { const d = new Date(); return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`; };
const uid = () => (crypto.randomUUID ? crypto.randomUUID() : Date.now() + "-" + Math.random());
const KANT = { left: "links", right: "rechts" };
const store = {
  get(k, def) { try { const v = localStorage.getItem("kracht." + k); return v == null ? def : JSON.parse(v); } catch { return def; } },
  set(k, v) { try { localStorage.setItem("kracht." + k, JSON.stringify(v)); } catch { /* privé-modus */ } },
};

// -------------------------------------------------------------------- state --
const S = {
  today: null,          // /api/today
  wos: {},              // workout-id -> sessietoestand
  implements: [],
  drafts: {},           // "wid:exid" -> {kind, vals:{work,warmup}, side, sideAuto, extra}
  queue: store.get("queue", []),   // [{wid, body, pending}]
  history: null, progress: null, progressDetail: {}, admin: null, core: null,
  sheet: null, loading: false, error: null,
  restTarget: store.get("restTarget", 90), sound: store.get("sound", false),
};
const geenImpl = () => (S.implements.find(i => i.name.startsWith("Geen")) || {}).id;
const implById = id => S.implements.find(i => i.id === id);
const openSession = () => S.today && S.today.session;

// ---------------------------------------------------------------------- api --
async function api(method, path, body) {
  let r;
  try {
    r = await fetch(path, {
      method, cache: "no-store",
      headers: body ? { "Content-Type": "application/json" } : {},
      body: body ? JSON.stringify(body) : undefined,
    });
  } catch (e) { const err = new Error("Geen verbinding"); err.offline = true; throw err; }
  if (!r.ok) {
    let msg = `Fout ${r.status}`;
    try { const j = await r.json(); if (j.detail) msg = typeof j.detail === "string" ? j.detail : msg; } catch { }
    if (r.status === 403) msg = "Geen toegang";
    const err = new Error(msg); err.status = r.status;
    err.offline = r.status === 502 || r.status === 503 && !/Backup/.test(msg) || r.status === 504;
    throw err;
  }
  return r.headers.get("content-type")?.includes("json") ? r.json() : r;
}
function putWo(st) {
  if (!st || !st.id) return;
  S.wos[st.id] = st;
  if (S.today) {
    const open = !st.completed_at && !st.deleted_at;
    if (S.today.session && S.today.session.id === st.id && !open) { S.today.session = null; refreshToday(); }
    else if (open) { S.today.session = st; S.today.start = null; }
  }
}
async function refreshToday() {
  try {
    const t = await api("GET", "/api/today");
    skew = Date.now() - toDate(t.now).getTime();
    S.today = t; S.implements = t.implements; S.core = t.core; S.error = null;
    if (t.session) S.wos[t.session.id] = t.session;
  } catch (e) { S.error = e.message; }
  render(); syncWake();
}
async function act(fn, okMsg) {
  try { const r = await fn(); if (okMsg) toast(okMsg); return r; }
  catch (e) { toast(e.message); throw e; }
  // Na de aanroeper: die zet vaak nog state met het resultaat (putWo(await act(…))).
  finally { setTimeout(render, 0); }
}

// ---------------------------------------------------- wachtrij voor sets --
let flushing = false;
function saveQueue() { store.set("queue", S.queue); }
async function flush() {
  if (flushing) return; flushing = true;
  try {
    while (S.queue.length) {
      const q = S.queue[0];
      try {
        const st = await api("POST", `/api/workouts/${q.wid}/sets`, q.body);
        q.setId = st.created_set_id;
        S.queue.shift(); saveQueue();
        lastCreated[q.body.client_id] = st.created_set_id;
        putWo(st);
      } catch (e) {
        if (e.offline) { render(); setTimeout(flush, 4000); return; }
        S.queue.shift(); saveQueue(); toast(`Set niet opgeslagen: ${e.message}`);
      }
      render();
    }
  } finally { flushing = false; }
}
const lastCreated = {};
window.addEventListener("online", flush);

// ------------------------------------------------------------------ router --
function route() {
  const p = location.hash.replace(/^#\/?/, "").split("/").filter(Boolean);
  return { name: p[0] || "home", a: p[1], b: p[2] };
}
function go(hash) { if (location.hash !== hash) location.hash = hash; else render(); }
window.addEventListener("hashchange", () => { S.sheet = null; $("#toast").replaceChildren(); window.scrollTo(0, 0); load(); });

async function load() {
  const r = route();
  render();
  if (r.name === "s" && r.a && !S.wos[r.a]) {
    try { putWo(await api("GET", `/api/workouts/${r.a}`)); } catch (e) { toast(e.message); }
  }
  if (r.name === "history" && !S.history) loadHistory();
  if (r.name === "progress") r.a ? loadProgressDetail(r.a) : loadProgress();
  if (r.name === "admin" && !S.admin) loadAdmin();
  render();
}

// ------------------------------------------------------------------ render --
let renderPending = false;
function render() {
  // Niet herbouwen terwijl je typt: dan verlies je je invoer en het toetsenbord.
  const f = document.activeElement;
  if (f && f.matches("input, textarea, select") && document.body.contains(f)) { renderPending = true; return; }
  renderPending = false;
  const r = route();
  const top = $("#top"), view = $("#view"), bar = $("#bar");
  let title = "Kracht", back = null, extra = null, content, barNode = null, tabs = true;

  if (!S.today && !S.error) content = h("div", { class: "empty" }, h("span", { class: "spin" }), " Laden…");
  else if (S.error && !S.today) content = h("div", { class: "empty" }, S.error, h("p", {}, h("button", { class: "btn", onclick: refreshToday }, "Opnieuw")));
  else if (r.name === "home") {
    const s = openSession();
    if (s) ({ title, extra, content, barNode } = viewSession(s, true));
    else { title = "Training"; content = viewStart(); }
  } else if (r.name === "s") {
    const wo = S.wos[r.a];
    if (!wo) content = h("div", { class: "empty" }, h("span", { class: "spin" }));
    else if (r.b) { ({ title, extra, content, barNode } = viewExercise(wo, Number(r.b))); back = sessHash(wo); tabs = false; }
    else { ({ title, extra, content, barNode } = viewSession(wo, false)); back = "#/history"; }
  } else if (r.name === "core") { title = "Core & mobiliteit"; content = viewCore(); }
  else if (r.name === "history") { title = "Historie"; content = viewHistory(); }
  else if (r.name === "progress") {
    if (r.a) { back = "#/progress"; ({ title, content } = viewProgressDetail(Number(r.a))); }
    else { title = "Voortgang"; content = viewProgress(); }
  } else if (r.name === "admin") { title = "Beheer"; content = viewAdmin(); }
  else content = h("div", { class: "empty" }, "Onbekende pagina");

  const wacht = S.queue.length ? h("span", { class: "pill warn" }, `${S.queue.length} set${S.queue.length > 1 ? "s" : ""} wacht`) : null;
  top.replaceChildren(...[
    back ? h("button", { class: "back", "aria-label": "Terug", onclick: () => go(back) }, "‹") : null,
    h("h1", {}, title), extra, wacht].filter(Boolean));
  view.replaceChildren(content);
  view.className = barNode ? "with-bar" : "";
  document.body.classList.toggle("has-bar", !!barNode);
  bar.hidden = !barNode;
  if (barNode) { bar.className = tabs ? "" : "notabs"; bar.replaceChildren(h("div", { class: "inner" }, barNode)); }
  $("#tabs").hidden = !tabs;
  renderTabs(r);
  renderSheet();
  tick();
}
document.addEventListener("focusout", () => setTimeout(() => { if (renderPending) render(); }, 0));
window.addEventListener("scroll", () => $("#top").classList.toggle("scrolled", window.scrollY > 4), { passive: true });

function renderTabs(r) {
  const s = openSession();
  const tab = (hash, ico, label, on, dot) =>
    h("a", { href: hash, class: on ? "on" : "" }, h("span", { class: "ico" }, ico), dot ? h("span", { class: "dot", "data-timer": "session-tab" }, dot) : label);
  $("#tabs").replaceChildren(
    tab("#/", "🏋️", "Training", r.name === "home" || r.name === "s", s ? " " : null),
    tab("#/core", "🧘", "Core", r.name === "core"),
    tab("#/history", "📋", "Historie", r.name === "history"),
    tab("#/progress", "📈", "Voortgang", r.name === "progress"),
    tab("#/admin", "⚙️", "Beheer", r.name === "admin"));
}
const sessHash = wo => openSession() && openSession().id === wo.id ? "#/" : `#/s/${wo.id}`;

// ----------------------------------------------------------------- toast --
let toastTimer;
function toast(text, action) {
  const el = $("#toast");
  el.replaceChildren(h("div", { class: "t" }, h("span", {}, text),
    action ? h("button", { onclick: () => { el.replaceChildren(); action.fn(); } }, action.label) : null));
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => el.replaceChildren(), action ? 6500 : 2800);
}

// ----------------------------------------------------------------- sheets --
function openSheet(s) { S.sheet = s; renderSheet(); }
function closeSheet() { S.sheet = null; renderSheet(); render(); }
function renderSheet() {
  const el = $("#sheet");
  if (!S.sheet) { el.className = ""; el.replaceChildren(); return; }
  const f = document.activeElement;
  if (el.contains(f) && f.matches("input, textarea, select")) return;
  const body = S.sheet.render();
  el.className = "open";
  el.replaceChildren(h("div", { class: "scrim", onclick: closeSheet }),
    h("div", { class: "panel" }, h("div", { class: "grip" }), body));
}

// ============================================================= startscherm ==
const startKeuze = { tpl: null, legs: null, deload: false };
function viewStart() {
  const st = S.today.start;
  if (!st || !st.templates.length) return h("div", { class: "empty" }, "Nog geen actieve sjablonen — voeg er een toe via Beheer.");
  const tplId = startKeuze.tpl ?? st.suggested_id ?? st.templates[0].id;
  const tpl = st.templates.find(t => t.id === tplId) || st.templates[0];
  const core = S.core;
  return h("div", {},
    st.conflicts.length ? h("div", { class: "note warn" }, "⚠️ Kwaliteitssessie dichtbij: ", st.conflicts.join(" · "), ". Houd de benen vandaag wat lichter.") : null,
    st.deload_hint ? h("div", { class: "note info" }, "💡 ", st.deload_hint) : null,
    h("div", { class: "card" },
      h("div", { class: "row between" },
        h("div", {}, h("div", { class: "faint" }, tpl.id === st.suggested_id ? "Aan de beurt" : "Gekozen"),
          h("h2", {}, `${tpl.code} · ${tpl.name}`)),
        h("span", { class: "pill accent" }, `fase ${st.phase}`)),
      h("div", { class: "sub" }, tpl.exercises.join(" · ")),
      st.templates.length > 1 ? h("div", { class: "faint", style: "margin-top:12px" }, "Liever een ander sjabloon? Kies hier:") : null,
      st.templates.length > 1 ? h("div", { class: "seg", style: "margin-top:6px" },
        st.templates.map(t => h("button", { class: t.id === tpl.id ? "on" : "", onclick: () => { startKeuze.tpl = t.id; render(); } }, t.code))) : null),
    h("div", { class: "card" },
      h("div", { class: "sub", style: "margin-bottom:8px" }, "Hoe voelen de benen?", h("span", { class: "faint" }, "  1 = zwaar · 5 = fris")),
      h("div", { class: "chips fill" }, [1, 2, 3, 4, 5].map(n =>
        h("button", { class: "chip" + (startKeuze.legs === n ? " on" : ""), onclick: () => { startKeuze.legs = startKeuze.legs === n ? null : n; render(); } }, n))),
      toggle("Deload-sessie (lichter)", startKeuze.deload, v => { startKeuze.deload = v; render(); })),
    h("button", {
      class: "btn primary xl block", style: "margin-top:6px",
      onclick: async e => {
        e.currentTarget.disabled = true;
        const st2 = await act(() => api("POST", "/api/workouts", { template_id: tpl.id, legs_feel: startKeuze.legs, is_deload: startKeuze.deload }));
        Object.assign(startKeuze, { tpl: null, legs: null, deload: false });
        putWo(st2); syncWake(); render();
      },
    }, "▶  Start sessie"),
    st.last ? h("p", { class: "faint", style: "text-align:center" }, `Vorige sessie: ${st.last.code}, ${dagNL(st.last.date)} (${geleden(st.last.date)})`) : null,
    core ? h("a", { href: "#/core", class: "card row", style: "text-decoration:none;color:inherit;display:flex" },
      h("div", { class: "grow" }, h("div", { style: "font-weight:600" }, "🧘 Core vandaag"),
        h("div", { class: "sub" }, `${core.exercises.filter(e => e.done).length} van ${core.exercises.length} gedaan · deze week ${core.this_week_real}/${core.goal} echte dagen`)),
      h("span", { class: "faint", style: "font-size:22px" }, "›")) : null);
}

function toggle(label, on, onchange, sub) {
  return h("button", { class: "toggle" + (on ? " on" : ""), onclick: () => onchange(!on) },
    h("span", {}, label, sub ? h("div", { class: "faint" }, sub) : null), h("span", { class: "sw" }));
}

// ========================================================= sessieoverzicht ==
function pendingFor(wid, exId) {
  return S.queue.filter(q => q.wid === wid && (exId == null || q.body.exercise_id === exId));
}
function dots(ex) {
  const n = Math.max(ex.target_sets || 0, ex.rounds_done + (ex.rounds_incomplete ? 1 : 0));
  const kids = [];
  for (let i = 0; i < n; i++) {
    let c = "";
    if (i < ex.rounds_done) c = i >= (ex.target_sets || 99) ? "extra" : "full";
    else if (i === ex.rounds_done && ex.rounds_incomplete) c = "half";
    kids.push(h("i", { class: c }));
  }
  return h("div", { class: "dots" }, kids);
}
function nextEx(wo) { return wo.exercises.find(e => !e.done); }

function viewSession(wo, isOpen) {
  const open = !wo.completed_at;
  const volgende = open ? nextEx(wo) : null;
  const klaar = wo.exercises.filter(e => e.done).length;
  const title = `${wo.template_code}${wo.template_name ? " · " + wo.template_name : ""}`;
  const extra = h("span", { class: "pill" + (wo.is_deload ? " accent" : "") }, wo.is_deload ? "deload" : `fase ${wo.phase}`);
  const list = wo.exercises.map(ex => {
    const pend = pendingFor(wo.id, ex.exercise_id).length;
    const laatste = ex.sets.filter(s => !s.is_warmup).slice(-1)[0];
    const meta = laatste ? `${ex.rounds_done}/${ex.target_sets ?? "?"} · laatst ${laatste.label}`
      : `${ex.target_sets ?? "?"}×${ex.target_reps ?? "?"}` + (ex.previous.sets.length ? ` · vorige ${ex.previous.sets[0]}` : "");
    return h("button", {
      class: "ex" + (ex === volgende ? " next" : "") + (ex.done ? " done" : ""),
      onclick: () => go(`#/s/${wo.id}/${ex.exercise_id}`),
    },
      h("div", { class: "grow" },
        h("div", { class: "name" }, ex.name),
        h("div", { class: "meta" }, meta, pend ? "  ·  ⏳" : "", ex.warmup_rounds ? `  ·  +${ex.warmup_rounds} opwarm` : ""),
        dots(ex)),
      h("span", { class: "state" }, ex.closed && ex.rounds_incomplete ? "⏹" : ex.done ? "✅" : ex.rounds_incomplete ? "◐" : "›"));
  });
  const content = h("div", {},
    !open ? h("div", { class: "note info" }, `Afgeronde sessie van ${dagNL(wo.started_at)} — wijzigingen worden direct opgeslagen.`) : null,
    h("div", { class: "row between", style: "margin:4px 2px 0" },
      h("span", { class: "sub" }, `${klaar} van ${wo.exercises.length} oefeningen klaar`),
      h("span", { class: "sub num" }, `${wo.n_sets} sets · ${nl(wo.volume_kg, 0)} kg`)),
    list,
    open ? h("button", { class: "btn block", style: "margin-top:14px", onclick: () => openSheet(finishSheet(wo)) }, "Sessie afronden")
      : h("button", { class: "btn block", style: "margin-top:14px", onclick: () => openSheet(finishSheet(wo)) }, "RPE en notities aanpassen"),
    h("button", { class: "btn ghost block danger", onclick: () => openSheet(deleteSheet(wo)) },
      open ? "Per ongeluk gestart? Verwijderen" : "Sessie verwijderen"));
  const barNode = open && volgende ? h("div", {}, timersNode(wo),
    h("button", { class: "btn primary block xl", onclick: () => go(`#/s/${wo.id}/${volgende.exercise_id}`) }, `${klaar ? "Verder" : "Begin"}: ${volgende.name}  ›`))
    : open ? h("div", {}, timersNode(wo), h("button", { class: "btn ok block xl", onclick: () => openSheet(finishSheet(wo)) }, "Alles gedaan — afronden")) : null;
  return { title, extra, content, barNode };
}

function finishSheet(wo) {
  const v = { rpe: wo.session_rpe, notes: wo.notes };
  return {
    render: () => {
      const duur = wo.completed_at ? (toDate(wo.completed_at) - toDate(wo.started_at)) / 1000 : (serverNow() - toDate(wo.started_at)) / 1000;
      return h("div", {},
        h("h3", {}, wo.completed_at ? "Sessie bijwerken" : "Sessie afronden"),
        h("div", { class: "kpis" },
          h("div", { class: "kpi" }, h("span", {}, "Duur"), h("b", {}, clock(duur))),
          h("div", { class: "kpi" }, h("span", {}, "Werksets"), h("b", {}, wo.n_sets)),
          h("div", { class: "kpi" }, h("span", {}, "Volume"), h("b", {}, `${nl(wo.volume_kg, 0)} kg`))),
        wo.open_sides.length ? h("div", { class: "note warn" }, "Nog een kant open bij: ", wo.open_sides.join(", "), ". Je kan gewoon afronden; die ronde telt dan als onvolledig.") : null,
        h("div", { class: "sub", style: "margin:14px 0 6px" }, "Sessie-RPE (zwaarte van de hele training)"),
        h("div", { class: "chips fill" }, [1, 2, 3, 4, 5, 6, 7, 8, 9, 10].map(n =>
          h("button", { class: "chip" + (v.rpe === n ? " on" : ""), onclick: () => { v.rpe = v.rpe === n ? null : n; renderSheet(); } }, n))),
        h("label", { class: "field" }, h("span", {}, "Notities"),
          h("textarea", { class: "input", placeholder: "Hoe ging het? Pijntjes, techniek, energie…", value: v.notes || "", oninput: e => { v.notes = e.target.value; } })),
        h("button", {
          class: "btn primary block xl", onclick: async () => {
            const st = await act(() => api("POST", `/api/workouts/${wo.id}/complete`, { session_rpe: v.rpe, notes: v.notes || "" }));
            const wasOpen = !wo.completed_at;
            putWo(st); S.history = null; S.progress = null; closeSheet(); syncWake();
            if (wasOpen) {
              go("#/");
              toast(`Sessie opgeslagen · ${clock(duur)} · ${st.n_sets} sets`, { label: "Heropenen", fn: async () => { putWo(await act(() => api("POST", `/api/workouts/${st.id}/resume`))); syncWake(); render(); } });
            } else toast("Opgeslagen");
          },
        }, wo.completed_at ? "Opslaan" : "✓  Sessie afronden"));
    },
  };
}

function deleteSheet(wo) {
  return {
    render: () => h("div", {},
      h("h3", {}, "Sessie verwijderen?"),
      h("p", { class: "sub" }, "De sets blijven bewaard, maar de sessie telt niet meer mee voor de rotatie, voortgang en het weekvolume."),
      h("button", {
        class: "btn block danger", onclick: async () => {
          await act(() => api("DELETE", `/api/workouts/${wo.id}`));
          delete S.wos[wo.id]; S.history = null; S.progress = null;
          closeSheet(); await refreshToday(); go(wo.completed_at ? "#/history" : "#/");
          toast("Sessie verwijderd", { label: "Herstellen", fn: async () => { putWo(await act(() => api("POST", `/api/workouts/${wo.id}/restore`))); S.history = null; await refreshToday(); } });
        },
      }, "Ja, verwijderen"),
      h("button", { class: "btn ghost block", onclick: closeSheet }, "Annuleren")),
  };
}

// ================================================================= timers ==
function timersNode(wo) {
  if (wo.completed_at) return null;
  return h("div", {},
    h("div", { class: "timers" },
      h("div", { class: "timer" }, h("span", {}, "Sessie"), h("b", { "data-timer": "session" }, "0:00")),
      h("button", { class: "timer rest idle", "data-timer-box": "rest", onclick: () => openSheet(restSheet()) },
        h("span", {}, "Rust"), h("b", { "data-timer": "rest" }, "–"), h("span", { "data-timer": "rest-goal" }, ""))));
}
function lastSetAt(wo) {
  let t = wo.last_set_at ? toDate(wo.last_set_at).getTime() : 0;
  for (const q of pendingFor(wo.id)) t = Math.max(t, q.at || 0);
  return t || null;
}
let restSignalFor = null;
function tick() {
  const wo = openSession();
  const now = serverNow();
  document.querySelectorAll('[data-timer="session"]').forEach(el => { el.textContent = wo ? clock((now - toDate(wo.started_at)) / 1000) : ""; });
  document.querySelectorAll('[data-timer="session-tab"]').forEach(el => { el.textContent = wo ? clock((now - toDate(wo.started_at)) / 1000) : ""; });
  if (!wo) return;
  const last = lastSetAt(wo);
  const rest = last ? (now - last) / 1000 : null;
  const due = rest != null && S.restTarget && rest >= S.restTarget;
  document.querySelectorAll('[data-timer="rest"]').forEach(el => { el.textContent = rest == null ? "–" : clock(rest); });
  document.querySelectorAll('[data-timer="rest-goal"]').forEach(el => { el.textContent = S.restTarget ? `/ ${clock(S.restTarget)}` : ""; });
  document.querySelectorAll('[data-timer-box="rest"]').forEach(el => { el.classList.toggle("due", !!due); el.classList.toggle("idle", rest == null); });
  if (due && restSignalFor !== last && rest < S.restTarget + 5) {
    restSignalFor = last;
    if (navigator.vibrate) navigator.vibrate([180, 90, 180]);
    if (S.sound) beep();
  }
}
setInterval(tick, 1000);
let audio;
function beep() {
  try {
    audio = audio || new (window.AudioContext || window.webkitAudioContext)();
    [0, 0.22].forEach(off => {
      const o = audio.createOscillator(), g = audio.createGain();
      o.frequency.value = 880; g.gain.setValueAtTime(0.0001, audio.currentTime + off);
      g.gain.exponentialRampToValueAtTime(0.3, audio.currentTime + off + 0.02);
      g.gain.exponentialRampToValueAtTime(0.0001, audio.currentTime + off + 0.18);
      o.connect(g).connect(audio.destination); o.start(audio.currentTime + off); o.stop(audio.currentTime + off + 0.2);
    });
  } catch { }
}
function restSheet() {
  return {
    render: () => h("div", {},
      h("h3", {}, "Rusttimer"),
      h("p", { class: "sub" }, "De rust loopt vanaf je laatste set. Bij het doel trilt je telefoon (Android) en kleurt de timer groen."),
      h("div", { class: "chips fill" }, [[0, "uit"], [60, "1:00"], [90, "1:30"], [120, "2:00"], [180, "3:00"]].map(([s, l]) =>
        h("button", { class: "chip" + (S.restTarget === s ? " on" : ""), onclick: () => { S.restTarget = s; store.set("restTarget", s); renderSheet(); tick(); } }, l))),
      toggle("Pieptoon bij het doel", S.sound, v => { S.sound = v; store.set("sound", v); if (v) beep(); renderSheet(); }),
      h("button", { class: "btn block", style: "margin-top:8px", onclick: closeSheet }, "Klaar")),
  };
}

// ---------------------------------------------------------------- wake lock --
let wakeLock = null;
async function syncWake() {
  const want = !!openSession() && document.visibilityState === "visible";
  if (!("wakeLock" in navigator)) return;
  try {
    if (want && !wakeLock) {
      wakeLock = await navigator.wakeLock.request("screen");
      wakeLock.addEventListener("release", () => { wakeLock = null; });
    } else if (!want && wakeLock) { await wakeLock.release(); wakeLock = null; }
  } catch { wakeLock = null; }
}
document.addEventListener("visibilitychange", () => {
  if (document.visibilityState === "visible") { refreshToday(); flush(); } else syncWake();
});
// Sommige browsers geven de wake lock pas na een gebruikersgebaar.
document.addEventListener("pointerup", () => { if (openSession() && !wakeLock) syncWake(); }, { passive: true });

// ================================================================ oefening ==
function draft(wo, ex) {
  const key = `${wo.id}:${ex.exercise_id}`;
  const d = S.drafts[key] || (S.drafts[key] = { kind: "work", vals: {}, sideAuto: true, side: null, extra: false });
  if (!d.vals[d.kind]) d.vals[d.kind] = { ...ex.suggest[d.kind] };
  return d;
}
function setsOfKind(wo, ex, kind) {
  const srv = ex.sets.filter(s => s.is_warmup === (kind === "warmup")).map(s => ({ side: s.side }));
  const pend = pendingFor(wo.id, ex.exercise_id).filter(q => q.body.is_warmup === (kind === "warmup")).map(q => ({ side: q.body.side }));
  return srv.concat(pend);
}
function nextSideLocal(list) {
  const ps = list.filter(s => s.side === "left" || s.side === "right");
  if (!ps.length) return null;
  const l = ps.filter(s => s.side === "left").length, r = ps.length - l;
  if (l === r) return ps[0].side;
  return l < r ? "left" : "right";
}
function roundInfo(wo, ex, kind) {
  const list = setsOfKind(wo, ex, kind);
  if (!ex.per_side) return { round: list.length + 1 };
  const l = list.filter(s => s.side === "left").length, r = list.filter(s => s.side === "right").length;
  return { round: Math.min(l, r) + 1 };
}
function showImpl(ex, d, v) {
  const g = geenImpl();
  return ex.load_type === "weight" || ex.load_type === "distance" || (ex.default_implement_id && ex.default_implement_id !== g)
    || d.extra || (v.implement_id && v.implement_id !== g);
}
function plateStep(impl) { return impl && (impl.unit_count > 1 || /dumbbell/i.test(impl.name)) ? 1.25 : 2.5; }

function stepper(label, value, step, onset, opts = {}) {
  const inp = h("input", {
    type: "text", inputmode: opts.int ? "numeric" : "decimal", value: value == null ? "" : nl(value), "aria-label": label,
    placeholder: "0", onfocus: e => e.target.select(),
    onchange: e => { onset(parseNum(e.target.value)); },
    onkeydown: e => { if (e.key === "Enter") e.target.blur(); },
  });
  const bump = dir => {
    const nv = Math.max(0, Math.round(((value || 0) + dir * step) * 100) / 100);
    onset(nv);
  };
  return h("div", { class: "stepper" }, h("label", {}, label), inp,
    h("div", { class: "pm" },
      h("button", { "aria-label": `${label} min ${step}`, onclick: () => bump(-1) }, `−${nl(step)}`),
      h("button", { "aria-label": `${label} plus ${step}`, onclick: () => bump(1) }, `+${nl(step)}`)));
}

function fmtVals(ex, v) {
  const impl = implById(v.implement_id);
  const tot = impl ? impl.unit_count * (impl.unit_weight_kg + (v.plates_kg || 0)) : (v.plates_kg || 0);
  if (ex.load_type === "weight") return `${v.reps ?? 0} × ${kg(tot)}`;
  if (ex.load_type === "bodyweight") return `${v.reps ?? 0}×` + (tot ? ` +${kg(tot)}` : "");
  if (ex.load_type === "time") return `${v.seconds ?? 0} s` + (tot ? ` · ${kg(tot)}` : "");
  return `${nl(v.meters ?? 0)} m` + (tot ? ` · ${kg(tot)}` : "");
}

function viewExercise(wo, exId) {
  const exs = wo.exercises;
  const idx = exs.findIndex(e => e.exercise_id === exId);
  const ex = exs[idx];
  if (!ex) return { title: "Oefening", content: h("div", { class: "empty" }, "Oefening niet in deze sessie") };
  const open = !wo.completed_at;
  const d = draft(wo, ex);
  const v = d.vals[d.kind];
  const side = ex.per_side ? (d.sideAuto ? (nextSideLocal(setsOfKind(wo, ex, d.kind)) || ex.next_side[d.kind] || "left") : d.side) : "both";
  const impl = implById(v.implement_id);
  const ri = roundInfo(wo, ex, d.kind);
  const prev = exs[idx - 1], next = exs[idx + 1];
  const volgendeOpen = exs.slice(idx + 1).concat(exs.slice(0, idx)).find(e => !e.done);
  const extra = h("span", { class: "pill" }, `${idx + 1}/${exs.length}`);
  const upd = patch => { Object.assign(v, patch); render(); };

  // ---- doel & vorige keer
  const info = h("div", { class: "card", style: "padding:12px 14px" },
    h("div", { class: "target" },
      h("span", {}, "Doel ", h("b", {}, `${ex.target_sets ?? "?"} × ${ex.target_reps ?? "?"}`), ex.per_side ? " per kant" : ""),
      h("span", {}, "Gedaan ", h("b", {}, `${ex.rounds_done}`), ex.warmup_rounds ? ` +${ex.warmup_rounds} opwarm` : "")),
    ex.previous.sets.length ? h("div", { class: "sub", style: "margin-top:4px" },
      `Vorige keer (${datumKort(ex.previous.date)}): `, ex.previous.sets.join(" · ")) : h("div", { class: "faint", style: "margin-top:4px" }, "Eerste keer — nog geen vorige waarden."),
    ex.cue ? h("p", { class: "cue" }, "💡 ", ex.cue) : null,
    ex.search_term ? h("a", { class: "faint", href: `https://www.youtube.com/results?search_query=${encodeURIComponent(ex.search_term)}`, target: "_blank", rel: "noopener" }, `▶ Uitleg: ${ex.search_term}`) : null,
    ex.status_text ? h("div", { style: "margin-top:6px;font-weight:600" }, ex.status_text) : null);

  // ---- invoer
  const g = geenImpl();
  const toonImpl = showImpl(ex, d, v);
  const invoer = h("div", {},
    h("div", { class: "seg", style: "margin:12px 0 10px" },
      h("button", { class: d.kind === "work" ? "on" : "", onclick: () => { d.kind = "work"; d.sideAuto = true; render(); } }, `Werkset ${d.kind === "work" ? ri.round : ""}`),
      h("button", { class: d.kind === "warmup" ? "on" : "", onclick: () => { d.kind = "warmup"; d.sideAuto = true; render(); } }, "🔥 Opwarmset")),
    ex.per_side ? h("div", { class: "seg accent", style: "margin-bottom:10px" },
      ["left", "right"].map(s => h("button", { class: side === s ? "on" : "", onclick: () => { d.side = s; d.sideAuto = false; render(); } }, KANT[s]))) : null,
    toonImpl ? h("button", { class: "implement", onclick: () => openSheet(implSheet(v, () => render())) },
      h("span", {}, impl ? h("b", {}, impl.name) : "Kies stang/dumbbell", impl && impl.empty_kg ? ` · ${kg(impl.empty_kg)} leeg` : ""), h("span", {}, "wijzig ▾"))
      : h("button", { class: "implement", onclick: () => { d.extra = true; render(); } }, h("span", {}, "Zonder extra gewicht"), h("span", {}, "+ gewicht")),
    h("div", { class: "steppers", style: "margin-top:10px" },
      toonImpl && impl && impl.id !== g ? stepper(impl.unit_count > 1 ? "Schijven per stuk" : "Schijven", v.plates_kg, plateStep(impl), x => upd({ plates_kg: x ?? 0 })) : null,
      ex.load_type === "weight" || ex.load_type === "bodyweight" ? stepper("Reps", v.reps, 1, x => upd({ reps: x == null ? null : Math.round(x) }), { int: true }) : null,
      ex.load_type === "time" ? stepper("Seconden", v.seconds, 5, x => upd({ seconds: x == null ? null : Math.round(x) }), { int: true }) : null,
      ex.load_type === "distance" ? stepper("Meters", v.meters, 5, x => upd({ meters: x })) : null),
    toonImpl && impl && impl.id !== g ? h("div", { class: "total" }, totalText(impl, v.plates_kg)) : null,
    h("div", { class: "row", style: "margin:12px 0 4px;gap:8px" },
      h("span", { class: "sub", style: "width:38px" }, "RPE"),
      h("div", { class: "chips fill grow" }, [3, 4, 5, 6, 7, 8, 9, 10].map(n =>
        h("button", { class: "chip" + (v.rpe === n ? " on" : ""), onclick: () => upd({ rpe: v.rpe === n ? null : n }) }, n)))));

  // ---- gelogde sets
  const pend = pendingFor(wo.id, ex.exercise_id);
  const rows = ex.sets.map(s => h("button", {
    class: "setrow" + (s.is_warmup ? " warm" : ""), onclick: () => openSheet(editSetSheet(wo, ex, s)),
  },
    h("span", { class: "r" }, s.is_warmup ? `🔥 ${s.round ?? ""}` : `Ronde ${s.round ?? ""}`),
    h("span", { class: "v" }, s.side !== "both" ? `${KANT[s.side]}: ` : "", s.label),
    h("span", { class: "rp" }, s.rpe != null ? `RPE ${nl(s.rpe)}` : ""),
    h("span", { class: "faint" }, "✎")));
  pend.forEach(q => rows.push(h("div", { class: "setrow pending" + (q.body.is_warmup ? " warm" : "") },
    h("span", { class: "r" }, h("span", { class: "spin" })),
    h("span", { class: "v" }, q.body.side !== "both" ? `${KANT[q.body.side]}: ` : "", fmtVals(ex, q.body)),
    h("span", { class: "rp" }, q.body.rpe != null ? `RPE ${q.body.rpe}` : ""))));

  const afronden = ex.closed
    ? h("button", { class: "btn ghost block", onclick: () => act(async () => putWo(await api("POST", `/api/workouts/${wo.id}/exercises/${ex.exercise_id}/reopen`))) }, "↩ Heropenen (was afgerond met een open kant)")
    : ex.rounds_incomplete ? h("button", { class: "btn ghost block", onclick: () => act(async () => putWo(await api("POST", `/api/workouts/${wo.id}/exercises/${ex.exercise_id}/close`)), "Oefening afgerond") }, "⏹ Afronden met onvolledige ronde (bijv. bij pijn)") : null;

  const content = h("div", {},
    info, invoer,
    rows.length ? h("div", { class: "section-title" }, "Gelogd") : null,
    rows.length ? h("div", { class: "card setlist", style: "padding:0 2px" }, rows) : null,
    afronden,
    h("div", { class: "row", style: "margin-top:14px" },
      h("button", { class: "btn grow", disabled: !prev, onclick: () => prev && go(`#/s/${wo.id}/${prev.exercise_id}`) }, "‹ Vorige"),
      h("button", { class: "btn grow", onclick: () => go(sessHash(wo)) }, "Overzicht"),
      h("button", { class: "btn grow", disabled: !next, onclick: () => next && go(`#/s/${wo.id}/${next.exercise_id}`) }, "Volgende ›")));

  const canLog = ex.load_type === "time" ? v.seconds > 0 : ex.load_type === "distance" ? v.meters > 0 : v.reps > 0;
  const logBtn = h("button", {
    class: "btn primary block xl", disabled: !canLog,
    onclick: () => logSet(wo, ex, d, v, side),
  }, d.kind === "warmup" ? "🔥  Opwarmset klaar" : `✓  ${ex.per_side ? KANT[side] + " klaar" : "Set klaar"}`, h("span", { style: "font-weight:500;opacity:.8;font-size:15px" }, ` · ${fmtVals(ex, v)}`));
  const barNode = h("div", {}, open ? timersNode(wo) : null,
    ex.done && d.kind === "work" && volgendeOpen
      ? h("div", { class: "row" },
        h("button", { class: "btn xl", style: "flex:0 0 auto", onclick: () => logSet(wo, ex, d, v, side), "aria-label": "Extra set" }, "+1"),
        h("button", { class: "btn ok xl grow", onclick: () => go(`#/s/${wo.id}/${volgendeOpen.exercise_id}`) }, `Volgende: ${volgendeOpen.name} ›`))
      : ex.done && d.kind === "work" && open
        ? h("div", { class: "row" },
          h("button", { class: "btn xl", style: "flex:0 0 auto", onclick: () => logSet(wo, ex, d, v, side) }, "+1"),
          h("button", { class: "btn ok xl grow", onclick: () => { go(sessHash(wo)); openSheet(finishSheet(wo)); } }, "Alles gedaan — afronden"))
        : logBtn);
  return { title: ex.name, extra, content, barNode };
}

function totalText(impl, plates) {
  const p = plates || 0;
  const tot = impl.unit_count * (impl.unit_weight_kg + p);
  const parts = [h("b", {}, kg(tot)), " totaal"];
  if (impl.unit_count > 1) parts.push(` · ${impl.unit_count} × (${nl(impl.unit_weight_kg)} + ${nl(p)})`);
  else if (impl.unit_weight_kg >= 5 && p > 0) parts.push(` · stang ${nl(impl.unit_weight_kg)} + ${nl(p / 2)} per kant`);
  else parts.push(` · ${nl(impl.unit_weight_kg)} + ${nl(p)}`);
  return parts;
}

function logSet(wo, ex, d, v, side) {
  const body = {
    client_id: uid(), exercise_id: ex.exercise_id,
    reps: ex.load_type === "weight" || ex.load_type === "bodyweight" ? v.reps : null,
    seconds: ex.load_type === "time" ? v.seconds : null,
    meters: ex.load_type === "distance" ? v.meters : null,
    side, rpe: v.rpe, is_warmup: d.kind === "warmup",
    implement_id: v.implement_id || geenImpl(), plates_kg: v.plates_kg || 0,
  };
  S.queue.push({ wid: wo.id, body, at: serverNow() }); saveQueue();
  d.sideAuto = true;
  if (navigator.vibrate) navigator.vibrate(25);
  if (S.sound && audio == null) { try { audio = new (window.AudioContext || window.webkitAudioContext)(); } catch { } }
  restSignalFor = null;
  render(); flush();
  toast(`${d.kind === "warmup" ? "Opwarmset" : side !== "both" ? KANT[side] : "Set"} gelogd`, { label: "Ongedaan maken", fn: () => undoSet(wo.id, body.client_id) });
}
async function undoSet(wid, clientId) {
  const i = S.queue.findIndex(q => q.body.client_id === clientId);
  if (i > 0 || (i === 0 && !flushing)) { S.queue.splice(i, 1); saveQueue(); render(); return; }
  // Al (of bijna) verstuurd: wacht tot het setnummer bekend is en verwijder dan.
  for (let n = 0; n < 40 && !lastCreated[clientId]; n++) await new Promise(r => setTimeout(r, 150));
  const id = lastCreated[clientId];
  if (!id) { toast("Kon de set niet terugdraaien — tik hem aan om te verwijderen"); return; }
  putWo(await act(() => api("DELETE", `/api/sets/${id}`), "Set verwijderd"));
}

function implSheet(v, after) {
  return {
    render: () => h("div", {},
      h("h3", {}, "Stang of dumbbell"),
      S.implements.filter(i => i.is_active).map(i => h("button", {
        class: "list-row", onclick: () => { v.implement_id = i.id; if (i.name.startsWith("Geen")) v.plates_kg = 0; closeSheet(); after && after(); },
      }, h("span", { class: "grow" }, h("div", { style: "font-weight:600" }, i.name),
        h("div", { class: "faint" }, i.unit_count > 1 ? `${i.unit_count} × ${kg(i.unit_weight_kg)} = ${kg(i.empty_kg)} leeg` : `${kg(i.empty_kg)} leeg`)),
        v.implement_id === i.id ? h("span", { style: "color:var(--accent);font-size:20px" }, "✓") : null))),
  };
}

function editSetSheet(wo, ex, s) {
  const v = { reps: s.reps, seconds: s.seconds, meters: s.meters, rpe: s.rpe, side: s.side, is_warmup: s.is_warmup, implement_id: s.implement_id, plates_kg: s.plates_kg ?? 0 };
  let confirmDel = false;
  const save = async () => {
    const body = {};
    for (const k of ["reps", "seconds", "meters", "side", "is_warmup"]) if (v[k] !== s[k]) body[k] = v[k];
    if (v.rpe !== s.rpe) { if (v.rpe == null) body.clear_rpe = true; else body.rpe = v.rpe; }
    if (v.implement_id && (v.implement_id !== s.implement_id || v.plates_kg !== (s.plates_kg ?? 0))) { body.implement_id = v.implement_id; body.plates_kg = v.plates_kg || 0; }
    if (Object.keys(body).length) putWo(await act(() => api("PATCH", `/api/sets/${s.id}`, body), "Set aangepast"));
    closeSheet();
  };
  return {
    render: () => {
      const impl = implById(v.implement_id);
      const g = geenImpl();
      return h("div", {},
        h("h3", {}, `${ex.name} — ${s.is_warmup ? "opwarmset" : "ronde " + (s.round ?? "")}`),
        h("div", { class: "seg", style: "margin-bottom:10px" },
          h("button", { class: !v.is_warmup ? "on" : "", onclick: () => { v.is_warmup = false; renderSheet(); } }, "Werkset"),
          h("button", { class: v.is_warmup ? "on" : "", onclick: () => { v.is_warmup = true; renderSheet(); } }, "🔥 Opwarmset")),
        ex.per_side ? h("div", { class: "seg accent", style: "margin-bottom:10px" },
          ["left", "right"].map(sd => h("button", { class: v.side === sd ? "on" : "", onclick: () => { v.side = sd; renderSheet(); } }, KANT[sd]))) : null,
        h("button", { class: "implement", onclick: () => { const terug = S.sheet; openSheet(implSheet(v, () => openSheet(terug))); } },
          h("span", {}, impl ? h("b", {}, impl.name) : "Geen implement"), h("span", {}, "wijzig ▾")),
        h("div", { class: "steppers", style: "margin-top:10px" },
          impl && impl.id !== g ? stepper("Schijven", v.plates_kg, plateStep(impl), x => { v.plates_kg = x ?? 0; renderSheet(); }) : null,
          ex.load_type === "weight" || ex.load_type === "bodyweight" ? stepper("Reps", v.reps, 1, x => { v.reps = x == null ? null : Math.round(x); renderSheet(); }, { int: true }) : null,
          ex.load_type === "time" ? stepper("Seconden", v.seconds, 5, x => { v.seconds = x == null ? null : Math.round(x); renderSheet(); }, { int: true }) : null,
          ex.load_type === "distance" ? stepper("Meters", v.meters, 5, x => { v.meters = x; renderSheet(); }) : null),
        impl && impl.id !== g ? h("div", { class: "total" }, totalText(impl, v.plates_kg)) : null,
        h("div", { class: "row", style: "margin:12px 0;gap:8px" }, h("span", { class: "sub", style: "width:38px" }, "RPE"),
          h("div", { class: "chips fill grow" }, [3, 4, 5, 6, 7, 8, 9, 10].map(n =>
            h("button", { class: "chip" + (v.rpe === n ? " on" : ""), onclick: () => { v.rpe = v.rpe === n ? null : n; renderSheet(); } }, n)))),
        h("button", { class: "btn primary block", onclick: save }, "Opslaan"),
        h("button", {
          class: "btn ghost block danger", onclick: async () => {
            if (!confirmDel) { confirmDel = true; renderSheet(); return; }
            putWo(await act(() => api("DELETE", `/api/sets/${s.id}`), "Set verwijderd")); closeSheet();
          },
        }, confirmDel ? "Tik nogmaals om te verwijderen" : "Set verwijderen"));
    },
  };
}

// ==================================================================== core ==
let coreDate = null;
function viewCore() {
  const c = S.core;
  if (!c) return h("div", { class: "empty" }, h("span", { class: "spin" }));
  const dag = c.date;
  const isToday = dag === todayISO();
  const shift = async n => {
    const d = new Date(dag + "T12:00:00"); d.setDate(d.getDate() + n);
    const iso = `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`;
    if (iso > todayISO() || iso < c.min_date) return;
    S.core = await act(() => api("GET", `/api/core?d=${iso}`)); coreDate = iso;
  };
  const gedaan = c.exercises.filter(e => e.done).length;
  const maxW = Math.max(c.goal, ...c.weeks.map(w => w.real_days + w.partial_days), 1);
  const toggleEx = async e => {
    e.done = !e.done; render();
    try { S.core = await api("POST", `/api/core/${e.id}`, { date: dag, done: e.done }); }
    catch (err) { e.done = !e.done; toast(err.message); }
    render();
  };
  const cats = [...new Set(c.exercises.map(e => e.category))];
  return h("div", {},
    h("div", { class: "card" },
      h("div", { class: "row between" },
        h("button", { class: "btn sm", disabled: dag <= c.min_date, onclick: () => shift(-1) }, "‹"),
        h("div", { style: "text-align:center" }, h("div", { style: "font-weight:650" }, isToday ? "Vandaag" : dagNL(dag)),
          h("div", { class: "faint" }, `${gedaan} van ${c.exercises.length} · ${gedaan >= c.threshold ? "echte dag ✅" : gedaan ? `deeldag (echte dag vanaf ${c.threshold})` : "nog niets"}`)),
        h("button", { class: "btn sm", disabled: isToday, onclick: () => shift(1) }, "›")),
      h("div", { class: "weekbars" }, c.weeks.map(w => h("div", {},
        w.partial_days ? h("i", { class: "part", style: `height:${(w.partial_days / maxW) * 40}px` }) : null,
        h("i", { class: w.real_days >= c.goal ? "goal" : "", style: `height:${Math.max(3, (w.real_days / maxW) * 40)}px` }),
        h("span", {}, w.week.slice(-2))))),
      h("div", { class: "faint", style: "margin-top:4px;text-align:center" }, `Deze week ${c.this_week_real} van ${c.goal} echte dagen`)),
    c.exercises.some(e => e.quick) ? h("button", {
      class: "btn block", onclick: async () => { S.core = await act(() => api("POST", "/api/core-quick", { date: dag }), "Korte dag gelogd"); },
    }, "⚡ Korte dag — vink de korte-dag-oefeningen in één keer af") : null,
    cats.map(cat => [h("div", { class: "section-title" }, cat),
      c.exercises.filter(e => e.category === cat).map(e => h("button", { class: "check" + (e.done ? " on" : ""), onclick: () => toggleEx(e) },
        h("span", { class: "box" }, "✓"),
        h("span", { class: "grow" }, h("div", { class: "nm", style: "font-weight:600" }, e.name),
          h("div", { class: "faint" }, e.dosage, !e.done && (e.days_since == null || e.days_since >= 10) ? `  ·  ${e.days_since == null ? "nog nooit gedaan" : e.days_since + " dagen niet gedaan"}` : "")),
        e.search_term ? h("a", { class: "yt", href: `https://www.youtube.com/results?search_query=${encodeURIComponent(e.search_term)}`, target: "_blank", rel: "noopener", "aria-label": `Uitleg ${e.name}`, onclick: ev => ev.stopPropagation() }, "▶") : null))]),
    coreHistorie(c));
}
function coreHistorie(c) {
  const dagen = c.grid.days;
  const tabel = h("table", { class: "grid14" },
    h("thead", {}, h("tr", {}, h("th", {}, ""), dagen.map(d => h("th", { class: d === todayISO() ? "today" : "" }, new Date(d + "T12:00").getDate())))),
    h("tbody", {}, c.grid.rows.map(r => h("tr", { class: r.active ? "" : "off" },
      h("td", { class: "nm" }, r.name), r.done.map(x => h("td", {}, h("i", { class: x ? "on" : "" })))))));
  const start = new Date(c.calendar.start + "T12:00");
  const weken = Math.ceil(c.calendar.levels.length / 7);
  const kal = h("div", { class: "cal", style: `grid-template-columns:repeat(${weken},1fr)` },
    c.calendar.levels.map((lv, i) => h("i", { class: ["", "part", "real"][lv], style: `grid-row:${(i % 7) + 1};grid-column:${Math.floor(i / 7) + 1}`, title: new Date(start.getTime() + i * 864e5).toLocaleDateString("nl-NL") })));
  return h("div", {},
    h("div", { class: "section-title" }, "Laatste 14 dagen"),
    h("div", { class: "card", style: "padding:10px 8px;overflow-x:auto" }, tabel),
    h("div", { class: "section-title" }, "Kalender (half jaar)"),
    h("div", { class: "card" }, kal,
      h("div", { class: "faint", style: "margin-top:8px" }, h("i", { class: "lg part" }), " deeldag   ", h("i", { class: "lg real" }), ` echte dag (vanaf ${c.threshold} oefeningen)`)));
}

// ================================================================ historie ==
async function loadHistory() { try { S.history = await api("GET", "/api/history?limit=60"); } catch (e) { toast(e.message); } render(); }
const openHist = new Set();
function viewHistory() {
  if (!S.history) return h("div", { class: "empty" }, h("span", { class: "spin" }));
  if (!S.history.items.length) return h("div", { class: "empty" }, "Nog geen afgeronde sessies.");
  return h("div", {}, S.history.items.map(w => {
    const isOpen = openHist.has(w.id);
    return h("div", { class: "card", style: "padding:0" },
      h("button", { class: "list-row", style: "padding:12px 14px;border:0", onclick: () => { isOpen ? openHist.delete(w.id) : openHist.add(w.id); render(); } },
        h("div", { class: "grow" },
          h("div", { style: "font-weight:650" }, `${dagNL(w.started_at)} · ${w.code}`, w.is_deload ? h("span", { class: "pill accent", style: "margin-left:8px" }, "deload") : null),
          h("div", { class: "sub" }, [w.duration_min != null ? `${w.duration_min} min` : null, `${w.rounds} sets`, w.volume_kg ? `${nl(w.volume_kg, 0)} kg` : null,
            w.session_rpe != null ? `RPE ${nl(w.session_rpe)}` : null, w.legs_feel != null ? `benen ${w.legs_feel}/5` : null].filter(Boolean).join(" · "))),
        h("span", { class: "faint", style: "font-size:20px" }, isOpen ? "▾" : "›")),
      isOpen ? h("div", { style: "padding:0 14px 12px" },
        w.notes ? h("p", { class: "cue" }, "📝 ", w.notes) : null,
        w.exercises.map(e => h("div", { style: "margin:6px 0" }, h("b", {}, e.name), h("div", { class: "sub" }, e.sets.join(" · ")))),
        h("button", { class: "btn sm", style: "margin-top:6px", onclick: async () => { putWo(await act(() => api("GET", `/api/workouts/${w.id}`))); go(`#/s/${w.id}`); } }, "✎ Bewerken")) : null);
  }));
}

// =============================================================== voortgang ==
async function loadProgress() { try { S.progress = await api("GET", "/api/progress"); } catch (e) { toast(e.message); } render(); }
async function loadProgressDetail(id) { try { S.progressDetail[id] = await api("GET", `/api/progress/${id}`); } catch (e) { toast(e.message); } render(); }
function fmtMetric(m, v) {
  if (v == null) return "–";
  if (m === "total_seconds") return clock(v);
  if (m === "total_meters") return `${nl(v, 0)} m`;
  if (m === "total_reps") return `${nl(v, 0)}`;
  if (m === "volume_kg") return `${nl(v, 0)} kg`;
  return `${nl(v, 1)} kg`;
}
function spark(points) {
  const p = points.filter(x => x != null);
  if (p.length < 2) return h("span", { class: "spark" });
  const min = Math.min(...p), max = Math.max(...p), span = max - min || 1;
  const pts = p.map((y, i) => `${(i / (p.length - 1)) * 80 + 2},${26 - ((y - min) / span) * 22}`).join(" ");
  const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  svg.setAttribute("viewBox", "0 0 84 28"); svg.setAttribute("class", "spark");
  svg.innerHTML = `<polyline points="${pts}"/>`;
  return svg;
}
function viewProgress() {
  if (!S.progress) return h("div", { class: "empty" }, h("span", { class: "spin" }));
  if (!S.progress.items.length) return h("div", { class: "empty" }, "Nog geen gelogde sets.");
  return h("div", {}, h("p", { class: "faint" }, "Per oefening de hoofdmaat: geschat 1RM waar dat aanstaat, anders de zwaarste set op het doelaantal reps, het aantal reps, of tijd/afstand."),
    S.progress.items.map(e => h("a", { href: `#/progress/${e.id}`, class: "card row", style: "text-decoration:none;color:inherit;display:flex;padding:12px 14px" },
      h("div", { class: "grow" }, h("div", { style: "font-weight:600" }, e.name, e.active ? "" : h("span", { class: "faint" }, " (inactief)")),
        h("div", { class: "sub" }, `${fmtMetric(e.metric, e.last)} · PR ${fmtMetric(e.metric, e.pr)}`),
        h("div", { class: "faint" }, `${e.metric_label} · ${e.n}× · laatst ${datumKort(e.last_date)}`)),
      spark(e.points))));
}
function lineChart(rows, key) {
  const pts = rows.filter(r => r.values[key] != null);
  if (pts.length < 2) return h("p", { class: "faint" }, "Nog te weinig punten voor een grafiek.");
  const W = 340, H = 180, L = 36, R = 10, T = 12, B = 24;
  const xs = pts.map(r => toDate(r.date).getTime()), ys = pts.map(r => r.values[key]);
  const x0 = Math.min(...xs), x1 = Math.max(...xs), y0 = Math.min(...ys) * 0.95, y1 = Math.max(...ys) * 1.05 || 1;
  const X = t => L + ((t - x0) / ((x1 - x0) || 1)) * (W - L - R), Y = y => T + (1 - (y - y0) / ((y1 - y0) || 1)) * (H - T - B);
  const lijn = pts.filter(r => !r.is_deload).map(r => `${X(toDate(r.date).getTime())},${Y(r.values[key])}`).join(" ");
  let s = "";
  for (const f of [0, 0.5, 1]) { const y = y0 + f * (y1 - y0); s += `<line class="gl" x1="${L}" x2="${W - R}" y1="${Y(y)}" y2="${Y(y)}"/><text class="ax" x="2" y="${Y(y) + 4}">${nl(y, 0)}</text>`; }
  s += `<polyline class="ln" points="${lijn}"/>`;
  for (const r of pts) s += `<circle class="pt${r.is_deload ? " dl" : ""}" cx="${X(toDate(r.date).getTime())}" cy="${Y(r.values[key])}" r="4"/>`;
  s += `<text class="ax" x="${L}" y="${H - 6}">${datumKort(pts[0].date)}</text><text class="ax" x="${W - R}" y="${H - 6}" text-anchor="end">${datumKort(pts[pts.length - 1].date)}</text>`;
  const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  svg.setAttribute("viewBox", `0 0 ${W} ${H}`); svg.setAttribute("class", "chart"); svg.innerHTML = s;
  return svg;
}
function viewProgressDetail(id) {
  const p = S.progressDetail[id];
  if (!p) return { title: "Voortgang", content: h("div", { class: "empty" }, h("span", { class: "spin" })) };
  const hoofd = p.metrics[0];
  return {
    title: p.name,
    content: h("div", {},
      h("div", { class: "kpis", style: "margin-top:6px" }, p.metrics.map(m => h("div", { class: "kpi" }, h("span", {}, `PR · ${m.label}`),
        h("b", {}, fmtMetric(m.key, p.records[m.key]?.value)), p.records[m.key] ? h("span", {}, datumKort(p.records[m.key].date)) : null))),
      hoofd ? h("div", { class: "card" }, h("div", { class: "sub", style: "margin-bottom:6px" }, hoofd.label, " ", h("span", { class: "faint" }, "· open = deload")), lineChart(p.sessions, hoofd.key)) : null,
      h("div", { class: "section-title" }, "Sessies"),
      p.sessions.slice().reverse().map(s => h("div", { class: "card", style: "padding:10px 14px" },
        h("div", { class: "row between" }, h("b", {}, dagNL(s.date), s.is_deload ? " · deload" : ""), h("span", { class: "sub" }, fmtMetric(hoofd.key, s.values[hoofd.key]))),
        h("div", { class: "sub" }, s.sets.join(" · "))))),
  };
}

// ================================================================== beheer ==
async function loadAdmin() { try { S.admin = await api("GET", "/api/admin"); S.implements = S.admin.implements; } catch (e) { toast(e.message); } render(); }
async function adm(method, path, body, msg = "Opgeslagen") {
  S.admin = await act(() => api(method, path, body), msg); S.implements = S.admin.implements;
  S.progress = null; refreshToday();
}
const openTpl = new Set();
const LT = { weight: "Gewicht", bodyweight: "Lichaamsgewicht", time: "Tijd", distance: "Afstand" };
function viewAdmin() {
  const a = S.admin;
  if (!a) return h("div", { class: "empty" }, h("span", { class: "spin" }));
  const fasen = { 1: "Opbouw", 2: "Kracht", 3: "Piek" };
  const inp = (val, onchange, attrs = {}) => h("input", { class: "input", value: val ?? "", onchange: e => onchange(e.target.value), ...attrs });
  return h("div", {},
    h("div", { class: "section-title" }, "Krachtfase"),
    h("div", { class: "card" }, h("div", { class: "seg accent" }, [1, 2, 3].map(f =>
      h("button", { class: a.phase === f ? "on" : "", onclick: () => adm("PUT", "/api/admin/phase", { phase: f }, `Fase ${f} actief`) }, `${f} · ${fasen[f]}`))),
      h("div", { class: "faint", style: "margin-top:6px" }, "Bepaalt de doelsets/reps van nieuwe sessies. Een lopende sessie houdt zijn eigen doelen.")),

    h("div", { class: "section-title" }, "Sjablonen"),
    a.templates.map((t, ti) => {
      const isOpen = openTpl.has(t.id);
      return h("div", { class: "card" + (t.is_active ? "" : " off"), style: "padding:0" },
        h("button", { class: "list-row", style: "padding:12px 14px;border:0", onclick: () => { isOpen ? openTpl.delete(t.id) : openTpl.add(t.id); render(); } },
          h("div", { class: "grow" }, h("b", {}, `${t.code} · ${t.name}`), h("div", { class: "faint" }, `${t.items.filter(i => i.is_active).length} oefeningen${t.is_active ? "" : " · inactief"}`)),
          h("span", { class: "faint", style: "font-size:20px" }, isOpen ? "▾" : "›")),
        isOpen ? h("div", { style: "padding:0 14px 14px" },
          h("div", { class: "row" }, h("label", { class: "field", style: "width:80px" }, h("span", {}, "Code"), inp(t.code, x => adm("PATCH", `/api/admin/templates/${t.id}`, { code: x }))),
            h("label", { class: "field grow" }, h("span", {}, "Naam"), inp(t.name, x => adm("PATCH", `/api/admin/templates/${t.id}`, { name: x })))),
          toggle("Actief in de rotatie", t.is_active, x => adm("PATCH", `/api/admin/templates/${t.id}`, { is_active: x })),
          h("div", { class: "row", style: "gap:6px;margin:6px 0 10px" },
            h("button", { class: "btn sm", disabled: ti === 0, onclick: () => { const ids = a.templates.map(x => x.id); [ids[ti - 1], ids[ti]] = [ids[ti], ids[ti - 1]]; adm("PUT", "/api/admin/templates-order", { ids }); } }, "↑ eerder"),
            h("button", { class: "btn sm", disabled: ti === a.templates.length - 1, onclick: () => { const ids = a.templates.map(x => x.id); [ids[ti + 1], ids[ti]] = [ids[ti], ids[ti + 1]]; adm("PUT", "/api/admin/templates-order", { ids }); } }, "↓ later")),
          t.items.map((it, ii) => h("div", { class: (it.is_active ? "" : "off"), style: "border-top:1px solid var(--line);padding:10px 0" },
            h("div", { class: "row between" }, h("b", {}, it.exercise_name),
              h("div", { class: "row", style: "gap:4px" },
                h("button", { class: "btn sm", disabled: ii === 0, "aria-label": "Omhoog", onclick: () => { const ids = t.items.map(x => x.id); [ids[ii - 1], ids[ii]] = [ids[ii], ids[ii - 1]]; adm("PUT", `/api/admin/templates/${t.id}/order`, { ids }); } }, "↑"),
                h("button", { class: "btn sm", disabled: ii === t.items.length - 1, "aria-label": "Omlaag", onclick: () => { const ids = t.items.map(x => x.id); [ids[ii + 1], ids[ii]] = [ids[ii], ids[ii + 1]]; adm("PUT", `/api/admin/templates/${t.id}/order`, { ids }); } }, "↓"),
                h("button", { class: "btn sm", onclick: () => adm("PATCH", `/api/admin/items/${it.id}`, { is_active: !it.is_active }) }, it.is_active ? "Uit" : "Aan"))),
            [1, 2, 3].map(p => h("div", { class: "mini" + (p === a.phase ? " cur" : ""), style: "margin-top:6px" },
              h("span", { class: "faint" }, `F${p}`),
              inp(it[`target_sets_p${p}`], x => adm("PATCH", `/api/admin/items/${it.id}`, { [`target_sets_p${p}`]: parseNum(x) }), { inputmode: "numeric", "aria-label": `Sets fase ${p}` }),
              h("span", { class: "faint", style: "text-align:center" }, "×"),
              inp(it[`target_reps_p${p}`], x => adm("PATCH", `/api/admin/items/${it.id}`, { [`target_reps_p${p}`]: x }), { "aria-label": `Reps fase ${p}`, placeholder: "8 / max / 30s / 40m" }))))),
          h("label", { class: "field" }, h("span", {}, "Oefening toevoegen"),
            h("select", { class: "input", onchange: e => { const id = Number(e.target.value); if (id) adm("POST", `/api/admin/templates/${t.id}/items`, { exercise_id: id, target_sets_p1: 3, target_reps_p1: "10", target_sets_p2: 3, target_reps_p2: "8", target_sets_p3: 3, target_reps_p3: "6" }, "Toegevoegd"); } },
              h("option", { value: "" }, "Kies…"), a.exercises.filter(e => e.is_active).map(e => h("option", { value: e.id }, e.name))))) : null);
    }),
    h("button", { class: "btn block", onclick: () => openSheet(newTemplateSheet()) }, "+ Nieuw sjabloon"),

    h("div", { class: "section-title" }, "Oefeningen"),
    h("div", { class: "card", style: "padding:2px 14px" }, a.exercises.map(e => h("button", { class: "list-row" + (e.is_active ? "" : " off"), onclick: () => openSheet(exerciseSheet(e)) },
      h("div", { class: "grow" }, h("div", { style: "font-weight:600" }, e.name),
        h("div", { class: "faint" }, [LT[e.load_type], e.per_side ? "per kant" : null, e.track_1rm ? "1RM" : null, e.is_active ? null : "inactief"].filter(Boolean).join(" · "))),
      h("span", { class: "faint" }, "✎")))),
    h("button", { class: "btn block", onclick: () => openSheet(exerciseSheet(null)) }, "+ Nieuwe oefening"),

    h("div", { class: "section-title" }, "Stangen & dumbbells"),
    h("div", { class: "card", style: "padding:2px 14px" }, a.implements.map(i => h("button", { class: "list-row" + (i.is_active ? "" : " off"), onclick: () => openSheet(implementSheet(i)) },
      h("div", { class: "grow" }, h("div", { style: "font-weight:600" }, i.name), h("div", { class: "faint" }, i.unit_count > 1 ? `${i.unit_count} × ${kg(i.unit_weight_kg)}` : kg(i.unit_weight_kg))),
      h("span", { class: "faint" }, "✎")))),
    h("button", { class: "btn block", onclick: () => openSheet(implementSheet(null)) }, "+ Nieuwe stang/dumbbell"),

    h("div", { class: "section-title" }, "Core-weekteller"),
    h("div", { class: "card" },
      h("div", { class: "row" },
        h("label", { class: "field grow" }, h("span", {}, "Echte dag vanaf (oefeningen)"),
          inp(a.core_settings.threshold, x => adm("PUT", "/api/admin/core-settings", { threshold: Math.round(parseNum(x) || 1), goal: a.core_settings.goal }), { inputmode: "numeric" })),
        h("label", { class: "field grow" }, h("span", {}, "Weekdoel (echte dagen)"),
          inp(a.core_settings.goal, x => adm("PUT", "/api/admin/core-settings", { threshold: a.core_settings.threshold, goal: Math.round(parseNum(x) || 1) }), { inputmode: "numeric" }))),
      h("div", { class: "faint" }, "Minder oefeningen op een dag is een deeldag: zichtbaar, maar telt niet mee voor het weekdoel.")),

    h("div", { class: "section-title" }, "Core-oefeningen"),
    h("div", { class: "card", style: "padding:2px 14px" }, a.core.map((e, i) => {
      const actief = a.core.filter(x => x.is_active);
      const ai = actief.indexOf(e);
      const schuif = d => { const ids = actief.map(x => x.id); [ids[ai + d], ids[ai]] = [ids[ai], ids[ai + d]]; adm("PUT", "/api/admin/core-order", { ids }); };
      return h("div", { class: "list-row" + (e.is_active ? "" : " off") },
        h("button", { class: "grow", style: "background:none;border:0;padding:0;text-align:left", onclick: () => openSheet(coreSheet(e)) },
          h("div", { style: "font-weight:600" }, e.name),
          h("div", { class: "faint" }, [e.category, e.dosage, e.quick ? "korte dag" : null, e.is_active ? null : "inactief"].filter(Boolean).join(" · "))),
        e.is_active ? h("button", { class: "btn sm", disabled: ai === 0, "aria-label": "Omhoog", onclick: () => schuif(-1) }, "↑") : null,
        e.is_active ? h("button", { class: "btn sm", disabled: ai === actief.length - 1, "aria-label": "Omlaag", onclick: () => schuif(1) }, "↓") : null);
    })),
    h("button", { class: "btn block", onclick: () => openSheet(coreSheet(null)) }, "+ Nieuwe core-oefening"),

    h("div", { class: "section-title" }, "Export voor de coach"),
    exportCard(),

    h("div", { class: "section-title" }, "App"),
    h("div", { class: "card" },
      h("button", { class: "list-row", onclick: () => openSheet(restSheet()) }, h("span", { class: "grow" }, "Rusttimer"), h("span", { class: "sub" }, S.restTarget ? clock(S.restTarget) : "uit")),
      h("div", { class: "faint", style: "margin-top:8px" },
        "wakeLock" in navigator ? "Het scherm blijft aan zolang er een sessie loopt." : "Deze browser ondersteunt 'scherm aan houden' niet.",
        " Tip: voeg deze pagina toe aan je beginscherm voor een app zonder adresbalk.")));
}
function exportCard() {
  const v = { van: "", tot: "" };
  const link = h("a", { class: "btn primary block", href: "/api/export.zip", download: "" }, "⬇ Exporteer alles (ZIP)");
  const upd = () => { const q = new URLSearchParams(); if (v.van) q.set("van", v.van); if (v.tot) q.set("tot", v.tot); link.href = "/api/export.zip" + (q.toString() ? "?" + q : ""); };
  return h("div", { class: "card" },
    h("p", { class: "sub", style: "margin-top:0" }, "Kracht (sets en sessies), core en metingen in één ZIP. Leeg = de hele historie."),
    h("div", { class: "row" },
      h("label", { class: "field grow" }, h("span", {}, "Van"), h("input", { class: "input", type: "date", onchange: e => { v.van = e.target.value; upd(); } })),
      h("label", { class: "field grow" }, h("span", {}, "Tot en met"), h("input", { class: "input", type: "date", onchange: e => { v.tot = e.target.value; upd(); } }))),
    link);
}
function newTemplateSheet() {
  const v = { code: "", name: "" };
  return {
    render: () => h("div", {}, h("h3", {}, "Nieuw sjabloon"),
      h("label", { class: "field" }, h("span", {}, "Code (bijv. C)"), h("input", { class: "input", oninput: e => { v.code = e.target.value; } })),
      h("label", { class: "field" }, h("span", {}, "Naam"), h("input", { class: "input", oninput: e => { v.name = e.target.value; } })),
      h("button", { class: "btn primary block", onclick: async () => { await adm("POST", "/api/admin/templates", v, "Sjabloon toegevoegd"); closeSheet(); } }, "Toevoegen")),
  };
}
function exerciseSheet(e) {
  const nieuw = !e;
  const v = e ? { ...e } : { name: "", load_type: "weight", per_side: false, track_1rm: false, cue: "", search_term: "", default_implement_id: null, is_active: true };
  return {
    render: () => h("div", {}, h("h3", {}, nieuw ? "Nieuwe oefening" : "Oefening bewerken"),
      h("label", { class: "field" }, h("span", {}, "Naam"), h("input", { class: "input", value: v.name, oninput: x => { v.name = x.target.value; } })),
      h("label", { class: "field" }, h("span", {}, "Type"), h("select", { class: "input", onchange: x => { v.load_type = x.target.value; } },
        S.admin.load_types.map(t => { const o = h("option", { value: t }, LT[t]); o.selected = v.load_type === t; return o; }))),
      h("label", { class: "field" }, h("span", {}, "Standaard stang/dumbbell"), h("select", { class: "input", onchange: x => { v.default_implement_id = Number(x.target.value) || null; } },
        S.admin.implements.filter(i => i.is_active).map(i => { const o = h("option", { value: i.id }, i.name); o.selected = v.default_implement_id === i.id; return o; }))),
      toggle("Per kant (links/rechts)", v.per_side, x => { v.per_side = x; renderSheet(); }),
      toggle("Geschat 1RM volgen", v.track_1rm, x => { v.track_1rm = x; renderSheet(); }, "Alleen zinvol als extern gewicht de belasting domineert"),
      h("label", { class: "field" }, h("span", {}, "Aandachtspunt"), h("textarea", { class: "input", value: v.cue, oninput: x => { v.cue = x.target.value; } })),
      h("label", { class: "field" }, h("span", {}, "Zoekterm (YouTube-uitleg)"), h("input", { class: "input", value: v.search_term, oninput: x => { v.search_term = x.target.value; } })),
      nieuw ? null : toggle("Actief", v.is_active, x => { v.is_active = x; renderSheet(); }),
      h("button", {
        class: "btn primary block", style: "margin-top:8px", onclick: async () => {
          const body = { name: v.name, load_type: v.load_type, per_side: v.per_side, track_1rm: v.track_1rm, cue: v.cue, search_term: v.search_term, default_implement_id: v.default_implement_id };
          if (nieuw) await adm("POST", "/api/admin/exercises", body, "Oefening toegevoegd");
          else await adm("PATCH", `/api/admin/exercises/${e.id}`, { ...body, is_active: v.is_active });
          closeSheet();
        },
      }, "Opslaan")),
  };
}
function coreSheet(e) {
  const nieuw = !e;
  const v = e ? { ...e } : { name: "", category: S.admin.core_categories[0], dosage: "", search_term: "", quick: false, is_active: true };
  return {
    render: () => h("div", {}, h("h3", {}, nieuw ? "Nieuwe core-oefening" : "Core-oefening bewerken"),
      h("label", { class: "field" }, h("span", {}, "Naam"), h("input", { class: "input", value: v.name, oninput: x => { v.name = x.target.value; } })),
      h("div", { class: "seg", style: "margin:10px 0" }, S.admin.core_categories.map(c =>
        h("button", { class: v.category === c ? "on" : "", onclick: () => { v.category = c; renderSheet(); } }, c))),
      h("label", { class: "field" }, h("span", {}, "Dosering"), h("input", { class: "input", value: v.dosage, placeholder: "2x10 per kant", oninput: x => { v.dosage = x.target.value; } })),
      h("label", { class: "field" }, h("span", {}, "Zoekterm (YouTube-uitleg)"), h("input", { class: "input", value: v.search_term, oninput: x => { v.search_term = x.target.value; } })),
      toggle("Hoort bij de korte dag", v.quick, x => { v.quick = x; renderSheet(); }),
      nieuw ? null : toggle("Actief", v.is_active, x => { v.is_active = x; renderSheet(); }),
      h("button", {
        class: "btn primary block", style: "margin-top:8px", onclick: async () => {
          const body = { name: v.name, category: v.category, dosage: v.dosage, search_term: v.search_term, quick: v.quick };
          if (nieuw) await adm("POST", "/api/admin/core", body, "Toegevoegd");
          else await adm("PATCH", `/api/admin/core/${e.id}`, { ...body, is_active: v.is_active });
          S.core = await api("GET", "/api/core"); closeSheet();
        },
      }, "Opslaan")),
  };
}
function implementSheet(i) {
  const nieuw = !i;
  const v = i ? { ...i } : { name: "", unit_weight_kg: null, unit_count: 1, is_active: true };
  return {
    render: () => h("div", {}, h("h3", {}, nieuw ? "Nieuwe stang/dumbbell" : "Bewerken"),
      h("label", { class: "field" }, h("span", {}, "Naam"), h("input", { class: "input", value: v.name, oninput: x => { v.name = x.target.value; } })),
      h("div", { class: "row" },
        h("label", { class: "field grow" }, h("span", {}, "Gewicht per stuk (kg)"), h("input", { class: "input", inputmode: "decimal", value: v.unit_weight_kg == null ? "" : nl(v.unit_weight_kg), oninput: x => { v.unit_weight_kg = parseNum(x.target.value); } })),
        h("label", { class: "field", style: "width:110px" }, h("span", {}, "Aantal stuks"), h("input", { class: "input", inputmode: "numeric", value: v.unit_count, oninput: x => { v.unit_count = Math.max(1, Math.round(parseNum(x.target.value) || 1)); } }))),
      h("p", { class: "faint" }, "Bestaande sets veranderen niet mee: die bewaren hun eigen leeggewicht."),
      nieuw ? null : toggle("Actief", v.is_active, x => { v.is_active = x; renderSheet(); }),
      h("button", {
        class: "btn primary block", onclick: async () => {
          const body = { name: v.name, unit_weight_kg: v.unit_weight_kg, unit_count: v.unit_count };
          if (nieuw) await adm("POST", "/api/admin/implements", body, "Toegevoegd");
          else await adm("PATCH", `/api/admin/implements/${i.id}`, { ...body, is_active: v.is_active });
          closeSheet();
        },
      }, "Opslaan")),
  };
}

// -------------------------------------------------------------------- start --
if ("serviceWorker" in navigator) navigator.serviceWorker.register("/sw.js").catch(() => { });
refreshToday().then(() => { load(); flush(); });
