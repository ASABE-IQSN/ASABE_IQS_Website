"use strict";
/* Tells a page whether the current run is running, held or stopped.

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
