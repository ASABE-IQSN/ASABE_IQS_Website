"use strict";
/* Shared by the operator pages for a desk: overlay producer and sensors. */

const QUIET_MS = 5000;  // a sensor silent for longer than this has stopped sending

const $ = id => document.getElementById(id);

function el(tag, attrs = {}, ...children) {
  const node = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (k.startsWith("on")) node.addEventListener(k.slice(2), v);
    else if (v !== false && v != null) node.setAttribute(k, v);
  }
  node.append(...children.filter(c => c != null && c !== false));
  return node;
}

function setText(node, text) {
  if (node.textContent !== text) node.textContent = text;
}

function ago(ms) {
  const s = Math.round(ms / 1000);
  if (s < 90) return `${s} s`;
  if (s < 5400) return `${Math.round(s / 60)} min`;
  return s < 172800 ? `${Math.round(s / 3600)} hours` : `${Math.round(s / 86400)} days`;
}

// ── When each sensor last sent a reading ──────────────────────────────────────

const lastReading = {};  // source, such as "sled" -> when, in ms on this computer's clock
let savedTs = {};

/** Call when the live feed connects. */
function newConnection() { savedTs = {}; }

/** Note a reading from the live feed. Returns whether it has just been taken.

    On connecting, the feed first sends the last reading it has, which may be old.
    Only that one goes by the device's clock; the rest have just arrived. */
function readingArrived(source, d) {
  if (d.exists === false) return false;
  const saved = !(source in savedTs) || d.ts === savedTs[source];
  if (!(source in savedTs)) savedTs[source] = d.ts;
  lastReading[source] = saved ? Math.min(Date.now(), d.ts * 1000) : Date.now();
  return !saved;
}
