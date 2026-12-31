"use strict";
/* Overlay producer. Cards are set up in a preview only this operator sees, then
   put on the stream. Both screens are the real overlay page in a frame, fed from
   here (see embeddedFeed in live_overlay.js), so the page needs only one feed. */

// key: a flag in _OVERLAY_TOGGLE_KEYS (api/views.py). data() says whether the card
// has anything to show: [true or false, words].
const CARDS = [
  { key: "pull_hud", name: "Pull info", group: "Pull", data: () => readings("sled") },
  { key: "pull_chart", name: "Pull chart", group: "Pull", data: () => readings("sled") },
  { key: "load_toad", name: "Load Toad", group: "Durability", data: () => readings("load_toad") },
  { key: "dur_hud", name: "Durability info", group: "Durability", data: () => runLive("dur_status", "durability") },
  { key: "dur_chart", name: "Durability chart", group: "Durability", data: () => readings("load_toad") },
  { key: "man_hud", name: "Maneuverability info", group: "Man.", data: () => runLive("man_status", "maneuverability") },
  { key: "tractor_card", name: "Tractor", group: "Any", data: tractorData },
  { key: "up_next", name: "Up next", group: "Any", data: upNextData },
  { key: "reactions", name: "Reactions", group: "Any", data: () => [true, "Appears when someone reacts"] },
  { key: "poll", name: "Poll", group: "Any", data: pollData },
];
const SETS = [
  ["Pull", ["pull_hud", "pull_chart"]],
  ["Durability", ["dur_hud", "dur_chart"]],
  ["Maneuverability", ["man_hud"]],
  ["Between runs", ["tractor_card", "up_next"]],
];
// Everything the overlay listens for, apart from the two this page decides on.
const FORWARDED = [
  "status", "info", "data", "load_toad", "pull_schedule", "reactions", "poll", "run_state",
  "dur_status", "dur_info", "dur_data", "dur_clock", "man_status", "man_info",
];
const QUIET_MS = 5000;  // readings older than this count as stopped

const $ = id => document.getElementById(id);
const frames = { preview: $("previewFrame"), stream: $("streamFrame") };
const ready = { preview: false, stream: false };
const latest = {};    // event name -> last message, as text
const lastSeen = {};  // "sled" or "load_toad" -> when a reading last arrived, in ms
let live = null;      // keys on the stream, or null until we know
let next = null;      // keys in the preview
let busy = false;
let problem = "";
let feed = null;
let feedOpen = false;

function el(tag, attrs = {}, ...children) {
  const node = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (k.startsWith("on")) node.addEventListener(k.slice(2), v);
    else if (v !== false && v != null) node.setAttribute(k, v);
  }
  node.append(...children.filter(c => c != null && c !== false));
  return node;
}

function message(name) {
  try { return JSON.parse(latest[name]) || {}; } catch (_) { return {}; }
}

// ── What each card has to show ────────────────────────────────────────────────

function ago(ms) {
  const s = Math.round(ms / 1000);
  if (s < 90) return `${s} s`;
  if (s < 5400) return `${Math.round(s / 60)} min`;
  return s < 172800 ? `${Math.round(s / 3600)} hours` : `${Math.round(s / 86400)} days`;
}

function readings(source) {
  const what = source === "sled" ? "Sled" : "Load Toad";
  if (!feedOpen) return [false, "Not connected"];
  if (!lastSeen[source]) return [false, `${what} has sent nothing yet`];
  const age = Date.now() - lastSeen[source];
  return age < QUIET_MS ? [true, `${what} is sending`] : [false, `No ${what.toLowerCase()} readings for ${ago(age)}`];
}

function runLive(event, name) {
  return message(event).status === 1 ? [true, "A run is live"] : [false, `No ${name} run is live`];
}

function tractorData() {
  const info = message("info");
  return info.tractor_id ? [true, info.tractor_name || "Ready"] : [false, "This pull has no tractor set"];
}

function upNextData() {
  // Mirrors UPCOMING in events/run_states.py
  const pulls = (message("pull_schedule").pulls || [])
    .filter(p => ["SCHEDULED", "CHECKED_IN", "ON_DECK"].includes(p.state));
  const n = Math.min(5, pulls.length);
  return n ? [true, n === 1 ? "1 pull listed" : `${n} pulls listed`] : [false, "No upcoming pulls"];
}

function pollData() {
  const p = message("poll");
  if (!p.question || p.status === "closed") return [false, "No poll is open"];
  return [true, `Poll is open, ${p.total_votes ?? 0} votes`];
}

// ── The two screens ───────────────────────────────────────────────────────────

function send(where, event, data) {
  if (ready[where]) frames[where].contentWindow.postMessage({ overlayEvent: event, data }, location.origin);
}

const flags = keys => JSON.stringify(Object.fromEntries(CARDS.map(c => [c.key, keys.has(c.key)])));

function showCards() {
  if (!live) return;
  send("preview", "overlay_toggle", flags(next));
  send("stream", "overlay_toggle", flags(live));
}

window.addEventListener("message", e => {
  if (e.origin !== location.origin || !e.data?.overlayReady) return;
  const where = Object.keys(frames).find(k => frames[k].contentWindow === e.source);
  if (!where) return;
  ready[where] = true;
  for (const name of FORWARDED) if (latest[name]) send(where, name, latest[name]);
  showCards();
});

function fitFrames() {
  for (const f of Object.values(frames)) f.style.transform = `scale(${f.parentElement.clientWidth / 1920})`;
}
new ResizeObserver(fitFrames).observe(frames.preview.parentElement);
// A frame that loaded before this script ran has already said it was ready.
for (const f of Object.values(frames)) f.src = f.src;

// ── Choosing cards ────────────────────────────────────────────────────────────

/** The stream changed, here or on another operator's screen. */
function setLive(state) {
  const now = new Set(CARDS.map(c => c.key).filter(k => state[k] === true));
  if (!live) next = new Set(now);
  // Follow the change in the preview too, but keep this operator's own changes.
  else for (const { key } of CARDS) {
    if (live.has(key) !== now.has(key)) now.has(key) ? next.add(key) : next.delete(key);
  }
  live = now;
  showCards();
  draw();
}

function setNext(keys) {
  next = new Set(keys);
  showCards();
  draw();
}

/** POST as JSON. Returns the answer, or null after saying what went wrong. */
async function post(url, body, what) {
  const csrf = document.cookie.split("; ").find(r => r.startsWith("csrftoken="))?.split("=")[1] ?? "";
  problem = "";
  try {
    const res = await fetch(url, {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-CSRFToken": csrf },
      body: JSON.stringify(body),
      signal: AbortSignal.timeout(8000),
    });
    if (res.ok) return await res.json();
    problem = res.status === 401 || res.status === 403 ? "login" : `${what} The website has a problem. Try again.`;
  } catch (_) {
    problem = `${what} No answer from the website. Check "On the stream", then try again.`;
  }
  draw();
  return null;
}

async function putOnStream(keys) {
  // Only what differs, so another operator's change isn't undone.
  const state = {};
  for (const { key } of CARDS) if (live.has(key) !== keys.has(key)) state[key] = keys.has(key);
  if (!Object.keys(state).length) return;
  busy = true;
  draw();
  const answer = await post("/api/v1/overlay/toggle/", { state }, "The stream may not have changed.");
  busy = false;
  if (answer) setLive(answer);
  draw();
}

/** Turn every card off, even if this page is wrong about what is on. */
async function clearStream() {
  const state = Object.fromEntries(CARDS.map(c => [c.key, false]));
  const answer = await post("/api/v1/overlay/toggle/", { state }, "The stream may not be clear.");
  if (answer) setLive(answer);
}

// ── Drawing ───────────────────────────────────────────────────────────────────

const names = keys => keys.map(k => CARDS.find(c => c.key === k).name).join(", ");

function changesText() {
  const add = CARDS.map(c => c.key).filter(k => next.has(k) && !live.has(k));
  const off = CARDS.map(c => c.key).filter(k => live.has(k) && !next.has(k));
  return [add.length && `Will appear: ${names(add)}.`, off.length && `Will leave: ${names(off)}.`]
    .filter(Boolean).join(" ");
}

const tiles = {};
for (const c of CARDS) {
  const where = el("span", { class: "where" });
  const data = el("span", { class: "data" });
  const button = el("button", {
    type: "button", class: "tile",
    onclick: () => { const keys = new Set(next); keys.delete(c.key) || keys.add(c.key); setNext(keys); },
  },
    el("span", { class: "pic" }, el("img", { src: `${window.IQS.thumbs}${c.key}.png`, alt: "" })),
    el("span", { class: "words" },
      el("span", { class: "top" }, el("strong", {}, c.name), el("span", { class: "group" }, c.group)),
      where, data));
  tiles[c.key] = { button, where, data };
  $("tiles").append(button);
}
const setButtons = SETS.map(([name, keys]) => {
  const button = el("button", { type: "button", class: "btn", onclick: () => setNext(keys) }, name);
  $("sets").append(button);
  return [button, keys];
});

function setText(node, text) {
  if (node.textContent !== text) node.textContent = text;
}

function draw() {
  const link = $("link");
  setText(link, feedOpen ? "Live" : "Reconnecting");
  link.className = `link ${feedOpen ? "live" : "off"}`;

  const banner = $("banner");
  banner.hidden = !problem;
  if (problem === "login") {
    banner.replaceChildren("You are logged out. ", el("a", { href: window.IQS.loginUrl }, "Log in again"));
  } else setText(banner, problem);

  const known = live !== null;
  const changes = known ? changesText() : "";
  setText($("diff"), !known ? "Loading…" : busy ? "Sending…" : changes || "The preview matches the stream.");
  $("take").disabled = $("undo").disabled = !changes || busy;

  for (const [button, keys] of setButtons) {
    button.disabled = !known;
    button.setAttribute("aria-pressed", known && next.size === keys.length && keys.every(k => next.has(k)));
  }
  for (const c of CARDS) {
    const t = tiles[c.key];
    const isLive = known && live.has(c.key), isNext = known && next.has(c.key);
    t.button.disabled = !known;
    t.button.setAttribute("aria-pressed", isNext);
    setText(t.where, isLive ? (isNext ? "On the stream" : "On the stream, will leave") : isNext ? "In the preview" : "Off");
    t.where.className = `where ${isLive ? "live" : isNext ? "next" : ""}`;
    const [ok, words] = c.data();
    setText(t.data, words);
    t.data.className = `data ${ok ? "ok" : ""}`;
  }
}

// ── Team cards ────────────────────────────────────────────────────────────────

// The page follows whichever event reported a run most recently.
let active = { param: null, id: null };
let teamName = "";
let loadCount = 0;

function follow(param, idField, s) {
  const id = s[idField] ?? null;
  if (id === null || (param === active.param && id === active.id)) return;
  active = { param, id };
  loadResponses();
}

function drawTeam() {
  setText($("active"), teamName ? `Team: ${teamName}` : "No run yet");
  setText($("teamName"), teamName ? ` for ${teamName}` : "");
}

async function loadResponses() {
  const box = $("responses");
  if (!active.param) {
    box.replaceChildren("They appear here when a run is chosen.");
    return;
  }
  const mine = ++loadCount;
  box.replaceChildren("Loading…");
  try {
    const res = await fetch(`/api/v1/overlay/active-responses/?${active.param}=${active.id}`);
    if (!res.ok) throw new Error(res.status);
    const data = await res.json();
    if (mine !== loadCount) return;  // the run changed meanwhile
    if (data.team) { teamName = data.team.team_name; drawTeam(); }
    const cards = [
      ...(data.layout_groups || []).map(layoutCard),
      ...(data.individual_responses || []).map(answerCard),
    ];
    box.replaceChildren(...(cards.length ? cards : ["This team has no form answers."]));
  } catch (_) {
    if (mine === loadCount) box.replaceChildren("Could not load them. Press Refresh to try again.");
  }
}

const isImage = v => /\.(jpe?g|png|gif|webp)(\?|$)/i.test(v) || (v.startsWith("http") && v.includes("/media/"));

function responseCard(form, title, body, payload) {
  const show = el("button", { type: "button", class: "btn" }, "Show");
  const preview = el("button", { type: "button", class: "btn" }, "Preview");
  payload = { form_name: form, team_name: teamName, ...payload };

  show.addEventListener("click", async () => {
    show.disabled = true;
    const answer = await post("/api/v1/overlay/card/", payload, "The card may not have been shown.");
    if (answer) { show.textContent = "Shown"; draw(); }
    setTimeout(() => { show.disabled = false; show.textContent = "Show"; }, answer ? 3000 : 0);
  });
  preview.addEventListener("click", async () => {
    const answer = await post("/api/v1/overlay/card/", { ...payload, preview: true }, "No preview.");
    if (answer) {
      // The overlay ignores old cards, so go by this computer's clock.
      send("preview", "overlay_card", JSON.stringify({ ...answer.card, ts: Date.now() / 1000 }));
      draw();
    }
  });
  return el("div", { class: "response" },
    el("div", { class: "body" }, el("div", { class: "form" }, form), el("strong", {}, title), ...body),
    el("div", { class: "btns" }, preview, show));
}

function layoutCard(g) {
  const row = ([role, value]) => {
    const v = String(value ?? "");
    return el("div", { class: "answer" }, el("span", { class: "role" }, `${role}: `),
      isImage(v) ? el("img", { src: v, alt: "" }) : v);
  };
  const info = Object.entries(g.info || {});
  return responseCard(g.form_name, g.group_name || g.layout_name,
    [...Object.entries(g.fields).map(row),
      info.length > 0 && el("div", { class: "only-here" }, "Only shown here, never on the stream", ...info.map(row))],
    { layout: g.layout_type, layout_name: g.layout_name, layout_id: g.layout_id, group_name: g.group_name, fields: g.fields });
}

function answerCard(r) {
  return responseCard(r.form_name, r.question,
    [el("div", { class: "answer" }, r.image_url ? el("img", { src: r.image_url, alt: "" }) : r.answer)],
    { layout: r.image_url ? "image" : "stat", question: r.question, answer: r.answer, image_url: r.image_url || "" });
}

// ── The live feed ─────────────────────────────────────────────────────────────

function connect() {
  feed = new EventSource(`${window.IQS.apiUrl}/api/stream`);
  let snapshots = {};  // readings saved from before we connected
  feed.onopen = () => { feedOpen = true; snapshots = {}; draw(); };
  feed.onerror = () => { feedOpen = false; draw(); };

  // On connecting, the feed first sends the last value it has, which may be old.
  // Only that one goes by the device's clock; the rest have just arrived.
  const seen = (source, d) => {
    if (d.exists === false) return;
    const first = !(source in snapshots);
    if (first) snapshots[source] = d.ts;
    lastSeen[source] = first || d.ts === snapshots[source] ? Math.min(Date.now(), d.ts * 1000) : Date.now();
  };
  const on = (name, handle) => feed.addEventListener(name, e => {
    try { handle(JSON.parse(e.data) || {}, e.data); } catch (err) { console.warn(name, err); }
  });

  for (const name of FORWARDED) {
    on(name, (_, text) => {
      latest[name] = text;
      send("preview", name, text);
      send("stream", name, text);
    });
  }
  on("overlay_toggle", setLive);
  on("overlay_card", (_, text) => send("stream", "overlay_card", text));
  on("pull_data", d => seen("sled", d));
  on("data", d => seen("sled", d));
  on("load_toad", d => seen("load_toad", d));
  on("status", s => follow("pull_id", "pull_id", s));
  on("dur_status", s => follow("dur_run_id", "run_id", s));
  on("man_status", s => follow("man_run_id", "run_id", s));
}

$("take").addEventListener("click", () => putOnStream(next));
$("undo").addEventListener("click", () => setNext(live));
$("clear").addEventListener("click", clearStream);
$("refresh").addEventListener("click", loadResponses);

setInterval(() => {
  if (feed.readyState === EventSource.CLOSED) connect();
  draw();
}, 1000);

fitFrames();
connect();
loadResponses();
draw();
