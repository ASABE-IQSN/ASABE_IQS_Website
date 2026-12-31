"use strict";
/* The "Up next" line on the announcer pages: who is next, and who has checked in. */

const UP_NEXT_COUNT = 5;

/** The first few runs to come, and any later ones that have checked in. */
function upNextRuns(data, kind) {
  const s = data.state[kind] || {};
  const left = data.runs[kind].filter((r) => ["SCHEDULED", "CHECKED_IN", "ON_DECK"].includes(r.state)
    && r.run_id !== s.run_id && (kind !== "pull" || r.hook_id === s.hook_id));
  const next = left.find((r) => r.run_id === s.next_run_id) || left.find((r) => r.state === "ON_DECK");
  const order = next ? [next, ...left.filter((r) => r !== next)] : left;
  return order.filter((r, i) => i < UP_NEXT_COUNT || r.checked_in);
}

function watchUpNext(es, kind) {
  const list = document.getElementById("upNext");
  let seq = null;
  let asking = false;
  let again = false;

  async function refresh() {
    if (asking) { again = true; return; }
    asking = true;
    try {
      do {
        again = false;
        const res = await fetch("/live/api/state/runs", { credentials: "same-origin", cache: "no-store" });
        if (!res.ok) break;
        const data = await res.json();
        seq = data.state.seq;
        const runs = upNextRuns(data, kind);
        list.replaceChildren(...runs.map((r) => {
          const item = document.createElement("li");
          item.className = r.checked_in ? "here" : "";
          const mark = document.createElement("small");
          mark.textContent = r.checked_in ? "✓ Checked in" : "Not checked in";
          item.append(r.team_name, " ", mark);
          return item;
        }));
        if (!runs.length) list.textContent = "Nobody";
      } while (again);
    } catch (_) {
      // Tried again below
    } finally {
      asking = false;
    }
  }
  es.addEventListener("run_state", (e) => { if (JSON.parse(e.data).seq !== seq) refresh(); });
  // The admin can change runs too, and the live feed can drop.
  setInterval(() => { if (!document.hidden) refresh(); }, 20000);
  refresh();
}
