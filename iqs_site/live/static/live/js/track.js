"use strict";
/* What the live feed says about the current runs: whether they are running, how long
   a maneuverability run has taken, and who leads.

   watchTrack tells a page whether the current run is running, held or stopped.

   Two messages say so: the website's run_state, and the older status message,
   which the on-site software also sends and which can't say "held". So the older
   one decides, and "held" is used only while run_state agrees with it. */

const TRACK_LABELS = { running: "Running", held: "On hold", stopped: "Not running" };

// kind: "pull", "maneuverability" or "durability".
// show(track, state) is called on every update. state is like "COMPLETED", or null
// if the website isn't the one running this.
function watchTrack(es, kind, show) {
  const [event, idField] = {
    pull: ["status", "pull_id"],
    maneuverability: ["man_status", "run_id"],
    durability: ["dur_status", "run_id"],
  }[kind];
  // What the older message says during a hold. Matches _old_status in run_state.py
  const heldStatus = kind === "pull" ? 0 : 1;
  let old = null;
  let run = null;

  function update() {
    if (!old || old.status === undefined) return;
    const same = run && run.run_id === old[idField];
    const held = same && run.track === "held" && old.status === heldStatus;
    show(held ? "held" : old.status === 1 ? "running" : "stopped", same ? run.state : null);
  }
  es.addEventListener(event, (e) => { old = JSON.parse(e.data); update(); });
  es.addEventListener("run_state", (e) => { run = JSON.parse(e.data)[kind]; update(); });
}

// How long the current maneuverability run has taken, from the start and end that
// run control saved, so it matches the clock there. show(seconds) is called on every
// change and four times a second during the run. seconds is null when there is no
// time: before the start, or when the website isn't the one running this.
function watchRunTime(es, show) {
  let old = null;
  let run = null;
  let offset = 0;  // server time minus this computer's time, in ms

  function update() {
    if (!run || !run.started_at || !old || run.run_id !== old.run_id) return show(null);
    const end = run.ended_at || (Date.now() + offset) / 1000;
    show(Math.max(0, Math.floor(end - run.started_at)));
  }
  es.addEventListener("man_status", (e) => { old = JSON.parse(e.data); update(); });
  es.addEventListener("run_state", (e) => { run = JSON.parse(e.data).maneuverability; update(); });
  setInterval(() => { if (run && run.started_at && !run.ended_at) update(); }, 250);

  // A computer with a wrong clock must still show the right time.
  fetch("/live/api/state", { cache: "no-store" }).then((res) => {
    const date = Date.parse(res.headers.get("Date") || "");
    // The header has whole seconds, so ignore small differences.
    if (date && Math.abs(date - Date.now()) > 1500) offset = date - Date.now();
    update();
  }).catch(() => {});
}

// The top five on the current hook. show({hook_id, hook_name, leaders}) is called with
// every answer. The live feed also has a list, but it is made when a pull starts or
// ends, and a pull's distance is saved a while after that. So this asks again every
// few seconds.
const LEADERS_EVERY_MS = 10000;

function watchHookLeaders(es, show) {
  let pull = null;   // the older status message
  let state = null;
  let asked = "";
  let count = 0;

  // run_state knows the hook as soon as an operator picks it. If the status message is
  // newer, the on-site software may be running the pulls, so go by its pull instead.
  function query() {
    const hook = state && state.pull && state.pull.hook_id;
    if (hook && (!pull || pull.pull_id === state.pull.run_id || state.ts > (pull.ts || 0))) {
      return `hook_id=${hook}`;
    }
    return pull && pull.pull_id ? `pull_id=${pull.pull_id}` : "";
  }
  async function ask() {
    const now = asked = query();
    if (!now) return;
    const mine = ++count;
    try {
      const res = await fetch(`/live/api/hook_leaders?${now}`, { cache: "no-store" });
      if (!res.ok) return;
      const answer = await res.json();
      if (mine === count) show(answer);  // else a newer question is out
    } catch (_) { /* keep the last list, and ask again soon */ }
  }
  const changed = () => { if (query() !== asked) ask(); };
  es.addEventListener("status", (e) => { pull = JSON.parse(e.data); changed(); });
  es.addEventListener("run_state", (e) => { state = JSON.parse(e.data); changed(); });
  setInterval(ask, LEADERS_EVERY_MS);
}

// The top five in durability, by laps. show({leaders}) is called with every answer.
function watchDurabilityLeaders(show) {
  async function ask() {
    try {
      const res = await fetch("/live/api/durability_leaders", { cache: "no-store" });
      if (res.ok) show(await res.json());
    } catch (_) { /* keep the last list, and ask again soon */ }
  }
  ask();
  setInterval(ask, LEADERS_EVERY_MS);
}
