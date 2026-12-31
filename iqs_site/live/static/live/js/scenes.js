"use strict";
/* Changes the scene in the stream OBS. A press asks for a scene, and the page shows
   it as on only when OBS says so. */

const ASK_MS = 1000;
const ASK_SOON_MS = 200;    // while waiting for OBS to change
const WAIT_MS = 5000;       // then say that OBS hasn't answered
const GIVE_UP_MS = 20000;   // by now a late change isn't coming
const LATE_S = 30;          // the program beside OBS checks in every 10 seconds

let site = null;            // the last answer from scenesUrl
let siteAt = 0;             // when it came
let siteProblem = "";
let waiting = null;         // { scene, id, since } for the change that was asked for here
let failed = "";            // why the last change didn't work
let unanswered = null;      // { scene, since } that OBS never confirmed. It may still come
let timer = 0;
const buttons = new Map();  // scene -> its button

const age = item => item.age_s + (Date.now() - siteAt) / 1000;

async function get(url, options = {}) {
  const res = await fetch(url, { ...options, signal: AbortSignal.timeout(WAIT_MS) });
  if (res.status === 403) { siteProblem = "login"; throw new Error("login"); }
  return res;
}

async function ask() {
  clearTimeout(timer);
  try {
    const res = await get(window.IQS.scenesUrl);
    if (!res.ok) throw new Error(res.status);
    site = await res.json();
    siteAt = Date.now();
    siteProblem = "";
    checkAnswer();
  } catch (_) {
    if (siteProblem !== "login") siteProblem = "The website isn't answering, so the scene shown may be wrong. Trying again.";
  }
  draw();
  clearTimeout(timer);
  timer = setTimeout(ask, waiting ? ASK_SOON_MS : ASK_MS);
}

/** See whether OBS has done what was asked. */
function checkAnswer() {
  if (unanswered && (site.obs?.details?.scene === unanswered.scene || Date.now() - unanswered.since > GIVE_UP_MS)) {
    failed = "";
    unanswered = null;
  }
  if (!waiting || !waiting.id) return;
  const last = site.obs?.details?.last_request;
  if (last && last.id >= waiting.id) {    // higher: someone else asked after us
    if (last.id === waiting.id && !last.ok) failed = `Couldn't change to ${waiting.scene}: ${last.error}.`;
    waiting = null;
  } else if (Date.now() - waiting.since > WAIT_MS) {
    unanswered = waiting;
    failed = `OBS hasn't answered. It may still change to ${waiting.scene}.`;
    waiting = null;
  }
}

function post(url, body) {
  return get(url, {
    method: "POST",
    headers: { "Content-Type": "application/json", "X-CSRFToken": document.cookie.match(/csrftoken=([^;]+)/)?.[1] || "" },
    body: JSON.stringify(body),
  });
}

/** What went wrong, in words for the operator. */
const reason = err => err instanceof SyntaxError || err.name !== "Error" ? "Check your connection and try again." : err.message;

async function press(scene) {
  if (waiting || scene === site?.obs?.details?.scene) return;
  failed = "";
  unanswered = null;
  waiting = { scene, id: 0, since: Date.now() };
  draw();
  try {
    const res = await post(window.IQS.changeUrl, { scene });
    const answer = await res.json();
    if (!res.ok) throw new Error(answer.error);
    waiting.id = answer.id;
  } catch (err) {
    waiting = null;
    if (err.message !== "login") failed = `Couldn't ask for ${scene}. ${reason(err)}`;
  }
  ask();
}

// ── Changing by itself during a pull ──────────────────────────────────────────

const form = $("ruleForm");
let edited = false;         // the form has changes that aren't saved
let saving = false;

async function saveRule(changes) {
  if (saving) return;
  saving = true;
  failed = "";
  drawRule();
  try {
    const res = await post(window.IQS.ruleUrl, changes);
    const answer = await res.json();
    if (!res.ok) throw new Error(answer.error);
    site.rule = answer.rule;
    if (!("on" in changes)) edited = false;
  } catch (err) {
    if (err.message !== "login") failed = `Couldn't save the automatic changes. ${reason(err)}`;
  }
  saving = false;
  draw();
}

$("auto").addEventListener("click", () => saveRule({ on: !site.rule.on }));
form.addEventListener("input", () => { edited = true; drawRule(); });
form.addEventListener("submit", e => {
  e.preventDefault();
  const values = Object.fromEntries(new FormData(form));
  saveRule({ ...values, distance_ft: Number(values.distance_ft) });
});

function drawRule() {
  const rule = site?.rule;
  if (!rule) return;
  const scenes = site.obs?.details?.scenes || [];
  $("auto").disabled = saving;
  $("auto").setAttribute("aria-pressed", rule.on);
  setText($("auto"), rule.on ? "Automatic: on" : "Automatic: off");
  const missing = [...new Set([rule.waiting_scene, rule.start_scene, rule.far_scene])].filter(s => s && scenes.length && !scenes.includes(s));
  setText($("autoText"), [
    rule.on ? "The scene changes by itself at each step below. A scene you press stays until the next step." : "The scene only changes when someone presses one.",
    rule.on && !site.rules_running && "It isn't working right now, because the program on the server that does this isn't running.",
    missing.length && `OBS has no scene called ${missing.join(" or ")}, so ${missing.length > 1 ? "those steps do" : "that step does"} nothing.`,
  ].filter(Boolean).join(" "));

  $("saveRule").hidden = !edited;
  $("saveRule").disabled = saving;
  for (const name of ["waiting_scene", "start_scene", "far_scene"]) {
    const select = form.elements[name], value = edited ? select.value : rule[name];
    const names = [...new Set(["", ...scenes, rule[name], value])];
    if (JSON.stringify([...select.options].map(o => o.value)) !== JSON.stringify(names)) {
      select.replaceChildren(...names.map(s => el("option", { value: s }, !s ? "Don't change" : scenes.length && !scenes.includes(s) ? `${s} (not in OBS)` : s)));
    }
    if (select.value !== value) select.value = value;
  }
  const distance = form.elements.distance_ft;
  if (!edited && distance.value !== String(rule.distance_ft)) distance.value = rule.distance_ft;
}

function draw() {
  const obs = site?.obs, details = obs?.details || {};
  const late = obs && age(obs) > LATE_S;
  const good = obs && obs.ok && !late && !siteProblem;

  setText($("link"), good ? "Live" : site || siteProblem ? "Problem" : "Connecting");
  $("link").className = `link ${good ? "live" : site || siteProblem ? "off" : ""}`;

  const banner = $("banner");
  const trouble = siteProblem || (!site ? "" : !obs ? "The program beside OBS has never connected to the website."
    : late ? `The program beside OBS was last heard from ${ago(age(obs) * 1000)} ago, so the scene shown may be wrong. Check that computer and its internet.`
      : !obs.ok ? `${obs.message || "The program beside OBS reports a problem"}.` : "");
  const text = [failed, siteProblem === "login" ? "" : trouble].filter(Boolean).join(" ");
  banner.hidden = !text && siteProblem !== "login";
  if (siteProblem !== "login") setText(banner, text);
  else if (!banner.querySelector("a")) banner.replaceChildren("You are logged out. ", el("a", { href: window.IQS.loginUrl }, "Log in again"));

  if (!site) return;
  drawRule();
  const scenes = details.scenes || [];
  $("now").hidden = !details.scene;
  if (details.scene && $("now").dataset.scene !== `${late} ${details.scene}`) {
    $("now").dataset.scene = `${late} ${details.scene}`;
    $("now").replaceChildren(late ? "Last known scene: " : "On now: ", el("b", {}, details.scene));
  }

  // Only when the list changes, so a button isn't replaced under a finger.
  if (JSON.stringify([...buttons.keys()]) !== JSON.stringify(scenes)) {
    buttons.clear();
    for (const scene of scenes) {
      buttons.set(scene, el("button", { type: "button", class: "scene", onclick: () => press(scene) }, el("span", {}, scene), el("small")));
    }
    $("scenes").replaceChildren(...buttons.values());
  }
  $("scenes").classList.toggle("old", !good);
  for (const [scene, button] of buttons) {
    const on = scene === details.scene, soon = waiting?.scene === scene;
    button.classList.toggle("on", on);
    button.classList.toggle("waiting", soon);
    button.setAttribute("aria-pressed", on);
    setText(button.lastChild, soon ? "Changing…" : on ? (late ? "Last known" : "On now") : "");
  }

  const asked = site.asked;
  setText($("asked"), asked ? `Last change from this website: ${asked.scene}, ${asked.by === "automatic" ? "by itself" : `by ${asked.by}`}, ${ago(age(asked) * 1000)} ago.` : "");
}

ask();
