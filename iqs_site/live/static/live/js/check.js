"use strict";
/* Pre-event check: one line for each thing the event needs. The website works out
   what is ready (live/health.py). */

const ASK_MS = 3000;
let checks = null;
let answeredAt = 0;
let problem = "";
let drawn = "";

function draw() {
  const banner = $("banner");
  banner.hidden = !problem;
  if (problem === "login") {
    banner.replaceChildren("You are logged out. ", el("a", { href: window.IQS.loginUrl }, "Log in again"));
  } else setText(banner, problem);

  // Old answers must not look like a pass.
  if (problem && Date.now() - answeredAt > 15000) checks = null;
  const text = JSON.stringify(checks);
  if (text === drawn) return;
  drawn = text;

  const summary = $("summary");
  if (!checks) {
    summary.className = "summary";
    setText(summary, "Can't check right now");
    $("groups").replaceChildren();
    return;
  }
  const bad = checks.filter(c => !c.ok).length;
  summary.className = `summary ${bad ? "bad" : "good"}`;
  setText(summary, bad ? `${bad} of ${checks.length} not ready` : `All ${checks.length} ready`);
  $("groups").replaceChildren(...[...new Set(checks.map(c => c.group))].map(group =>
    el("section", { class: "panel" }, el("h2", {}, group),
      el("ul", {}, ...checks.filter(c => c.group === group).map(c =>
        el("li", { class: c.ok ? "ok" : "" },
          el("span", { class: "mark" }, c.ok ? "✓ Ready" : "✗ Not ready"),
          el("strong", {}, c.name), el("span", { class: "reason" }, c.reason)))))));
}

async function ask() {
  try {
    const res = await fetch(window.IQS.healthUrl, { cache: "no-store", signal: AbortSignal.timeout(8000) });
    if (res.status === 403) problem = "login";
    else if (!res.ok) throw new Error(res.status);
    else { checks = (await res.json()).checks; answeredAt = Date.now(); problem = ""; }
  } catch (_) {
    problem = "The website isn't answering. Trying again.";
  }
  draw();
  setTimeout(ask, ASK_MS);
}

ask();
