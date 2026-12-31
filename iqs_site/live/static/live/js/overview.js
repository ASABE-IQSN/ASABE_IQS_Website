"use strict";
/* Everything going on, for a large monitor. It only shows; each heading links to the
   page that changes it.

   Live numbers come from the public feed. The runs, scene, cameras and replays are
   asked for, because some of that is only for staff. Alerts are alerts.js. */

const ASK_MS = 2000;
const ASK_RUNS_MS = 15000;    // also asked at once when the run state changes
const ASK_TEAM_MS = 60000;    // also asked when a run starts or ends
const LATE_S = 30;            // a program checks in every 10 seconds
const CLOCK_LATE_S = 15;      // a replay sends its clock at least every 5 seconds
const NEXT_COUNT = 4;

const EVENTS = {
  pull: { name: "Pull", status: "status", info: "info", id: "pull_id" },
  maneuverability: { name: "Maneuverability", status: "man_status", info: "man_info", id: "run_id" },
  durability: { name: "Durability", status: "dur_status", info: "dur_info", id: "run_id" },
};
const UPCOMING = ["SCHEDULED", "CHECKED_IN", "ON_DECK"];  // as in events/run_states.py
const OVER = { COMPLETED: "Finished", DNC: "DNC", SCRATCHED: "Scratched" };
// As CARDS in overlay_producer.js
const CARDS = {
  pull_hud: "Pull info", pull_chart: "Pull chart", leaderboard: "Leaderboard", load_toad: "Load Toad",
  dur_hud: "Durability info", dur_chart: "Durability chart", dur_leaderboard: "Durability leaderboard",
  man_hud: "Maneuverability info", tractor_card: "Tractor", up_next: "Up next", reactions: "Reactions",
  poll: "Poll", preliminary: "Preliminary results",
};

const feed = {};              // event name -> its last message
const track = {};             // kind -> "running", "held" or "stopped"
const teams = {};             // kind -> { key, at, data } from the announcer pages' address
let lists = null;             // the last answer from runsUrl
let site = null;              // the last answer from overviewUrl
let siteAt = 0;               // when it came
let problem = "";
let feedOpen = false;
let feedLostAt = Date.now();   // or when the page opened
let runTime = null;           // seconds of the maneuverability run
let timeLeft = {};            // { id, s }: seconds on the durability clock, and its run

const age = item => item && item.age_s != null ? item.age_s + (Date.now() - siteAt) / 1000 : Infinity;
const number = (v, digits = 0) => Number.isFinite(v)
  ? v.toLocaleString("en-US", { minimumFractionDigits: digits, maximumFractionDigits: digits }) : "–";
const clock = s => s == null ? "–" : `${Math.floor(s / 60)}:${String(Math.floor(s) % 60).padStart(2, "0")}`;
const p = (cls, ...text) => el("p", { class: cls }, ...text);

/** Replace what's inside only when it changed, so links keep their focus. */
function show(node, ...children) {
  const fresh = el("div", {}, ...children);
  if (node.innerHTML !== fresh.innerHTML) node.replaceChildren(...fresh.childNodes);
}

// ── The three events ──────────────────────────────────────────────────────────

/** The run this event is on. The website's state decides, unless the older status
    message, which on-site software can send too, is newer and about another run. */
function current(kind) {
  // The feed's is newer, unless the feed is down.
  const state = (feed.run_state?.seq ?? -1) >= (lists?.state.seq ?? -1) ? feed.run_state : lists.state;
  const s = state?.[kind] || {}, old = feed[EVENTS[kind].status] || {};
  const oldId = old[EVENTS[kind].id];
  const ours = s.run_id && (!oldId || oldId === s.run_id || state.ts > (old.ts || 0));
  const id = ours ? s.run_id : oldId;
  const run = lists?.runs[kind].find(r => r.run_id === id);
  return {
    id, s, ours, run,
    name: run?.team_name || (ours ? s.team_name : feed[EVENTS[kind].info]?.team_name),
    // Another run's status message is out, so its track isn't this run's.
    track: !id ? "" : ours && oldId !== id ? s.track : track[kind],
    state: ours ? s.state : run?.state,
  };
}

function badge(c) {
  if (!c.id) return ["", "No run chosen"];
  if (c.track === "running") return ["running", "Running"];
  if (c.track === "held") return ["held", "On hold"];
  if (OVER[c.state]) return ["", OVER[c.state]];
  if (UPCOMING.includes(c.state)) return ["", "Ready to start"];
  return c.state === "RUNNING" ? ["stopped", "Stopped, not finished"] : ["", "Not running"];
}

/** Laps are on the clock message. The status message only has them once the run changes. */
function laps(id) {
  if (!id) return null;
  if (feed.dur_clock?.run_id === id && feed.dur_clock.lap_count != null) return feed.dur_clock.lap_count;
  return feed.dur_status?.run_id === id ? feed.dur_status.current_lap : null;
}

function values(kind, id) {
  const fresh = source => lastReading[source] && Date.now() - lastReading[source] < QUIET_MS;
  const from = (source, event, key, digits) => fresh(source) ? number(feed[event]?.[key], digits) : "–";
  return {
    pull: () => [["Distance, ft", from("sled", "data", "distance", 1)], ["Speed, mph", from("sled", "data", "speed_mph", 1)],
      ["Force, lbf", from("sled", "data", "force")]],
    maneuverability: () => [["Time", clock(runTime)]],
    durability: () => [["Time left", clock(timeLeft.id === id ? timeLeft.s : null)],
      ["Laps", number(laps(id))],
      ["Speed, mph", from("load_toad", "load_toad", "speed", 1)]],
  }[kind]();
}

/** Who is next, as the announcer pages order them. */
function nextRuns(kind, c) {
  const left = (lists?.runs[kind] || []).filter(r => UPCOMING.includes(r.state) && r.run_id !== c.id
    && (kind !== "pull" || r.hook_id === (c.run?.hook_id ?? c.s.hook_id)));
  const next = left.find(r => r.run_id === c.s.next_run_id) || left.find(r => r.state === "ON_DECK");
  return next ? [next, ...left.filter(r => r !== next)] : left;
}

/** What an announcer can say about the team. */
function facts(kind, c) {
  const t = teams[kind]?.key.startsWith(`${c.id} `) && teams[kind].data;
  if (!t) return [];
  const { team, tractor, event_standing: standing } = t;
  const pulls = (t.all_event_pulls || []).filter(x => x.final_distance != null)
    .map(x => `${x.hook_name || "Hook"}: ${number(x.final_distance, 1)} ft`);
  return [
    [team.info.nickname && `“${team.info.nickname}”`, team.team_class && `Class ${team.team_class}`,
      standing.rank && standing.total_score != null && `Ranked ${standing.rank} with ${number(standing.total_score, 1)} points`]
      .filter(Boolean).join(". "),
    tractor && `Tractor: ${tractor.tractor_name || "no name"}${tractor.year ? `, ${tractor.year}` : ""}`,
    pulls.length && `Pulls: ${pulls.join(", ")}`,
  ].filter(Boolean);
}

const cards = {};
for (const kind of Object.keys(EVENTS)) $("events").append(cards[kind] = el("section", { class: "event" }));

function drawEvent(kind) {
  const c = current(kind), [cls, word] = badge(c), waiting = nextRuns(kind, c);
  const hook = kind === "pull" && lists?.hooks.find(h => h.hook_id === (c.run?.hook_id ?? c.s.hook_id));
  // Only staff see flags, so they come with the lists and not with the feed.
  const flags = (lists?.state[kind]?.flags || []).filter(f => f.kind === "wrong_team");
  cards[kind].className = `event ${cls}`;
  show(cards[kind],
    el("div", { class: "top" }, el("h2", {}, EVENTS[kind].name, hook && `, ${hook.name}`), el("span", { class: "badge" }, word)),
    p("team", !lists && !c.name ? "Loading…" : c.name || "–", c.run?.team_number && el("small", { class: "muted" }, ` #${c.run.team_number}`)),
    ...flags.map(f => el("div", { class: "flag" }, `Wrong team? The engine belongs to ${f.detected_team_name || "another team"}`)),
    el("div", { class: "values" }, ...values(kind, c.id).map(([name, v]) => el("div", {}, name, el("b", {}, v)))),
    ...facts(kind, c).map(text => p("facts", text)),
    el("h3", {}, "Up next"),
    waiting.length
      ? el("ul", { class: "next" }, ...waiting.slice(0, NEXT_COUNT).map(r => el("li", {}, el("span", {}, r.team_name),
        r.checked_in ? el("span", { class: "here" }, "✓ Checked in") : el("span", { class: "muted" }, "Not checked in"))))
      : p("facts muted", lists ? "Nobody" : "Loading…"),
    waiting.length > NEXT_COUNT && el("div", { class: "muted" }, `And ${waiting.length - NEXT_COUNT} more`),
    el("div", { class: "more" }, el("a", { href: window.IQS.announcer[kind] }, "Everything about this team")));
}

/** Ask about a team when its run is chosen, starts or ends. */
async function askTeam(kind) {
  const c = current(kind), key = `${c.id} ${c.state}`;
  if (!c.id || (teams[kind]?.key === key && Date.now() - teams[kind].at < ASK_TEAM_MS)) return;
  const mine = teams[kind] = { key, at: Date.now(), data: teams[kind]?.key.startsWith(`${c.id} `) ? teams[kind].data : null };
  try {
    const res = await fetch(window.IQS.teamUrl[kind].replace("/0/", `/${c.id}/`), { signal: AbortSignal.timeout(8000) });
    if (res.ok) mine.data = await res.json();
  } catch (_) {
    mine.at = Date.now() - ASK_TEAM_MS + 5000;  // again in 5 seconds
  }
}

// ── The stream ────────────────────────────────────────────────────────────────

/** Why a device's last words can't be trusted or need attention, or "". */
function trouble(d, name) {
  if (!d) return `${name} has never checked in`;
  if (age(d) > LATE_S) return `${name} was last heard from ${ago(age(d) * 1000)} ago`;
  return d.ok ? "" : d.message || `${name} reports a problem`;
}

function drawScene() {
  const obs = site.obs, details = obs?.details || {}, late = obs && age(obs) > LATE_S;
  const bad = trouble(obs, "The program beside OBS");
  show($("scene"),
    details.scene && p("big", details.scene),
    late && details.scene && p("muted", "Last known"),
    bad && p("bad", bad),
    p("", site.rule.on ? "Changes by itself during a pull" : "Changes only by hand"),
    site.rule.on && !site.rules_running && p("bad", "The program that changes it isn't running"),
    site.asked && p("muted", `Last changed here ${site.asked.by === "automatic" ? "by itself" : `by ${site.asked.by}`}, ${ago(age(site.asked) * 1000)} ago`));
}

function drawCards() {
  const on = Object.entries(feed.overlay_toggle || {}).filter(([, v]) => v === true).map(([k]) => CARDS[k] || k.replaceAll("_", " "));
  if (!feed.overlay_toggle && !feedOpen) return;
  show($("cards"), on.length ? el("ul", {}, ...on.map(name => el("li", {}, name))) : p("muted", "None on the stream"));
}

function drawCameras() {
  const { camera_recorder: recorder, gopro, camera_control: control } = site.devices;
  const list = Array.isArray(recorder?.details?.cameras) ? recorder.details.cameras : [];
  const late = recorder && age(recorder) > LATE_S;
  const recorderBad = trouble(recorder, "The camera recorder"), goproBad = trouble(gopro, "The GoPro program");
  const controlBad = control && trouble(control, "Camera control");
  const moving = controlBad && age(control) > LATE_S ? [] : (control?.details?.targets || []).filter(t => "tracking" in t);
  show($("cameras"),
    !late && list.length > 0 && el("ul", {}, ...list.map(cam => el("li", { class: cam.connected && cam.recording ? "" : "bad" },
      el("b", {}, cam.name), !cam.connected ? "Not connected" : cam.recording ? "Recording" : "Not recording"))),
    recorderBad && p("bad", recorderBad),
    p("", goproBad ? el("span", { class: "bad" }, goproBad) : `GoPro: ${gopro.details?.state || "connected"}`),
    moving.length > 0 && el("ul", {}, ...moving.map(t => el("li", { class: t.connected ? "" : "bad" }, el("b", {}, t.name),
      !t.connected ? "Can't be moved, not connected"
        : [t.tracking ? "Following the sled" : "Not following the sled", holder(t.target)].filter(Boolean).join(". ")))),
    controlBad && p("bad", controlBad));
}

/** Whose joystick moves a camera or replay, as camera control last said. */
function holder(target) {
  const control = site.devices.camera_control;
  if (!control || age(control) > LATE_S) return "";
  const stick = (control.details?.joysticks || []).find(j => j.connected && j.target === target);
  return stick ? `${stick.name} has it` : "";
}

function drawReplays() {
  show($("replays"), el("ul", {}, ...site.replays.map((c, i) => {
    const name = `Replay ${i + 1}`, d = site.devices[`replay_${i + 1}`];
    const bad = trouble(d, "It").replace(/^It has never checked in$/, "Not set up");
    const run = c && lists?.runs[c.run_type]?.find(r => r.run_id === c.run_id);
    const playing = c && age(c) < CLOCK_LATE_S;
    return el("li", {}, el("b", {}, name),
      bad && el("span", { class: d ? "bad" : "muted" }, `${bad}. `),
      playing ? `${run?.team_name || `Run ${c.run_id}`}, ${EVENTS[c.run_type]?.name.toLowerCase() || c.run_type}. `
        + (c.playing ? `Playing${c.speed === 1 ? "" : ` at ${c.speed}×`}, ${clock(c.t + age(c) * c.speed)}. ` : `Paused at ${clock(c.t)}. `)
        : !bad && "No run loaded. ",
      holder(`replay_${i + 1}`));
  })));
}

function drawFans() {
  const poll = feed.poll, open = poll?.question && poll.status !== "closed", n = site.submissions;
  show($("fans"),
    p(n ? "big" : "", n ? el("a", { href: window.IQS.queueUrl }, `${n} to approve`) : "Nothing to approve"),
    p("", open ? `Poll: ${poll.question} ${number(poll.total_votes ?? 0)} votes` : "No poll is open"));
}

function draw() {
  const lost = !feedOpen && Date.now() - feedLostAt > 3000;
  setText($("link"), problem || lost ? "Problem" : feedOpen ? "Live" : "Connecting");
  $("link").className = `link ${problem || lost ? "off" : feedOpen ? "live" : ""}`;
  const banner = $("banner");
  const text = [lost && "This page isn't getting live numbers. Trying again.",
    problem && problem !== "login" && problem].filter(Boolean).join(" ");
  banner.hidden = !text && problem !== "login";
  if (problem === "login") show(banner, "You are logged out. ", el("a", { href: window.IQS.loginUrl }, "Log in again"));
  else setText(banner, text);

  Object.keys(EVENTS).forEach(kind => { drawEvent(kind); askTeam(kind); });
  drawCards();
  if (site) { drawScene(); drawCameras(); drawReplays(); drawFans(); }
}

// ── Getting the data ──────────────────────────────────────────────────────────

async function get(url) {
  const res = await fetch(url, { cache: "no-store", signal: AbortSignal.timeout(8000) });
  if (res.status === 403) throw new Error("login");
  if (!res.ok) throw new Error(res.status);
  return res.json();
}

async function ask() {
  try {
    site = await get(window.IQS.overviewUrl);
    siteAt = Date.now();
    problem = "";
  } catch (err) {
    problem = err.message === "login" ? "login" : "The website isn't answering, so this page may be out of date. Trying again.";
  }
  setTimeout(ask, ASK_MS);
}

let asking = false, again = false, runsTimer = 0;

async function askRuns() {
  if (asking) { again = true; return; }
  asking = true;
  clearTimeout(runsTimer);
  // ask() says so if the website doesn't answer.
  do { again = false; try { lists = await get(window.IQS.runsUrl); } catch (_) { /* asked again below */ } } while (again);
  asking = false;
  runsTimer = setTimeout(askRuns, lists ? ASK_RUNS_MS : ASK_MS);
}

// The feed gets replaced when it closes, but track.js and durability_clock.js listen once.
const relay = new EventTarget();
let source = null;

function connect() {
  source = new EventSource(`${window.IQS.apiUrl}/api/stream`);
  source.onopen = () => { feedOpen = true; newConnection(); };
  source.onerror = () => { if (feedOpen) feedLostAt = Date.now(); feedOpen = false; };
  const names = ["data", "load_toad", "overlay_toggle", "poll", "run_state", "dur_clock",
    ...Object.values(EVENTS).flatMap(e => [e.status, e.info])];
  for (const name of names) {
    source.addEventListener(name, e => {
      try { feed[name] = JSON.parse(e.data) || {}; } catch (_) { return; }
      if (name === "data" || name === "load_toad") readingArrived(name === "data" ? "sled" : name, feed[name]);
      if (name === "run_state" && feed[name].seq !== lists?.state.seq) askRuns();
      relay.dispatchEvent(new MessageEvent(name, { data: e.data }));
    });
  }
}

for (const kind of Object.keys(EVENTS)) watchTrack(relay, kind, t => { track[kind] = t; });
watchRunTime(relay, s => { runTime = s; });
watchDurabilityClock(relay, s => { timeLeft = { id: current("durability").id, s }; });

setInterval(() => {
  if (source.readyState === EventSource.CLOSED) connect();
  draw();
}, 250);
connect();
ask();
askRuns();
draw();
