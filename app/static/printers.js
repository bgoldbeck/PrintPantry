// Printer pages: live status cards (#/printers) and the "Print on ..." dialog.
import { realColour, swatchHtml } from "./filament.js";
import { estimateCost, loadPricing, money } from "./spools.js";
import { calibrationDialog, calibrationHtml, flowSection, flowWizard } from "./calibration.js";
import { settingsDialog } from "./settings.js";
import { playSound, printerSounds, setSoundsEnabled, soundsBlocked, soundsEnabled } from "./sounds.js";
const esc = (s) =>
  String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]);

async function api(path, opts) {
  const res = await fetch(path, opts);
  if (res.status === 401) { location.href = "/login"; throw new Error("login"); }
  if (!res.ok) throw new Error((await res.json().catch(() => ({}))).detail || res.statusText);
  return res.json();
}

const fmtGrams = (g) => (g == null ? "" : `${g >= 100 ? Math.round(g) : g.toFixed(1)} g`);
function fmtDur(sec) {
  if (sec == null) return "";
  sec = Math.max(0, Math.round(sec));
  const h = Math.floor(sec / 3600), m = Math.floor((sec % 3600) / 60);
  return h ? `${h}h ${String(m).padStart(2, "0")}m` : `${m}m`;
}
// "about 1h 30m left, done ~2:48 PM" (finish time in the browser's local time)
function etaText(st) {
  if (st.eta_seconds == null || st.state !== "printing") return "";
  const base = st.updated_at ? st.updated_at * 1000 : Date.now();
  const done = new Date(base + st.eta_seconds * 1000);
  const sameDay = done.toDateString() === new Date().toDateString();
  const clock = done.toLocaleTimeString([], { hour: "numeric", minute: "2-digit" });
  const when = sameDay ? clock : `${done.toLocaleDateString([], { weekday: "short" })} ${clock}`;
  return `about ${fmtDur(st.eta_seconds)} left, done ~${when}`;
}
const fmtTemp = (t) => (t == null ? "–" : `${Math.round(t)}°`);
export function fmtAge(ts) {
  if (!ts) return "";
  const s = Math.max(0, Date.now() / 1000 - ts);
  if (s < 5) return "just now";
  if (s < 90) return `${Math.round(s)} s ago`;
  if (s < 3600) return `${Math.round(s / 60)} min ago`;
  return `${(s / 3600).toFixed(1)} h ago`;
}

const STATE_LABEL = {
  offline: "Offline", idle: "Ready", printing: "Printing", paused: "Paused", complete: "Finished",
  cancelled: "Cancelled", failed: "Failed", error: "Error", starting: "Starting up", not_set_up: "Not set up",
};

// Toolheads are T1..T4 on the U1; on the P1S they are AMS trays (A1..A4) and "Ext".
const headName = (t) => t.label || `T${t.index + 1}`;

let PRINTERS = null;
export async function loadPrinters() {
  try {
    PRINTERS = (await api("/api/printers")).printers;
    printerSounds(PRINTERS);
  } catch { PRINTERS = PRINTERS || []; }
  paintDock();
  return PRINTERS;
}
export const canPrintOn = (id) => !!PRINTERS?.find((p) => p.id === id && p.can_print);
export const printerById = (id) => PRINTERS?.find((p) => p.id === id);

// What's loaded on a printer's toolheads, as one comparable string.
export const headsSig = (heads) => JSON.stringify((heads || []).map((t) => [t.index, t.type, t.color, t.vendor, t.loaded]));

// Keep a dialog in step with the printer: re-reads the printers right away and
// then every few seconds, and calls onChange(toolheads, printer) whenever the
// loaded filaments change (a spool swapped, colour edited on the screen, RFID
// read). Returns a function that stops watching.
export function watchToolheads(id, onChange, initial, every = 3000) {
  let stopped = false, timer = null;
  let sig = headsSig(initial ?? printerById(id)?.status?.toolheads);
  const tick = async () => {
    if (stopped) return;
    if (!document.hidden) {
      await loadPrinters();
      const p = printerById(id);
      const now = headsSig(p?.status?.toolheads);
      if (!stopped && p?.status?.online && now !== sig) {
        sig = now;
        try { await onChange(p.status.toolheads || [], p); } catch (e) { console.error(e); }
      }
    }
    if (!stopped) timer = setTimeout(tick, every);
  };
  timer = setTimeout(tick, 0);
  return () => { stopped = true; clearTimeout(timer); };
}

// ---------------------------------------------------------------- one word for what a printer is doing
// kind: ok (free), busy, warn (needs a look), bad (can't print), off (not set up).
function heating(st) {
  return st.temps.some((t) => t.target > 0 && t.current != null && t.current < t.target - 3);
}
export function printerState(p) {
  const st = p?.status || {};
  const pct = st.progress != null ? Math.round(st.progress * 100) : null;
  const withPct = (label) => (pct != null ? `${label} ${pct}%` : label);
  if (!p || !p.configured) return { key: "not_set_up", kind: "off", label: "Not set up", free: false };
  if (!st.online) return { key: "offline", kind: "bad", label: "Offline", free: false, detail: st.message };
  if (p.calibrating?.state === "running") {
    return { key: "calibrating", kind: "busy", label: "Calibrating", free: false, detail: p.calibrating.name };
  }
  const temps = st.temps || [];
  const send = p.sending;
  if (send?.state === "slicing") return { key: "sending", kind: "busy", label: "Slicing…", free: false, detail: `${send.file}: prints when sliced` };
  if (send?.state === "sending" && ["cancelling", "stopping"].includes(send.stage)) {
    return { key: "cancelling", kind: "busy", label: "Cancelling…", free: false, detail: send.file };
  }
  if (send?.state === "sending") return { key: "sending", kind: "busy", label: "Sending…", free: false, detail: send.file };
  if (p.cancel?.state === "stopping") return { key: "cancelling", kind: "busy", label: "Cancelling…", free: false, detail: st.file };
  if (p.cancel?.state === "stuck") return { key: "cancelling", kind: "warn", label: "Cancel not confirmed", free: false, detail: "Still printing after Cancel. Check the printer screen." };
  switch (st.state) {
    case "printing": return { key: "printing", kind: "busy", label: heating({ temps }) && !pct ? "Heating" : withPct("Printing"), free: false, detail: st.file };
    case "paused": return { key: "paused", kind: "warn", label: withPct("Paused"), free: false, detail: st.problem?.title || st.file };
    case "starting": return { key: "starting", kind: "busy", label: heating({ temps }) ? "Heating" : "Starting", free: false, detail: st.file || st.message };
    case "error": return { key: "error", kind: "bad", label: "Error", free: false, detail: st.problem?.title || st.message };
    case "failed": return { key: "failed", kind: "warn", label: "Failed", free: true, detail: st.message || st.file };
    case "complete": return { key: "complete", kind: "ok", label: "Finished", free: true, detail: st.file };
    case "cancelled": return { key: "cancelled", kind: "ok", label: "Cancelled", free: true, detail: st.file };
    case "idle": return heating({ temps })
      ? { key: "heating", kind: "busy", label: "Heating", free: true }
      : { key: "idle", kind: "ok", label: "Idle", free: true };
    default: return { key: st.state, kind: "warn", label: STATE_LABEL[st.state] || st.state, free: false };
  }
}
export function stateBadge(p, withName = false) {
  const s = printerState(p);
  const title = [p?.name, s.label, s.detail].filter(Boolean).join(" · ");
  return `<span class="pstate ${s.kind}" data-pstate="${esc(s.key)}" title="${esc(title)}"><i></i>${withName ? `<b>${esc(p.name.split(" ").pop())}</b> ` : ""}${esc(s.label)}</span>`;
}

// Floating fleet dock at the bottom corner on every page:
// compact live pill when idle, expandable into a vertical overview.
let dockEl = null;
let dockOpen = false;

function printerIconSvg() {
  return `<svg class="dock-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
    <path d="M6 9V2h12v7M6 18H4a2 2 0 0 1-2-2v-5a2 2 0 0 1 2-2h16a2 2 0 0 1 2 2v5a2 2 0 0 1-2 2h-2"/>
    <path d="M6 14h12v8H6z"/>
  </svg>`;
}

function chevronSvg() {
  return `<svg class="dock-chevron" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
    <path d="M18 15l-6-6-6 6"/>
  </svg>`;
}

export function updateDockVisibility() {
  if (!dockEl) return;
  const isPrintersPage = location.hash === "#/printers";
  dockEl.classList.toggle("on-printers-page", isPrintersPage);
  if (isPrintersPage && dockOpen) {
    dockOpen = false;
    renderDockPopup();
  }
}

function renderDockPopup() {
  if (!dockEl) return;
  const popup = dockEl.querySelector(".printer-dock-popup");
  const pill = dockEl.querySelector(".printer-dock-pill");
  if (!popup || !pill) return;
  popup.hidden = !dockOpen;
  pill.setAttribute("aria-expanded", String(dockOpen));
}

export function paintDock() {
  if (!dockEl) return;
  const list = (PRINTERS || []).filter((p) => p.configured);
  dockEl.hidden = !list.length;
  if (!list.length) return;

  const states = list.map((p) => ({ printer: p, state: printerState(p) }));
  const printingCount = states.filter((x) => ["printing", "starting"].includes(x.state.key)).length;
  const pausedCount = states.filter((x) => x.state.key === "paused").length;
  const idleCount = states.filter((x) => x.state.kind === "ok").length;
  const errorCount = states.filter((x) => x.state.kind === "bad").length;

  let overallKind = "ok";
  if (errorCount) overallKind = "bad";
  else if (pausedCount) overallKind = "warn";
  else if (printingCount) overallKind = "busy";

  // Pill Trigger contents
  let pillBody = "";
  if (list.length <= 2) {
    pillBody = `<div class="dock-pill-items">${states.map(({ printer: p, state: s }) => {
      const shortName = p.name.split(" ").pop();
      return `<span class="dock-pill-item"><i class="dock-pip ${s.kind}"></i><b>${esc(shortName)}</b> ${esc(s.label)}</span>`;
    }).join("")}</div>`;
  } else {
    const summary = printingCount
      ? `${printingCount} printing`
      : (pausedCount ? `${pausedCount} paused` : (errorCount ? `${errorCount} attention` : `${idleCount} idle`));
    pillBody = `<div class="dock-pill-items">
      <i class="dock-pip ${overallKind}"></i>
      <b>${list.length} Printers</b>
      <span class="dock-pill-sub">${esc(summary)}</span>
    </div>`;
  }

  // Popup rows
  const rows = states.map(({ printer: p, state: s }) => {
    const st = p.status || {};
    const pct = st.progress != null ? Math.round(st.progress * 100) : null;
    const isPrinting = ["printing", "paused", "starting"].includes(st.state);
    const jobName = st.file ? st.file.replace(/\.gcode(\.3mf)?$/i, "") : "";

    let jobHtml = "";
    const trouble = st.problem || st.blockers?.[0];
    const troubleHtml = trouble ? `<div class="dock-row-sub dock-trouble">⚠ ${esc(trouble.title)}</div>` : "";
    if (isPrinting && st.file) {
      jobHtml = `<div class="dock-row-job">
        <div class="dock-job-name" title="${esc(st.file)}">${esc(jobName || st.file)}</div>
        ${pct != null ? `<div class="dock-bar"><i style="width:${pct}%"></i></div>` : ""}
        <div class="dock-job-meta">
          ${pct != null ? `<span><b>${pct}%</b></span>` : ""}
          ${etaText(st) ? `<span>${etaText(st)}</span>` : ""}
          ${st.layer && st.total_layers ? `<span>Layer ${st.layer}/${st.total_layers}</span>` : ""}
        </div>
      </div>`;
    } else if (st.state === "complete" && st.file) {
      jobHtml = `<div class="dock-row-sub">Finished: ${esc(jobName || st.file)}</div>`;
    } else if (st.temps && st.temps.length) {
      const tDesc = st.temps.map((t) => `${t.name} ${fmtTemp(t.current)}`).join(" · ");
      jobHtml = `<div class="dock-row-sub">${esc(tDesc)}</div>`;
    }

    return `<a href="#/printers" class="dock-row" data-id="${esc(p.id)}">
      <div class="dock-row-head">
        <span class="dock-printer-name">${esc(p.name)}</span>
        ${stateBadge(p, false)}
      </div>
      ${troubleHtml}
      ${jobHtml}
    </a>`;
  }).join("");

  dockEl.innerHTML = `
    <div class="printer-dock-popup" ${dockOpen ? "" : "hidden"}>
      <div class="dock-popup-head">
        <div class="dock-popup-title">
          ${printerIconSvg()}
          <span>Printers <span class="dock-count">(${list.length})</span></span>
        </div>
        <button type="button" class="dock-close" aria-label="Close printer overview">✕</button>
      </div>
      <div class="dock-popup-list">${rows}</div>
      <div class="dock-popup-foot">
        <a href="#/printers" class="dock-footer-link">
          <span>All printers &amp; cameras</span>
          <svg viewBox="0 0 24 24" width="14" height="14" fill="none" stroke="currentColor" stroke-width="2"><path d="M5 12h14M12 5l7 7-7 7"/></svg>
        </a>
      </div>
    </div>
    <button type="button" class="printer-dock-pill" aria-expanded="${dockOpen}" title="Fleet status · Click for printer overview">
      ${printerIconSvg()}
      ${pillBody}
      ${chevronSvg()}
    </button>
  `;

  updateDockVisibility();
  window.dispatchEvent(new CustomEvent("printers:update"));
}

export function startPrinterDock(el) {
  if (!el || dockEl) return;
  dockEl = el;

  dockEl.addEventListener("click", (e) => {
    const closeBtn = e.target.closest(".dock-close");
    if (closeBtn) {
      dockOpen = false;
      renderDockPopup();
      return;
    }
    const link = e.target.closest("a");
    if (link) {
      dockOpen = false;
      renderDockPopup();
      return;
    }
    const pill = e.target.closest(".printer-dock-pill");
    if (pill) {
      dockOpen = !dockOpen;
      renderDockPopup();
      return;
    }
  });

  document.addEventListener("click", (e) => {
    if (dockOpen && !dockEl.contains(e.target)) {
      dockOpen = false;
      renderDockPopup();
    }
  });

  document.addEventListener("keydown", (e) => {
    if (dockOpen && e.key === "Escape") {
      dockOpen = false;
      renderDockPopup();
    }
  });

  window.addEventListener("hashchange", updateDockVisibility);

  (async function loop() {
    for (;;) {
      // Keep notifications live in an audio-enabled background tab without polling cameras.
      if (!document.hidden || (soundsEnabled() && !soundsBlocked())) await loadPrinters();
      const busy = (PRINTERS || []).some((p) => ["busy", "warn"].includes(printerState(p).kind));
      await new Promise((r) => setTimeout(r, document.hidden ? 15000 : busy ? 4000 : 6000));
    }
  })();
}

export function startPrinterStrip(el) {
  startPrinterDock(el);
}


// ---------------------------------------------------------------- camera
// Swap frames only once loaded so the picture never flashes blank.
export function cameraLoop(img, printerId, every, onFrame) {
  let timer = null, alive = true, busy = false;
  async function tick() {
    if (!alive) return;
    if (!document.hidden && !busy && !img.closest?.('.printer-card[data-offline="true"]')) {
      busy = true;
      try {
        const res = await fetch(`/api/printers/${printerId}/snapshot?t=${Date.now()}`, { cache: "no-store" });
        if (res.ok) {
          const taken = Number(res.headers.get("X-Frame-Time")) || null;
          const url = URL.createObjectURL(await res.blob());
          const old = img.src;
          img.onload = () => { if (old.startsWith("blob:")) URL.revokeObjectURL(old); };
          img.src = url;
          img.classList.remove("nocam");
          onFrame?.(taken, "");
        } else {
          onFrame?.(null, (await res.json().catch(() => ({}))).detail || "Camera unavailable");
        }
      } catch (e) { onFrame?.(null, e.message); }
      busy = false;
    }
    clearTimeout(timer);
    timer = setTimeout(tick, every);
  }
  tick();
  const stop = () => { alive = false; clearTimeout(timer); };
  // Fetch a new frame after `delay` ms instead of waiting for the next tick
  // (used after the light is switched, so the picture shows the change).
  stop.kick = (delay = 0) => {
    if (!alive) return;
    clearTimeout(timer);
    timer = setTimeout(tick, delay);
  };
  return stop;
}

// ---------------------------------------------------------------- status card
function tempsHtml(st) {
  return st.temps.map((t) => `<span class="temp${t.target ? " hot" : ""}"><b>${esc(t.name)}</b> ${fmtTemp(t.current)}${t.target ? ` / ${fmtTemp(t.target)}` : ""}</span>`).join("");
}
function repairLink(p, problems) {
  if (p.id !== "p1s" || !p.status.online) return "";
  const text = [p.status.message, ...problems.flatMap(x => [x.title, x.code, x.detail])].join(" ");
  const fan = /0300-?8010|hotend cooling fan/i.test(text);
  if (!fan && !/jammed|filament jam|cutter|clogg?ed|failed to (?:pull back|retract)|(?:extruder|filament).{0,30}stuck/i.test(text)) return "";
  return `<a class="wiki-help" href="#/wiki/p1s-extruder-jam">${fan ? "Hotend fan troubleshooting" : "Filament and cutter repair guide"} →</a>`;
}

function connectionPanel(p) {
  return `<details class="printer-network">
    <summary>Connection · ${esc(p.address || p.name)}</summary>
    <div data-contact></div>
    <div data-diagnostic></div>
    <div class="file-actions">
      <button type="button" class="small" data-connect="retry">Reconnect</button>
      <button type="button" class="small ghost" data-connect="check">Check network</button>
    </div>
    <div role="status" data-network-result></div>
  </details>`;
}

function updateConnection(card, p) {
  const panel = card.querySelector(".printer-network");
  if (!panel) return;
  const offline = !p.status.online;
  if (card.dataset.offline !== String(offline)) {
    panel.querySelector("[data-network-result]").textContent = "";
    if (offline) panel.open = true;
  }
  card.dataset.offline = String(offline);
  panel.querySelector("[data-contact]").textContent = p.last_online ? "Last contact " + fmtAge(p.last_online) : "Waiting for the first status update.";
  panel.querySelector("[data-diagnostic]").textContent = offline
    ? "Retrying automatically. Check power and compare the printer’s Wi-Fi address with the address above. " + (p.status.message || "") : "";
}

function maintenancePanel(p) {
  const heater = (key, title, max, presets) => `
    <div class="heater-row">
      <label>${title} °C<input type="number" data-temp="${key}" min="0" max="${max}" placeholder="0–${max}" required></label>
      <button type="button" class="small" data-maint="${key}">Set</button>
      ${presets.map(n => `<button type="button" class="small ghost" data-maint="${key}" data-value="${n}">${n ? n + "°" : "Off"}</button>`).join("")}
    </div>`;
  return `<details class="p1-tools"><summary>Maintenance · Heat &amp; filament</summary>
    ${p.id === "u1" ? `<div class="file-actions"><label>Toolhead <select data-maint-head>${[0,1,2,3].map(i => `<option value="${i}">T${i+1}</option>`).join("")}</select></label>
      <button type="button" class="small" data-maint="unload" data-value="0">Unload</button></div>
      <p class="hint" data-unload-info></p>` : ""}
    <div data-readings></div>
    ${heater("nozzle", "Nozzle", 260, [210, 240, 250, 0])}
    ${heater("bed", "Bed", 100, [55, 70, 80, 0])}
    <div class="file-actions">
      <button class="small ghost" data-maint="extrude" data-value="5">Extrude 5 mm</button>
      <button class="small ghost" data-maint="retract" data-value="5">Retract 5 mm</button>
      <button class="small" data-maint="cool" data-value="0">All heaters off</button>
    </div>
    <p class="hint" data-reason></p>
    <p class="hint">Use the temperature on the spool. Stay with the printer and turn heaters off when done. Stop if the extruder clicks or nothing comes out.</p>
    ${p.id === "p1s" ? `<p class="hint">To cut and rewind, choose <b>Unload</b> in the AMS section. Retract only backs up 5 mm. If the cutter sticks, stop and follow the repair guide.</p>` : ""}
    <div role="status" data-result></div></details>`;
}

function updateMaintenance(card, p) {
  const box = card.querySelector(".p1-tools");
  if (!box) return;
  const st = p.status, f = st.ams_feed;
  const select = box.querySelector("[data-maint-head]");
  if (select) {
    if (!select.onchange) select.value = String(st.toolheads.find(t => t.active)?.index ?? 0);
    select.onchange = () => {
      box.querySelector("[data-result]").textContent = "";
      updateMaintenance(card, p);
    };
    select.disabled = !!box.dataset.pending;
    for (const opt of select.options) {
      const t = st.toolheads.find(h => h.index === Number(opt.value));
      opt.textContent = "T" + (Number(opt.value) + 1) + " · " + (t?.loaded ? t.type || "Loaded" : t?.loaded === false ? "Empty" : "Unknown") + (t?.active ? " · Attached" : "");
    }
  }
  const head = Number(select?.value ?? 0);
  const selected = st.toolheads.find(h => h.index === head);
  const feeder = st.feeders?.[head];
  const nozzle = st.temps.find(t => t.name === (select ? "T" + (head + 1) : "Nozzle"));
  if (select) {
    box.querySelector("[data-maint=unload]").textContent = "Unload T" + (head + 1);
    box.querySelector("[data-unload-info]").textContent = feeder?.can_unload
      ? "Automatic unload heats, cuts and retracts rigid filament. Follow the printer screen to finish."
      : "Automatic unload needs a ready feeder and loaded rigid filament. Check the printer screen.";
  }
  box.querySelector("[data-readings]").innerHTML = tempsHtml(st);
  const blocked = !st.online || !["idle", "complete", "cancelled", "failed"].includes(st.state)
      || p.calibrating?.state === "running" || f?.busy || p.sending?.state === "sending";
  const ready = nozzle?.current >= 190 && nozzle.target >= 190 && nozzle.target <= 260 &&
      Math.abs(nozzle.current - nozzle.target) <= 5 && (select ? selected?.active && selected.loaded : f?.sensor === 1);
  box.querySelector("[data-reason]").textContent = blocked ? f?.reason || "Wait for the printer to be online and idle."
      : select && !selected?.active ? "Attach the selected tool using the printer screen before a 5 mm move."
      : !ready ? "Extrude and retract need filament at the toolhead and a hot nozzle within 5 °C of its target (190–260 °C)." : "";
  for (const b of box.querySelectorAll("[data-maint]")) {
    b.disabled = blocked || !!box.dataset.pending || (b.dataset.maint === "unload" && !feeder?.can_unload) || (!ready && ["extrude", "retract"].includes(b.dataset.maint));
  }
}

// What's in an AMS tray, in words: "White PLA+", "Empty" or "Unknown filament".
export function trayText(t) {
  if (t.loaded === false) return "Empty";
  return t.type ? [colorName((t.color || "").slice(0, 7)), t.type].filter(Boolean).join(" ") : "Unknown filament";
}

export function amsControls(st) {
  const f = st.ams_feed;
  if (!st.online || !f) return "";
  const sensor = f.sensor === 1 ? "Filament detected" : f.sensor === 0 ? "No filament detected" : "Unknown";
  const unloading = f.unload != null;
  const buttons = st.toolheads.filter(t => t.index < 16 && (!unloading || t.index === f.unload))
    .map(t => {
      const known = t.loaded !== false && t.type && t.color;
      return `<button type="button" class="small tray-btn${unloading ? " ghost" : ""}" data-feed="${t.index}" title="${esc([trayText(t), t.loaded !== false && t.spool].filter(Boolean).join(" · "))}"
      ${unloading || f.slots.includes(t.index) ? "" : "disabled"}><i${known ? ` style="--c:${esc(t.color)}"` : ` class="none"`}></i><span>${unloading ? "Unload" : "Load"} ${esc(t.label)}${unloading ? " · Cut & rewind" : ""}<small>${esc(trayText(t))}</small></span></button>`;
    });
  // Nothing in the head and nothing wrong: the P1S rewinds into the AMS after a print.
  const resting = f.source === "None" && f.sensor === 0 && !f.reason && !f.busy;
  const inHead = st.toolheads.find((t) => t.index === f.unload);
  return `<section class="ams-feed"><strong>AMS · ${resting ? "Ready" : esc(f.source === "None" ? "No tray selected" : f.source)}</strong>
    <span>${resting ? "The toolhead is empty. That's normal between prints: a print loads the tray it needs by itself."
      : inHead ? `${esc(trayText(inHead))} is loaded in the toolhead.` : `Toolhead · ${sensor}`}</span>
    <div class="file-actions">${f.can_abort
      ? '<button type="button" class="small danger" data-abort-feed>Cancel filament change</button>'
      : buttons.join("")}</div>
    <div class="hint" role="status">${esc(f.reason || (unloading ? "Unload before switching trays. The sensor cannot verify nozzle flow." :
      "To load one by hand, choose a tray here. Load on the P1S screen expects the external spool."))}</div></section>`;
}

// ``used``: toolheads the running print uses; the others are dimmed.
function toolsHtml(st, used = null) {
  return st.toolheads.map((t) => `<button type="button" data-tool="${t.index}" class="tool${t.active ? " active" : ""}${t.loaded === false ? " empty" : ""}${used?.size && !used.has(t.index) ? " unused" : ""}"
      title="${esc([t.vendor, t.type].filter(Boolean).join(" ") || "Unknown")}${t.custom_color ? " (colour set by hand)" : ""}. Click to set the colour.">
      <i style="--c:${esc(t.color || "transparent")}"></i>${esc(headName(t))} ${esc(t.loaded === false ? "empty" : t.type || "?")}${t.custom_color ? " ✎" : ""}</button>`).join("");
}

const FILAMENT_COLORS = [
  ["White", "#FFFFFF"], ["Black", "#1A1A1A"], ["Grey", "#8A8D8F"], ["Silver", "#C0C0C0"],
  ["Yellow", "#FFD400"], ["Orange", "#FF7A00"], ["Red", "#D7263D"], ["Pink", "#F49AC2"],
  ["Purple", "#7B4FBF"], ["Blue", "#1F5FBF"], ["Light blue", "#6EC1E4"], ["Green", "#2E9E44"],
  ["Lime", "#A4D233"], ["Brown", "#7A4E2D"], ["Beige", "#E8D5B0"], ["Gold", "#C9A227"],
];

// Closest everyday name for a colour, e.g. "#FFD200" -> "Yellow".
export function colorName(hex) {
  const rgb = (h) => [1, 3, 5].map((k) => parseInt(h.slice(k, k + 2), 16));
  if (!/^#[0-9a-f]{6}$/i.test(hex || "")) return "";
  const [r, g, b] = rgb(hex);
  let best = "", dist = Infinity;
  for (const [n, c] of FILAMENT_COLORS) {
    const [R, G, B] = rgb(c);
    const d = (r - R) ** 2 * 0.3 + (g - G) ** 2 * 0.59 + (b - B) ** 2 * 0.11;
    if (d < dist) { dist = d; best = n; }
  }
  return best;
}

// Pick the colour shown for a toolhead. Saved in Print Pantry; it resets by itself
// when the printer reports a different spool for that toolhead.
function colorDialog(p, t, onSaved) {
  const dlg = document.createElement("dialog");
  dlg.innerHTML = `<h2>${esc(headName(t))} colour</h2>
    <p class="sub" style="margin-bottom:12px">${esc([t.vendor, t.type].filter(Boolean).join(" ") || "Filament")} on ${esc(p.name)}.
      This only changes what Print Pantry shows. It resets when you load a different spool.</p>
    <div class="colors big">${FILAMENT_COLORS.map(([n, c]) =>
      `<button type="button" style="--c:${c}" data-color="${c}" title="${n}" aria-label="${n}" aria-pressed="${c === (t.color || "").toUpperCase()}"></button>`).join("")}</div>
    <div class="dialog-row"><label>Other colour <input type="color" data-custom value="${esc(t.color || "#FFFFFF")}"></label></div>
    <div class="dialog-actions">
      ${t.custom_color ? `<button type="button" class="ghost" data-reset>Use the printer's colour</button>` : ""}
      <button type="button" class="ghost" data-close>Cancel</button></div>`;
  document.body.appendChild(dlg);
  const save = async (color) => {
    try {
      const res = await api(`/api/printers/${p.id}/toolheads/${t.index}/color`, {
        method: "PUT", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ color }),
      });
      dlg.close();
      onSaved(res);
    } catch (e) { alert(e.message); }
  };
  dlg.addEventListener("click", (e) => {
    const b = e.target.closest("button");
    if (!b) return;
    if (b.dataset.color) save(b.dataset.color);
    else if ("reset" in b.dataset) save(null);
    else if ("close" in b.dataset) dlg.close();
  });
  dlg.querySelector("[data-custom]").addEventListener("change", (e) => save(e.target.value.toUpperCase()));
  dlg.addEventListener("close", () => dlg.remove());
  dlg.showModal();
}

// One printer problem, explained: what happened, steps to fix it, and a button where the app can fix it.
function problemHtml(x, st) {
  const heads = x.heads || (x.head != null ? [x.head] : []);
  const btn = x.action === "set_filament" && heads.length
    ? `<button type="button" class="small" data-setfil="${heads.join(",")}">Set filament${st.state === "paused" ? " and resume" : ""}</button>` : "";
  return `<div class="notice ${x.level === "warning" ? "warn" : "error"} small-notice problem">
    <div class="problem-title"><b>${esc(x.title)}</b>${x.code ? ` <span class="problem-code" title="${esc(x.raw || "")}">code ${esc(x.code)}</span>` : ""}${x.link ? ` <a class="problem-link" href="${esc(x.link)}" target="_blank" rel="noopener">${esc(x.link_label || "Help")} ↗</a>` : ""}</div>
    ${x.detail ? `<div class="problem-detail">${esc(x.detail)}</div>` : ""}
    ${x.fix?.length ? `<ol class="problem-fix">${x.fix.map((f) => `<li>${esc(f)}</li>`).join("")}</ol>` : ""}
    ${btn ? `<div class="file-actions">${btn}</div>` : ""}
  </div>`;
}

const FIL_TYPES = ["PLA", "PETG", "ABS", "ASA", "TPU", "PLA-CF", "PETG-CF", "PA-CF", "PC", "PVA"];
// Tell the printer what filament is in some toolheads (the U1 won't resume without it), then maybe resume.
function filamentDialog(p, heads, onSaved) {
  const st = p.status;
  const byIdx = new Map((st.toolheads || []).map((t) => [t.index, t]));
  const rows = heads.map((i) => {
    const t = byIdx.get(i) || { index: i };
    const type = (t.type || "PLA").toUpperCase();
    const types = FIL_TYPES.includes(type) ? FIL_TYPES : [type, ...FIL_TYPES];
    const vendor = /snapmaker/i.test(t.vendor || "") ? "Snapmaker" : /polymaker/i.test(t.vendor || "") ? "Polymaker" : "Generic";
    return `<div class="dialog-row fil-row" data-head="${i}">
      <b>${esc(headName(t))}</b>
      <select data-type>${types.map((x) => `<option${x === type ? " selected" : ""}>${esc(x)}</option>`).join("")}</select>
      <select data-vendor>${["Generic", "Snapmaker", "Polymaker"].map((x) => `<option${x === vendor ? " selected" : ""}>${x}</option>`).join("")}</select>
      <input type="color" data-color value="${esc(t.color || "#FFFFFF")}" title="Colour">
    </div>`;
  }).join("");
  const dlg = document.createElement("dialog");
  const paused = st.state === "paused";
  dlg.innerHTML = `<h2>Set filament on ${esc(p.name)}</h2>
    <p class="sub" style="margin-bottom:12px">Tells the printer what's loaded, the same as picking it on its Filament page.
      Filled in from your Spools page where a spool is on that toolhead.</p>
    ${rows}
    <div class="dialog-actions">
      <button type="button" class="ghost" data-close>Cancel</button>
      ${paused ? `<button type="button" class="ghost" data-save>Save only</button>` : ""}
      <button type="button" data-save="${paused ? "resume" : ""}">${paused ? "Save and resume" : "Save"}</button>
    </div>`;
  document.body.appendChild(dlg);
  dlg.addEventListener("click", async (e) => {
    const b = e.target.closest("button");
    if (!b) return;
    if ("close" in b.dataset) { dlg.close(); return; }
    if (!("save" in b.dataset)) return;
    dlg.querySelectorAll("button").forEach((x) => { x.disabled = true; });
    try {
      let res;
      for (const row of dlg.querySelectorAll("[data-head]")) {
        res = await api(`/api/printers/${p.id}/toolheads/${row.dataset.head}/filament`, {
          method: "PUT", headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            type: row.querySelector("[data-type]").value,
            vendor: row.querySelector("[data-vendor]").value,
            color: row.querySelector("[data-color]").value,
          }),
        });
      }
      if (b.dataset.save === "resume") res = await api(`/api/printers/${p.id}/resume`, { method: "POST" });
      dlg.close();
      if (res) onSaved(res);
    } catch (err) {
      alert(err.message);
      dlg.querySelectorAll("button").forEach((x) => { x.disabled = false; });
    }
  });
  dlg.addEventListener("close", () => dlg.remove());
  dlg.showModal();
}

// What "Cancel print" is doing: the click (sending), the printer's answer
// (server-side p.cancel: stopping / stuck / done) or the error if it failed.
function cancelHtml(p, local) {
  const c = p.cancel;
  const secs = (n) => (n >= 60 ? `${Math.floor(n / 60)} min ${n % 60} s` : `${n} s`);
  if (local?.phase === "sending") {
    return `<div class="notice busy small-notice" role="status"><span class="spinner"></span>Sending cancel to ${esc(p.name)}…</div>`;
  }
  if (local?.phase === "error") {
    return `<div class="notice error small-notice" role="alert"><b>Cancel didn't go through.</b> ${esc(local.message)}
      The print is still running. Try again, or stop it on the printer's screen.</div>`;
  }
  if (c?.state === "stopping") {
    return `<div class="notice busy small-notice" role="status"><span class="spinner"></span><b>Cancel sent.</b>
      Waiting for ${esc(p.name)} to stop (${secs(c.age)})…</div>`;
  }
  if (c?.state === "stuck") {
    return `<div class="notice warn small-notice" role="alert"><b>${esc(p.name)} still says it's printing</b>
      ${secs(c.age)} after Cancel. Check the printer's screen, or press Cancel print again.</div>`;
  }
  if (c?.state === "done") {
    return `<div class="notice ok small-notice" role="status">✓ Print cancelled. ${esc(p.name)} has stopped.</div>`;
  }
  return "";
}

// A print sent in the background (or waiting for its slice): what it's doing,
// or why it didn't start.
export function sendHtml(p) {
  const s = p.sending;
  if (!s) return "";
  const secs = (n) => (n >= 60 ? `${Math.floor(n / 60)} min ${n % 60} s` : `${n} s`);
  if (s.state === "slicing") {
    return `<div class="notice busy small-notice" role="status"><span class="spinner"></span><b>Slicing ${esc(s.file)}</b>
      (${secs(s.age)}). It will be sent to ${esc(p.name)} when it's done.</div>`;
  }
  if (s.state === "sending" && s.stage === "cancelling") {
    return `<div class="notice busy small-notice" role="status"><span class="spinner"></span><b>Cancelling.</b>
      ${esc(s.file)} won't print. Stopping the upload…</div>`;
  }
  if (s.state === "sending" && s.stage === "stopping") {
    return `<div class="notice busy small-notice" role="status"><span class="spinner"></span><b>Stopping ${esc(s.file)}.</b>
      The upload had just finished and ${esc(p.name)} was already told to start, so it's being told to stop…</div>`;
  }
  if (s.state === "sending") {
    const what = ["starting", "started"].includes(s.stage) ? "Starting" : "Sending";
    return `<div class="notice busy small-notice send-notice" role="status"><span class="spinner"></span><span><b>${what} ${esc(s.file)}</b>
      ${what === "Starting" ? "on" : "to"} ${esc(p.name)} (${secs(s.age)})…</span>
      <button type="button" class="small danger" data-cancel-send title="Stop sending; the print won't run">Cancel</button></div>`;
  }
  if (s.state === "cancelled") {
    return `<div class="notice ${s.message ? "warn" : "ok"} small-notice" role="status">✓ Cancelled. ${esc(s.file)} was not started.${s.message ? ` ${esc(s.message)}` : ""}</div>`;
  }
  if (s.state === "stopped") return "";  // the "Print cancelled" notice follows it from here
  if (s.state === "not_stopped") {
    return `<div class="notice error small-notice" role="alert"><b>${esc(s.file)} may still print.</b> ${esc(s.message)}</div>`;
  }
  if (s.state === "sent") return `<div class="notice ok small-notice" role="status">✓ ${esc(s.file)} sent. ${esc(p.name)} is starting it.</div>`;
  if (s.state === "failed") {
    return `<div class="notice error small-notice" role="alert"><b>${esc(s.file)} didn't start.</b> ${esc(s.message)}</div>`;
  }
  return "";
}

// ---------------------------------------------------------------- picture of the print
// The library file behind the printer's current job. Null for a file we don't
// have, or one sliced again since the print started (it may look different).
export const jobSource = (st, last) => (last && st.file && last.job_file === st.file && !last.replaced ? last : null);

// {file filament: colour of the spool that prints it}, else the sliced colour.
export function jobColours(st, src) {
  const out = { ...src.colors };
  for (const [slot, head] of Object.entries(src.tool_map || {})) {
    const h = (st.toolheads || []).find((t) => t.index === head);
    if (h?.color && h.loaded !== false) out[slot] = h.color;
  }
  return out;
}

// Same rule as the server's same_material: PLA matches PLA+, not PETG.
export function sameMaterial(a, b) {
  const [x, y] = [a, b].map((v) => String(v || "").toUpperCase().replace(/[^A-Z0-9]/g, ""));
  return !x || !y || x.startsWith(y) || y.startsWith(x);
}

// The spools a print uses, one row per filament of the file.
// ``fils``: [{slot, type, color, grams}] as sliced; ``map``: {slot: toolhead}.
// Without a map (a print started on the printer itself) the toolhead isn't
// known, so the row only says what the file was sliced for.
export function spoolRows(fils, map, heads) {
  return (fils || []).map((f) => {
    const index = map?.[f.slot];
    const h = index == null ? null : (heads || []).find((t) => t.index === index);
    const empty = h?.loaded === false;
    const live = h && !empty;
    return {
      index: index ?? null,
      label: index == null ? "" : headName(h || { index }),
      color: (live && h.color) || realColour(f.color),
      type: (live && h.type) || f.type || "",
      grams: f.grams ?? null,
      warn: empty ? "looks empty" : live && !sameMaterial(f.type, h.type) ? `sliced for ${f.type}` : "",
    };
  });
}

// "Printing in (o) T4 White PETG HF 33 g": big swatches, colour in words.
export function spoolsHtml(rows, lead) {
  if (!rows.length) return "";
  return `<div class="spools-line"><span class="lead">${esc(lead)}</span>${rows.map((r) => {
    const c = (r.color || "").slice(0, 7);
    return `<span class="spool-used${r.warn ? " warn" : ""}"><i${c ? ` style="--c:${esc(c)}"` : ` class="any"`}></i><b>${esc([r.label, colorName(c), r.type].filter(Boolean).join(" "))}</b>${
      r.grams ? `<small>${r.grams < 10 ? r.grams.toFixed(1) : Math.round(r.grams)} g</small>` : ""}${r.warn ? `<em>⚠ ${esc(r.warn)}</em>` : ""}</span>`;
  }).join("")}</div>`;
}

// Only while it prints: afterwards the toolheads may hold other spools.
export const jobSpools = (st, src) => (src && ["printing", "paused"].includes(st.state) ? spoolRows(src.filaments, src.tool_map, st.toolheads) : []);

const jobPictures = new Map(); // file version + colours -> picture address ("" while drawing or if it can't be drawn)
function jobPicture(st, src, onReady) {
  const colours = jobColours(st, src);
  const key = `${src.file_id}|${src.v}|${JSON.stringify(colours)}`;
  if (!jobPictures.has(key)) {
    jobPictures.set(key, "");
    (async () => {
      const res = await fetch(`/api/files/${encodeURIComponent(src.file_id)}/toolpath?plate=${src.plate || 1}`);
      if (!res.ok) throw new Error(`toolpath ${res.status}`);
      const { renderJobPicture } = await import("./viewer.js");
      const blob = await renderJobPicture(await res.arrayBuffer(), colours);
      if (!blob) throw new Error("no picture");
      jobPictures.set(key, URL.createObjectURL(blob));
      onReady?.();
    })().catch((e) => {
      console.warn("print picture failed", src.name, e);
      setTimeout(() => { if (!jobPictures.get(key)) jobPictures.delete(key); }, 60000); // try again later
    });
  }
  return jobPictures.get(key);
}

export function jobHtml(st, src, picture, progress) {
  const name = st.file.replace(/\.(gcode\.3mf|gcode|bgcode|3mf)$/i, "").replace(/_(U1|P1S)$/i, "");
  const link = src?.model_id ? `#/m/${encodeURIComponent(src.model_id)}` : "";
  const img = picture ? `<img src="${esc(picture)}" alt="Preview of ${esc(name)}">` : "";
  return `<div class="job${img ? " with-pic" : ""}">
      ${img ? (link ? `<a class="job-pic" href="${link}" title="Open ${esc(src.model_name || name)}">${img}</a>` : `<div class="job-pic">${img}</div>`) : ""}
      <div class="job-text">
        <div class="job-file" title="${esc(st.file)}">${esc(name)}</div>
        ${src?.model_name && src.model_name !== name ? `<div class="job-model">${esc(src.model_name)}</div>` : ""}
        ${progress}
      </div>
    </div>`;
}

function cardBody(p, local, last, onPicture) {
  const st = p.status;
  if (!p.configured) return `<p class="empty">${esc(p.setup_hint)}</p>`;
  const job = ["printing", "paused"].includes(st.state) || (st.file && ["complete", "cancelled", "failed", "error"].includes(st.state));
  const src = job ? jobSource(st, last) : null;
  const spools = jobSpools(st, src);
  const pct = st.progress != null ? Math.round(st.progress * 100) : null;
  const facts = [
    st.layer != null && st.total_layers ? `Layer ${st.layer} / ${st.total_layers}` : "",
    st.print_seconds ? `${fmtDur(st.print_seconds)} elapsed` : "",
    etaText(st),
  ].filter(Boolean).map((t) => `<span>${t}</span>`).join("");
  const buttons = [];
  if (st.online && st.light != null) {
    const isLit = !!st.light;
    const isAuto = !!p.light_auto;
    const bulbTitle = isLit ? "Chamber light is on · Click to turn off" : "Chamber light is off · Click to turn on";
    const autoTitle = isAuto ? "Auto mode is ON (turns on while printing, off when idle) · Click to turn off" : "Auto mode is OFF · Click to turn on automatically while printing";
    buttons.push(`
      <div class="light-control-group">
        <button type="button" class="small ghost light-btn${isLit ? " on" : ""}" data-act="${isLit ? "light_off" : "light_on"}"
          aria-pressed="${isLit}" aria-label="${isLit ? "Turn light off" : "Turn light on"}" title="${bulbTitle}">
          <svg class="light-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
            <path class="bulb-glass" d="M15 14c.2-1 .7-1.7 1.5-2.5 1-.9 1.5-2.2 1.5-3.5A6 6 0 0 0 6 8c0 1 .2 2.2 1.5 3.5.7.7 1.3 1.5 1.5 2.5Z"/>
            <path d="M9 18h6"/>
            <path d="M10 22h4"/>
          </svg>
        </button>
        <button type="button" class="small ghost light-auto-btn${isAuto ? " active" : ""}" data-act="${isAuto ? "light_auto_off" : "light_auto_on"}"
          aria-pressed="${isAuto}" title="${autoTitle}">Auto</button>
      </div>`);
  }
  const cancelling = local?.phase === "sending" || p.cancel?.state === "stopping";
  if (st.state === "printing" && !cancelling) buttons.push(`<button class="small ghost" data-act="pause">Pause</button>`);
  if (st.state === "paused" && !cancelling) buttons.push(`<button class="small" data-act="resume">Resume</button>`);
  if (cancelling) buttons.push(`<button class="small danger" disabled><span class="spinner"></span>Cancelling…</button>`);
  else if (["printing", "paused"].includes(st.state)) {
    const again = local?.phase === "error" || p.cancel?.state === "stuck";
    buttons.push(`<button class="small danger" data-act="cancel">${again ? "Cancel print again" : "Cancel print"}</button>`);
  }
  if (last && st.online && ["idle", "complete", "cancelled", "failed"].includes(st.state) && !cancelling) {
    buttons.push(`<button class="small ghost" data-reprint title="Print ${esc(last.name)} again">↻ Reprint last</button>`);
  }
  if (p.has_settings && st.online) buttons.push(`<button class="small ghost" data-settings title="AI detection, AMS, fans and more">Settings</button>`);
  const problems = [st.problem, ...(st.blockers || [])].filter(Boolean);
  const plainMsg = st.online && st.message && !problems.length && ["error", "failed", "offline", "starting", "paused"].includes(st.state);
  return `
    ${sendHtml(p)}
    ${cancelHtml(p, local)}
    ${plainMsg ? `<div class="notice error small-notice">${esc(st.message)}</div>` : ""}
    ${problems.map((x) => problemHtml(x, st)).join("")}
    ${repairLink(p, problems)}
    ${job ? jobHtml(st, src, src && jobPicture(st, src, onPicture),
      spoolsHtml(spools, spools.some((r) => r.label) ? "Printing in" : "Sliced for") + (pct != null ? `<div class="bar"><i style="width:${pct}%"></i></div><div class="job-facts"><span><b>${pct}%</b></span>${facts}</div>` : "")) : ""}
    ${st.temps.length ? `<div class="temps">${tempsHtml(st)}</div>` : ""}
    ${st.toolheads.length ? `<div class="tools">${toolsHtml(st, new Set(spools.map((r) => r.index).filter((i) => i != null)))}</div>` : ""}
    ${buttons.length ? `<div class="file-actions">${buttons.join("")}</div>` : ""}
    ${amsControls(st)}
    ${calibrationHtml(p)}`;
}

function askDialog(title, text, okLabel, noLabel = "Back") {
  return new Promise((resolve) => {
    const dlg = document.createElement("dialog");
    dlg.className = "prompt-dialog";
    dlg.innerHTML = `<h2>${esc(title)}</h2><p style="margin:0 0 16px">${esc(text)}</p>
      <div class="dialog-actions"><button type="button" class="ghost" data-no>${esc(noLabel)}</button>
      <button type="button" class="danger" data-ok>${esc(okLabel)}</button></div>`;
    document.body.appendChild(dlg);
    let answer = false;
    dlg.querySelector("[data-no]").onclick = () => dlg.close();
    dlg.querySelector("[data-ok]").onclick = () => { answer = true; dlg.close(); };
    dlg.addEventListener("close", () => { dlg.remove(); resolve(answer); });
    dlg.showModal();
    dlg.querySelector("[data-no]").focus();
  });
}

// Swap in new HTML without rebuilding the parts that didn't change. The page
// repaints every 3 s; replacing a button between mouse-down and mouse-up eats
// the click, which made Cancel print (and the other buttons) hit-and-miss.
function patchHtml(el, html) {
  if (el._html === html) return;
  el._html = html;
  const tpl = document.createElement("template");
  tpl.innerHTML = html;
  const next = [...tpl.content.childNodes].filter((n) => n.nodeType === 1 || n.textContent.trim());
  const cur = [...el.childNodes].filter((n) => n.nodeType === 1 || n.textContent.trim());
  if (next.length !== cur.length || next.some((n, i) => n.nodeName !== cur[i].nodeName)) {
    el.replaceChildren(...tpl.content.childNodes);
    return;
  }
  next.forEach((n, i) => {
    const old = cur[i];
    if (n.nodeType !== 1) { if (old.textContent !== n.textContent) old.textContent = n.textContent; return; }
    if (old.outerHTML === n.outerHTML) return;
    // Same kind of element: recurse so e.g. the button row survives a progress tick.
    if (n.attributes.length === old.attributes.length && [...n.attributes].every((a) => old.getAttribute(a.name) === a.value)
        && n.children.length) {
      patchHtml(old, n.innerHTML);
    } else {
      old.replaceWith(n);
    }
  });
}

export async function printersPage(view) {
  document.title = "Printers · Print Pantry";
  const list = [...await loadPrinters()].sort((a, b) => b.configured - a.configured);
  view.innerHTML = `<div class="crumbs"><a href="#/">All categories</a></div>
    <div class="page-head"><h1>Printers</h1><div class="sound-ctl" data-sounds></div></div><p class="sub">Open Connection to check the network or reconnect. Use Maintenance for heat and filament controls.</p>
    <div class="printer-grid">${list.map((p) => `
      <section class="panel printer-card" data-id="${p.id}" style="--c:${p.color}">
        <div class="printer-head"><h2><span class="badge printer" style="--c:${p.color}">${esc(p.name)}</span></h2>
          <span data-state></span></div>
        ${p.configured ? connectionPanel(p) : ""}
        ${p.can_camera ? `<div class="cam"><img alt="${esc(p.name)} camera" class="nocam"><span class="cam-age" data-age></span></div>` : ""}

        <div data-body></div>
        ${p.configured && ["p1s", "u1"].includes(p.id) ? maintenancePanel(p) : ""}
      </section>`).join("")}</div>
    <section class="panel flow-panel" data-flow-panel></section>`;

  const stops = [];
  const soundBox = view.querySelector("[data-sounds]");
  function paintSounds() {
    const on = soundsEnabled();
    soundBox.innerHTML = `
      <button type="button" class="small ghost sound-toggle${on ? " on" : ""}" data-sound-toggle aria-pressed="${on}"
        title="${on ? "Sounds are on for print starts, finishes and printer problems. Click to turn off." : "Sounds are off. Click to turn on."}">
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
          <path d="M11 5 6 9H2v6h4l5 4V5Z"/>${on ? '<path d="M15.5 8.5a5 5 0 0 1 0 7"/><path d="M19 5a10 10 0 0 1 0 14"/>' : '<path d="m22 9-6 6"/><path d="m16 9 6 6"/>'}
        </svg>Sounds ${on ? "on" : "off"}</button>
      <details class="sound-tests"><summary>Test sounds</summary>
      <button type="button" class="small ghost" data-sound-test="start" title="Play the print-started chime">Test start</button>
      <button type="button" class="small ghost" data-sound-test="finish" title="Play the print-finished chime">Test finish</button>
      <button type="button" class="small ghost" data-sound-test="error" title="Play the problem alert">Test error</button></details>
      ${on && soundsBlocked() ? `<span class="sound-hint" title="Browsers only allow sound after you click or type on the page">Click anywhere to allow sound</span>` : ""}`;
  }
  paintSounds();
  const onSoundsChange = () => paintSounds();
  window.addEventListener("sounds:change", onSoundsChange);
  stops.push(() => window.removeEventListener("sounds:change", onSoundsChange));
  const onSoundClick = (e) => {
    if (e.target.closest("[data-sound-toggle]")) {
      const on = !soundsEnabled();
      setSoundsEnabled(on);
      if (on) playSound("start", true);
      return;
    }
    const t = e.target.closest("[data-sound-test]");
    if (t) playSound(t.dataset.soundTest, true);
  };
  soundBox.addEventListener("click", onSoundClick);
  const latest = new Map(list.map((p) => [p.id, p]));
  const pending = new Map();  // printer id -> {phase: "sending"|"error", message} for Cancel print
  function paint(p) {
    latest.set(p.id, p);
    const card = view.querySelector(`.printer-card[data-id="${p.id}"]`);
    if (!card) return;
    const st = p.status;
    if (pending.get(p.id)?.phase === "error" && !["printing", "paused"].includes(st.state)) pending.delete(p.id);
    const s = card.querySelector("[data-state]");
    patchHtml(s, stateBadge(p));
    updateConnection(card, p);
    updateMaintenance(card, p);
    patchHtml(card.querySelector("[data-body]"), cardBody(p, pending.get(p.id), lastFiles.get(p.id), () => paint(latest.get(p.id))));
    // A print just ended or started: the "Reprint last" file may have changed.
    const seen = `${st.state}|${st.file}|${p.sending?.state || ""}`;
    if (seenState.has(p.id) && seenState.get(p.id) !== seen) loadLast(p.id);
    // The history row can land a moment after the print starts.
    else if (["printing", "paused"].includes(st.state) && !jobSource(st, lastFiles.get(p.id))
        && Date.now() - (lastTry.get(p.id) || 0) > 20000) loadLast(p.id);
    seenState.set(p.id, seen);
  }
  // Newest print per printer whose file is still in the library, for "Reprint last".
  const lastFiles = new Map();
  const seenState = new Map();
  const lastTry = new Map();
  async function loadLast(id) {
    lastTry.set(id, Date.now());
    try {
      const { last } = await api(`/api/history/last?printer=${encodeURIComponent(id)}`);
      if (last) lastFiles.set(id, last); else lastFiles.delete(id);
      const p = latest.get(id);
      if (p) paint(p);
    } catch { /* no button then */ }
  }
  list.forEach(paint);
  list.filter((p) => p.configured).forEach((p) => loadLast(p.id));
  const flowBox = view.querySelector("[data-flow-panel]");
  const refreshFlow = () => flowSection(flowBox, () => [...latest.values()]);
  refreshFlow();

  const onClick = async (e) => {
    const abort = e.target.closest("[data-abort-feed]");
    if (abort) {
      const id = abort.closest(".printer-card").dataset.id;
      if (!await askDialog("Cancel filament change?", "Stop the current manual load or unload. Keep clear until the P1S finishes.", "Cancel filament change", "Keep going")) return;
      abort.disabled = true;
      try {
        paint(await api(`/api/printers/${id}/maintenance/abort`, {
          method: "POST", headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ confirmed: true, value: 0 }),
        }));
      } catch (err) {
        abort.disabled = false;
        alert(err.message);
      }
      return;
    }
    const stopSend = e.target.closest("[data-cancel-send]");
    if (stopSend) {
      const id = stopSend.closest(".printer-card").dataset.id;
      stopSend.disabled = true;
      try {
        paint(await api(`/api/printers/${id}/send/cancel`, { method: "POST" }));
      } catch (err) {
        stopSend.disabled = false;
        alert(err.message);
        try { paint(await api(`/api/printers/${id}`)); } catch { /* the next poll repaints */ }
      }
      return;
    }
    const connect = e.target.closest("[data-connect]");
    if (connect) {
      const card = connect.closest(".printer-card");
      const result = card.querySelector("[data-network-result]");
      const buttons = card.querySelectorAll("[data-connect]");
      const check = connect.dataset.connect === "check";
      buttons.forEach(b => b.disabled = true);
      result.textContent = check ? "Checking the control port…" : "Requesting fresh status…";
      try {
        const r = await api(`/api/printers/${card.dataset.id}/connection/${connect.dataset.connect}`, {method:"POST"});
        paint(r.printer);
        result.textContent = check
          ? r.reachable ? "Control port reachable." : "No response. Check the Wi-Fi address and power."
          : r.printer.status.online ? "Connected." : "Waiting for status. Try Check network.";
      } catch (err) {
        result.textContent = err.message;
      } finally {
        buttons.forEach(b => b.disabled = false);
      }
      return;
    }
    const tool = e.target.closest("[data-maint]");
    if (tool) {
      const box = tool.closest(".p1-tools");
      const card = box.closest(".printer-card");
      const id = card.dataset.id;
      const key = tool.dataset.maint;
      const input = box.querySelector(`[data-temp="${key}"]`);
      if (tool.dataset.value == null && !input.reportValidity()) return;
      const value = Number(tool.dataset.value ?? input.value);
      const select = box.querySelector("[data-maint-head]");
      const head = select ? Number(select.value) : undefined;
      const prefix = select && !["bed","cool","unload"].includes(key) ? "T" + (head + 1) + " · " : "";
      const label = prefix + (input ? `Set ${key} to ${value} °C` : tool.textContent);
      const unload = key === "unload";
      const warning = unload
        ? "Rigid filament only. Clear the travel path. The U1 may home, pick up the tool, heat, cut and retract. Stay nearby and keep hands clear."
        : "Check the material temperature, clear the nozzle area and keep hands away from hot and moving parts.";
      if ((value || unload) && !await askDialog(latest.get(id).name + " · " + label + "?", warning, label)) return;
      const result = box.querySelector("[data-result]");
      box.dataset.pending = "1";
      updateMaintenance(card, latest.get(id));
      result.textContent = unload ? label + " in progress. Watch the printer screen." : "Sending…";
      try {
        paint(await api(`/api/printers/${id}/maintenance/${key}`, {
          method: "POST", headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ confirmed: true, value, head }),
        }));
        result.textContent = unload ? label + " requested. Follow the printer screen to finish." : label + " requested. " + (input || key === "cool" ? "Check the live targets above." : "Check the filament at the nozzle.");
      } catch (err) {
        result.textContent = err.message;
      } finally {
        delete box.dataset.pending;
        updateMaintenance(card, latest.get(id));
      }
      return;
    }
    const feed = e.target.closest("[data-feed]");
    if (feed) {
      const id = feed.closest(".printer-card").dataset.id;
      const st = latest.get(id).status;
      const t = st.toolheads.find(h => h.index === Number(feed.dataset.feed));
      if (!t || !st.ams_feed) return;
      const unload = st.ams_feed.unload === t.index;
      const action = (unload ? "Unload " : "Load ") + t.label;
      const material = trayText(t);
      if (!await askDialog(action + " · " + material + "?", "The P1S may heat the nozzle and move the toolhead. Confirm the toolhead is assembled, the cutter moves freely and the path is clear.", action)) return;
      feed.disabled = true;
      try {
        paint(await api(`/api/printers/${id}/ams/${t.index}`, {
          method: "POST", headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ confirmed: true, unload }),
        }));
      } catch (err) {
        feed.disabled = false;
        alert(err.message);
      }
      return;
    }
    const chip = e.target.closest("[data-tool]");
    if (chip) {
      const p = latest.get(chip.closest(".printer-card").dataset.id);
      const t = p?.status.toolheads.find((x) => x.index === Number(chip.dataset.tool));
      if (t) colorDialog(p, t, paint);
      return;
    }
    const cal = e.target.closest("[data-calib]");
    if (cal) {
      const p = latest.get(cal.closest(".printer-card").dataset.id);
      if (p) calibrationDialog(p, cal.dataset.calib, paint);
      return;
    }
    const sf = e.target.closest("[data-setfil]");
    if (sf) {
      const p = latest.get(sf.closest(".printer-card").dataset.id);
      if (p) filamentDialog(p, sf.dataset.setfil.split(",").map(Number), paint);
      return;
    }
    const rp = e.target.closest("[data-reprint]");
    if (rp) {
      const id = rp.closest(".printer-card").dataset.id;
      const last = lastFiles.get(id);
      if (last) openPrintDialog(last.file_id, id, last.tool_map);
      return;
    }
    const sb = e.target.closest("[data-settings]");
    if (sb) {
      const p = latest.get(sb.closest(".printer-card").dataset.id);
      if (p) settingsDialog(p);
      return;
    }
    const fl = e.target.closest("[data-flow]");
    if (fl) {
      flowWizard([...latest.values()], { printer: fl.dataset.flow }, refreshFlow);
      return;
    }
    const b = e.target.closest("[data-act]");
    if (!b) return;
    const card = b.closest(".printer-card");
    if (!card) return;
    const act = b.dataset.act;
    // In-page dialogs: the browser's confirm() can be silenced ("don't let this
    // page create more dialogs") and then returns false with nothing shown.
    if (act === "cancel" && !await askDialog("Cancel this print?", "It stops now and can't be resumed.", "Cancel print", "Keep printing")) return;
    if (act === "estop" && !await askDialog("Emergency stop?", "Motors and heaters stop at once and the printer's firmware restarts.", "Emergency stop")) return;
    if (act === "cancel") {
      const id = card.dataset.id;
      pending.set(id, { phase: "sending" });
      paint(latest.get(id));
      try {
        const p = await api(`/api/printers/${id}/cancel`, { method: "POST" });
        pending.delete(id);
        paint(p);
      } catch (err) {
        pending.set(id, { phase: "error", message: err.message });
        paint(latest.get(id));
      }
      return;
    }
    b.disabled = true;
    try {
      paint(await api(`/api/printers/${card.dataset.id}/${act}`, { method: "POST" }));
      if (act.startsWith("light")) {
        // The camera writes a frame about every 2 s and its exposure takes a few
        // seconds to settle, so grab a few quick frames after the switch.
        const cam = cams.get(card.dataset.id);
        [800, 2500, 5000].forEach((ms) => setTimeout(() => cam?.kick(), ms));
      }
    }
    catch (err) { alert(err.message); b.disabled = false; }
  };
  view.addEventListener("click", onClick);
  stops.push(() => view.removeEventListener("click", onClick));
  const cams = new Map();

  for (const p of list.filter((x) => x.can_camera)) {
    const card = view.querySelector(`.printer-card[data-id="${p.id}"]`);
    const age = card.querySelector("[data-age]");
    let taken = null, err = "";
    const label = () => { age.textContent = err || (taken ? `Picture from ${fmtAge(taken)}` : ""); };
    const cam = cameraLoop(card.querySelector(".cam img"), p.id, 3000, (t, e) => { taken = t; err = e; label(); });
    cams.set(p.id, cam);
    stops.push(cam);
    const ageTimer = setInterval(label, 1000);
    stops.push(() => clearInterval(ageTimer));
  }

  let alive = true;
  (async function poll() {
    while (alive) {
      await new Promise((r) => setTimeout(r, 3000));
      if (!alive || document.hidden) continue;
      try { (await loadPrinters()).forEach(paint); } catch { /* keep the last view */ }
    }
  })();
  stops.push(() => { alive = false; });
  return () => stops.forEach((f) => f());
}

// ---------------------------------------------------------------- print dialog
const swatch = (type, color) => swatchHtml(type, color);

// ``startMap`` (file filament -> toolhead) starts the dialog with those picks,
// e.g. the toolheads the last print of this file used.
export async function openPrintDialog(fileId, printerId, startMap = null) {
  const dlg = document.createElement("dialog");
  dlg.className = "print-dialog";
  dlg.innerHTML = `<h2>Checking the printer...</h2>`;
  document.body.appendChild(dlg);
  let stopCam = null;
  let platePreview = null;
  let stopHeads = null;
  dlg.addEventListener("close", () => { stopCam?.(); stopHeads?.(); platePreview?.dispose(); dlg.remove(); });
  dlg.showModal();

  let chk;
  try {
    const q0 = startMap ? Object.entries(startMap).map(([k, v]) => `${k}:${v}`).join(",") : "";
    chk = await api(`/api/printers/${printerId}/check?file_id=${encodeURIComponent(fileId)}${q0 ? `&map=${q0}` : ""}`);
  } catch (e) {
    dlg.innerHTML = `<h2>Can't print right now</h2><div class="notice error">${esc(e.message)}</div>
      <div class="dialog-actions"><button class="ghost" data-close>Close</button></div>`;
    dlg.querySelector("[data-close]").onclick = () => dlg.close();
    return;
  }
  await loadPricing().catch(() => null);
  const p = chk.printer, f = chk.file;
  const plate = (f.plates || [])[0] || {};
  const heads = () => chk.printer.status.toolheads || [];
  let map = { ...chk.tool_map };  // file filament -> toolhead, as the server suggested
  let picked = !!startMap && Object.keys(startMap).length > 0;  // toolheads chosen by hand (else the server re-suggests)

  // One button per toolhead, showing its colour, so you can see which spool you're picking.
  const headChip = (t, h) => {
    const empty = h.loaded === false;
    const what = empty ? "empty" : [h.type || "?", h.vendor].filter(Boolean).join(" ");
    const cname = !empty && h.color ? colorName(h.color) : "";
    return `<button type="button" class="headpick${empty ? " empty" : ""}" data-map="${t.file_index}" data-head="${h.index}"
        aria-pressed="${h.index === t.index}" title="${esc(headName(h))}: ${esc([cname, what].filter(Boolean).join(" "))}${h.custom_color ? " (colour set by hand)" : ""}">
        <i style="--c:${esc(empty ? "transparent" : h.color || "#999")}"></i>
        <span><b>${esc(headName(h))}</b> ${esc(cname)}<small>${esc(what)}</small></span></button>`;
  };
  // Filament this file uses: per slot (grams, and metres when the slicer wrote
  // them), then a total line with time and cost like the print-file cards.
  const slotGrams = (t) => t.file.grams ?? (chk.tools.length === 1 ? plate.grams : null);
  function usesHtml(t) {
    const g = slotGrams(t), m = t.file.meters;
    if (g == null && m == null) return `<small class="muted">?</small>`;
    return `${g != null ? `<b>${fmtGrams(g)}</b>` : ""}${m != null ? `<small class="muted"> ${m.toFixed(2)} m</small>` : ""}`;
  }
  function totalsHtml() {
    const grams = plate.grams ?? (chk.tools.reduce((a, t) => a + (slotGrams(t) || 0), 0) || null);
    const meters = chk.tools.reduce((a, t) => a + (t.file.meters || 0), 0) || null;
    // Price each slot at the material of the spool it will print with.
    const fils = chk.tools.map((t) => ({ grams: slotGrams(t), type: t.loaded?.type || t.file.type }));
    const c = estimateCost(p.id, { ...plate, grams, filaments: fils });
    const parts = [
      grams != null ? `<b>${fmtGrams(grams)}</b>${meters ? ` (${meters.toFixed(2)} m)` : ""}` : "",
      plate.seconds ? fmtDur(plate.seconds) : "",
      c ? `<span title="Filament ${money(c.filament)}${c.power ? ` + electricity ${money(c.power)}` : ""}">≈ ${money(c.total)}</span>` : "",
    ].filter(Boolean);
    return parts.length ? `<p class="print-totals">Total ${parts.join(" · ")}</p>` : "";
  }
  // Sliced files carry the colours of the spools loaded when slicing. Say so
  // when a toolhead now holds a clearly different colour than that.
  const rgb = (c) => { const m = /^#?([0-9a-f]{6})/i.exec(c || ""); if (!m) return null; const n = parseInt(m[1], 16); return [n >> 16, (n >> 8) & 255, n & 255]; };
  const farApart = (a, b) => { const x = rgb(a), y = rgb(b); return !!(x && y) && Math.hypot(x[0] - y[0], x[1] - y[1], x[2] - y[2]) > 60; };
  function colourNote() {
    const off = chk.tools.map((t) => ({ t, h: heads().find((x) => x.index === map[t.file_index]) }))
      .filter(({ t, h }) => h && h.loaded !== false && farApart(t.file.color, h.color)
        && colorName((t.file.color || "").slice(0, 7)) !== colorName((h.color || "").slice(0, 7)));
    if (!off.length) return `<p class="hint">Colours as sliced. The material is checked too.</p>`;
    return `<p class="hint colour-off">${off.map(({ t, h }) => `${esc(headName(h))} has ${esc(colorName(h.color.slice(0, 7)))} now; filament ${t.file_index + 1} was sliced as ${esc(colorName(t.file.color.slice(0, 7)))}.`).join(" ")}
      It prints in the toolhead's colour, as the plate preview shows.</p>`;
  }
  function checksHtml() {
    const rows = chk.tools.map((t) => `<tr class="${t.ok ? "" : "warn"}">
        <td>${swatch(t.file.type, t.file.color)}<small class="muted"> filament ${t.file_index + 1}</small></td>
        <td>${heads().length > 1 ? `<div class="headpicks" role="group" aria-label="Toolhead for filament ${t.file_index + 1}">${heads().map((h) => headChip(t, h)).join("")}</div>`
          : `${esc(t.label || `T${t.index + 1}`)} ${t.loaded ? swatch(t.loaded.type, t.loaded.color) : "<em>unknown</em>"}`}</td>
        <td class="uses">${usesHtml(t)}</td>
        <td>${t.spool ? `<small title="Spool on this toolhead">${esc(t.spool.label)}<br>${Math.round(t.spool.remaining_g)} g left</small>` : ""}</td>
        <td>${t.ok ? "✓" : "⚠"}</td></tr>`).join("");
    return `
      ${chk.blockers.length ? `<div class="notice error"><strong>Can't start:</strong><ul>${chk.blockers.map((b) => `<li>${esc(b)}</li>`).join("")}</ul></div>` : ""}
      ${rows ? `<table class="toolmap"><thead><tr><th>File needs</th><th>Print with</th><th>Uses</th><th>Spool</th><th></th></tr></thead><tbody>${rows}</tbody></table>
        ${totalsHtml()}
        ${colourNote()}` : ""}
      ${chk.warnings.length ? `<div class="notice warn"><ul>${chk.warnings.map((w) => `<li>${esc(w)}</li>`).join("")}</ul></div>
        <label class="check"><input type="checkbox" data-ack> I've checked the toolheads and want to print anyway</label>` : ""}`;
  }

  dlg.innerHTML = `
    <h2 class="with-state">Print on ${esc(p.name)} ${stateBadge(p)}</h2>
    <p class="sub" style="margin-bottom:12px"><strong>${esc(f.name)}</strong>${plate.seconds ? ` · about ${fmtDur(plate.seconds)}` : ""}</p>
    <div class="print-views${p.can_camera ? "" : " single"}">
      ${p.can_camera ? `<div class="cam"><img alt="Camera" class="nocam"><span class="cam-age" data-age>Getting a fresh picture...</span></div>` : ""}
      <div class="cam plate-view" data-plate title="Drag to turn, scroll to zoom"><span class="cam-age" data-plate-note>Loading the build plate...</span></div>
    </div>
    <div data-checks>${checksHtml()}</div>
    <label class="check"><input type="checkbox" data-bed> The bed is clear and the build plate is in place</label>
    <div class="dialog-actions"><div class="prints-in" data-prints-in></div><button class="ghost" data-close>Cancel</button><button data-go disabled>Start print</button></div>`;

  const go = dlg.querySelector("[data-go]");
  const bed = dlg.querySelector("[data-bed]");
  const checks = dlg.querySelector("[data-checks]");
  const ack = () => checks.querySelector("[data-ack]");
  const update = () => {
    go.disabled = !!chk.blockers.length || !bed.checked || (ack() && !ack().checked);
    dlg.querySelector("[data-prints-in]").innerHTML = spoolsHtml(
      spoolRows(chk.tools.map((t) => ({ slot: t.file_index, type: t.file.type, color: t.file.color })), map, heads()), "Prints in");
  };
  update();
  bed.onchange = update;
  checks.addEventListener("change", (e) => { if (e.target.matches("[data-ack]")) update(); });
  checks.addEventListener("click", async (e) => {
    const sel = e.target.closest("[data-head]");
    if (!sel || sel.getAttribute("aria-pressed") === "true") return;
    map[sel.dataset.map] = Number(sel.dataset.head);
    picked = true;
    const q = Object.entries(map).map(([k, v]) => `${k}:${v}`).join(",");
    try {
      chk = await api(`/api/printers/${printerId}/check?file_id=${encodeURIComponent(fileId)}&map=${q}`);
      map = { ...chk.tool_map };
      checks.innerHTML = checksHtml();
      paintPlate();
    } catch (err) { alert(err.message); }
    update();
  });
  dlg.querySelector("[data-close]").onclick = () => dlg.close();

  // A spool loaded or swapped while the dialog is open: check again with the same picks.
  stopHeads = watchToolheads(printerId, async () => {
    const q = picked ? Object.entries(map).map(([k, v]) => `${k}:${v}`).join(",") : "";
    const acked = !!ack()?.checked;
    chk = await api(`/api/printers/${printerId}/check?file_id=${encodeURIComponent(fileId)}${q ? `&map=${q}` : ""}`);
    map = { ...chk.tool_map };
    checks.innerHTML = checksHtml();
    if (acked && ack()) ack().checked = true;
    paintPlate();
    update();
  }, chk.printer.status.toolheads);

  // Build plate preview: the sliced lines, each filament in the colour of the
  // toolhead it's mapped to (updates when you pick another toolhead).
  function plateColours() {
    const out = {};
    chk.tools.forEach((t) => {
      const h = heads().find((x) => x.index === map[t.file_index]);
      out[t.file_index] = (h && h.loaded !== false && h.color) || t.loaded?.color || t.file.color || "#999";
    });
    return out;
  }
  function paintPlate() {
    if (!platePreview) return;
    const cols = plateColours();
    platePreview.tools.forEach((i) => { if (!cols[i]) cols[i] = (plate.filaments || [])[i]?.color || "#999"; });
    platePreview.setColours(cols);
  }
  (async () => {
    const box = dlg.querySelector("[data-plate]"), note = dlg.querySelector("[data-plate-note]");
    try {
      const res = await fetch(`/api/files/${encodeURIComponent(fileId)}/toolpath?plate=${plate.index || 1}&detail=true`);
      if (!res.ok) throw new Error((await res.json().catch(() => ({}))).detail || "No preview");
      const buf = await res.arrayBuffer();
      if (!dlg.isConnected) return;
      const { createToolpathViewer } = await import("./viewer.js");
      platePreview = createToolpathViewer(box, buf);
      paintPlate();
      note.textContent = "Build plate";
    } catch (e) {
      note.textContent = `No plate preview: ${e.message}`;
    }
  })();

  if (p.can_camera) {
    const age = dlg.querySelector("[data-age]");
    stopCam = cameraLoop(dlg.querySelector(".cam img"), printerId, 3000, (t, e) => {
      age.textContent = e || (t ? `Picture from ${fmtAge(t)}` : "Live picture");
    });
  }

  go.onclick = async () => {
    go.disabled = true;
    go.textContent = "Sending...";
    try {
      await api(`/api/printers/${printerId}/print`, {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ file_id: fileId, bed_clear: bed.checked, accept_warnings: !!ack()?.checked, tool_map: map, background: true }),
      });
      dlg.close();
      location.hash = "#/printers";
    } catch (e) {
      alert(e.message);
      go.textContent = "Start print";
      update();
    }
  };
}
