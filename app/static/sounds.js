// Web Audio chimes for print starts, successful finishes and printer problems.
// On/off is saved per browser in localStorage; default on.
//
// Each sound plays once per event: the first status a page sees is only a
// baseline (no sound on page load), and a short localStorage note stops other
// open tabs from playing the same event again.
const ENABLED_KEY = "pp.sounds";
const PLAYED_KEY = "pp.sounds.played";

export function soundsEnabled() {
  try { return localStorage.getItem(ENABLED_KEY) !== "0"; } catch { return true; }
}
export function setSoundsEnabled(on) {
  try { localStorage.setItem(ENABLED_KEY, on ? "1" : "0"); } catch { /* private mode */ }
  window.dispatchEvent(new CustomEvent("sounds:change"));
}

// ---------------------------------------------------------------- audio
// Browsers keep audio locked until the person clicks or types on the page, so
// make (or wake) the context on the first gesture.
let ctx = null;
function audio() {
  const AC = window.AudioContext || window.webkitAudioContext;
  if (!AC) return null;
  if (!ctx) ctx = new AC();
  if (ctx.state === "suspended") ctx.resume().catch(() => {});
  return ctx;
}
export const soundsBlocked = () => !ctx || ctx.state !== "running";
function unlock() {
  const c = audio();
  if (c?.state === "running") {
    ["pointerdown", "keydown"].forEach((ev) => document.removeEventListener(ev, unlock, true));
  }
  c?.resume().then(() => window.dispatchEvent(new CustomEvent("sounds:change"))).catch(() => {});
}
["pointerdown", "keydown"].forEach((ev) => document.addEventListener(ev, unlock, true));

function tone(c, out, { freq, start, dur, type = "sine", gain = 0.3, attack = 0.01, glideTo = null }) {
  const o = c.createOscillator();
  const g = c.createGain();
  o.type = type;
  o.frequency.setValueAtTime(freq, start);
  if (glideTo) o.frequency.exponentialRampToValueAtTime(glideTo, start + dur);
  g.gain.setValueAtTime(0.0001, start);
  g.gain.exponentialRampToValueAtTime(gain, start + attack);
  g.gain.exponentialRampToValueAtTime(0.0001, start + dur);
  o.connect(g).connect(out);
  o.start(start);
  o.stop(start + dur + 0.05);
}

function master(c, level) {
  const comp = c.createDynamicsCompressor();
  const g = c.createGain();
  g.gain.value = level;
  g.connect(comp).connect(c.destination);
  return g;
}

// Rising major arpeggio with a soft bell overtone: "all good, it's going".
function playStart(c) {
  const out = master(c, 0.6);
  const t = c.currentTime + 0.03;
  [523.25, 659.25, 783.99, 1046.5].forEach((f, i) => {
    const s = t + i * 0.11;
    const last = i === 3;
    tone(c, out, { freq: f, start: s, dur: last ? 0.9 : 0.35, gain: 0.32 });
    tone(c, out, { freq: f * 2, start: s, dur: last ? 0.5 : 0.2, gain: 0.06 });
  });
}

// Two falling two-note calls, rounder than a beep: "come and look".
function playError(c) {
  const out = master(c, 0.55);
  const lp = c.createBiquadFilter();
  lp.type = "lowpass";
  lp.frequency.value = 2400;
  lp.connect(out);
  const t = c.currentTime + 0.03;
  for (const k of [0, 0.5]) {
    tone(c, lp, { freq: 880, start: t + k, dur: 0.2, type: "triangle", gain: 0.5 });
    tone(c, lp, { freq: 880 * 1.5, start: t + k, dur: 0.12, type: "sine", gain: 0.08 });
    tone(c, lp, { freq: 622.25, start: t + k + 0.2, dur: 0.28, type: "triangle", gain: 0.5, glideTo: 587.33 });
  }
}

// A slower descending bell phrase resolves to a sustained C major chord.
function playFinish(c) {
  const out = master(c, 0.6);
  const t = c.currentTime + 0.03;
  for (const [freq, offset, dur, gain] of [
    [987.77, 0, 0.5, 0.28], [783.99, 0.18, 0.5, 0.28],
    [523.25, 0.4, 1.4, 0.32], [659.25, 0.4, 1.2, 0.16], [783.99, 0.4, 1.2, 0.13],
  ]) {
    tone(c, out, { freq, start: t + offset, dur, gain });
  }
}

const SOUNDS = { start: playStart, finish: playFinish, error: playError };

// force: play even when sounds are off (the Test buttons).
export function playSound(kind, force = false) {
  if (!force && !soundsEnabled()) return false;
  const c = audio();
  if (!c) return false;
  const go = () => { try { SOUNDS[kind]?.(c); } catch (e) { console.warn("sound", e); } };
  if (c.state === "running") { go(); return true; }
  // Locked until a click: try once, else stay quiet (the page shows a hint).
  c.resume().then(() => { if (c.state === "running") go(); }).catch(() => {});
  return false;
}

// ---------------------------------------------------------------- events
const seen = new Map(); // printer id -> {state, problem, file}

function problemKey(st) {
  const p = st.problem;
  if (!p) return null;
  return String(p.code || p.title || p.raw || "problem");
}

// Only one tab plays a given event, and only once within ``ms`` (other tabs
// see the same change a few seconds apart; a flapping warning shouldn't nag).
function claim(sig, ms) {
  try {
    const now = Date.now();
    const all = JSON.parse(localStorage.getItem(PLAYED_KEY) || "{}");
    for (const k of Object.keys(all)) if (all[k] < now) delete all[k];
    if (all[sig]) return false;
    all[sig] = now + ms;
    localStorage.setItem(PLAYED_KEY, JSON.stringify(all));
  } catch { /* private mode: just play */ }
  return true;
}

const ERROR_STATES = new Set(["error", "failed"]);

// Called with every fresh /api/printers list.
export function printerSounds(printers) {
  for (const p of printers || []) {
    // A connection gap is not a job transition. Keep the last known state.
    if (!p?.configured) { if (p) seen.delete(p.id); continue; }
    const st = p.status;
    if (!st?.online) continue;
    const now = { state: st.state, problem: problemKey(st), file: st.file };
    const before = seen.get(p.id);
    seen.set(p.id, now);
    if (!before) continue; // first look after page load: baseline only
    if (now.state === "printing" && !["printing", "paused"].includes(before.state)) {
      if (claim(`${p.id}|start|${st.file || ""}`, 60 * 1000)) playSound("start");
    }
    if (now.state === "complete" && !now.problem && ["printing", "paused"].includes(before.state)
        && (!now.file || !before.file || now.file === before.file)
        && soundsEnabled() && !soundsBlocked()) {
      if (claim(`${p.id}|finish|${now.file || before.file || ""}`, 30000)) playSound("finish");
    }
    const newProblem = now.problem && now.problem !== before.problem;
    const newErrorState = ERROR_STATES.has(now.state) && !ERROR_STATES.has(before.state);
    if (newProblem || newErrorState) {
      if (claim(`${p.id}|error|${now.problem || now.state}|${st.file || ""}`, 10 * 60 * 1000)) playSound("error");
    }
  }
}
