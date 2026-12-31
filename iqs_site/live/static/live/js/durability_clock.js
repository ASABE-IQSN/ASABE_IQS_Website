"use strict";
/* The durability clock, for any page that shows it.

   The website's clock counts for the run it has selected. For any other run, the
   on-site clock (dur_clock) does. show(seconds, running) is called on every change
   and about four times a second while the website's clock runs. */
function watchDurabilityClock(es, show) {
  let old = null;      // the on-site clock
  let status = null;
  let run = null;
  let offset = 0;      // server time minus this computer's time, in ms

  function update() {
    if (run && run.clock && status && run.run_id === status.run_id) {
      const c = run.clock;
      const left = c.remaining_s - (c.running ? (Date.now() + offset) / 1000 - c.as_of : 0);
      show(Math.ceil(Math.min(Math.max(left, 0), c.remaining_s)), c.running && left > 0);
    } else if (old && Number.isFinite(Number(old.time_remaining ?? NaN))) {
      show(Math.max(0, Math.ceil(Number(old.time_remaining))), !!old.clock_running);
    }
  }
  es.addEventListener("dur_clock", (e) => { old = JSON.parse(e.data); update(); });
  es.addEventListener("dur_status", (e) => { status = JSON.parse(e.data); update(); });
  es.addEventListener("run_state", (e) => { run = JSON.parse(e.data).durability; update(); });
  setInterval(() => { if (run && run.clock && run.clock.running) update(); }, 250);

  // A computer with a wrong clock must still show the right time left.
  fetch("/live/api/state", { cache: "no-store" }).then((res) => {
    const date = Date.parse(res.headers.get("Date") || "");
    // The header has whole seconds, so ignore small differences.
    if (date && Math.abs(date - Date.now()) > 1500) offset = date - Date.now();
    update();
  }).catch(() => {});
}
