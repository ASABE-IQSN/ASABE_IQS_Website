"use strict";
/* Switches tracking, and says which joystick moves what. A press asks for a change, and
   the page shows it as done only when camera control on site says so. */

const ASK_MS = 1000;
const ASK_SOON_MS = 200;    // while waiting for camera control
const WAIT_MS = 5000;       // then say that it hasn't answered
const LATE_S = 30;          // camera control checks in every 10 seconds

let site = null;            // the last answer from camerasUrl
let siteAt = 0;             // when it came
let siteProblem = "";
let waiting = null;         // { wanted, id, since } for the change that was asked for here
let failed = "";            // why the last change didn't work
let timer = 0;
const rows = { cameras: new Map(), joysticks: new Map() };

const age = item => item.age_s + (Date.now() - siteAt) / 1000;

async function get(url, options = {}) {
  const res = await fetch(url, { ...options, signal: AbortSignal.timeout(WAIT_MS) });
  if (res.status === 403) { siteProblem = "login"; throw new Error("login"); }
  return res;
}

async function ask() {
  clearTimeout(timer);
  try {
    const res = await get(window.IQS.camerasUrl);
    if (!res.ok) throw new Error(res.status);
    site = await res.json();
    siteAt = Date.now();
    siteProblem = "";
    checkAnswer();
  } catch (_) {
    if (siteProblem !== "login") siteProblem = "The website isn't answering, so what is shown may be wrong. Trying again.";
  }
  draw();
  clearTimeout(timer);
  timer = setTimeout(ask, waiting ? ASK_SOON_MS : ASK_MS);
}

/** See whether camera control has done what was asked. */
function checkAnswer() {
  if (!waiting || !waiting.id) return;
  const last = site.control?.details?.last_request;
  if (last && last.id >= waiting.id) {    // higher: someone else asked after us
    if (last.id === waiting.id && !last.ok) failed = `That didn't work: ${last.error}.`;
    waiting = null;
  } else if (Date.now() - waiting.since > WAIT_MS) {
    failed = "Camera control hasn't answered. What is shown below is what it last said.";
    waiting = null;
  }
}

async function change(wanted) {
  if (waiting) return;
  failed = "";
  waiting = { wanted, id: 0, since: Date.now() };
  draw();
  try {
    const res = await get(window.IQS.changeUrl, {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-CSRFToken": document.cookie.match(/csrftoken=([^;]+)/)?.[1] || "" },
      body: JSON.stringify(wanted),
    });
    const answer = await res.json();
    if (!res.ok) throw new Error(answer.error);
    waiting.id = answer.id;
  } catch (err) {
    waiting = null;
    if (err.message !== "login") failed = `Couldn't ask for that. ${err instanceof SyntaxError || err.name !== "Error" ? "Check your connection and try again." : err.message}`;
  }
  ask();
}

const cameras = () => (site?.control?.details?.targets || []).filter(t => "tracking" in t);
const trackAll = on => change({ tracking: Object.fromEntries(cameras().filter(c => c.can_track).map(c => [c.target, on])) });

/** Keep one row for each key, and only rebuild when the list changes, so nothing is
    replaced under a finger. */
function keepRows(id, keys, make) {
  const kept = rows[id];
  if (JSON.stringify([...kept.keys()]) === JSON.stringify(keys)) return kept;
  kept.clear();
  for (const key of keys) kept.set(key, make(key));
  $(id).replaceChildren(...[...kept.values()].map(r => r.row));
  return kept;
}

function makeRow(control) {
  const name = el("b"), note = el("small");
  return { name, note, control, row: el("div", { class: "row" }, el("div", {}, name, note), control) };
}

function drawCameras(usable) {
  const list = cameras();
  $("trackingPanel").hidden = !list.length;
  const kept = keepRows("cameras", list.map(c => c.target), target =>
    makeRow(el("button", { type: "button", class: "btn", onclick: () => change({ tracking: { [target]: !cameras().find(c => c.target === target)?.tracking } }) })));
  for (const c of list) {
    const { name, note, control } = kept.get(c.target);
    const asked = waiting?.wanted.tracking;
    const soon = !!asked && c.target in asked && asked[c.target] !== c.tracking;
    setText(name, c.name);
    setText(note, !c.connected ? `Not connected${c.problem ? `: ${c.problem}` : ""}`
      : !c.can_track ? `Can't follow the sled: ${c.why_not}`
        : c.taken_by ? `${c.taken_by} took over` : "");
    note.classList.toggle("bad", !c.connected);
    setText(control, soon ? "Changing…" : c.tracking ? "On" : "Off");
    control.setAttribute("aria-pressed", c.tracking);
    control.setAttribute("aria-label", `${c.name} follows the sled`);
    control.classList.toggle("waiting", soon);
    control.disabled = !usable || !!waiting || (!c.can_track && !c.tracking);
  }
  const able = list.filter(c => c.can_track);
  $("allOn").disabled = !usable || !!waiting || able.every(c => c.tracking);
  $("allOff").disabled = !usable || !!waiting || able.every(c => !c.tracking);
}

function drawJoysticks(usable) {
  const details = site.control?.details || {};
  const list = details.joysticks || [], targets = details.targets || [];
  $("stickPanel").hidden = !targets.length;
  if (!list.length) {
    rows.joysticks.clear();
    $("joysticks").replaceChildren(el("p", {}, "No joystick has been connected yet."));
    return;
  }
  const kept = keepRows("joysticks", list.map(j => j.name), name =>
    makeRow(el("select", { onchange: e => change({ joysticks: { [name]: e.target.value || null } }) })));
  for (const j of list) {
    const { name, note, control } = kept.get(j.name);
    const asked = waiting?.wanted.joysticks;
    const soon = !!asked && j.name in asked;
    setText(name, j.name);
    setText(note, j.connected ? "" : "Not connected");
    note.classList.toggle("bad", !j.connected);
    const options = [["", "Nothing"], ...targets.map(t => {
      const holder = list.find(o => o.target === t.target && o !== j);
      return [t.target, holder ? `${t.name} (${holder.name} has it)` : t.name];
    })];
    const key = JSON.stringify(options);
    if (control.dataset.options !== key) {
      control.dataset.options = key;
      control.replaceChildren(...options.map(([value, text]) => el("option", { value }, text)));
      control.value = "";
    }
    const value = (soon ? asked[j.name] : j.target) || "";
    if (control.value !== value) control.value = value;
    control.setAttribute("aria-label", `What ${j.name} moves`);
    control.classList.toggle("waiting", soon);
    control.disabled = !usable || !!waiting;
  }
}

function draw() {
  const control = site?.control;
  const late = control && age(control) > LATE_S;
  const good = control && control.ok && !late && !siteProblem;

  setText($("link"), good ? "Live" : site || siteProblem ? "Problem" : "Connecting");
  $("link").className = `link ${good ? "live" : site || siteProblem ? "off" : ""}`;

  const banner = $("banner");
  const trouble = siteProblem || (!site ? "" : !control ? "Camera control has never connected to the website."
    : late ? `Camera control was last heard from ${ago(age(control) * 1000)} ago, so what is shown may be wrong, and nothing can be changed here. The consoles on site may still work.`
      : !control.ok ? `${control.message || "Camera control reports a problem"}.` : "");
  const text = [failed, siteProblem === "login" ? "" : trouble].filter(Boolean).join(" ");
  banner.hidden = !text && siteProblem !== "login";
  if (siteProblem !== "login") setText(banner, text);
  else if (!banner.querySelector("a")) banner.replaceChildren("You are logged out. ", el("a", { href: window.IQS.loginUrl }, "Log in again"));

  if (!site) return;
  $("loading").hidden = true;
  const usable = !!control && !late && !siteProblem;
  drawCameras(usable);
  drawJoysticks(usable);
  const asked = site.asked;
  setText($("asked"), asked ? `Last change from this website: by ${asked.by}, ${ago(age(asked) * 1000)} ago.` : "");
}

$("allOn").addEventListener("click", () => trackAll(true));
$("allOff").addEventListener("click", () => trackAll(false));
ask();
