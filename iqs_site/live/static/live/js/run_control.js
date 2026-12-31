"use strict";
/* Run control. The website decides everything; this page shows the last state it
   was given and sends button presses. The messages are in the mega repo's
   docs/spec/interfaces.md. */

const KINDS = { pull: "Pull", maneuverability: "Maneuverability", durability: "Durability" };
// These mirror UPCOMING and the others in events/run_states.py
const UPCOMING = ["SCHEDULED", "CHECKED_IN", "ON_DECK"];
const OVER = ["COMPLETED", "DNC"];
const LABELS = {
  SCHEDULED: "Scheduled", CHECKED_IN: "Checked in", ON_DECK: "On deck", RUNNING: "Not finished",
  COMPLETED: "Finished", DNC: "DNC", SCRATCHED: "Scratched",
};
// When the buttons change, a tap already on its way must not hit the new one.
const SETTLE_MS = 700;
const CONFIRM_MS = 4000;
const ENGINE_FRESH_S = 30;  // engines are reported every 10 seconds while connected
const SLED_FRESH_S = 5;
// The switches for each event, as AUTO_ITEMS in live/run_state.py
const AUTO = {
  pull: { team: "Get the team ready when its engine connects",
          start_stop: "Start and finish with the sled" },
  maneuverability: { team: "Get the team ready when its engine connects" },
  durability: { team: "Get the team ready when its engine connects",
                start_stop: "Start and hold with the engine",
                laps: "Count laps from the pylons here, not with the on-site lap counter",
                finish: "Finish when the clock runs out" },
};

let state = null;   // the state message, as staff see it
let lists = null;   // hooks and runs of the event, and the engines seen
let listsAt = 0;    // when we got them, by this phone's clock
let sled = null;    // the last sled reading on the live feed
let clockOffset = 0;  // server time minus this phone's time, in ms
let busy = false;
let feedOpen = false;
let reachable = true;
let shown = Object.keys(KINDS).includes(location.hash.slice(1)) ? location.hash.slice(1) : null;
const ui = {};
for (const kind of Object.keys(KINDS)) {
  ui[kind] = { openRow: null, armed: null, armedTimer: null, message: "", lockedUntil: 0, seen: null, drawn: null,
               adding: false, addTeam: null, newAfter: null };
}

// ── Small helpers ─────────────────────────────────────────────────────────────

function el(tag, attrs = {}, ...children) {
  const node = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (k.startsWith("on")) node.addEventListener(k.slice(2), v);
    else if (v === true) node.setAttribute(k, "");
    else if (v !== false && v != null) node.setAttribute(k, v);
  }
  node.append(...children.filter(c => c != null));
  return node;
}

const section = kind => (state && state[kind]) || {};
const runs = kind => (lists && lists.runs[kind]) || [];
const findRun = (kind, id) => runs(kind).find(r => r.run_id === id);
const serverNow = () => (Date.now() + clockOffset) / 1000;

function clockText(kind) {
  const s = section(kind);
  if (!s.started_at || (!s.open && !s.ended_at)) return "";
  const t = Math.max(0, Math.floor((s.open ? serverNow() : s.ended_at) - s.started_at));
  const mmss = `${String(Math.floor(t / 60) % 60).padStart(t >= 3600 ? 2 : 1, "0")}:${String(t % 60).padStart(2, "0")}`;
  return t >= 3600 ? `${Math.floor(t / 3600)}:${mmss}` : mmss;
}

/** What the durability clock shows, counting down between updates. */
function timeLeftText(kind) {
  const c = section(kind).clock;
  if (!c) return "";
  const t = Math.ceil(Math.min(c.remaining_s, Math.max(0, c.remaining_s - (c.running ? serverNow() - c.as_of : 0))));
  return `${Math.floor(t / 60)}:${String(t % 60).padStart(2, "0")}`;
}

/** What the pylons did, or will do. */
function lapText(kind) {
  const s = section(kind);
  if (!s.open) return "";
  if (s.clock?.ready) return lists.auto_works === false ? "" : "The clock starts at the first pylon pass.";
  return s.lap_count == null ? "" : `${s.lap_count} ${s.lap_count === 1 ? "lap" : "laps"}`;
}

/** The engine connected at this event now, if any. */
function engineAt(kind) {
  const e = lists?.engines?.[kind];
  return e && e.age_s != null && e.age_s + (Date.now() - listsAt) / 1000 < ENGINE_FRESH_S ? e : null;
}

/** What the sled says it is doing, or "" if it isn't connected. */
function sledText() {
  if (!sled || Math.abs(serverNow() - sled.ts) > SLED_FRESH_S) return "";
  return ["resetting", "pulling", "stopped"].includes(sled.sled_state) ? `Sled: ${sled.sled_state}`
    : "The sled isn't reporting its state, so start and finish by hand";
}

/** The live event that keeps this one from starting, if any. */
function blockedBy(kind) {
  return Object.keys(KINDS).find(other => other !== kind
    && (kind === "pull" || other === "pull") && section(other).open);
}

function statusOf(kind) {
  const s = section(kind);
  if (s.open) {
    return { running: ["running", "Running"], held: ["held", s.engine_hold ? "On hold, engine off" : "On hold"],
             stopped: ["stopped", "Stopped, not finished"] }[s.track];
  }
  if (!s.run_id) return ["", "No run chosen"];
  return ["", OVER.includes(s.state) || s.state === "SCRATCHED" ? LABELS[s.state] : "Ready to start"];
}

// ── What can be pressed ───────────────────────────────────────────────────────

const REOPEN = { action: "reopen", label: "Reopen", confirm: "Tap again: run goes live" };
const DNC = { action: "dnc", label: "DNC", confirm: "Tap again: DNC" };

/** The buttons for the current run: [big ones, small ones, a note]. */
function mainButtons(kind) {
  const s = section(kind);
  const blocker = blockedBy(kind);
  const note = blocker ? `A ${blocker === "pull" ? "pull" : `${blocker} run`} is still live. Finish it first.` : "";
  if (s.open) {
    const finish = { action: "finish", label: "Finish", cls: "finish" };
    const stop = { action: "stop", label: "Stop, don't finish" };
    if (s.track === "running") {
      return [[{ action: "hold", label: "Hold", cls: "hold" }, finish], [stop, DNC], ""];
    }
    return [[{ action: "start", label: "Resume", cls: "go" }, finish],
            s.track === "held" ? [stop, DNC] : [DNC], ""];
  }
  if (s.run_id && !OVER.includes(s.state) && s.state !== "SCRATCHED") {
    return [[{ action: "start", label: "Start", cls: "go", off: !!blocker }], [DNC], note];
  }
  const next = findRun(kind, s.next_run_id) || (kind !== "pull" && !s.run_id
    // Nothing was set for this event yet, so the website hasn't worked out who is next.
    && (runs(kind).find(r => r.state === "ON_DECK") || runs(kind).find(r => UPCOMING.includes(r.state))));
  const big = next ? [{ action: "select_run", run_id: next.run_id, label: `Get ready: ${next.team_name}`, cls: "load" }] : [];
  const reopen = OVER.includes(s.state) ? [{ ...REOPEN, off: !!blocker }] : [];
  if (next) return [big, reopen, reopen.length ? note : ""];
  return [big, reopen, kind === "pull" && !s.hook_id ? "Choose a hook to begin." : "No runs left to do."];
}

/** The durability clock's buttons, while its run is live. */
function clockButtons(kind) {
  const s = section(kind);
  if (!s.clock || !s.open) return [];
  const full = !s.clock.running && s.clock.remaining_s === 1200;  // CLOCK_S in live/run_state.py
  return [s.clock.running
    ? { action: "clock_stop", label: "Stop clock" }
    : { action: "clock_start", label: "Start clock", cls: "go", off: s.track === "stopped" || !s.clock.remaining_s },
  { action: "clock_reset", label: "Reset", confirm: "Tap again: 20:00", off: full }];
}

/** The buttons under one run in the list: [buttons, a note]. */
function rowButtons(kind, run) {
  const s = section(kind);
  if (run.state === "SCRATCHED") return [[], "This run was scratched."];
  const out = [];
  if (OVER.includes(run.state)) {
    const blocker = blockedBy(kind);
    out.push({ ...REOPEN, run_id: run.run_id, off: !!(s.open || blocker) });
    return [out, s.open || blocker ? `Finish the ${s.open ? "current" : blocker} run first.` : ""];
  }
  out.push({ action: "select_run", run_id: run.run_id, label: "Get ready", cls: "load", off: !!s.open });
  if (UPCOMING.includes(run.state) && run.run_id !== s.next_run_id) {
    out.push({ action: "set_next", run_id: run.run_id, label: "Make next" });
  }
  if (UPCOMING.includes(run.state)) {
    out.push(run.checked_in
      ? { action: "undo_check_in", run_id: run.run_id, label: "Undo check-in" }
      : { action: "check_in", run_id: run.run_id, label: "Check in", cls: "go" });
  }
  return [out, s.open ? "Finish the current run before getting another ready." : ""];
}

// ── Drawing ───────────────────────────────────────────────────────────────────

function button(kind, b) {
  const u = ui[kind];
  const key = `${b.action}:${b.run_id ?? ""}:${b.team_id ?? ""}`;
  const armed = u.armed === key;
  return el("button", {
    type: "button", class: `btn ${armed ? "armed" : b.cls || ""}`,
    disabled: b.off || busy || Date.now() < u.lockedUntil,
    onclick: () => {
      if (b.confirm && !armed) {
        disarm(kind);
        u.armed = key;
        u.armedTimer = setTimeout(() => { disarm(kind); draw(); }, CONFIRM_MS);
        lock(kind, 350);  // a double tap isn't a confirmation
        draw();
        return;
      }
      disarm(kind);
      press(kind, { action: b.action, ...(b.run_id ? { run_id: b.run_id } : {}),
                    ...(b.team_id ? { team_id: b.team_id } : {}), ...(b.flag ? { kind: b.flag } : {}) });
    },
  }, armed ? b.confirm : b.label);
}

function disarm(kind) {
  clearTimeout(ui[kind].armedTimer);
  ui[kind].armed = null;
}

function lock(kind, ms) {
  ui[kind].lockedUntil = Date.now() + ms;
  setTimeout(draw, ms + 10);
}

function hookPicker(kind) {
  const s = section(kind);
  return el("label", { class: "hook" }, "Hook",
    el("select", {
      disabled: busy || !!s.open,
      onchange: e => { if (e.target.value) press(kind, { action: "set_hook", hook_id: Number(e.target.value) }); },
    },
    s.hook_id ? null : el("option", { value: "" }, "Choose a hook"),
    ...lists.hooks.map(h => el("option", { value: h.hook_id, selected: h.hook_id === s.hook_id }, h.name))));
}

function listItem(kind, run) {
  const u = ui[kind];
  const s = section(kind);
  const isNext = run.run_id === s.next_run_id;
  const expanded = u.openRow === run.run_id;
  const item = el("li", {}, el("button", {
    type: "button", class: "row", "aria-expanded": String(expanded),
    onclick: () => { disarm(kind); u.openRow = expanded ? null : run.run_id; draw(); showOpenRow(kind); },
  },
  el("span", { class: "order" }, String(run.run_order ?? "")),
  el("span", { class: "name" }, run.team_name),
  isNext ? el("span", { class: "tag isnext" }, "Next") : null,
  run.checked_in ? el("span", { class: "tag here" }, "✓ Checked in")
    : isNext ? null : el("span", { class: "tag" }, LABELS[run.state] || run.state)));
  if (expanded) {
    const [btns, note] = rowButtons(kind, run);
    if (btns.length) item.append(el("div", { class: "rowbtns" }, ...btns.map(b => button(kind, b))));
    if (note) item.append(el("p", { class: "note" }, note));
  }
  return item;
}

/** Scroll so that an opened run's buttons can be reached. */
function showOpenRow(kind) {
  document.querySelector(`#card-${kind} [aria-expanded=true]`)?.parentElement.scrollIntoView({ block: "nearest" });
}

function list(kind, title, rows) {
  return rows.length ? [el("h3", {}, title), el("ul", {}, ...rows.map(r => listItem(kind, r)))] : [];
}

/** Another team's engine is connected, or was during a run. */
function flagBox(kind, flag) {
  const s = section(kind);
  const run = findRun(kind, flag.run_id);
  if (flag.kind !== "wrong_team" || !run) return null;
  const theirs = flag.detected_team_name || "another team";
  const keep = { action: "clear_flag", flag: "wrong_team", run_id: run.run_id, label: `Keep ${run.team_name}` };
  if (!UPCOMING.includes(run.state)) {
    return el("div", { class: "flag", role: "alert" },
      el("strong", {}, "Wrong team?"),
      el("p", {}, `${theirs}'s engine was connected for ${run.team_name}'s run (number ${run.run_order}). `
                  + `It counts for ${run.team_name} unless you change it.`),
      el("div", { class: "btns" }, button(kind, keep),
        button(kind, { action: "set_team", run_id: run.run_id, team_id: flag.detected_team_id,
                       label: `Change to ${theirs}`, cls: "load", confirm: "Tap again: change team" })));
  }
  const other = runs(kind).find(r => r.team_id === flag.detected_team_id && UPCOMING.includes(r.state)
                                     && (kind !== "pull" || r.hook_id === s.hook_id));
  return el("div", { class: "flag", role: "alert" },
    el("strong", {}, "Wrong team?"),
    el("p", {}, `${theirs}'s engine is connected, but ${run.team_name} is up.`
                + (other ? "" : ` ${theirs} has no run left here.`)),
    el("div", { class: "btns" }, button(kind, keep),
      other ? button(kind, { action: "select_run", run_id: other.run_id, label: `Get ready: ${theirs}`, cls: "load", off: !!s.open }) : null));
}

function engineLine(kind) {
  const e = engineAt(kind);
  if (!e) return null;
  if (e.team_name) return el("p", { class: "muted" }, `Engine connected: ${e.team_name}`);
  return el("p", { class: "muted" }, `Engine ${e.serial} is connected, but it isn't on a team's tractor. `,
    el("a", { href: window.IQS.enginesUrl }, "Assign it"));
}

function autoSwitches(kind) {
  const auto = section(kind).auto || {};
  const isOn = item => auto[item] ?? item === "finish";
  // The clock doesn't need the program that follows the site.
  const stuck = lists.auto_works === false && Object.keys(AUTO[kind]).some(i => i !== "finish" && isOn(i));
  return [el("h3", {}, "Automatic"),
    stuck ? el("p", { class: "flag" }, "The server isn't following the site right now, so run this by hand.") : null,
    ...Object.entries(AUTO[kind]).map(([item, label]) => el("label", { class: "auto" },
      el("input", { type: "checkbox", checked: isOn(item), disabled: busy,
                    onchange: e => press(kind, { action: "set_auto", item, value: e.target.checked }) }), label))];
}

/** Add a pull or durability run on the spot. */
function addForm(kind) {
  const u = ui[kind];
  if (kind === "maneuverability" || (kind === "pull" && !section(kind).hook_id)) return null;
  if (!u.adding) {
    return el("button", { type: "button", class: "btn add", onclick: () => { u.adding = true; draw(); } }, "Add a run");
  }
  return el("div", { class: "addform" },
    el("label", { class: "hook" }, "Team",
      el("select", { disabled: busy, onchange: e => { u.addTeam = Number(e.target.value) || null; draw(); } },
        el("option", { value: "" }, "Choose a team"),
        ...lists.teams.map(t => el("option", { value: t.team_id, selected: t.team_id === u.addTeam },
                                   `${t.name} (${t.number})`)))),
    el("div", { class: "btns" },
      el("button", { type: "button", class: "btn", onclick: () => { u.adding = false; u.addTeam = null; draw(); } }, "Cancel"),
      el("button", { type: "button", class: "btn load", disabled: busy || !u.addTeam,
                     onclick: () => press(kind, { action: "add_run", team_id: u.addTeam }) }, "Add run")));
}

function drawCard(kind) {
  const card = document.getElementById(`card-${kind}`);
  const u = ui[kind];
  const s = section(kind);

  // Only when the big buttons turn into others. A new "next" while a run is live,
  // for example, must not get in the way of Finish.
  const [big, small, note] = mainButtons(kind);
  const clockBtns = clockButtons(kind);
  const now = JSON.stringify([s.run_id, big, small, clockBtns.map(b => b.action)]);
  if (u.seen !== null && u.seen !== now) {
    disarm(kind);
    lock(kind, SETTLE_MS);
  }
  u.seen = now;

  // Open the run that was just added, ready to be made next.
  const newest = Math.max(0, ...runs(kind).map(r => r.run_id));
  if (u.newAfter !== null && newest > u.newAfter) {
    u.newAfter = null;
    u.openRow = newest;
    setTimeout(() => showOpenRow(kind));
  }

  // Leave the page alone when nothing changed: a redraw would lose a tap in progress.
  const drawn = JSON.stringify([s, runs(kind), lists.hooks, lists.teams, u.adding, u.addTeam, busy, Date.now() < u.lockedUntil, u.armed, u.openRow,
                                u.message, blockedBy(kind), engineAt(kind), lists.auto_works]);
  if (u.drawn === drawn) return;
  u.drawn = drawn;

  const [cls, status] = statusOf(kind);
  const current = findRun(kind, s.run_id);
  const next = findRun(kind, s.next_run_id);
  const others = runs(kind).filter(r => r.run_id !== s.run_id && (kind !== "pull" || r.hook_id === s.hook_id));
  const isOver = r => OVER.includes(r.state) || r.state === "SCRATCHED";

  const scroll = el("div", { class: "scroll" },
    el("h2", {}, KINDS[kind]),
    ...(s.flags || []).map(f => flagBox(kind, f)),
    kind === "pull" ? hookPicker(kind) : null,
    el("div", { class: `now ${cls}` },
      el("span", { class: "clock", "data-clock": kind, title: "Time since the start" }, clockText(kind)),
      el("span", { class: "status" }, status),
      s.run_id ? el("p", { class: "team" }, s.team_name || "Unknown team") : null,
      current ? el("p", { class: "muted" }, `Team ${current.team_number} · number ${current.run_order} in the order`) : null,
      lapText(kind) ? el("p", { class: "next" }, lapText(kind)) : null),
    engineLine(kind),
    kind === "pull" ? el("p", { class: "muted", "data-sled": true }, sledText()) : null,
    next ? el("p", { class: "next" }, "Next: ", el("strong", {}, next.team_name),
              next.checked_in ? " (checked in)" : " (not checked in)") : null,
    ...list(kind, "Still to do", others.filter(r => !isOver(r))),
    addForm(kind),
    ...list(kind, "Done", others.filter(isOver)),
    ...autoSwitches(kind));

  const foot = el("div", { class: "foot" },
    u.message ? el("button", { type: "button", class: "msg", role: "alert", "aria-label": `${u.message} Tap to close.`,
                               onclick: () => { u.message = ""; draw(); } }, u.message) : null,
    note ? el("p", { class: "note" }, note) : null,
    clockBtns.length ? el("div", { class: "btns timer" },
      el("span", { class: `left ${s.clock.running ? "" : "off"}`, "data-left": kind, title: "Time left" }, timeLeftText(kind)),
      ...clockBtns.map(b => button(kind, b))) : null,
    big.length ? el("div", { class: "btns big" }, ...big.map(b => button(kind, b))) : null,
    small.length ? el("div", { class: "btns" }, ...small.map(b => button(kind, b))) : null);

  const top = card.querySelector(".scroll")?.scrollTop || 0;
  card.replaceChildren(scroll, foot);
  scroll.scrollTop = top;
}

let tabsDrawn = "";
function drawTabs() {
  const tabs = Object.keys(KINDS).map(kind => [kind, ...(section(kind).flags?.length ? ["stopped", "Wrong team?"]
    : section(kind).open ? statusOf(kind) : ["", ""])]);
  const drawn = JSON.stringify([tabs, shown]);
  if (drawn === tabsDrawn) return;
  tabsDrawn = drawn;
  document.getElementById("tabs").replaceChildren(...tabs.map(([kind, cls, status]) =>
    el("button", { type: "button", "aria-current": String(kind === shown),
                   onclick: () => { shown = kind; history.replaceState(null, "", `#${kind}`); draw(); } },
    KINDS[kind], el("b", { class: cls }, status.split(",")[0]))));
}

function drawLink() {
  const link = document.getElementById("link");
  link.textContent = !reachable ? "Offline" : feedOpen ? "Live" : "Slow updates";
  link.className = `link ${!reachable ? "off" : feedOpen ? "live" : ""}`;
}

function banner(text, withLogin = false) {
  const node = document.getElementById("banner");
  node.hidden = !text;
  node.replaceChildren(text, ...(withLogin ? [" ", el("a", { href: window.IQS.loginUrl }, "Log in")] : []));
}

function draw() {
  drawLink();
  if (!state || !lists) return;
  document.getElementById("eventName").textContent = lists.event_name || "";
  if (!shown) shown = Object.keys(KINDS).find(k => section(k).open) || "pull";
  for (const kind of Object.keys(KINDS)) {
    document.getElementById(`card-${kind}`).classList.toggle("shown", kind === shown);
    drawCard(kind);
  }
  drawTabs();
}

// ── Talking to the website ────────────────────────────────────────────────────

async function ask(url, options = {}) {
  const abort = new AbortController();
  const timer = setTimeout(() => abort.abort(), 10000);
  try {
    const res = await fetch(url, { credentials: "same-origin", cache: "no-store", signal: abort.signal, ...options });
    const date = Date.parse(res.headers.get("Date") || "");
    // The header has whole seconds, so ignore small differences.
    if (date && Math.abs(date - Date.now() - clockOffset) > 1500) clockOffset = date - Date.now();
    let body = null;
    try { body = await res.json(); } catch (_) { /* an error page */ }
    return { status: res.status, body };
  } finally {
    clearTimeout(timer);
  }
}

/** Keep the newest state. Replies can arrive out of order. */
function accept(newState) {
  if (state && newState.seq < state.seq) return false;
  state = newState;
  return true;
}

let refreshing = false;
let refreshAgain = false;
async function refresh() {
  if (refreshing) { refreshAgain = true; return; }
  refreshing = true;
  try {
    do {
      refreshAgain = false;
      const { status, body } = await ask(window.IQS.runsUrl);
      reachable = status < 500;
      if (status === 403) {
        banner("You are logged out.", true);
      } else if (status === 200 && body) {
        if (accept(body.state)) { lists = body; listsAt = Date.now(); }
        else refreshAgain = true;
        banner(lists?.event_name == null && !body.state.event_id ? "There is no active event." : "");
      } else {
        reachable = false;
        banner("The website has a problem. What you see may be old.");
      }
    } while (refreshAgain);
  } catch (_) {
    reachable = false;
    banner("No connection. What you see may be old.");
  } finally {
    refreshing = false;
    draw();
  }
}

const csrf = () => document.cookie.split("; ").find(c => c.startsWith("csrftoken="))?.split("=")[1] ?? "";

async function press(kind, body) {
  if (busy) return;
  busy = true;
  ui[kind].message = "";
  draw();
  const before = JSON.stringify([state.event_id, state[kind]]);
  let seq = state.seq;
  let message = "";
  try {
    for (let attempt = 0; ; attempt++) {
      const { status, body: reply } = await ask(window.IQS.actionUrl, {
        method: "POST",
        headers: { "Content-Type": "application/json", "X-CSRFToken": csrf() },
        body: JSON.stringify({ event: kind, seen_seq: seq, ...body }),
      });
      if (reply?.state) accept(reply.state);
      // Someone changed another event, not this one. The press still means the same.
      if (status === 409 && attempt < 3 && JSON.stringify([reply.state.event_id, reply.state[kind]]) === before) {
        seq = reply.state.seq;
        continue;
      }
      if (status === 200) {
        ui[kind].openRow = null;
        if (body.action === "add_run") {
          Object.assign(ui[kind], { adding: false, addTeam: null, newAfter: Math.max(0, ...runs(kind).map(r => r.run_id)) });
        }
        if (!reply.published) message = "Saved, but the live pages and overlay could not be told.";
      } else if (status === 403) {
        message = "Not done: you are logged out. Reload this page to log in.";
      } else {
        message = reply?.error || "Not done: the website has a problem. Try again.";
      }
      break;
    }
  } catch (_) {
    message = "No answer from the website, so this may not have been done. Check the status above.";
  }
  ui[kind].message = message;
  busy = false;
  draw();
  refresh();
}

let feed = null;
function connectFeed() {
  feed = new EventSource(`${window.IQS.apiUrl}/api/stream`);
  feed.onopen = () => { feedOpen = true; refresh(); };
  feed.onerror = () => { feedOpen = false; drawLink(); };
  // The feed is public and leaves out what only staff see, so ask for the rest.
  feed.addEventListener("run_state", e => {
    const s = JSON.parse(e.data);
    if (!state || s.seq > state.seq) refresh();
    else if (s.seq === state.seq && s.durability && state.durability) {
      state.durability.lap_count = s.durability.lap_count;  // a new lap doesn't change seq
      draw();
    }
  });
  feed.addEventListener("data", e => { sled = JSON.parse(e.data); });
}

// ── Start ─────────────────────────────────────────────────────────────────────

document.getElementById("cards").append(
  ...Object.entries(KINDS).map(([kind, name]) =>
    el("section", { id: `card-${kind}`, class: "card", "aria-label": name })));

setInterval(() => {
  for (const node of document.querySelectorAll("[data-clock]")) node.textContent = clockText(node.dataset.clock);
  for (const node of document.querySelectorAll("[data-left]")) node.textContent = timeLeftText(node.dataset.left);
  for (const node of document.querySelectorAll("[data-sled]")) {
    const text = sledText();
    if (node.textContent !== text) node.textContent = text;
  }
}, 250);

let ticks = 0;
setInterval(() => {
  if (feed.readyState === EventSource.CLOSED) connectFeed();
  // Even with the feed open: it can die silently, and the admin can change runs too.
  if (!document.hidden && (!feedOpen || !reachable || ++ticks % 2 === 0)) refresh();
}, 5000);
document.addEventListener("visibilitychange", () => { if (!document.hidden) refresh(); });
window.addEventListener("online", refresh);

connectFeed();
refresh();
