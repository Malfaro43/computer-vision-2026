"use strict";
// Robot console page. Everything comes from the server: the scripts and cameras (from
// each submodule's robot-console.json), the network layouts (from the robots' own
// network module) and status (from the status probe). This file renders and forwards.

const $ = (sel, root = document) => root.querySelector(sel);
const $$ = (sel, root = document) => [...root.querySelectorAll(sel)];
const el = (tag, props = {}, ...kids) => {
  const node = Object.assign(document.createElement(tag), props);
  for (const kid of kids) if (kid != null) node.append(kid);
  return node;
};

const HOLD_MS = 1500;
const ui = { catalog: null, state: null, selected: null, output: {}, outputTimer: null, tab: "output" };

async function api(method, path, body) {
  const res = await fetch(path, {
    method,
    headers: body ? { "Content-Type": "application/json" } : {},
    body: body ? JSON.stringify(body) : undefined,
  });
  let data = {};
  try { data = await res.json(); } catch (_) { /* empty */ }
  if (!res.ok || data.ok === false) throw new Error(data.error || `HTTP ${res.status}`);
  return data;
}

const and = (words) => words.join(" and ");
const clock = (epoch) => new Date(epoch * 1000).toLocaleTimeString([], { hour: "numeric", minute: "2-digit" });
function elapsed(job) {
  const s = Math.max(0, Math.round((job.ended || Date.now() / 1000) - job.started));
  return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, "0")}`;
}

// ---- hold to start: anything that moves a robot ------------------------------------
function holdToStart(button, onDone, moves = []) {
  let raf = 0;
  let start = 0;
  let hint = 0;
  const label = button.textContent;
  if (moves.length) button.setAttribute("aria-label", `${label} (moves the ${and(moves)})`);
  const reset = () => {
    if (raf && performance.now() - start < HOLD_MS) {      // let go early: say why nothing happened
      button.textContent = "Keep holding";
      clearTimeout(hint);
      hint = setTimeout(() => { button.textContent = label; }, 1200);
    }
    cancelAnimationFrame(raf);
    raf = 0;
    button.style.setProperty("--p", 0);
  };
  const tick = () => {
    const p = Math.min(1, (performance.now() - start) / HOLD_MS);
    button.style.setProperty("--p", p);
    if (p >= 1) { cancelAnimationFrame(raf); raf = 0; button.style.setProperty("--p", 0); onDone(); }
    else { raf = requestAnimationFrame(tick); }
  };
  const begin = (event) => {
    if (button.disabled || raf) return;
    event.preventDefault();
    start = performance.now();
    raf = requestAnimationFrame(tick);
  };
  button.classList.add("hold");
  button.addEventListener("pointerdown", begin);
  for (const type of ["pointerup", "pointerleave", "pointercancel"]) button.addEventListener(type, reset);
  button.addEventListener("keydown", (e) => { if ((e.key === " " || e.key === "Enter") && !e.repeat) begin(e); });
  button.addEventListener("keyup", (e) => { if (e.key === " " || e.key === "Enter") reset(); });
  button.addEventListener("click", (e) => e.preventDefault());       // a tap does nothing
  button.addEventListener("contextmenu", (e) => e.preventDefault()); // long-press on touch
}

// ---- network ---------------------------------------------------------------------------
function renderNetwork(net) {
  $("#net").hidden = !net.available;
  if (!net.available) return;
  const box = $("#layouts");
  const sel = net.selection;
  if (box.children.length !== Object.keys(net.layouts).length) {
    box.replaceChildren();
    for (const [name, layout] of Object.entries(net.layouts)) {
      const b = el("button", { type: "button", textContent: layout.label || name });
      b.setAttribute("role", "radio");
      b.dataset.layout = name;
      b.addEventListener("click", () => setLayout(name));
      box.append(b);
    }
  }
  for (const b of box.children) b.setAttribute("aria-checked", String(b.dataset.layout === sel.layout));
  const layout = net.layouts[sel.layout];
  for (const [id, override, fallback] of [["#net-drone", sel.drone_override, layout.drone],
                                          ["#net-pi", sel.pi_override, layout.pi_url]]) {
    const input = $(id);
    input.placeholder = fallback;
    if (document.activeElement !== input && !input.dataset.dirty) input.value = override;
  }
}

async function setLayout(layout, drone = "", pi = "") {
  try {
    await api("POST", "/api/network", { layout, drone, pi });
    $("#addr-msg").textContent = "";
    $$("#addr-form input").forEach((i) => delete i.dataset.dirty);
  } catch (err) {
    $("#addr-msg").textContent = err.message;
  }
  await refreshState();
}

// ---- connections --------------------------------------------------------------------------
function jobTitle(owner) {
  const job = (ui.state.jobs || []).find((j) => `job:${j.id}` === owner);
  return job ? job.title : "another program";
}

function renderReach(state) {
  const status = state.status || {};
  const robots = (status.report || {}).robots || {};
  for (const robot of ["dog", "drone"]) {
    const facts = robots[robot] || {};
    const owner = state.busy[robot];
    let mode = "unknown", label = "", words = "Not checked", reading = "";
    if (owner && owner !== "status") {
      mode = "busy"; label = "busy"; words = `Busy: ${jobTitle(owner)}`;
    } else if (facts.checked && facts.reachable) {
      mode = "ok"; words = "Connected";
      const ms = robot === "dog" ? facts.stats_ms : (facts.query_ms ?? facts.sdk_ms);
      label = ms != null ? `${ms} ms` : "";
      if (facts.battery != null) reading = `Battery ${facts.battery}%`;
    } else if (facts.checked) {
      mode = "fail"; label = "no answer"; words = "No answer";
    }
    const node = $(`#node-${robot}`);
    node.dataset.state = mode;
    node.title = robot === "dog" ? (state.network.selection || {}).pi_url || "" : (state.network.selection || {}).drone || "";
    $(".state", node).textContent = words;
    $(".reading", node).textContent = reading;
    const wire = $(`#wire-${robot}`);
    wire.dataset.state = mode;
    $(".label", wire).textContent = label;
    if (status.checking && mode !== "busy") wire.dataset.checking = ""; else delete wire.dataset.checking;
  }
  const btn = $("#check-now");
  btn.disabled = !!status.checking || !status.available;
  btn.textContent = status.checking ? "Checking…" : "Check robots";
  $("#checked-at").textContent = status.checked_at && !status.checking ? `Checked ${clock(status.checked_at)}` : "";
  renderFix(status);
}

function renderFix(status) {
  const fails = ((status.report || {}).checks || []).filter((c) => c.ok === false);
  const lines = fails.map((c) => `${{ laptop: "Laptop", dog: "Dog", drone: "Drone", both: "Both" }[c.robot] || c.robot}: ${c.name} (${c.detail || "failed"})`);
  let first = fails.length ? (fails[0].hint || lines[0]) : "";
  if (status.state === "error" || status.state === "unavailable") first = `Status check didn't run: ${status.error}`;
  $("#fix").hidden = !first;
  if (!first) return;
  $("#fix-text").textContent = first.charAt(0).toUpperCase() + first.slice(1);
  $("#fix-list").replaceChildren(...lines.map((t) => el("li", { textContent: t })));
  $("#fix-more").hidden = lines.length === 0;
}

// ---- scripts ---------------------------------------------------------------------------------
function fieldFor(arg) {
  const id = `f-${Math.random().toString(36).slice(2)}`;
  if (arg.type === "bool") {
    return el("label", { className: "field check", htmlFor: id },
      el("input", { type: "checkbox", id, name: arg.name, checked: !!arg.default }), arg.label);
  }
  let input;
  if (arg.type === "choice") {
    input = el("select", { id, name: arg.name });
    for (const c of arg.choices) input.append(el("option", { value: c, textContent: c, selected: c === arg.default }));
  } else {
    input = el("input", { id, name: arg.name, value: arg.default ?? "", required: arg.required,
      inputMode: arg.type === "str" ? "text" : "decimal", spellcheck: false });
  }
  return el("label", { className: "field", htmlFor: id }, el("span", { textContent: arg.label }), input);
}

function formValues(form, script) {
  const values = {};
  for (const arg of script.args) {
    const input = form.elements[arg.name];
    values[arg.name] = arg.type === "bool" ? input.checked : input.value;
  }
  return values;
}

async function startScript(key, values, confirmed) {
  const { job } = await api("POST", "/api/jobs", { script: key, values, confirm_moves: confirmed });
  showTab("output");
  await refreshState();
  selectJob(job.id);
  return job;
}

function renderScripts(catalog) {
  const root = $("#scripts");
  root.replaceChildren();
  const groups = new Map();
  const listed = catalog.scripts.filter((s) => !s.hidden);
  for (const s of listed.filter((s) => !s.more)) {
    if (!groups.has(s.group)) groups.set(s.group, []);
    groups.get(s.group).push(s);
  }
  for (const [name, scripts] of groups) {
    root.append(el("section", { className: "group" }, el("h2", { textContent: name }),
      ...scripts.map(buildScript)));
  }
  const more = listed.filter((s) => s.more);
  if (more.length) {
    root.append(el("details", { className: "more" }, el("summary", { textContent: "More" }),
      ...more.map(buildScript)));
  }
  ui.catalogProblems = [...catalog.problems, ...catalog.repos.filter((r) => r.problem).map((r) => r.problem)].join(" ");
}

function buildScript(s) {
  const node = $("#script-tpl").content.firstElementChild.cloneNode(true);
  const row = $(".script-row", node);
  const form = $(".script-form", node);
  const go = $("button.go", form);
  const error = $(".form-error", form);
  if (s.problem) node.classList.add("unavailable");
  $(".script-title", node).textContent = s.title;
  if (s.moves.length) {
    const dot = $(".moves-dot", node);
    dot.hidden = false;
    dot.title = `Moves the ${and(s.moves)}`;
    dot.setAttribute("role", "img");
    dot.setAttribute("aria-label", dot.title);
  }
  row.title = s.description;                       // on hover only; the form stays bare
  $(".desc", form).textContent = s.problem;        // shown only when it can't run
  $(".desc", form).hidden = !s.problem;
  for (const arg of s.args) $(".fields", form).append(fieldFor(arg));
  go.disabled = !!s.problem;

  const fail = (msg) => { error.textContent = msg; error.hidden = !msg; };
  const run = async (confirmed) => {
    fail("");
    try { await startScript(s.key, formValues(form, s), confirmed); } catch (err) { fail(err.message); }
  };
  if (s.moves.length) {
    go.textContent = "Hold to start";
    holdToStart(go, () => run(true), s.moves);
    form.addEventListener("submit", (e) => e.preventDefault());
  } else {
    form.addEventListener("submit", (e) => { e.preventDefault(); run(false); });
  }

  row.addEventListener("click", () => {
    const opening = form.hidden;
    $$(".script-form").forEach((f) => { f.hidden = true; });
    $$(".script-row").forEach((r) => r.setAttribute("aria-expanded", "false"));
    form.hidden = !opening;
    row.setAttribute("aria-expanded", String(opening));
  });
  return node;
}

// ---- output ------------------------------------------------------------------------------------
const mood = (job) => (job.running ? "running" : job.returncode === 0 ? "ok"
  : job.stop_step > 0 ? "stopped" : "failed");

function renderRuns(jobs) {
  const box = $("#runs");
  box.replaceChildren(...[...jobs].reverse().slice(0, 8).map((job) => {
    const tab = el("button", { type: "button", className: "run-tab" },
      el("span", { className: `dot ${mood(job)}` }), job.title);
    tab.setAttribute("aria-selected", String(job.id === ui.selected));
    tab.addEventListener("click", () => selectJob(job.id));
    return tab;
  }));
  const job = jobs.find((j) => j.id === ui.selected);
  $("#no-run").hidden = !!job;
  $("#run-view").hidden = !job;
  if (job) renderRunHead(job);
  $("#stop-all").hidden = !jobs.some((j) => j.running);
}

function renderRunHead(job) {
  $("#run-title").textContent = job.title;
  $("#run-title").title = job.command;
  const state = $("#run-state");
  state.className = `run-state ${mood(job)}`;
  state.textContent = { running: elapsed(job), ok: "Done", stopped: "Stopped" }[mood(job)]
    || `Failed (code ${job.returncode})`;
  const stop = $("#run-stop");
  stop.hidden = !job.running;
  stop.textContent = ["Stop", "Force stop", "Force quit"][Math.min(job.stop_step, 2)];
  stop.title = job.stop_step === 0 ? "Sends Ctrl+C: the drone lands, the dog stops" : "";
  const link = $("#run-link");
  link.hidden = !(job.link && job.running);
  if (job.link) link.href = job.link;
  $("#reply-form").hidden = !job.running;
}

function selectJob(id) {
  ui.selected = id;
  const term = $("#terminal");
  term.textContent = (ui.output[id] || {}).text || "";
  term.scrollTop = term.scrollHeight;
  if (ui.state) renderRuns(ui.state.jobs);
  pollOutput();
}

async function pollOutput() {
  clearTimeout(ui.outputTimer);
  const id = ui.selected;
  if (!id) return;
  const cache = ui.output[id] || (ui.output[id] = { text: "", offset: 0 });
  let job = null;
  const from = cache.offset;
  try {
    const data = await api("GET", `/api/jobs/${id}?offset=${from}`);
    job = data.job;
    if (cache.offset !== from) data.text = "";   // another poll already added this output
    cache.offset = Math.max(cache.offset, data.offset);
    if (data.text) {
      cache.text += data.text;
      if (id === ui.selected) {
        const term = $("#terminal");
        const follow = term.scrollHeight - term.scrollTop - term.clientHeight < 40;
        term.append(data.text);
        if (follow) term.scrollTop = term.scrollHeight;     // stay put if you scrolled up
      }
    }
    if (id === ui.selected) renderRunHead(job);
  } catch (_) { /* dropped from history */ }
  if (id === ui.selected && job && job.running) ui.outputTimer = setTimeout(pollOutput, 400);
}

// ---- cameras ------------------------------------------------------------------------------------
const cameraTiles = {};

function renderCameras(cameras, layouts) {
  const box = $("#cameras");
  const visible = ui.tab === "cameras";
  for (const cam of cameras) {
    let tile = cameraTiles[cam.robot];
    if (!tile) {
      const img = el("img", { alt: cam.title });
      const off = el("div", { className: "off" });
      const stop = el("button", { type: "button", className: "link-btn", textContent: "Stop" });
      const readings = el("div", { className: "readings", hidden: true });
      tile = { img, off, stop, readings, cam: null, failed: false, retry: 0, more: false, data: null,
        node: el("article", { className: "camera" },
          el("div", { className: "camera-head" }, el("h3", { textContent: cam.title }), stop),
          el("div", { className: "screen" }, img, off), readings) };
      img.addEventListener("load", () => { tile.failed = false; tile.off.hidden = true; img.style.visibility = ""; });
      img.addEventListener("error", () => { tile.failed = true; drawCameraOff(tile, layouts); });
      stop.addEventListener("click", () => tile.cam.running_job && api("POST", `/api/jobs/${tile.cam.running_job}/stop`).then(refreshState));
      cameraTiles[cam.robot] = tile;
      box.append(tile.node);
    }
    const changed = !tile.cam || tile.cam.url !== cam.url || tile.cam.layout_ok !== cam.layout_ok
      || tile.cam.running_job !== cam.running_job;
    tile.cam = cam;
    tile.stop.hidden = !cam.running_job;
    // Only load the picture when there is one: the camera's program is running (or it
    // needs none). Otherwise failed loads kept redrawing the tile, which cancelled a
    // press-and-hold on its start button before it could finish.
    const want = visible && cam.layout_ok && (!!cam.running_job || !cam.start);
    if (!want) {
      if (tile.img.getAttribute("src")) tile.img.removeAttribute("src");   // closes the stream
      clearTimeout(tile.slow);
      tile.failed = false;
      drawCameraOff(tile, layouts);
    } else if (changed || !tile.img.getAttribute("src") || (tile.failed && Date.now() - tile.retry > 5000)) {
      tile.retry = Date.now();
      tile.off.hidden = false;
      tile.img.style.visibility = "hidden";
      tile.off.replaceChildren();
      tile.offKey = "";
      tile.img.src = `${cam.stream}?t=${Date.now()}`;   // relayed by the console
      clearTimeout(tile.slow);
      tile.slow = setTimeout(() => {         // unreachable hosts take long to fail
        if (tile.img.naturalWidth === 0) { tile.failed = true; drawCameraOff(tile, layouts); }
      }, 8000);
    }
    if (want && tile.img.naturalWidth > 0) { tile.off.hidden = true; tile.img.style.visibility = ""; }
  }
}

function drawCameraOff(tile, layouts) {
  const cam = tile.cam;
  tile.off.hidden = false;
  tile.img.style.visibility = "hidden";
  // Rebuild only when what it shows changes: replacing the button mid-press would
  // cancel the hold (the state refreshes every few seconds).
  const key = [cam.layout_ok, cam.layout, cam.running_job, tile.failed, cam.start].join("|");
  if (tile.offKey === key) return;
  tile.offKey = key;
  if (!cam.layout_ok) {
    const label = (layouts[cam.layout] || {}).label || cam.layout;
    const b = el("button", { type: "button", textContent: `Switch to ${label}` });
    b.addEventListener("click", () => setLayout(cam.layout));
    tile.off.replaceChildren(b);
    return;
  }
  const kids = [];
  if (cam.running_job) kids.push(el("p", { textContent: tile.failed ? "No picture" : "Starting…" }));
  if (cam.start && !cam.running_job) {
    const b = el("button", { type: "button", textContent: "Turn on" });
    if (cam.start_moves.length) {                     // e.g. "Hold to start the dog"
      b.classList.add("go");                          // the hold style: fills while held
      b.textContent = `Hold to ${cam.start_title.charAt(0).toLowerCase()}${cam.start_title.slice(1)}`;
      holdToStart(b, () => startScript(cam.start, {}, true).catch((e) => showBanner(e.message)), cam.start_moves);
      kids.push(b);
    } else {
      b.addEventListener("click", () => startScript(cam.start, {}, false).catch((e) => showBanner(e.message)));
      kids.push(b);
    }
  }
  tile.off.replaceChildren(...kids);
}

// ---- readings: live sensor values under each camera. Which ones, labels, units and limits
// all come from the robot's manifest (camera "readings"); nothing robot-specific here. -----
const READINGS_MS = 1000;

function readingsWanted(tile) {
  const cam = tile.cam;
  return ui.tab === "cameras" && cam && cam.readings && cam.layout_ok && (cam.running_job || !cam.start);
}

async function pollReadings() {
  for (const tile of Object.values(cameraTiles)) {
    if (!readingsWanted(tile)) {
      tile.data = null;
      tile.readings.hidden = true;
      continue;
    }
    if (tile.polling) continue;
    tile.polling = true;
    api("GET", tile.cam.readings.api)
      .then((data) => { tile.data = data; tile.dataError = ""; })
      .catch((e) => { tile.dataError = e.message; })
      .finally(() => { tile.polling = false; drawReadings(tile); });
  }
}
setInterval(pollReadings, READINGS_MS);

const at = (data, path) => path.split(".").reduce((o, k) => (o == null ? undefined : o[k]), data);

function reading(value, f) {
  if (typeof value !== "number" || !Number.isFinite(value)) return { text: "–", warn: false };
  const v = value * (f.scale ?? 1);
  const digits = f.digits ?? (Number.isInteger(v) ? 0 : 1);
  const warn = (f.low != null && v < f.low) || (f.high != null && v > f.high);
  return { text: v.toFixed(digits), warn };
}

function readingRow(label, parts, unit) {
  const dd = el("dd");
  parts.forEach(([key, r], i) => {
    if (i) dd.append(" ");
    const span = el("span", { className: r.warn ? "warn" : "" });
    if (key) span.append(el("small", { textContent: `${key} ` }));
    span.append(r.text);
    dd.append(span);
  });
  if (unit) dd.append(el("small", { textContent: ` ${unit}` }));
  return [el("dt", { textContent: label }), dd];
}

function drawReadings(tile) {
  const box = tile.readings;
  if (!readingsWanted(tile)) { box.hidden = true; return; }
  const data = tile.data;
  const fields = tile.cam.readings.fields;
  const hasMore = fields.some((f) => f.more);
  const list = el("dl");
  for (const f of fields) {
    if (f.more && !tile.more) continue;
    const value = data ? at(data, f.path) : undefined;
    if (f.list) {                         // e.g. joints: one row per item
      const [nameKey, valueKey] = f.list;
      for (const item of Array.isArray(value) ? value : []) {
        list.append(...readingRow(String(item[nameKey]), [["", reading(item[valueKey], f)]], f.unit));
      }
    } else if (f.keys) {                  // e.g. x / y / z
      list.append(...readingRow(f.label, f.keys.map((k) => [k, reading(value && value[k], f)]), f.unit));
    } else {
      list.append(...readingRow(f.label, [["", reading(value, f)]], f.unit));
    }
  }
  const kids = [list];
  const problem = tile.dataError || (data && data.ok === false && data.error) || "";
  if (problem) kids.unshift(el("p", { className: "readings-note", textContent: problem }));
  if (hasMore) {
    const toggle = el("button", { type: "button", className: "link-btn", textContent: tile.more ? "Less" : "More" });
    toggle.addEventListener("click", () => { tile.more = !tile.more; drawReadings(tile); });
    kids.push(toggle);
  }
  box.replaceChildren(...kids);
  box.hidden = false;
}

// ---- logs ------------------------------------------------------------------------------------
async function loadLogs() {
  const { logs } = await api("GET", "/api/logs");
  const list = $("#log-list");
  list.replaceChildren(...logs.map((log) => {
    const b = el("button", { type: "button" },
      el("span", { className: `dot ${log.returncode == null ? "running" : log.returncode === 0 ? "ok" : "failed"}` }),
      el("span", { textContent: log.title || log.name }),
      el("span", { className: "when", textContent: new Date(log.modified * 1000).toLocaleString([], { month: "short", day: "numeric", hour: "numeric", minute: "2-digit" }) }));
    b.addEventListener("click", async () => {
      $$("#log-list button").forEach((x) => x.removeAttribute("aria-current"));
      b.setAttribute("aria-current", "true");
      $("#log-view").textContent = (await api("GET", `/api/logs/${encodeURIComponent(log.name)}`)).text;
    });
    return el("li", {}, b);
  }));
  if (!logs.length) $("#log-view").textContent = "No runs yet.";
}

// ---- tabs, banner, polling ------------------------------------------------------------------------
function showTab(name) {
  ui.tab = name;
  for (const b of $$(".tabs button")) b.setAttribute("aria-selected", String(b.dataset.tab === name));
  for (const t of ["output", "cameras", "logs"]) $(`#tab-${t}`).hidden = t !== name;
  if (ui.state) renderCameras(ui.state.cameras, ui.state.network.layouts);
  if (name === "logs") loadLogs().catch((e) => { $("#log-view").textContent = e.message; });
}

function showBanner(text) {
  $("#banner").hidden = !text;
  $("#banner").textContent = text || "";
}

async function refreshState() {
  try {
    ui.state = await api("GET", "/api/state");
  } catch (err) {
    showBanner("Can't reach the console. Restart it with ./robot-console.");
    return;
  }
  const s = ui.state;
  showBanner([s.environment.local_network_warning, ui.catalogProblems].filter(Boolean).join(" "));
  renderNetwork(s.network);
  renderReach(s);
  if (!ui.selected && s.jobs.length) selectJob(s.jobs[s.jobs.length - 1].id);
  else renderRuns(s.jobs);
  renderCameras(s.cameras, s.network.layouts);
}

async function init() {
  $("#addr-toggle").addEventListener("click", (e) => {
    const form = $("#addr-form");
    form.hidden = !form.hidden;
    e.target.setAttribute("aria-expanded", String(!form.hidden));
  });
  $$("#addr-form input").forEach((i) => i.addEventListener("input", () => { i.dataset.dirty = "1"; }));
  $("#addr-form").addEventListener("submit", (e) => {
    e.preventDefault();
    const layout = ui.state.network.selection.layout;
    setLayout(layout, $("#net-drone").value.trim(), $("#net-pi").value.trim());
  });
  $("#fix-more").addEventListener("click", (e) => {
    const list = $("#fix-list");
    list.hidden = !list.hidden;
    e.target.setAttribute("aria-expanded", String(!list.hidden));
    e.target.textContent = list.hidden ? "Details" : "Hide";
  });
  $("#check-now").addEventListener("click", async () => {
    await api("POST", "/api/status/check");
    setTimeout(refreshState, 300);
  });
  $("#stop-all").addEventListener("click", async () => {
    await api("POST", "/api/stop-all");
    refreshState();
    pollOutput();
  });
  $("#run-stop").addEventListener("click", async () => {
    if (!ui.selected) return;
    await api("POST", `/api/jobs/${ui.selected}/stop`);
    pollOutput();
  });
  $("#reply-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const input = $("#reply");
    try {
      await api("POST", `/api/jobs/${ui.selected}/input`, { text: input.value });
      input.value = "";
    } catch (err) {
      input.value = "";
      input.placeholder = err.message;
    }
    pollOutput();
  });
  for (const b of $$(".tabs button")) b.addEventListener("click", () => showTab(b.dataset.tab));

  ui.catalog = await api("GET", "/api/catalog");
  renderScripts(ui.catalog);
  await refreshState();
  setInterval(refreshState, 2000);
}

init();
