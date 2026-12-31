"use strict";
/* Engines: put each engine on the tractor it's in. The website finds the team from
   that, so the dongle, run control and the sensors page know whose engine they see. */

const ASK_MS = 3000;
const LATE_S = 30;  // an engine is reported every 10 seconds
const PLACES = { pull: "the pull", maneuverability: "maneuverability", durability: "durability" };

let data = null;    // the answer from enginesUrl
let dataAt = 0;     // when it came
let asked = 0;      // the newest question, so that an older answer is dropped
const rows = {};    // serial -> its row on the page, kept so that an open list isn't closed

const age = e => e.age_s == null ? Infinity : e.age_s + (Date.now() - dataAt) / 1000;
const label = t => `${t.teams.join(" and ")}, ${t.name}`;

function whereText(e) {
  const place = PLACES[e.location] || e.location;
  if (e.age_s == null) return "Not seen lately";
  return age(e) < LATE_S ? `Connected at ${place}` : `Last seen at ${place}, ${ago(age(e) * 1000)} ago`;
}

function banner(text, withLogin = false) {
  $("banner").hidden = !text;
  if (withLogin) $("banner").replaceChildren(text, " ", el("a", { href: window.IQS.loginUrl }, "Log in again"));
  else setText($("banner"), text);
}

// ── Drawing ───────────────────────────────────────────────────────────────────

function makeRow() {
  return { node: el("li", { class: "engine" }), where: el("span"), open: false, choice: "", busy: false, problem: "" };
}

function drawRow(row, e) {
  setText(row.where, whereText(e));
  row.where.className = `where ${age(e) < LATE_S ? "here" : ""}`;

  // Everything else stays as it is until it changes, or it would close an open list.
  const drawn = JSON.stringify([e.serial, e.tractor_id, e.last_tractor, data.tractors, row.open, row.busy, row.problem]);
  if (row.drawn === drawn) return;
  row.drawn = drawn;

  const on = data.tractors.find(t => t.tractor_id === e.tractor_id);
  const top = el("div", { class: "top" }, el("span", { class: "serial" }, e.serial), row.where);
  const problem = row.problem && el("p", { class: "problem", role: "alert" }, row.problem);
  if (on && !row.open) {
    row.node.replaceChildren(el("div", { class: "known" },
      el("div", {}, top, el("div", { class: "on" }, label(on))),
      el("button", { type: "button", class: "btn", "aria-label": `Change the tractor of ${e.serial}`,
                     onclick: () => { row.open = true; row.choice = ""; draw(); row.node.querySelector("select").focus(); } }, "Change")));
    return;
  }
  const save = el("button", { type: "button", class: "btn go", disabled: row.busy || !row.choice,
                              onclick: () => assign(row, e.serial) }, row.busy ? "Saving…" : "Assign");
  const select = el("select", {
    disabled: row.busy, "aria-label": `Tractor for ${e.serial}`,
    onchange: ev => { row.choice = ev.target.value; save.disabled = !row.choice; },
  }, el("option", { value: "" }, "Choose a tractor"),
  ...data.tractors.filter(t => t !== on).map(t => el("option", { value: t.tractor_id }, label(t))));
  select.value = row.choice;
  if (select.selectedIndex < 0) { select.value = row.choice = ""; save.disabled = true; }
  row.node.replaceChildren(...[top,
    on && el("div", { class: "on" }, `Now on ${label(on)}`),
    e.last_tractor && el("div", { class: "on" }, `Last on ${e.last_tractor}, which isn't at this event`),
    el("div", { class: "pick" }, select, save,
      on ? el("button", { type: "button", class: "btn", disabled: row.busy,
                          onclick: () => { row.open = false; row.problem = ""; draw(); } }, "Cancel") : null),
    problem].filter(Boolean));
}

/** Put the rows in order, moving only those out of place. Moving one closes its list. */
function place(list, engines) {
  const nodes = engines.map(e => rows[e.serial].node);
  for (const old of [...list.children]) if (!nodes.includes(old)) old.remove();
  nodes.forEach((node, i) => { if (list.children[i] !== node) list.insertBefore(node, list.children[i] || null); });
}

function draw() {
  if (!data) return;
  for (const e of data.engines) drawRow(rows[e.serial] ||= makeRow(), e);
  for (const serial of Object.keys(rows)) if (!data.engines.some(e => e.serial === serial)) delete rows[serial];

  const connected = e => age(e) < LATE_S ? 0 : 1;
  const sorted = [...data.engines].sort((a, b) => connected(a) - connected(b) || a.serial.localeCompare(b.serial));
  const unknown = sorted.filter(e => !e.tractor_id), known = sorted.filter(e => e.tractor_id);
  place($("unknown"), unknown);
  place($("known"), known);
  $("noUnknown").hidden = unknown.length > 0;
  setText($("noUnknown"), "Every engine seen lately is on a tractor.");
  if (!data.engines.some(e => e.age_s != null)) setText($("noUnknown"), "No engine has been seen lately.");
  $("noKnown").hidden = known.length > 0;
  setText($("noKnown"), "No engine is on a tractor at this event yet.");
  $("missing").hidden = !data.event_id;
  if (data.event_id) $("missing").querySelector("a").href = window.IQS.enrollmentUrl.replace("/0/", `/${data.event_id}/`);
}

// ── Talking to the website ────────────────────────────────────────────────────

async function refresh() {
  const mine = ++asked;
  try {
    const res = await fetch(window.IQS.enginesUrl, { signal: AbortSignal.timeout(8000) });
    if (res.status === 403) { banner("You are logged out.", true); return; }
    if (!res.ok) throw new Error(res.status);
    const answer = await res.json();
    if (mine !== asked) return;
    data = answer;
    dataAt = Date.now();
    banner(data.event_id ? "" : "There is no active event, so engines can't be assigned.");
  } catch (_) {
    if (mine === asked) banner("The website isn't answering. What you see may be old.");
  }
  draw();
}

const csrf = () => document.cookie.split("; ").find(c => c.startsWith("csrftoken="))?.split("=")[1] ?? "";

async function assign(row, serial) {
  row.busy = true;
  row.problem = "";
  draw();
  try {
    const res = await fetch(window.IQS.assignUrl, {
      method: "POST", signal: AbortSignal.timeout(10000),
      headers: { "Content-Type": "application/json", "X-CSRFToken": csrf() },
      body: JSON.stringify({ serial, tractor_id: Number(row.choice) }),
    });
    const body = await res.json().catch(() => ({}));
    if (res.ok) { row.open = false; row.choice = ""; } else row.problem = body.error || "That didn't save. Reload the page and try again.";
  } catch (_) {
    row.problem = "No answer, so it may not have saved. Check the engine's tractor before trying again.";
  }
  await refresh();
  row.busy = false;
  draw();
}

async function loop() {
  await refresh();
  setTimeout(loop, ASK_MS);
}
setInterval(draw, 1000);
loop();
