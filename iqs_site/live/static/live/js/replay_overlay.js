"use strict";
/* The overlay page as a replay's own overlay, at /live/overlay?replay=1#key=<device key>.

   The replay server sends its clock on every change, and once a second while playing.
   This page counts on by itself in between, and shows the run's saved readings at that
   moment in the same cards as the live overlay (live_overlay.js, which also has the
   cards' functions used here). The messages are in the mega repo's
   docs/spec/interfaces.md, under Replay. */

const REPLAY_DRAW_MS = 50;
const REPLAY_CHART_POINTS = 600;
const REPLAY_QUIET_MS = 15000;  // the feed says something every 5 seconds
const REPLAY_RETRY_MS = 2000;

// ── The feed ──────────────────────────────────────────────────────────────────

// Not an EventSource: that can't send a key, except in the address, where it would end
// up in the server's logs. For the same reason, the key is after the # of this page.
function replayFeed(n) {
  const es = new EventTarget();
  const key = new URLSearchParams(location.hash.slice(1)).get("key") || "";

  async function read() {
    const stop = new AbortController();
    let timer;
    const heard = () => { clearTimeout(timer); timer = setTimeout(() => stop.abort(), REPLAY_QUIET_MS); };
    heard();
    try {
      const res = await fetch(`${window.IQS.apiUrl}/api/replay/${n}/stream`,
        { headers: { "X-Ingest-Key": key }, cache: "no-store", signal: stop.signal });
      if (!res.ok) throw new Error(`the live API answered ${res.status}`);
      const reader = res.body.pipeThrough(new TextDecoderStream()).getReader();
      for (let text = ""; ;) {
        const { done, value } = await reader.read();
        if (done) return;
        heard();
        const messages = (text + value).split("\n\n");
        text = messages.pop();
        for (const m of messages) {
          const name = /^event: (.*)$/m.exec(m), data = /^data: (.*)$/m.exec(m);
          if (name && data) es.dispatchEvent(new MessageEvent(name[1], { data: data[1] }));
        }
      }
    } finally {
      clearTimeout(timer);
      stop.abort();
    }
  }
  (async () => {
    for (;;) {
      try { await read(); } catch (err) { console.warn("Replay feed:", err); }
      await new Promise((resolve) => setTimeout(resolve, REPLAY_RETRY_MS));
    }
  })();
  return es;
}

// ── The run ───────────────────────────────────────────────────────────────────

/** How many of the sorted `times` are at or before t. */
function countUntil(times, t) {
  let low = 0, high = times.length;
  while (low < high) {
    const mid = (low + high) >> 1;
    if (times[mid] <= t) low = mid + 1; else high = mid;
  }
  return low;
}

/** Fill each reading that is missing with the one before it, as the live cards do. */
function fillGaps(samples) {
  for (const [name, values] of Object.entries(samples)) {
    if (name === "t") continue;
    for (let i = 1; i < values.length; i++) values[i] ??= values[i - 1];
  }
  return samples;
}

function startReplay(n) {
  let clock = null;
  let run = null;      // the website's answer for the run on the clock, or null
  let wanted = "";     // which run that is, such as "pull/1204"
  let timer = null;
  let drawn = "";

  async function load(name, wait = 3000) {
    let answer = null;
    try {
      const res = await fetch(`/api/v1/replay/${name}/`, { cache: "no-store", signal: AbortSignal.timeout(10000) });
      if (res.ok) answer = await res.json();
    } catch (err) { console.warn("Replay data:", err); }
    if (name !== wanted) return;  // another run was loaded meanwhile
    if (answer) {
      fillGaps(answer.samples);
      run = answer;
      drawn = "";
      setUpCharts();
      handleTractorInfo(run);
    }
    // A run that has just ended still gets readings.
    if (!run || !run.complete) timer = setTimeout(load, wait, name, Math.min(wait * 1.5, 60000));
  }

  /** Seconds from the start of the run, for the picture on screen now. */
  function moment() {
    const since = clock.playing ? Math.max(0, Date.now() / 1000 - clock.ts) : 0;
    const t = clock.t + since * clock.speed;
    // The clips may count from another start than the website, such as in an old run.
    return clock.started_at && run && run.started_at ? t + clock.started_at - run.started_at : t;
  }

  /** Axes for the whole run, so they stay put while the line is drawn. */
  function setUpCharts() {
    const s = run.samples;
    const top = (values) => values.reduce((a, b) => Math.max(a, b ?? 0), 0);
    const fit = (c, axes) => {
      if (!c) return;
      for (const [axis, values] of Object.entries(axes)) {
        c.options.scales[axis].suggestedMax = top(values);
        if (axis !== "x") c.options.scales[axis].bounds = "ticks";  // end on a round number
      }
    };
    if (run.run_type === "pull") fit(chart, { x: s.distance, ySpeed: s.speed_mph, yForce: s.force });
    if (run.run_type === "durability") fit(durChart, { x: s.t, ySpeed: s.speed_mph, yPressure: s.pressure });
  }

  function drawChart(c, xs, lines, count) {
    if (!c) return;
    const step = Math.ceil(xs.length / REPLAY_CHART_POINTS) || 1;
    const shown = [];
    for (let i = 0; i < count; i += step) shown.push(i);
    if (count && (count - 1) % step) shown.push(count - 1);  // so the line ends at this moment
    c.data.datasets.forEach((d, k) => {
      d.data = lines[k] ? shown.filter((i) => xs[i] != null && lines[k][i] != null)
        .map((i) => ({ x: xs[i], y: lines[k][i] })) : [];
    });
    c.update("none");
  }

  function draw() {
    if (!clock) return;
    const t = moment();
    const type = run && run.run_type;
    const s = run ? run.samples : { t: [] };
    const count = countUntil(s.t, t);
    const end = run && run.ended_at ? run.ended_at - run.started_at : Infinity;
    const seconds = Math.floor(Math.max(0, Math.min(t, end)));
    const now = `${wanted} ${count} ${type === "maneuverability" ? seconds : ""}`;
    if (now === drawn) return;
    drawn = now;

    // The reading at this moment. Before the first one, nothing has moved yet.
    const at = (name, digits, before = 0) => {
      if (!s.t.length || !s[name]) return "—";
      const value = count ? s[name][count - 1] : before;
      return value == null ? "—" : value.toFixed(digits);
    };
    const about = (kind, name) => (type === kind && run[name]) || "—";
    const number = (kind) => (type === kind && run.team_number ? `#${run.team_number}` : "");

    setField("team_name", about("pull", "team_name"));
    setField("team_number", type === "pull" ? run.team_number || "" : "");
    setField("hook_name", about("pull", "hook_name"));
    setField("speed", type === "pull" ? at("speed_mph", 1) : "—");
    setField("distance", at("distance", 1));
    setField("force", at("force", 0));
    drawChart(chart, s.distance || [], [s.speed_mph, s.force], type === "pull" ? count : 0);

    const durSpeed = type === "durability" ? at("speed_mph", 1) : "—";
    setDurField("team_name", about("durability", "team_name"));
    setDurField("team_number", number("durability"));
    setDurField("tractor_name", about("durability", "tractor_name"));
    setDurField("speed", durSpeed);
    setDurField("pressure", at("pressure", 1));
    setDurField("current_lap", at("lap_count", 0));
    const left = at("time_remaining", 3, null);
    setDurField("time_remaining", left === "—" ? left : fmtClock(Math.ceil(left)));
    setField("lt_speed", durSpeed);
    setField("lt_drive_pressure", at("pressure", 1));
    drawChart(durChart, s.t, [s.speed_mph, s.pressure], type === "durability" ? count : 0);

    setManField("team_name", about("maneuverability", "team_name"));
    setManField("team_number", number("maneuverability"));
    setManField("tractor_name", about("maneuverability", "tractor_name"));
    setManField("time", type === "maneuverability" && run.started_at ? fmtClock(seconds) : "—");
  }

  // The same cards as live, in other words where they would claim to be live.
  document.querySelector("#pullHud .title").textContent = "Pull";
  document.querySelector("#ocTractorCard .tc-badge").textContent = "Replay";
  document.querySelectorAll(".chart-card .small").forEach((el) => { el.textContent = "Replay"; });
  setStatus("neutral", "Replay");
  setDurStatus("neutral", "Replay");
  setManStatus("neutral", "Replay");
  // What the live chart calls power isn't horsepower, so it is left out here.
  if (durChart) {
    durChart.data.datasets.pop();
    delete durChart.options.scales.yPower;
    durChart.update("none");
    document.querySelector("#durChartCard .chart-title").textContent = "Speed & Pressure vs Time";
  }

  const es = window.IQS.embed ? embeddedFeed() : replayFeed(n);
  es.addEventListener("overlay_toggle", (e) => applyOverlayToggle(JSON.parse(e.data)));
  es.addEventListener("clock", (e) => {
    clock = JSON.parse(e.data);
    const name = `${clock.run_type}/${clock.run_id}`;
    if (name !== wanted) {
      wanted = name;
      run = null;
      handleTractorInfo(null);
      clearTimeout(timer);
      load(name);
    }
    draw();
  });
  setInterval(draw, REPLAY_DRAW_MS);
}
