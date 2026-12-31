"use strict";
/* What has stopped, on every operator page. The website works it out (live/health.py);
   this asks and shows it. In a function of its own, because the pages around it use
   the same short names. */
(() => {
  const ASK_MS = 3000;
  const GIVE_UP_MS = 15000;  // without an answer for this long, say that alerts don't work

  const box = document.getElementById("operatorAlerts");
  const { show, url, sensors, login } = box.dataset;
  const shown = new Map();   // alert ID -> what is on the page for it
  const hidden = new Set();  // alerts this person closed, until they clear
  let answeredAt = Date.now();
  let timer = null;
  let asking = false;

  function agoText(s) {
    if (s == null) return "";
    if (s < 90) return `${Math.round(s)} s ago`;
    return s < 5400 ? `${Math.round(s / 60)} min ago` : `${Math.round(s / 3600)} hours ago`;
  }

  function make(alert) {
    const node = document.createElement("div");
    const words = document.createElement("div");
    const title = document.createElement("strong");
    const time = document.createElement("span");
    const text = document.createElement("span");
    // The time changes all the time, so a screen reader leaves it out.
    time.setAttribute("aria-hidden", "true");
    words.append(title, time, " ", text);
    if (alert.link) {
      const a = document.createElement("a");
      [a.href, a.textContent] = alert.link;
      words.append(" ", a);
    }
    node.append(words);
    if (show !== "all" && !alert.keep) {
      const close = document.createElement("button");
      close.type = "button";
      close.textContent = "Hide";
      close.addEventListener("click", () => { hidden.add(alert.id); remove(alert.id); });
      node.append(close);
    }
    return { node, title, time, text };
  }

  function remove(id) {
    shown.get(id)?.node.remove();
    shown.delete(id);
  }

  const put = (node, value) => { if (node.textContent !== value) node.textContent = value; };

  function draw(alerts) {
    const ids = new Set(alerts.map(a => a.id));
    for (const id of [...shown.keys()]) if (!ids.has(id)) remove(id);
    for (const id of hidden) if (!ids.has(id)) hidden.delete(id);
    for (const a of alerts) {
      if (hidden.has(a.id)) continue;
      if (!shown.has(a.id)) {
        shown.set(a.id, make(a));
        box.append(shown.get(a.id).node);
      }
      const s = shown.get(a.id);
      s.node.className = `op-alert ${a.level}`;
      put(s.title, a.title);
      put(s.time, a.age_s == null ? "" : `${agoText(a.age_s)}.`);
      put(s.text, a.text);
    }
  }

  /** Alerts can't be trusted right now. Run control and sensors say so themselves. */
  function broken(title, text, link) {
    draw(show === "desk" ? [{ id: "alerts", level: "warn", title, text, link, keep: true }] : []);
  }

  const wanted = a => show === "all" || (a.level === "bad" && (show !== "phone" || a.phones));

  async function ask() {
    if (asking) return;
    asking = true;
    clearTimeout(timer);
    const abort = new AbortController();
    const limit = setTimeout(() => abort.abort(), 8000);
    try {
      const res = await fetch(url, { credentials: "same-origin", cache: "no-store", signal: abort.signal });
      if (res.status === 403) {
        broken("You are logged out", "Alerts have stopped.", [login, "Log in again"]);
      } else {
        if (!res.ok) throw new Error(res.status);
        const link = show === "desk" ? { link: [sensors, "See sensors"] } : {};
        draw((await res.json()).alerts.filter(wanted).map(a => ({ ...a, ...link })));
      }
      answeredAt = Date.now();
    } catch (_) {
      if (Date.now() - answeredAt > GIVE_UP_MS) {
        broken("Alerts aren't working", "The website isn't answering, so nobody is told if something stops.");
      }
    } finally {
      clearTimeout(limit);
      asking = false;
      if (!document.hidden) timer = setTimeout(ask, ASK_MS);
    }
  }

  document.addEventListener("visibilitychange", () => {
    clearTimeout(timer);
    if (!document.hidden) { answeredAt = Date.now(); ask(); }
  });
  ask();
})();
