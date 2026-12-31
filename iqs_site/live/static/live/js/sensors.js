"use strict";
/* Sensors: live readings, and what is connected. Readings come from the public
   feed. Check-ins, pylons and engine serials are for staff, and are asked for.

   A sensor has two links that can break: its program (does it check in?) and the
   sensor itself (do readings arrive?). Something is red only if the live run
   needs it, so a Load Toad that is off during a pull is no problem. */

const ASK_MS = 3000;
const LATE_S = 30;          // a program checks in every 10 seconds
const PYLON_LATE_S = 10;    // a pylon reports every second
const FORGET_S = 12 * 3600; // silent for longer: not in use today, so no alert
const CHART_MS = 30000;

const num = (digits = 0) => v => v.toLocaleString("en-US", { minimumFractionDigits: digits, maximumFractionDigits: digits });
const SENSORS = [
  {
    id: "sled", name: "Sled", program: "can_parse", needs: ["pull"], check: "the sled's CAN cable",
    values: [["Distance", "distance", "ft", num(1)], ["Speed", "speed_mph", "mph", num(1)], ["Force", "force", "lbf", num()]],
    chart: ["Force", "force", 1000],
    note: d => d.sled_state && `Sled says: ${d.sled_state}`,
  },
  {
    id: "engine", name: "Engine", program: "engine_decode", needs: ["pull", "durability"], check: "the engine's diagnostic plug",
    values: [["Speed", "eng_speed", "rpm", num()], ["Load", "percent_load", "%", num()], ["Coolant", "coolant_temp", "°C", num()]],
    more: [["Oil pressure", "oil_press", "kPa", num()], ["Oil temp", "oil_temp", "°C", num()],
      ["Throttle", "throttle_pos", "%", num()], ["Torque", "eng_percent_torque", "%", num()],
      ["Boost", "turbo_boost_press", "kPa", num()], ["Fuel rate", "fuel_rate", "L/h", num(1)],
      ["Fuel level", "fuel_level", "%", num()]],
  },
  {
    id: "load_toad", name: "Load Toad", program: "can_parse", needs: ["durability"], check: "the Load Toad's CAN cable",
    values: [["Drive pressure", "drive_pressure", "psi", num()], ["Wheel speed", "speed", "mph", num(1)]],
    chart: ["Drive pressure", "drive_pressure", 500],
  },
];
const EVENTS = { pull: "Pull", maneuverability: "Maneuverability", durability: "Durability" };
const ANY = Object.keys(EVENTS);
// Always listed. Other devices that check in are added below these.
const OTHERS = [
  { id: "camera_recorder", name: "Camera recorder", needs: ANY },
  { id: "gopro", name: "GoPro", needs: ["pull"] },
  { id: "replay_1", name: "Replay 1", needs: [] },
  { id: "replay_2", name: "Replay 2", needs: [] },
  { id: "obs", name: "Stream OBS", needs: [] },
  { id: "camera_control", name: "Camera control", needs: [] },
  { id: "video_box", name: "Video box", needs: [] },
];
const DONGLE = "man_dongle";

const live = { pull: false, maneuverability: false, durability: false };
const team = {};      // event -> team name
const reading = {};   // sensor -> last message
const points = {};    // sensor -> [time in ms, message], the last 30 seconds
let site = null;      // the answer from devicesUrl
let siteAt = 0;       // when it came
let siteProblem = "";
let feed = null;
let feedOpen = false;
let feedOpenedAt = 0;

const needed = needs => needs.find(kind => live[kind]);
/** Seconds since something happened, counting on from when we asked. */
const age = item => item && item.age_s != null ? item.age_s + (Date.now() - siteAt) / 1000 : Infinity;
const agoText = s => s === Infinity ? "Never" : `${ago(s * 1000)} ago`;
const device = id => site && site.devices.find(d => d.device === id);

// ── Working out what is wrong ─────────────────────────────────────────────────

/** A program or device that checks in: how it is, in one of the four levels. */
function checkIn(item, needs, lateS = LATE_S) {
  const s = age(item);
  const now = needed(needs);
  if (s === Infinity) return { level: "idle", word: "Not set up", s };
  if (s > FORGET_S) return { level: now ? "warn" : "idle", word: "Not seen today", s };
  if (s > lateS) return { level: now ? "bad" : "warn", word: "Late", s, late: true };
  return { level: "good", word: "Working", s };
}

function sensorState(c) {
  const now = needed(c.needs);
  const quiet = lastReading[c.id] ? Date.now() - lastReading[c.id] : Infinity;
  const out = { now, quiet, sending: quiet < QUIET_MS };
  if (!feedOpen) return { ...out, level: "idle", word: "Not connected" };
  if (out.sending) return { ...out, level: "good", word: "Working" };
  if (quiet === Infinity) return { ...out, level: "idle", word: "Nothing yet" };
  if (!now) return { ...out, level: "idle", word: "Not needed now" };
  if (quiet > FORGET_S * 1000) return { ...out, level: "warn", word: "Nothing today" };
  // Just connected: the next reading may be on its way.
  if (Date.now() - feedOpenedAt < 3000) return { ...out, level: "idle", word: "Connecting" };
  return { ...out, level: "bad", word: "Stopped sending" };
}

function advice(c) {
  if (!site) return `Check ${c.check} and ${c.program}.`;
  const p = device(c.program);
  if (age(p) === Infinity) return `Check ${c.check}, and that ${c.program} is running.`;
  if (age(p) > LATE_S) return `${c.program} has stopped checking in too, so check its computer and network first.`;
  if (!p.ok) return `${c.program} says: ${p.message || "something is wrong"}`;
  return `${c.program} is still running, so check ${c.check} first.`;
}

const during = kind => `during a ${kind === "pull" ? "pull" : `${kind} run`}`;

/** Which serial matters: the live event's, or else the newest. */
function engineSerial() {
  if (!site) return null;
  const kind = needed(ANY);
  const all = Object.values(site.engines).filter(Boolean);
  return (kind ? site.engines[kind] : all.sort((a, b) => age(a) - age(b))[0]) || null;
}

function cameraTrouble(d) {
  const list = Array.isArray(d?.details?.cameras) ? d.details.cameras : [];
  const off = list.filter(c => !c.connected).map(c => c.name);
  const idle = list.filter(c => c.connected && !c.recording).map(c => c.name);
  return [off.length && `Not connected: ${off.join(", ")}`,
    idle.length && needed(ANY) && `Not recording: ${idle.join(", ")}`].filter(Boolean).join(". ");
}

function alerts() {
  const out = [];
  const add = (level, title, text) => out.push({ level, title, text });

  if (feedOpen) for (const c of SENSORS) {
    const s = sensorState(c);
    if (s.level === "bad") add("bad", `${c.name} stopped sending ${ago(s.quiet)} ago, ${during(s.now)}`, advice(c));
    if (s.level === "warn") add("warn", `${c.name} has sent nothing today`, advice(c));
  }
  if (!site) return out;

  for (const kind of ANY) {
    const e = site.engines[kind];
    if (live[kind] && e && e.expected === false && age(e) < LATE_S) {
      add("bad", `Wrong engine for this ${kind === "pull" ? "pull" : "run"}`,
        `Serial ${e.serial} belongs to ${e.team_name}${team[kind] ? `, not ${team[kind]}` : ""}.`);
    }
  }
  const checked = [
    ...site.pylons.map(p => ({ item: p, name: `Pylon ${p.pylon_id}`, needs: ["durability"], lateS: PYLON_LATE_S,
      trouble: p.sensor_status && p.sensor_status !== "OK" && `Its sensor says: ${p.sensor_status}` })),
    ...[...OTHERS, { id: DONGLE, name: "Maneuverability dongle", needs: ["maneuverability"] },
      { id: "can_parse", name: "can_parse", needs: [] }, { id: "engine_decode", name: "engine_decode", needs: [] }]
      .map(o => ({ ...o, item: device(o.id) })),
    ...extras().map(d => ({ item: d, name: d.device, needs: [] })),
  ];
  for (const { item, name, needs, lateS, trouble } of checked) {
    if (!item) continue;
    const s = checkIn(item, needs, lateS);
    const now = needed(needs);
    if (s.late) {
      add(s.level, `${name} last checked in ${ago(s.s * 1000)} ago${now ? `, ${during(now)}` : ""}`,
        now || !needs.length ? "Check its power and network."
          : `Not needed right now, but ${needs.join(" and ")} needs it. Check its power and network.`);
    } else if (s.level === "good") {
      const words = [trouble, item.ok === false && (item.message || "It reports a problem"), cameraTrouble(item)].filter(Boolean);
      if (words.length) add(now ? "bad" : "warn", `${name} needs attention`, `${words.join(". ")}.`);
    }
  }
  return out.sort((a, b) => (b.level === "bad") - (a.level === "bad"));
}

/** Devices that check in but have no place of their own on this page. */
function extras() {
  const known = new Set([...OTHERS.map(o => o.id), ...SENSORS.map(c => c.program), DONGLE]);
  return site.devices.filter(d => !known.has(d.device) && !/^pylon/.test(d.device));
}

// ── Drawing ───────────────────────────────────────────────────────────────────

const box = (level, title, text) => el("div", { class: `box ${level}` }, el("strong", {}, title), text);

/** Replace what's inside only when it changed, so screen readers stay quiet. */
function show(node, ...children) {
  const fresh = el("div", {}, ...children);
  if (node.innerHTML !== fresh.innerHTML) node.replaceChildren(...fresh.childNodes);
}

function chart(c) {
  const [label, key, least] = c.chart;
  const now = Date.now();
  const data = (points[c.id] || []).filter(p => now - p[0] < CHART_MS && Number.isFinite(p[1][key]));
  if (!data.length) return null;
  const top = Math.max(least, ...data.map(p => p[1][key]));
  let path = "", before = 0;
  for (const [t, d] of data) {
    // Leave a hole where readings were missing.
    path += `${t - before > 2000 ? "M" : "L"}${(400 - (now - t) / CHART_MS * 400).toFixed(1)} ${(76 - Math.max(0, d[key]) / top * 70).toFixed(1)}`;
    before = t;
  }
  const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  svg.setAttribute("viewBox", "0 0 400 80");
  svg.setAttribute("preserveAspectRatio", "none");
  svg.setAttribute("aria-hidden", "true");
  const line = document.createElementNS("http://www.w3.org/2000/svg", "path");
  line.setAttribute("d", path);
  svg.append(line);
  return el("div", { class: "chart" }, `${label}, last 30 seconds. Top of the chart: ${num()(top)}`, svg);
}

function programBox(c) {
  if (!site) return box("idle", "Program unknown", c.program);
  const p = device(c.program), s = checkIn(p, c.needs);
  if (s.level === "good" && !p.ok) return box("bad", "Program has a problem", p.message || c.program);
  if (s.level === "good") return box("good", "Program running", `${c.program}, ${agoText(s.s)}`);
  if (s.s === Infinity) return box("idle", "Program doesn't check in", c.program);
  return box(s.level, "Program silent", `${c.program}, ${agoText(s.s)}`);
}

function engineBox() {
  const e = engineSerial();
  if (!e) return box("idle", "No engine identified", "No serial has been reported");
  if (age(e) > LATE_S) return box("idle", "No engine connected", `Last: ${e.team_name || e.serial}, ${agoText(age(e))}`);
  if (!e.team_name) return box("warn", "Unknown engine", `Serial ${e.serial} isn't assigned to a team`);
  const text = `Serial ${e.serial} belongs to ${e.team_name}`;
  if (e.expected === false) return box("bad", "Wrong engine", text);
  return box("good", e.expected ? "Right engine" : "Engine identified", text);
}

const cards = {};
for (const c of SENSORS) {
  cards[c.id] = el("section", { class: "sensor idle" });
  $("sensors").append(cards[c.id]);
}

function drawSensor(c) {
  const s = sensorState(c), d = reading[c.id] || {};
  const text = (key, format) => Number.isFinite(d[key]) ? format(d[key]) : null;
  const rate = (points[c.id] || []).filter(p => Date.now() - p[0] < QUIET_MS).length / (QUIET_MS / 1000);
  cards[c.id].className = `sensor ${s.level}${s.sending ? "" : " old"}`;
  show(cards[c.id],
    el("div", { class: "sensor-head" }, el("h2", {}, c.name), el("span", { class: "badge" }, s.word)),
    el("div", { class: "values" }, ...c.values.map(([name, key, unit, format]) =>
      el("div", {}, name, el("b", {}, text(key, format) ?? "–"), unit))),
    !s.sending && s.quiet !== Infinity && el("div", { class: "muted" }, `These are old values, from ${agoText(s.quiet / 1000)}.`),
    c.chart && chart(c),
    c.more && el("dl", { class: "more" }, ...c.more.map(([name, key, unit, format]) => {
      const v = text(key, format);
      return el("div", {}, el("dt", {}, name), el("dd", { class: v === null && "none" }, v === null ? "Not sent" : `${v} ${unit}`));
    })),
    c.id === "engine" && engineBox(),
    s.sending && c.note?.(d) && el("div", { class: "muted" }, c.note(d)),
    el("div", { class: "links" }, programBox(c),
      s.sending ? box("good", "Readings arriving", rate >= 1 ? `${Math.round(rate)} a second` : "Less than 1 a second")
        : box(s.level === "bad" ? "bad" : "idle", "No readings", s.quiet === Infinity ? "None so far" : `For ${ago(s.quiet)}`)));
}

const COLORS = { "255,0,0": "red", "0,255,0": "green", "0,0,255": "blue", "255,255,0": "yellow", "255,255,255": "white" };
function lightText(rgb) {
  if (!Array.isArray(rgb)) return "No light color set";
  if (rgb.every(v => !v)) return "Light off";
  const dot = el("span", { class: "dot" });
  dot.style.background = `rgb(${rgb.map(Number).join(",")})`;
  return el("span", {}, dot, `Showing ${COLORS[rgb.join(",")] || "another color"}`);
}

function drawPicos() {
  if (!site) return show($("picos"), "Loading…");
  const pico = (name, s, trouble, ...lines) => el("div", { class: `pico ${trouble && s.level === "good" ? "warn" : s.level}` },
    el("div", { class: "top" }, el("strong", {}, name),
      el("span", { class: "state" }, s.late ? `Late, ${ago(s.s * 1000)}` : trouble && s.level === "good" ? "Check it" : s.word)),
    ...lines.filter(Boolean).map(line => el("div", {}, line)));

  const dongle = device(DONGLE), e = site.engines.maneuverability;
  show($("picos"),
    ...site.pylons.map(p => {
      const s = checkIn(p, ["durability"], PYLON_LATE_S);
      const trouble = p.sensor_status && p.sensor_status !== "OK" && `Sensor: ${p.sensor_status}`;
      const pass = p.last_pass;
      return pico(`Pylon ${p.pylon_id}`, s, trouble, trouble,
        s.level === "good" ? lightText(p.light) : "Light unknown",
        pass ? `Last pass ${agoText(age(pass))}${pass.distance_cm != null ? `, ${(pass.distance_cm / 100).toFixed(1)} m away` : ""}` : "No passes yet");
    }),
    !site.pylons.length && el("div", { class: "pico idle" }, el("div", { class: "top" }, el("strong", {}, "Pylons"), el("span", { class: "state" }, "Not set up")), "None has reported yet"),
    pico("Maneuverability dongle", checkIn(dongle, ["maneuverability"]), dongle?.ok === false && dongle.message,
      dongle?.message,
      !e ? "No engine seen yet" : age(e) < LATE_S ? `Engine: ${e.team_name || `unknown, serial ${e.serial}`}` : `Last engine: ${e.team_name || e.serial}, ${agoText(age(e))}`));
}

function detailText(d) {
  const { cameras, disk_free_gb, scene, ...rest } = d.details || {};
  const words = [d.message, cameraTrouble(d)];
  if (Array.isArray(cameras)) words.push(`${cameras.filter(c => c.recording).length} of ${cameras.length} cameras recording`);
  if (disk_free_gb != null) words.push(`${num()(Number(disk_free_gb))} GB free`);
  if (scene) words.push(`Scene: ${scene}`);
  for (const [k, v] of Object.entries(rest)) if (typeof v !== "object") words.push(`${k.replaceAll("_", " ")}: ${v}`);
  if (d.version) words.push(`Version ${d.version}`);
  return words.filter(Boolean).join(". ");
}

function drawOthers() {
  if (!site) return;
  const rows = [...OTHERS.map(o => ({ ...o, d: device(o.id) })), ...extras().map(d => ({ name: d.device, needs: [], d }))];
  show($("others"), ...rows.map(({ name, needs, d }) => {
    const s = checkIn(d, needs);
    const trouble = s.level === "good" && (!d.ok || cameraTrouble(d));
    return el("tr", {}, el("th", { scope: "row" }, name),
      el("td", {}, el("span", { class: `state ${trouble ? "warn" : s.level}` }, trouble ? "Needs attention" : s.word)),
      el("td", {}, agoText(s.s)), el("td", {}, d ? detailText(d) : "It has never checked in"));
  }));
}

function draw() {
  setText($("link"), feedOpen ? "Live" : "Reconnecting");
  $("link").className = `link ${feedOpen ? "live" : "off"}`;
  const now = ANY.filter(kind => live[kind]);
  setText($("active"), now.length ? now.map(k => `${EVENTS[k]} live${team[k] ? `: ${team[k]}` : ""}`).join(". ") : "No run is live");

  const banner = $("banner");
  const text = !feedOpen && feedOpenedAt ? "This page lost its connection, so it can't tell what is working. Trying again."
    : siteProblem && siteProblem !== "login" ? siteProblem : "";
  banner.hidden = !text && siteProblem !== "login";
  if (siteProblem === "login") show(banner, "You are logged out. ", el("a", { href: window.IQS.loginUrl }, "Log in again"));
  else setText(banner, text);

  show($("alerts"), ...alerts().map(a => el("div", { class: `alert ${a.level}` }, el("strong", {}, a.title), el("span", {}, a.text))));
  SENSORS.forEach(drawSensor);
  drawPicos();
  drawOthers();
}

// ── Getting the data ──────────────────────────────────────────────────────────

async function ask() {
  try {
    const res = await fetch(window.IQS.devicesUrl, { signal: AbortSignal.timeout(8000) });
    if (res.status === 403) siteProblem = "login";
    else if (!res.ok) throw new Error(res.status);
    else { site = await res.json(); siteAt = Date.now(); siteProblem = ""; }
  } catch (_) {
    siteProblem = "The website isn't answering, so what is connected may be out of date.";
  }
  // Ages would keep growing and make every device look late.
  if (siteProblem && Date.now() - siteAt > 15000) site = null;
  setTimeout(ask, ASK_MS);
}

function connect() {
  feed = new EventSource(`${window.IQS.apiUrl}/api/stream`);
  feed.onopen = () => { feedOpen = true; feedOpenedAt = Date.now(); newConnection(); };
  feed.onerror = () => { feedOpen = false; };
  const on = (name, handle) => feed.addEventListener(name, e => {
    try { handle(JSON.parse(e.data) || {}); } catch (err) { console.warn(name, err); }
  });
  const readings = (name, id) => on(name, d => {
    if (d.exists === false) return;
    reading[id] = d;
    if (!readingArrived(id, d)) return;
    const now = Date.now();
    const list = points[id] ||= [];
    list.push([now, d]);
    while (now - list[0][0] > CHART_MS) list.shift();
  });
  readings("data", "sled");
  readings("load_toad", "load_toad");
  readings("engine_data", "engine");
  for (const [kind, status, info] of [["pull", "status", "info"],
    ["maneuverability", "man_status", "man_info"], ["durability", "dur_status", "dur_info"]]) {
    on(status, s => { live[kind] = s.status === 1; });
    on(info, i => { team[kind] = i.team_name; });
  }
}

setInterval(() => {
  if (feed.readyState === EventSource.CLOSED) connect();
  draw();
}, 500);
connect();
ask();
draw();
