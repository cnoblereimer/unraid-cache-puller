"use strict";

// ---- helpers -------------------------------------------------------------

// Build DOM nodes. Strings become text nodes, so file names can never inject HTML.
function el(tag, attrs, ...children) {
  const node = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v === null || v === undefined || v === false) continue;
    if (k === "class") node.className = v;
    else if (k.startsWith("on")) node.addEventListener(k.slice(2), v);
    else if (k === "style" && typeof v === "object") Object.assign(node.style, v);
    else if (v === true) node.setAttribute(k, "");
    else node.setAttribute(k, v);
  }
  for (const c of children.flat(Infinity)) {
    if (c === null || c === undefined || c === false) continue;
    node.append(c instanceof Node ? c : document.createTextNode(String(c)));
  }
  return node;
}
const $ = (sel) => document.querySelector(sel);

function bytes(n) {
  if (!n) return "0 B";
  const units = ["B", "KiB", "MiB", "GiB", "TiB", "PiB"];
  let i = 0;
  while (Math.abs(n) >= 1024 && i < units.length - 1) { n /= 1024; i++; }
  return `${n.toFixed(i === 0 ? 0 : n < 10 ? 2 : 1)} ${units[i]}`;
}

function ago(ts) {
  if (!ts) return "never";
  const s = Math.round(Date.now() / 1000 - ts);
  if (s < 0) return "in " + span(-s);
  if (s < 45) return "just now";
  return span(s) + " ago";
}
function until(ts) {
  const s = Math.round(ts - Date.now() / 1000);
  return s <= 0 ? "any moment" : "in " + span(s);
}
function span(s) {
  if (s < 90) return `${s} s`;
  if (s < 5400) return `${Math.round(s / 60)} min`;
  if (s < 129600) return `${Math.round(s / 3600)} h`;
  return `${Math.round(s / 86400)} days`;
}
const when = (ts) => ts ? new Date(ts * 1000).toLocaleString() : "";

async function api(path, body) {
  const opts = body === undefined ? {} : {
    method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
  };
  const res = await fetch(path, opts);
  let data = null;
  try { data = await res.json(); } catch (_) { /* not JSON */ }
  if (!res.ok) throw new Error((data && data.error) || `${res.status} ${res.statusText}`);
  return data;
}

function toast(msg, bad) {
  const t = el("div", { class: "toast" + (bad ? " bad" : "") }, msg);
  $("#toasts").append(t);
  setTimeout(() => t.remove(), bad ? 8000 : 4500);
}

const STATE_LABELS = {
  pool: ["On cache", "ok"],
  candidate: ["Will move", "info"],
  cold: ["On array", ""],
  blocked: ["Won't move", "warn"],
  missing: ["Gone", ""],
  unmanaged: ["Not managed", ""],
};

// ---- state -----------------------------------------------------------------

const FILE_FILTER_DEFAULTS = { q: "", hot: false, share: "", status: "", where: "", since: "" };
const FILE_DEFAULTS = { ...FILE_FILTER_DEFAULTS, sort: "score", dir: "desc", offset: 0, limit: 100 };
const FILTERS_KEY = "cachepuller.files";

// Remember filters and sort in this browser (never required: storage can fail).
function loadFileFilters() {
  let saved = {};
  try { saved = JSON.parse(localStorage.getItem(FILTERS_KEY) || "{}") || {}; } catch (_) { /* ignore */ }
  const f = { ...FILE_DEFAULTS };
  for (const k of Object.keys(FILE_DEFAULTS)) {
    if (k !== "offset" && k !== "limit" && typeof saved[k] === typeof FILE_DEFAULTS[k]) f[k] = saved[k];
  }
  return f;
}
function saveFileFilters() {
  const { offset, limit, ...keep } = state.files;
  try { localStorage.setItem(FILTERS_KEY, JSON.stringify(keep)); } catch (_) { /* ignore */ }
}
function filtersActive() {
  return Object.keys(FILE_FILTER_DEFAULTS).some((k) => state.files[k] !== FILE_FILTER_DEFAULTS[k]);
}
function setFiles(changes) {
  Object.assign(state.files, changes, { offset: 0 });
  saveFileFilters();
  syncFilterControls();
  loadFiles().catch(showError);
}
function syncFilterControls() {
  const f = state.files;
  if (document.activeElement !== $("#file-search")) $("#file-search").value = f.q;
  $("#hot-only").checked = f.hot;
  $("#f-status").value = f.status;
  $("#f-since").value = f.since;
  const sortValue = `${f.sort}:${f.dir}`;
  const sortSel = $("#f-sort");
  if (![...sortSel.options].some((o) => o.value === sortValue)) {
    sortSel.append(el("option", { value: sortValue }, `Sort: ${f.sort} (${f.dir})`));
  }
  sortSel.value = sortValue;
  const o = state.fileOptions || { shares: [], pools: [], disks: [] };
  setOptions($("#f-share"), [["", "All shares"], ...o.shares.map((s) => [s, s])], f.share);
  setOptions($("#f-where"), [["", "Anywhere"], ["array", "Array (any disk)"],
    ...o.pools.map((p) => [p, `Pool: ${p}`]), ...o.disks.map((d) => [d, d])], f.where);
  $("#f-clear").hidden = !filtersActive();
}
// Fill a <select> with fixed + dynamic options, keeping the current choice.
function setOptions(select, options, value) {
  const have = new Set(options.map((o) => o[0]));
  if (value && !have.has(value)) options.push([value, value]);
  const cur = [...select.options].map((o) => o.value + "\u0000" + o.textContent).join("|");
  const next = options.map((o) => o[0] + "\u0000" + o[1]).join("|");
  if (cur !== next) select.replaceChildren(...options.map(([v, label]) => el("option", { value: v }, label)));
  select.value = value;
}

const state = {
  tab: "overview",
  overview: null,
  files: loadFileFilters(),
  settings: null,
  pending: {},
};

// ---- header ----------------------------------------------------------------

function renderHeader(o) {
  const badge = $("#mode-badge");
  const blocked = o.gates.find((g) => !g.ok);
  if (o.dry_run) { badge.className = "badge warn"; badge.textContent = "Dry run"; }
  else if (blocked) { badge.className = "badge bad"; badge.textContent = "Paused"; badge.title = blocked.detail; }
  else { badge.className = "badge ok"; badge.textContent = "Active"; badge.title = ""; }

  const c = o.cycle;
  const parts = [];
  if (c.running) parts.push("Running now…");
  else {
    parts.push(c.last_end ? `Last run ${ago(c.last_end)}` : "No run yet");
    parts.push(`next ${until(c.next_at)}`);
  }
  $("#run-info").textContent = parts.join(" · ");
  $("#run-now").disabled = c.running;
  $("#run-now").textContent = c.running ? "Running…" : "Run now";
}

// ---- overview ----------------------------------------------------------------

function renderOverview(o) {
  const root = $("#tab-overview");
  const nodes = [];

  if (o.dry_run) {
    nodes.push(el("div", { class: "banner" },
      el("div", {},
        el("strong", {}, "Dry run: nothing is being moved yet."),
        "Let it watch your shares for a few days, check the plan on the Files tab, then switch dry run off in Settings."),
      el("div", { class: "row" },
        el("button", { class: "btn", type: "button", onclick: () => showTab("files", { filters: { status: "candidate" } }) }, "Review plan"),
        el("button", { class: "btn primary", type: "button", onclick: () => showTab("settings") }, "Open settings"))));
  }
  const managed = o.shares.filter((s) => s.status === "managed");
  if (!managed.length) {
    nodes.push(el("div", { class: "banner bad" }, el("div", {},
      el("strong", {}, "No shares to manage."),
      "Only shares with a pool as primary storage and the array as secondary storage are managed. Check the share list below and the Shares settings.")));
  }

  // The mover: at the top while it runs, below the status cards otherwise.
  const moverBox = el("div", { id: "mover-card" });
  const moverBusy = !!(o.mover && o.mover.running);
  if (moverBusy) nodes.push(moverBox);

  // Safety + tracking + last run
  const gates = el("ul", { class: "gates" }, o.gates.map((g) => el("li", {},
    el("span", { class: "gate-icon " + (g.ok ? "ok" : "bad") }, g.ok ? "✓" : "✕"),
    el("div", {}, el("div", { class: "gate-label" }, g.label), el("div", { class: "gate-detail" }, g.detail)))));
  const allOk = o.gates.every((g) => g.ok);

  const t = o.tracker;
  const tracking = el("div", { class: "stats" },
    stat(o.counts.hot.toLocaleString(), `frequently used (score ≥ ${o.min_score})`),
    stat(o.counts.tracked.toLocaleString(), "files seen"),
    stat(o.counts.promoted.toLocaleString(), `moved to cache (${bytes(o.counts.promoted_bytes)})`),
    trackingStat(t));
  const trackerWarn = [];
  if (t.active && t.scanning) {
    const dirs = t.scan_progress.reduce((n, p) => n + p.dirs, 0);
    trackerWarn.push(el("p", { class: "hint" },
      `Scanning folders so accesses in them can be counted: ${dirs.toLocaleString()} so far on ${t.scan_progress.length} share folder(s). `,
      t.fanotify_available ? "" : "Give the container the SYS_ADMIN and DAC_READ_SEARCH capabilities to skip this scan entirely."));
  }
  if (t.active && t.mode === "inotify" && !t.scanning && !t.fanotify_available) {
    trackerWarn.push(el("p", { class: "hint" }, "Tip: with the SYS_ADMIN and DAC_READ_SEARCH capabilities, whole disks are watched instantly instead of folder by folder."));
  }
  if (t.limit_reached) trackerWarn.push(el("p", { class: "hint" }, "⚠ The inotify watch limit was reached, so some folders aren't watched. Raise fs.inotify.max_user_watches on the host."));
  if (t.overflows) trackerWarn.push(el("p", { class: "hint" }, `⚠ ${t.overflows} event queue overflow(s): some accesses were missed.`));

  const r = o.cycle.last_report;
  let last;
  if (o.cycle.last_error) last = el("p", {}, el("span", { class: "badge bad" }, "Error"), " ", o.cycle.last_error);
  else if (!r) last = el("p", { class: "hint" }, `The first run starts ${until(o.cycle.next_at)}.`);
  else {
    const verb = o.dry_run ? "Would move" : "Moved";
    last = el("div", {},
      el("div", { class: "stats" },
        stat(r.promoted.length.toLocaleString(), `${verb.toLowerCase()} to cache (${bytes(r.bytes_promoted)})`),
        stat(r.demoted.length.toLocaleString(), `${o.dry_run ? "would move" : "moved"} back to array (${bytes(r.bytes_demoted)})`),
        stat(r.failed.length.toLocaleString(), "failed"),
        stat(r.ignore_list_entries.toLocaleString(), "in mover ignore list")),
      r.skipped_reason ? el("p", { class: "hint" }, "Stopped early: ", r.skipped_reason) : null,
      el("p", { class: "hint" }, `Finished ${ago(o.cycle.last_end)} (${when(o.cycle.last_end)}).`));
  }

  nodes.push(el("div", { class: "grid" },
    el("div", { class: "card" },
      el("h2", {}, allOk ? "Safe to move files" : "Moving is paused"), gates),
    el("div", { class: "card" }, el("h2", {}, "Usage tracking"), tracking, trackerWarn),
    el("div", { class: "card" }, el("h2", {}, "Last run"), last)));
  if (!moverBusy) nodes.push(moverBox);

  // Pools
  if (o.pools.length) {
    nodes.push(el("div", { class: "card" }, el("h2", {}, "Cache pools"), o.pools.map((p) => renderPool(p, o)),
      el("div", { class: "legend" },
        el("span", {}, el("i", { style: { background: "var(--text)", width: "3px" } }), "maximum usage setting")),
      poolNotes(o)));
  }

  // Shares
  const rows = o.shares.map((s) => el("tr", {},
    el("td", {}, el("strong", {}, s.name)),
    el("td", {}, s.status === "managed" ? el("span", { class: "badge ok" }, "Managed")
      : s.status === "excluded" ? el("span", { class: "badge warn" }, "Excluded in settings")
      : el("span", { class: "badge" }, "Not applicable")),
    el("td", {}, storageText(s)),
    el("td", { class: "num" }, s.status === "managed" ? s.hot_files.toLocaleString() : "")));
  nodes.push(el("div", { class: "card" }, el("h2", {}, "Shares"),
    el("p", { class: "hint" }, "Shares that use a pool as primary storage and the array as secondary storage can be managed."),
    el("div", { class: "table-wrap", style: { boxShadow: "none" } }, el("table", { class: "data" },
      el("thead", {}, el("tr", {}, el("th", {}, "Share"), el("th", {}, "Status"), el("th", {}, "Storage"), el("th", { class: "num" }, "Frequently used"))),
      el("tbody", {}, rows.length ? rows : el("tr", {}, el("td", { colspan: 4, class: "empty" }, "No share configs found.")))))));

  const build = o.build || {};
  const buildText = build.commit
    ? `build ${build.commit}${build.date ? ", " + new Date(build.date).toLocaleDateString() : ""}`
    : "local build";
  nodes.push(el("p", { class: "hint", title: "The build changes with every update, even when the version number doesn't." },
    `Cache Puller ${o.version} (${buildText}) · array disks: ${o.disks.join(", ") || "none mounted"}`));
  root.replaceChildren(...nodes);
  renderMover(o.mover, o);
}

// ---- mover -------------------------------------------------------------------

function duration(s) {
  s = Math.max(0, Math.round(s));
  if (s < 60) return `${s} s`;
  if (s < 3600) return `${Math.round(s / 60)} min`;
  const h = Math.floor(s / 3600), m = Math.round((s % 3600) / 60);
  if (h >= 48) return `${Math.round(s / 86400)} days`;
  return m === 60 ? `${h + 1} h` : m ? `${h} h ${m} min` : `${h} h`;
}
// "today at 3:40 AM", "tomorrow at 3:40 AM", "Sunday at 4:30 AM", "12 Dec at 1:00 AM"
function clock(ts) {
  const d = new Date(ts * 1000);
  const time = d.toLocaleTimeString([], { hour: "numeric", minute: "2-digit" });
  const days = Math.round((new Date(d).setHours(0, 0, 0, 0) - new Date().setHours(0, 0, 0, 0)) / 86400000);
  if (days === 0) return `today at ${time}`;
  if (days === 1) return `tomorrow at ${time}`;
  if (days === -1) return `yesterday at ${time}`;
  if (days > 1 && days < 7) return `${d.toLocaleDateString([], { weekday: "long" })} at ${time}`;
  return `${d.toLocaleDateString([], { day: "numeric", month: "short" })} at ${time}`;
}
const speed = (n) => n > 0 ? `${bytes(n)}/s` : "–";
const PLACE_KINDS = { pool: "cache pool", disk: "array disk", array: "disk picked by Unraid" };
const moverName = (m, kind) => kind === "tuning"
  ? `Mover Tuning${m.tuning && m.tuning.version ? " " + m.tuning.version : ""}` : "Unraid mover";

function renderMover(m, o) {
  const box = $("#mover-card");
  if (!box) return;
  if (!m || !m.enabled) { box.replaceChildren(); return; }
  box.replaceChildren(m.running && m.run ? moverRunning(m, o) : moverIdle(m, o));
}

function progressBar(pct, cls, label) {
  const known = pct !== null && pct !== undefined;
  return el("div", { class: "progress " + (cls || "") + (known ? "" : " unknown"), role: "progressbar",
    "aria-label": label, "aria-valuemin": 0, "aria-valuemax": 100, "aria-valuenow": known ? Math.round(pct) : null },
    known && pct <= 0 ? null : el("span", { style: { width: (known ? Math.min(100, pct) : 100) + "%" } }));
}

function placeBox(side, place, o) {
  if (!place) {
    return el("div", { class: "place unknown" }, el("div", { class: "place-side" }, side),
      el("div", { class: "place-name" }, "?"), el("div", { class: "place-kind" }, "not known yet"));
  }
  const pool = place.kind === "pool" && (o.pools || []).find((p) => p.name === place.name && p.total);
  return el("div", { class: "place " + place.kind },
    el("div", { class: "place-side" }, side),
    el("div", { class: "place-name" }, place.name),
    el("div", { class: "place-kind" }, PLACE_KINDS[place.kind] || ""),
    pool ? el("div", { class: "place-usage", title: `${bytes(pool.used)} of ${bytes(pool.total)} used` },
      progressBar((pool.used / pool.total) * 100, "thin", `${place.name} usage`),
      el("span", {}, `${Math.round((pool.used / pool.total) * 100)}% full`)) : null);
}

function moverRunning(m, o) {
  const r = m.run;
  const PHASES = {
    moving: ["Moving", "info"], calculating: ["Working out what to move", "warn"],
    paused: ["Paused", "warn"], working: [r.action || "Working", "info"],
  };
  const [phaseLabel, phaseCls] = PHASES[r.phase] || PHASES.working;
  const cur = r.current;

  // When: the headline.
  let headline, sub;
  if (r.phase === "paused") {
    headline = "Paused";
    sub = "The finish time comes back when the mover is resumed.";
  } else if (r.phase === "calculating") {
    headline = "Working out what to move…";
    sub = "The total and the finish time appear once files start moving.";
  } else if (r.eta !== null && r.eta < 20) {
    headline = "Almost done";
    sub = r.action && r.phase !== "moving" ? r.action : "Finishing the last files.";
  } else if (r.eta !== null) {
    headline = `Done ${clock(r.finish_at)}`;
    sub = `in about ${duration(r.eta)} · ${bytes(r.remaining)} left`;
  } else if (r.total === null) {
    headline = "Finish time not known";
    sub = "Unraid's own mover doesn't say how much is left. On Unraid 7.4 or newer, turn on Mover Progress in Mover Settings; Mover Tuning reports it on any version.";
  } else {
    headline = r.phase === "moving" ? "Measuring speed…" : (r.action || "Working…");
    sub = r.remaining ? `${bytes(r.remaining)} left` : "";
  }

  const overall = r.total ? el("div", { class: "mover-overall" },
    el("div", { class: "mover-bar-head" },
      el("span", {}, `${bytes(r.done)} of ${bytes(r.total)} moved`),
      el("strong", {}, `${r.percent.toFixed(r.percent < 10 ? 1 : 0)}%`)),
    progressBar(r.percent, "big", "Mover progress")) : null;

  // Where: source -> destination, with the current speed on the arrow.
  const paused = r.phase !== "moving";
  const period = 700;
  const lane = el("div", { class: "lane" + (paused ? " still" : "") },
    el("div", { class: "lane-speed" }, r.phase === "moving" ? speed(r.rate || r.rate_average) : phaseLabel),
    el("div", { class: "lane-track", "aria-hidden": "true" },
      // Keeps the dashes in step with the clock, so re-drawing doesn't make them jump.
      el("i", { style: { animationDelay: `-${Date.now() % period}ms` } })),
    el("div", { class: "lane-verb" }, cur && cur.verb === "sync" ? "copying" : "moving"));
  const where = cur ? el("div", { class: "mover-where" },
    placeBox("From", cur.from, o), lane, placeBox("To", cur.to, o)) : null;

  // What: the file in hand.
  let what = null;
  if (cur) {
    const fileText = cur.pos !== null && cur.size
      ? `${bytes(cur.pos)} of ${bytes(cur.size)} (${Math.round(cur.percent)}%)`
      : cur.size ? bytes(cur.size) : "";
    what = el("div", { class: "mover-file" },
      el("div", { class: "mover-file-head" },
        el("div", { class: "path" }, el("div", { class: "share" }, cur.share), el("div", { class: "name" }, cur.relpath)),
        el("span", { class: "part-figure" }, fileText)),
      cur.pos !== null && cur.size ? progressBar(cur.percent, "thin", "Progress of this file") : null);
  } else if (r.phase === "working" && r.action) {
    what = el("p", { class: "hint" }, r.action);
  }

  const plan = r.plan;
  const filesText = plan && plan.flows.every((f) => f.done_files !== null)
    ? `${plan.flows.reduce((n, f) => n + f.done_files, 0).toLocaleString()} of ${plan.files.toLocaleString()}`
    : plan ? plan.files.toLocaleString() : r.files_seen.toLocaleString();
  const stats = el("div", { class: "stats mover-stats" },
    stat(speed(r.rate), "speed now"),
    stat(speed(r.rate_average), "average speed"),
    stat(duration(Date.now() / 1000 - r.started), "running for"),
    stat(filesText, plan ? "files done" : "files seen moving"));

  let flows = null;
  if (plan && plan.flows.length) {
    const rows = plan.flows.map((f) => {
      const pct = f.done_bytes === null ? null : f.bytes ? (f.done_bytes / f.bytes) * 100 : (f.done_files >= f.files ? 100 : 0);
      const state = pct === null ? "" : pct >= 100 ? "Done" : f.active ? "Moving now" : pct > 0 ? "Part done" : "Waiting";
      return el("tr", { class: f.active ? "active" : "" },
        el("td", {}, el("strong", {}, f.share)),
        el("td", { class: "nowrap" }, `${f.from.name} → ${f.to.name}`, f.verb === "sync" ? " (copy)" : ""),
        el("td", { class: "num hide-sm" }, f.files.toLocaleString()),
        el("td", { class: "num" }, bytes(f.bytes)),
        el("td", { class: "flow-progress" }, pct === null ? "–" : [progressBar(pct, "thin", `${f.share} progress`),
          el("span", { class: "reason" }, state)]));
    });
    flows = el("div", { class: "mover-plan" },
      el("h3", {}, "What this run moves"),
      el("div", { class: "table-wrap", style: { boxShadow: "none" } }, el("table", { class: "data" },
        el("thead", {}, el("tr", {}, el("th", {}, "Share"), el("th", {}, "From → to"),
          el("th", { class: "num hide-sm" }, "Files"), el("th", { class: "num" }, "Size"), el("th", {}, "Progress"))),
        el("tbody", {}, rows))));
  }

  const recent = r.recent && r.recent.length ? el("p", { class: "hint mover-recent" }, "Just finished: ",
    r.recent.slice(0, 3).map((f, i) => [i ? ", " : "", el("span", { title: f.path }, f.relpath.split("/").pop())])) : null;

  const basis = { status: "Figures reported by the mover itself.",
    plan: "Total taken from Mover Tuning's plan for this run; speed measured here.",
    processes: "Measured by watching the mover's file activity." }[r.source];
  return el("div", { class: "card mover running" },
    el("div", { class: "mover-head" },
      el("h2", {}, "Mover"),
      el("span", { class: "badge " + phaseCls }, phaseLabel),
      el("span", { class: "hint" }, moverName(m, r.kind))),
    el("div", { class: "mover-when" }, el("div", { class: "mover-headline" }, headline), el("div", { class: "hint" }, sub)),
    overall, where, what, stats, flows, recent,
    el("p", { class: "hint mover-basis" }, basis));
}

function moverIdle(m, o) {
  const t = m.tuning || {};
  const kindText = t.installed ? moverName(m, "tuning") : t.installed === false ? "Unraid mover" : "";
  const parts = [];

  // When: the next run.
  const next = (m.schedule || []).find((e) => e.next_at);
  if (t.installed && t.disabled && !next) {
    parts.push(el("div", { class: "mover-when" }, el("div", { class: "mover-headline" }, "No run scheduled"),
      el("div", { class: "hint" }, "The schedule is switched off in Mover Tuning.")));
  } else if (next) {
    parts.push(el("div", { class: "mover-when" },
      el("div", { class: "mover-headline" }, `Next run ${clock(next.next_at)}`),
      el("div", { class: "hint" }, `${until(next.next_at)} · ${next.label}`)));
    const others = m.schedule.filter((e) => e !== next && e.next_at);
    if (others.length) {
      parts.push(el("p", { class: "hint" }, "Also: ",
        others.map((e, i) => [i ? "; " : "", `${e.label} ${clock(e.next_at)}`])));
    }
  } else {
    parts.push(el("div", { class: "mover-when" }, el("div", { class: "mover-headline" }, "No run scheduled"),
      el("div", { class: "hint" }, m.sources && m.sources.host === false
        ? "The server's schedule can't be read from inside the container, so the next run isn't known. A running mover is still shown here."
        : "No mover schedule was found on the server.")));
  }

  // Will that run move anything? Mover Tuning only moves above its threshold.
  if (t.installed && t.moving_threshold !== null && t.moving_threshold !== undefined && t.moving_threshold > 0) {
    const pools = (o.pools || []).filter((p) => p.mounted && p.total);
    if (pools.length) {
      parts.push(el("div", { class: "mover-gauges" }, pools.map((p) => {
        const pct = (p.used / p.total) * 100;
        const over = pct >= t.moving_threshold;
        const free = t.freeing_threshold;
        return el("div", { class: "gauge" },
          el("div", { class: "pool-head" },
            el("span", { class: "pool-name" }, p.name),
            el("span", { class: "badge plain " + (over ? "info" : "") },
              over ? "Above the threshold: the next run moves files" : "Below the threshold: the next run moves nothing")),
          el("div", { class: "bar gauge-bar", role: "img",
            "aria-label": `${p.name} is ${Math.round(pct)}% full; Mover Tuning moves files above ${t.moving_threshold}%` },
            el("div", { class: "segs" }, el("div", { class: "seg " + (over ? "over" : "other"), style: { width: pct + "%" } })),
            el("div", { class: "limit", style: { left: t.moving_threshold + "%" }, title: `Mover Tuning starts moving above ${t.moving_threshold}%` }),
            free !== null && free !== undefined && free < t.moving_threshold
              ? el("div", { class: "limit dashed", style: { left: free + "%" }, title: `and keeps moving until the pool is down to ${free}%` }) : null),
          el("div", { class: "gauge-scale" },
            el("span", {}, `${Math.round(pct)}% full now`),
            el("span", {}, `moves above ${t.moving_threshold}%` + (free !== null && free !== undefined && free < t.moving_threshold ? `, down to ${free}%` : ""))));
      })));
    }
  }

  // Rules that decide what a run moves.
  const chips = [];
  if (t.installed) {
    if (t.test_mode) chips.push(["warn", "Test mode is on: runs only log what they would move"]);
    if (t.age_filter) chips.push(["", t.age_days > 0 ? `Only files older than ${t.age_days} day${t.age_days === 1 ? "" : "s"}` : "Only older files (age set automatically)"]);
    const needsList = o.mover_ignore_file && (o.shares || []).some((s) => s.status === "managed" && s.use_cache === "yes");
    if (t.ignore_list_is_ours === true) chips.push(["ok", "Leaves Cache Puller's frequently used files on the cache"]);
    else if (needsList && t.ignore_list_is_ours === false) chips.push(["warn", "Not using Cache Puller's ignore list: frequently used files get moved back to the array"]);
    else if (needsList && t.ignore_list) chips.push(["", `Ignore list: ${t.ignore_list} (can't confirm it is Cache Puller's)`]);
    if (t.watchdog && t.watchdog_threshold) chips.push(["", `Also starts by itself when a pool passes ${t.watchdog_threshold}%`]);
  }
  if (chips.length) parts.push(el("div", { class: "mover-rules" }, chips.map(([cls, text]) => el("span", { class: "badge plain " + cls }, text))));

  const last = m.last_run;
  if (last) {
    const moved = last.bytes ? `moved ${last.exact ? "" : "about "}${bytes(last.bytes)}` + (last.files ? ` in ${last.files.toLocaleString()} file${last.files === 1 ? "" : "s"}` : "")
      : "moved nothing";
    parts.push(el("p", { class: "hint", title: when(last.ended) },
      `Last run ${clock(last.started)}: ${moved}, took ${duration(last.ended - last.started)}.`));
  } else {
    parts.push(el("p", { class: "hint" }, "No mover run seen since Cache Puller started watching. When one starts, this card shows what is moving, where to, and when it will be done."));
  }
  if (t.installed === null) {
    parts.push(el("p", { class: "hint" }, "Mover Tuning's settings can't be read from inside the container (the container needs pid: host and SYS_PTRACE)."));
  }

  return el("div", { class: "card mover" },
    el("div", { class: "mover-head" },
      el("h2", {}, "Mover"),
      el("span", { class: "badge" }, "Idle"),
      kindText ? el("span", { class: "hint" }, kindText) : null),
    parts);
}

// While the mover runs, its card is refreshed more often than the rest of the page.
let moverPolling = false;
async function pollMover() {
  const o = state.overview;
  if (moverPolling || refreshing || document.hidden || state.tab !== "overview" || !o || !o.mover || !o.mover.enabled) return;
  moverPolling = true;
  try {
    const m = await api("/api/mover");
    const changed = m.running !== o.mover.running;
    o.mover = m;
    if (changed) await refresh();  // the card changes place, and the safety checks change with it
    else renderMover(m, o);
  } catch (_) { /* the regular refresh reports connection problems */ } finally {
    moverPolling = false;
  }
}

function storageText(s) {
  if (s.use_cache === "no") return "Array only";
  if (s.use_cache === "only") return `${s.pool} only`;
  const dir = s.use_cache === "yes" ? `${s.pool} → ${s.secondary}` : `${s.secondary} → ${s.pool}`;
  return `${s.pool} + ${s.secondary} (mover ${dir})`;
}

function trackingStat(t) {
  if (!t.active) return stat("–", "watching");
  if (t.mode === "fanotify") return stat(t.filesystems.toLocaleString(), `disk${t.filesystems === 1 ? "" : "s"} watched (whole disk)`);
  if (t.mode === "mixed") return stat(`${t.filesystems} + ${t.watches.toLocaleString()}`, "whole disks + single folders watched");
  if (t.scanning) return stat(t.watches.toLocaleString(), "folders watched (scanning…)");
  return stat(t.watches.toLocaleString(), "folders watched");
}

function stat(value, label) {
  return el("div", { class: "stat" }, el("div", { class: "value" }, value), el("div", { class: "label" }, label));
}

function renderPool(p, o) {
  if (!p.mounted || !p.total) {
    return el("div", { class: "pool" }, el("div", { class: "pool-head" },
      el("span", { class: "pool-name" }, p.name), el("span", { class: "badge bad" }, p.error || "not mounted")));
  }
  const share = (n) => Math.max(0, Math.min(100, (n / p.total) * 100));
  // Parts of the used space, in bar order. Clamped so they never exceed it.
  const moved = Math.min(p.promoted_bytes, p.used);
  const kept = Math.min(p.kept_bytes || 0, p.used - moved);
  const other = Math.max(0, p.used - moved - kept);
  const keptName = o.dry_run ? "Already here; would be kept from the mover (dry run)"
    : "Already here, kept from the mover by Cache Puller";
  const parts = [
    { cls: "moved", name: "Moved here by Cache Puller", bytes: moved, files: p.promoted_files },
    { cls: "kept", name: keptName, bytes: kept, files: p.kept_files || 0, hide: !o.mover_ignore_file },
    { cls: "other", name: "Other data", bytes: other, files: null },
  ].filter((x) => !x.hide);
  const figure = (x) => `${bytes(x.bytes)} (${share(x.bytes).toFixed(share(x.bytes) < 10 ? 1 : 0)}% of the pool)`
    + (x.files === null ? "" : ` · ${x.files.toLocaleString()} file${x.files === 1 ? "" : "s"}`);
  const label = parts.map((x) => `${x.name}: ${figure(x)}`).join("; ");
  return el("div", { class: "pool" },
    el("div", { class: "pool-head" },
      el("span", { class: "pool-name" }, p.name),
      el("span", { class: "hint", style: { margin: 0 } },
        `${bytes(p.used)} of ${bytes(p.total)} used (${share(p.used).toFixed(0)}%) · ${bytes(p.avail)} free · limit ${p.limit_percent}%`)),
    el("div", { class: "bar", role: "img", "aria-label": `${p.name}: ${label}; ${bytes(p.avail)} free` },
      el("div", { class: "segs" }, parts.filter((x) => x.bytes > 0).map((x) =>
        el("div", { class: "seg " + x.cls, style: { width: share(x.bytes) + "%" }, title: `${x.name}: ${figure(x)}` }))),
      el("div", { class: "limit", style: { left: p.limit_percent + "%" }, title: `maximum usage setting: ${p.limit_percent}%` })),
    el("ul", { class: "parts" }, parts.map((x) => el("li", {},
      el("i", { class: "swatch " + x.cls, "aria-hidden": "true" }),
      el("div", {}, el("span", { class: "part-name" }, x.name), " ",
        el("span", { class: "part-figure" }, figure(x)))))));
}

function poolNotes(o) {
  const notes = [];
  if (o.mover_ignore_file && o.ignore_stats_at) {
    notes.push(`"Kept from the mover" is measured at the end of each run (last: ${ago(o.ignore_stats_at)}), with the minimum score in use then.`);
  }
  for (const p of o.pools || []) {
    if (!p.released_files) continue;
    notes.push(`${p.name} is over its ${p.limit_percent}% limit, so ${p.released_files.toLocaleString()} frequently used file(s) (${bytes(p.released_bytes)}), the least used of them, ${o.dry_run ? "would be" : "were"} left off the mover ignore list. The mover moves them to the array on its next run to make room.`);
  }
  const l = o.ledger || {};
  if (l.running) notes.push("Checking the record of moved files against the cache…");
  if (l.missing) notes.push(`${l.missing.toLocaleString()} moved file(s) can't be found right now. They stay on record for a few hours in case a disk is only temporarily unavailable, and aren't counted above.`);
  const last = l.last;
  if (last && last.finished && !last.skipped_reason) {
    const n = last.from_history + last.from_markers;
    if (n) notes.push(`Last check (${ago(last.finished)}) put ${n.toLocaleString()} file(s) (${bytes(last.bytes)}) back on record: see the Activity tab.`);
  }
  return notes.map((t) => el("p", { class: "hint" }, t));
}

// ---- files -------------------------------------------------------------------

let filesRequest = 0;
async function loadFiles() {
  const f = state.files;
  const qs = new URLSearchParams({
    q: f.q, hot: f.hot ? "1" : "0", share: f.share, status: f.status, where: f.where, since: f.since,
    sort: f.sort, dir: f.dir, limit: f.limit, offset: f.offset,
  });
  const mine = ++filesRequest;
  // Status/location filters and size sorting look every file up on disk; say so if it's slow.
  const slow = setTimeout(() => {
    if (mine === filesRequest) $("#files-hint").textContent = "Checking where each file is… (the first time can take a few seconds with many files)";
  }, 400);
  try {
    const data = await api(`/api/files?${qs}`);
    if (mine === filesRequest) renderFiles(data);  // ignore answers to outdated requests
  } finally {
    clearTimeout(slow);
  }
}

const FILE_COLUMNS = [
  // [label, sort key or null, css class, default direction]
  ["File", "path", "", "asc"],
  ["Score", "score", "num", "desc"],
  ["Accesses", "hits", "num hide-sm", "desc"],
  ["Last used", "last_access", "hide-sm", "desc"],
  ["Where", null, "hide-sm"],
  ["Size", "size", "num hide-sm", "desc"],
  ["Status", null, ""],
  ["", null, ""],
];

function fileHeader() {
  const f = state.files;
  return el("thead", {}, el("tr", {}, FILE_COLUMNS.map(([label, key, cls, defDir]) => {
    if (!key) return el("th", { class: cls }, label);
    const active = f.sort === key;
    const arrow = active ? (f.dir === "asc" ? "▲" : "▼") : "↕";
    return el("th", {
      class: `${cls} sortable`, tabindex: 0, role: "button",
      "aria-sort": active ? (f.dir === "asc" ? "ascending" : "descending") : null,
      title: `Sort by ${label.toLowerCase()}`,
      onclick: () => sortBy(key, defDir),
      onkeydown: (e) => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); sortBy(key, defDir); } },
    }, label, " ", el("span", { class: "arrow", "aria-hidden": "true" }, arrow));
  })));
}

function sortBy(key, defDir) {
  const f = state.files;
  const dir = f.sort === key ? (f.dir === "asc" ? "desc" : "asc") : defDir;
  setFiles({ sort: key, dir });
}

function renderCleanupBar(c) {
  const bar = $("#cleanup-bar");
  if (!c) { bar.replaceChildren(); return; }
  const parts = [];
  if (c.running) parts.push(el("strong", {}, "Checking for deleted files…"));
  else if (!c.interval) parts.push("Deleted files are only removed from this list when you click the button, or right after they're deleted.");
  else parts.push(`Deleted files are removed from this list within a minute of being deleted, and by a full check every ${span(c.interval)}.`);
  const last = c.last;
  if (last && !c.running) {
    parts.push(" ");
    if (last.skipped_reason) parts.push(el("strong", {}, `Last check ${ago(last.finished)} was skipped: ${last.skipped_reason}.`));
    else parts.push(el("strong", {}, `Last check ${ago(last.finished)}: ${last.removed.toLocaleString()} removed.`));
    if (last.skipped_shares && last.skipped_shares.length) parts.push(` Skipped: ${last.skipped_shares.join("; ")}.`);
  }
  if (c.removed_on_delete) parts.push(` ${c.removed_on_delete.toLocaleString()} removed right after deletion since the container started.`);
  if (c.next_at && !c.running) parts.push(` Next check ${until(c.next_at)}.`);
  bar.replaceChildren(el("span", {}, parts),
    el("button", { class: "btn small", type: "button", disabled: c.running, onclick: cleanupNow }, "Clean up now"));
}

async function cleanupNow(e) {
  e.target.disabled = true;
  try {
    const res = await api("/api/cleanup", {});
    toast(res.message);
  } catch (err) { showError(err); }
  // The check runs in the background; poll until it's done.
  const poll = async () => {
    await refresh();
    const c = state.overview && state.overview.cleanup;
    if (c && c.running) setTimeout(poll, 1500);
    else if (c && c.last) {
      toast(c.last.skipped_reason ? `Check skipped: ${c.last.skipped_reason}`
        : `Removed ${c.last.removed.toLocaleString()} deleted file(s) from the list.`, !!c.last.skipped_reason);
    }
  };
  setTimeout(poll, 800);
}

async function forget(r, btn) {
  btn.disabled = true;
  try {
    const res = await api("/api/forget", { share: r.share, relpath: r.relpath });
    toast(res.message, !res.ok);
  } catch (e) { showError(e); }
  refresh();
}

function renderFiles(data) {
  $("#files-hint").textContent =
    `Score ≈ number of separate recent accesses (older ones count less). Files scoring ${data.min_score} or more are moved to the cache.`;
  if (data.checked && data.elapsed >= 1) {
    $("#files-hint").textContent += ` Checked where ${data.total === 1 ? "the file is" : "files are"} in ${data.elapsed.toFixed(1)} s; results are reused for a few minutes.`;
  }
  renderCleanupBar(state.overview && state.overview.cleanup);
  state.fileOptions = data.options;
  syncFilterControls();
  const table = $("#files-table");
  const head = fileHeader();
  const rows = data.rows.map((r) => {
    const [label, cls] = STATE_LABELS[r.state] || [r.state, ""];
    const pct = Math.min(100, (r.score / (data.min_score * 2)) * 100);
    const actions = [];
    if (r.state === "cold" || r.state === "candidate") {
      actions.push(el("button", { class: "btn small", type: "button", title: "Move this file to the cache now (all safety checks still apply)",
        onclick: (e) => promote(r, e.target) }, "Move to cache"));
    }
    if (r.state === "missing") {
      actions.push(el("button", { class: "btn small", type: "button", title: "This file no longer exists: remove it from the list",
        onclick: (e) => forget(r, e.target) }, "Remove from list"));
    }
    if (r.state !== "unmanaged" && r.state !== "missing" && r.reason !== "matches an exclude pattern") {
      actions.push(el("button", { class: "btn small link", type: "button", title: "Add this file to the exclude patterns",
        onclick: (e) => exclude(r, e.target) }, "Never move"));
    }
    return el("tr", {},
      el("td", { class: "path" }, el("div", { class: "share" }, r.share), el("div", { class: "name" }, r.relpath)),
      el("td", { class: "num" }, el("div", { class: "score" }, r.score.toFixed(1),
        el("div", { class: "mini" }, el("span", { class: r.hot ? "hot" : "", style: { width: pct + "%" } })))),
      el("td", { class: "num hide-sm" }, r.hits.toLocaleString()),
      el("td", { class: "nowrap hide-sm", title: when(r.last_access) }, ago(r.last_access)),
      el("td", { class: "nowrap hide-sm" }, r.location || "–"),
      el("td", { class: "num hide-sm" }, r.size ? bytes(r.size) : "–"),
      el("td", {}, el("span", { class: "badge " + cls }, label), el("div", { class: "reason" }, r.reason)),
      el("td", {}, el("div", { class: "actions" }, actions)));
  });
  const emptyText = data.too_many
    ? el("span", {}, `Filtering by status or location, and sorting by size, check each file on the disks, so they work on up to ${data.too_many.limit.toLocaleString()} files. `,
      `Your other filters match ${data.too_many.candidates.toLocaleString()}: narrow them down first, e.g. pick a share, a "Used in the last…" period, tick "Only frequently used", or search.`)
    : filtersActive()
    ? el("span", {}, "No files match these filters. ",
      el("button", { class: "btn small link", type: "button", onclick: () => setFiles({ ...FILE_FILTER_DEFAULTS }) }, "Clear filters"))
    : "No file accesses recorded yet. Open some files on a managed share and they'll appear here.";
  table.replaceChildren(head, el("tbody", {}, rows.length ? rows
    : el("tr", {}, el("td", { colspan: FILE_COLUMNS.length, class: "empty" }, emptyText))));

  const f = state.files;
  const pager = $("#files-pager");
  const from = data.total ? data.offset + 1 : 0;
  const to = Math.min(data.total, data.offset + data.rows.length);
  pager.replaceChildren(
    el("span", {}, `${from.toLocaleString()}–${to.toLocaleString()} of ${data.total.toLocaleString()}`),
    el("button", { class: "btn small", type: "button", disabled: f.offset === 0,
      onclick: () => { f.offset = Math.max(0, f.offset - f.limit); loadFiles().catch(showError); } }, "Previous"),
    el("button", { class: "btn small", type: "button", disabled: to >= data.total,
      onclick: () => { f.offset += f.limit; loadFiles().catch(showError); } }, "Next"));
}

async function promote(r, btn) {
  btn.disabled = true;
  btn.textContent = "Moving…";
  try {
    const res = await api("/api/promote", { share: r.share, relpath: r.relpath });
    toast(res.message, !res.ok);
  } catch (e) { showError(e); }
  refresh();
}

async function exclude(r, btn) {
  if (!confirm(`Never move "${r.share}/${r.relpath}"?\n\nIt will be added to the exclude patterns in Settings, where you can remove it again.`)) return;
  btn.disabled = true;
  try {
    const res = await api("/api/exclude", { share: r.share, relpath: r.relpath });
    toast(res.message);
    state.settings = null;
  } catch (e) { showError(e); }
  refresh();
}

// ---- activity ----------------------------------------------------------------

const ACTIONS = {
  promote: "Array → cache",
  demote: "Cache → array",
  mover: "Cache → array (by the mover)",
  mover_run: "Mover run",
  gone: "No longer on the cache",
  recovered: "Put back on record",
};

async function loadActivity() {
  const data = await api("/api/activity?limit=200");
  const RESULT = { ok: ["Done", "ok"], skipped: ["Skipped", "warn"], error: ["Failed", "bad"] };
  const rows = data.rows.map((r) => {
    const [label, cls] = RESULT[r.result] || [r.result, ""];
    return el("tr", {},
      el("td", { class: "nowrap", title: when(r.ts) }, ago(r.ts)),
      el("td", { class: "nowrap" }, ACTIONS[r.action] || r.action),
      el("td", { class: "path" }, el("div", { class: "share" }, r.share), el("div", { class: "name" }, r.relpath)),
      el("td", { class: "num" }, bytes(r.size)),
      el("td", {}, el("span", { class: "badge " + cls }, label), r.message ? el("div", { class: "reason" }, r.message) : null));
  });
  $("#activity-table").replaceChildren(
    el("thead", {}, el("tr", {}, el("th", {}, "When"), el("th", {}, "What"), el("th", {}, "File"),
      el("th", { class: "num" }, "Size"), el("th", {}, "Result"))),
    el("tbody", {}, rows.length ? rows : el("tr", {}, el("td", { colspan: 5, class: "empty" },
      state.overview && state.overview.dry_run
        ? "Nothing has been moved yet: dry run is on. Planned moves are listed on the Files tab."
        : "Nothing has been moved yet."))));
}

// ---- settings ------------------------------------------------------------------

async function loadSettings(force) {
  if (!state.settings || force) {
    state.settings = await api("/api/settings");
    state.pending = {};
  }
  renderSettings();
}

function currentValue(f) {
  return Object.prototype.hasOwnProperty.call(state.pending, f.key) ? state.pending[f.key] : f.value;
}

function setPending(f, value) {
  const same = JSON.stringify(value) === JSON.stringify(f.value);
  if (same) delete state.pending[f.key]; else state.pending[f.key] = value;
  updateSavebar();
  const row = document.querySelector(`[data-field="${f.key}"]`);
  if (row) row.classList.toggle("changed", !same);
}

function updateSavebar() {
  const n = Object.keys(state.pending).length;
  $("#savebar").hidden = n === 0;
  $("#savebar-text").textContent = `${n} unsaved change${n === 1 ? "" : "s"}`;
}

function control(f) {
  const v = currentValue(f);
  switch (f.kind) {
    case "bool":
      return el("label", { class: "switch" },
        el("input", { type: "checkbox", checked: !!v, id: f.key, onchange: (e) => setPending(f, e.target.checked) }),
        el("span", {}));
    case "number":
      return el("div", { class: "row" },
        el("input", { type: "number", id: f.key, value: v, step: "any", min: 0,
          oninput: (e) => { if (e.target.value !== "") setPending(f, Number(e.target.value)); } }),
        f.unit ? el("span", { class: "unit" }, f.unit) : null);
    case "size":
      return el("div", { class: "row" },
        el("input", { type: "text", id: f.key, value: v, placeholder: "e.g. 50G",
          oninput: (e) => setPending(f, e.target.value.trim()) }),
        el("span", { class: "unit" }, "K / M / G / T"));
    case "hours":
      return el("input", { type: "text", id: f.key, value: v, placeholder: "any time",
        oninput: (e) => setPending(f, e.target.value.trim()) });
    case "choice":
      return el("select", { id: f.key, onchange: (e) => setPending(f, e.target.value) },
        f.choices.map((c) => el("option", { value: c, selected: c === v }, c)));
    case "list":
      return el("textarea", { id: f.key, spellcheck: "false",
        oninput: (e) => setPending(f, e.target.value.split("\n").map((x) => x.trim()).filter(Boolean)) },
        (v || []).join("\n"));
    case "multichoice":
    case "shares": {
      const options = f.kind === "shares" ? state.settings.available_shares : f.choices;
      const all = [...new Set([...options, ...(v || [])])];
      if (!all.length) return el("span", { class: "hint" }, "No shares with the array as secondary storage found.");
      return el("div", { class: "chips" }, all.map((c) => {
        const on = (v || []).includes(c);
        return el("label", { class: "chip" + (on ? " on" : "") },
          el("input", { type: "checkbox", checked: on, onchange: (e) => {
            const cur = new Set(currentValue(f) || []);
            e.target.checked ? cur.add(c) : cur.delete(c);
            e.target.parentElement.classList.toggle("on", e.target.checked);
            setPending(f, all.filter((x) => cur.has(x)));
          } }), c);
      }));
    }
    default:
      return el("input", { type: "text", id: f.key, value: v, oninput: (e) => setPending(f, e.target.value) });
  }
}

function renderSettings() {
  const s = state.settings;
  const groups = s.groups.map((g) => {
    const fields = s.fields.filter((f) => f.group === g.key);
    return el("div", { class: "card settings-group" }, el("h2", {}, g.label),
      fields.map((f) => el("div", { class: "field" + (f.key in state.pending ? " changed" : ""), "data-field": f.key },
        el("div", {},
          el("label", { class: "name", for: f.key }, f.label,
            f.customized ? el("span", { class: "dot", title: "Changed from the container default" }) : null)),
        el("div", { class: "control" }, control(f), el("div", { class: "help" }, f.help)))));
  });
  const footer = el("div", { class: "settings-footer" },
    el("span", {}, el("span", { class: "dot" }), " = changed here (saved in /config/settings.json, overrides the container's environment variables)"),
    el("button", { class: "btn", type: "button", onclick: resetSettings }, "Reset all to container defaults"));
  $("#settings-form").replaceChildren(...groups, footer);
  updateSavebar();
}

async function saveSettings() {
  const btn = $("#save");
  btn.disabled = true;
  try {
    state.settings = await api("/api/settings", { changes: state.pending });
    state.pending = {};
    renderSettings();
    toast("Settings saved and applied.");
    refresh();
  } catch (e) { showError(e); }
  btn.disabled = false;
}

async function resetSettings() {
  if (!confirm("Reset every setting changed here back to the container's defaults?")) return;
  try {
    state.settings = await api("/api/settings/reset", {});
    state.pending = {};
    renderSettings();
    toast("Settings reset.");
    refresh();
  } catch (e) { showError(e); }
}

// ---- navigation & refresh ----------------------------------------------------------

function showTab(tab, opts) {
  state.tab = tab;
  document.querySelectorAll(".tabs button").forEach((b) => b.classList.toggle("active", b.dataset.tab === tab));
  document.querySelectorAll(".tab").forEach((s) => s.classList.toggle("active", s.id === `tab-${tab}`));
  if (opts && opts.filters) {
    Object.assign(state.files, FILE_FILTER_DEFAULTS, opts.filters, { offset: 0 });
    saveFileFilters();
    syncFilterControls();
  }
  if (location.hash !== `#${tab}`) history.replaceState(null, "", `#${tab}`);
  refresh();
}

function showError(e) { toast(e.message || String(e), true); }

let refreshing = false;
async function refresh() {
  if (refreshing) return;
  refreshing = true;
  try {
    state.overview = await api("/api/overview");
    renderHeader(state.overview);
    if (state.tab === "overview") renderOverview(state.overview);
    else if (state.tab === "files") await loadFiles();
    else if (state.tab === "activity") await loadActivity();
    else if (state.tab === "settings") await loadSettings(false);
  } catch (e) {
    $("#run-info").textContent = "Can't reach the service: " + e.message;
  } finally {
    refreshing = false;
  }
}

function init() {
  document.querySelectorAll(".tabs button").forEach((b) => b.addEventListener("click", () => showTab(b.dataset.tab)));
  $("#run-now").addEventListener("click", async () => {
    try { await api("/api/run", {}); toast("Run started."); } catch (e) { showError(e); }
    setTimeout(refresh, 800);
  });
  let timer;
  $("#file-search").addEventListener("input", (e) => {
    clearTimeout(timer);
    timer = setTimeout(() => setFiles({ q: e.target.value.trim() }), 400);
  });
  $("#hot-only").addEventListener("change", (e) => setFiles({ hot: e.target.checked }));
  $("#f-share").addEventListener("change", (e) => setFiles({ share: e.target.value }));
  $("#f-status").addEventListener("change", (e) => setFiles({ status: e.target.value }));
  $("#f-where").addEventListener("change", (e) => setFiles({ where: e.target.value }));
  $("#f-since").addEventListener("change", (e) => setFiles({ since: e.target.value }));
  $("#f-sort").addEventListener("change", (e) => {
    const [sort, dir] = e.target.value.split(":");
    setFiles({ sort, dir });
  });
  $("#f-clear").addEventListener("click", () => setFiles({ ...FILE_FILTER_DEFAULTS }));
  syncFilterControls();
  $("#save").addEventListener("click", saveSettings);
  $("#discard").addEventListener("click", () => { state.pending = {}; renderSettings(); });
  window.addEventListener("beforeunload", (e) => { if (Object.keys(state.pending).length) e.preventDefault(); });

  const TABS = ["overview", "files", "activity", "settings"];
  window.addEventListener("hashchange", () => {
    const t = location.hash.slice(1);
    if (TABS.includes(t) && t !== state.tab) showTab(t);
  });
  const initial = location.hash.slice(1);
  showTab(TABS.includes(initial) ? initial : "overview");
  // Keep the page live, but never re-render the settings form under the user's cursor.
  setInterval(() => { if (!document.hidden && state.tab !== "settings") refresh(); }, 10000);
  setInterval(pollMover, 2000);
}

init();
