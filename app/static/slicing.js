// "Slice for U1 / P1S" dialog. The slicer runs on the NAS (OrcaSlicer's
// command line in its own container); new files land in the model's
// "sliced" folder and show up under Print files.
import { colorName, loadPrinters, printerById, stateBadge, watchToolheads } from "./printers.js";
import { createPartsViewer, createToolpathViewer, IDENTITY3, isIdentity, mulM, turnM } from "./viewer.js";
import { createProcessPanel } from "./process.js";
import { pickPreset, presetShort, processLabel } from "./presetnames.js";
import { pickPieces, pieceKey, stlStem } from "./parts.js";
import { hasSettings, sameMaterial, settingLabel, summaryHtml } from "./partsettings.js";
const esc = (s) =>
  String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]);

async function api(path, opts) {
  const res = await fetch(path, opts);
  if (res.status === 401) { location.href = "/login"; throw new Error("login"); }
  if (!res.ok) throw new Error((await res.json().catch(() => ({}))).detail || res.statusText);
  return res.json();
}

// Inspect real extrusion moves. A trial slice has no library or printer side effects.
export async function showLayers(title, colours, { url, body }) {
  const dlg = document.createElement("dialog");
  dlg.className = "layer-dialog";
  dlg.setAttribute("aria-label", "Layer preview");
  dlg.innerHTML = `<header><div><h2>Layer preview</h2><small class="muted"></small></div>
    <button type="button" class="ghost">Close</button></header>
    <div class="layer-scene"><span role="status">Loading extrusion paths…</span></div>`;
  dlg.querySelector("small").textContent = title;
  const box = dlg.querySelector(".layer-scene");
  const status = box.querySelector("[role=status]");
  const cancel = new AbortController();
  const signal = cancel.signal;
  let scene;
  dlg.querySelector("button").onclick = () => dlg.close();
  dlg.onclose = () => { cancel.abort(); scene?.dispose(); dlg.remove(); };
  document.body.appendChild(dlg);
  dlg.showModal();
  try {
    if (body) {
      status.textContent = "Preparing trial slice… No print file will be saved or sent.";
      let job = await api("/api/slicer/jobs", {
        method: "POST", signal, headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ ...body, preview_only: true, print_after: false }),
      });
      const start = Date.now();
      while (job.state !== "done") {
        if (job.state === "failed") throw new Error(job.message || "Slicing failed");
        status.textContent = `${job.message || "Slicing…"} · ${Math.floor((Date.now() - start) / 1000)} s`;
        await new Promise((resolve) => setTimeout(resolve, 1000));
        if (!dlg.open) return;
        job = await api("/api/slicer/jobs/" + job.id, { signal });
      }
      url = "/api/slicer/previews/" + job.id;
      status.textContent = "Loading extrusion paths…";
    }
    const res = await fetch(url, { signal });
    if (!res.ok) throw new Error((await res.json().catch(() => ({}))).detail || res.statusText);
    const buffer = await res.arrayBuffer();
    if (!dlg.open) return;
    scene = createToolpathViewer(box, buffer);
    scene.setColours(colours);
    status.remove();
  } catch (err) {
    if (signal.aborted) return;
    status.textContent = "Preview unavailable. " + err.message;
    status.setAttribute("role", "alert");
  }
}

let STATUS = null;
export async function loadSlicer() {
  if (STATUS?.available) return STATUS;
  try { STATUS = await api("/api/slicer"); } catch { STATUS = { available: false }; }
  return STATUS;
}
export const slicerPrinters = () => (STATUS?.available ? STATUS.printers || [] : []);

const option = (value, label, selected) =>
  `<option value="${esc(value)}"${selected ? " selected" : ""}>${esc(label ?? value)}</option>`;
// The last choices per printer, kept in this browser.
const LAST_KEY = "pp.slice.last";
function loadLast(printerId) {
  try { return JSON.parse(localStorage.getItem(LAST_KEY) || "{}")[printerId] || {}; } catch { return {}; }
}
function saveLast(printerId, choice) {
  try {
    const all = JSON.parse(localStorage.getItem(LAST_KEY) || "{}");
    const prev = all[printerId] || {};
    all[printerId] = { ...choice, byType: { ...(prev.byType || {}), ...choice.byType } };
    localStorage.setItem(LAST_KEY, JSON.stringify(all));
  } catch { /* private mode: nothing to remember */ }
}

const swatch = (c) => (c ? `<i class="dot" style="--c:${esc(c)}"></i>` : "");
// Dark or light text on a colour swatch.
export function inkOn(hex) {
  const m = /^#?([0-9a-f]{6})/i.exec(hex || "");
  if (!m) return "#1b1712";
  const n = parseInt(m[1], 16), lin = (v) => { v /= 255; return v <= 0.04045 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4; };
  const L = 0.2126 * lin(n >> 16) + 0.7152 * lin((n >> 8) & 255) + 0.0722 * lin(n & 255);
  return L > 0.3 ? "#1b1712" : "#ffffff";
}

// Preview colours for filament slots nobody has a colour for.
const PALETTE = ["#E9A23B", "#3B82E9", "#E94B3B", "#3BBF6A", "#9B59D0", "#E9D63B", "#3BD0D0", "#E93BA8"];
// Build plate sizes (mm) for the preview.
const BEDS = { u1: [270, 270], p1s: [256, 256] };
const mm = (v) => (v >= 10 ? Math.round(v) : Math.round(v * 10) / 10);
const MAX_COPIES = 200;

// Copies spread evenly over the whole bed: rows of pieces with the spare room
// shared out between them and the edges. Same algorithm as slicer/layout.py
// (which places them for the slice): keep them in step. ``rects``: {g, w, d}
// footprints (mm); ``gap``: least room between pieces (the toolhead's
// clearance radius when printing by object). null if they don't fit. Returns
// {c, g, x, y} per piece: centres in mm from the middle of the bed (y = back).
const GAP = 8, EDGE = 3;
function rowsGreedy(items, width, gap) {
  const rows = [];
  let row = [], x = 0;
  for (const it of items) {
    if (row.length && x + gap + it.w > width) { rows.push(row); row = []; x = 0; }
    x += (row.length ? gap : 0) + it.w;
    row.push(it);
  }
  if (row.length) rows.push(row);
  return rows;
}
function rowsEven(items, n) {
  const rows = [];
  let start = 0;
  for (let r = 0; r < n; r++) {
    const k = Math.floor(items.length / n) + (r < items.length % n ? 1 : 0);
    rows.push(items.slice(start, start + k));
    start += k;
  }
  return rows.filter((r) => r.length);
}
const sum = (a) => a.reduce((t, v) => t + v, 0);
const rowDepth = (row) => Math.max(...row.map((i) => i.d));
function spaced(sizes, total, gap, edge) {
  const k = sizes.length, free = total - sum(sizes), even = free / (k + 1);
  const end = k === 1 ? even : Math.max(edge, Math.min(even, (free - (k - 1) * gap) / 2));
  const between = k > 1 ? (free - 2 * end) / (k - 1) : 0;
  let pos = end;
  return sizes.map((s) => { const c = pos + s / 2; pos += s + between; return c; });
}
// "Pause at layers" text ("12, 30" or "12 30") -> sorted unique layer numbers.
export function parsePauses(text) {
  const parts = String(text).split(/[\s,;]+/).filter(Boolean);
  const out = new Set();
  for (const p of parts) {
    const n = Number(p);
    if (!Number.isInteger(n) || n < 2) throw new Error(`Pause at layers: "${p}" isn't a layer number (2 or more)`);
    out.add(n);
  }
  return [...out].sort((a, b) => a - b);
}

export function spreadCopies(rects, copies, bed, gap = GAP, edge = EDGE) {
  if (!bed) return null;
  const [W, D] = bed;
  const items = [];
  for (let c = 0; c < Math.max(1, copies); c++) rects.forEach((r) => items.push({ c, g: r.g, w: r.w, d: r.d }));
  if (!items.length) return null;
  items.sort((a, b) => b.d - a.d || b.w - a.w || a.c - b.c);
  const fits = (rows) => rows.every((row) => sum(row.map((i) => i.w)) + gap * (row.length - 1) + 2 * edge <= W + 1e-6)
    && sum(rows.map(rowDepth)) + gap * (rows.length - 1) + 2 * edge <= D + 1e-6;
  const score = (rows) => Math.min(
    Math.min(...rows.map((row) => (W - sum(row.map((i) => i.w))) / (row.length + 1))),
    (D - sum(rows.map(rowDepth))) / (rows.length + 1));
  let best = null, bestScore = -Infinity;
  const tryRows = (rows) => {
    if (!fits(rows)) return;
    const s = score(rows);
    if (s > bestScore + 1e-9 || (Math.abs(s - bestScore) <= 1e-9 && rows.length < best.length)) { best = rows; bestScore = s; }
  };
  tryRows(rowsGreedy(items, W - 2 * edge, gap));
  for (let n = 1; n <= items.length; n++) tryRows(rowsEven(items, n));
  if (!best) return null;
  const ys = spaced(best.map(rowDepth), D, gap, edge);
  const out = [];
  best.forEach((row, r) => {
    const xs = spaced(row.map((i) => i.w), W, gap, edge);
    row.forEach((it, j) => out.push({ ...it, x: xs[j] - W / 2, y: D / 2 - ys[r] }));
  });
  return out;
}
export function maxCopies(rects, bed, gap = GAP) {
  if (!rects.length || !bed || !spreadCopies(rects, 1, bed, gap)) return 1;
  let n = 1;
  while (n < MAX_COPIES && spreadCopies(rects, n + 1, bed, gap)) n++;
  return n;
}

// "Slice for ..." on an STL of a model that has other STLs, or on a 3MF with
// several objects: each object (or STL, or separate body inside an STL) can
// print with its own toolhead. ctx.siblings: the model's other STLs.
// A slice left running when its dialog was closed: keep checking, then refresh
// the page so the new print file shows up (unless you've moved on).
function watchInBackground(job, onDone) {
  const page = location.hash;
  const poll = async () => {
    try { job = await api(`/api/slicer/jobs/${job.id}`); } catch { /* try again */ }
    if (job.state === "failed") return;
    if (job.state !== "done") { setTimeout(poll, 3000); return; }
    if (location.hash === page && !document.querySelector("dialog[open]")) onDone?.(job);
  };
  setTimeout(poll, 1500);
}

const CUSTOM_PART = /^(.+ - .+) - ([^-]+?)\.stl$/i;
export function customizePartners(file, siblings) {
  const m = CUSTOM_PART.exec(file.name || "");
  if (!m) return [];
  const [, stem, part] = m;
  const p = part.trim().toLowerCase();
  return siblings.filter((s) => {
    const x = CUSTOM_PART.exec(s.name || "");
    if (s.id === file.id || !x || x[1] !== stem) return false;
    const q = x[2].trim().toLowerCase();
    // One-word colour parts of one design (SignWhite + SignBase), not
    // separate pieces that happen to share a word (Clamp body, Clamp screw).
    if (/\s/.test(p) || /\s/.test(q)) return false;
    return p.length >= 3 && q.length >= 3 && p.slice(0, 3) === q.slice(0, 3);
  });
}

export async function openSliceDialog(file, printerId, onDone, ctx = {}) {
  const dlg = document.createElement("dialog");
  dlg.className = "slice-dialog";
  dlg.innerHTML = `<h2>Getting slicer settings...</h2>`;
  document.body.appendChild(dlg);
  let timer = null;
  let viewer = null;
  let stopHeads = null;
  let running = null; // the slice job while it runs; closing the dialog doesn't stop it
  dlg.addEventListener("close", () => {
    clearTimeout(timer); stopHeads?.(); viewer?.dispose(); dlg.remove();
    if (running) watchInBackground(running, onDone);
  });
  dlg.showModal();

  let o;
  try {
    o = await api(`/api/slicer/options?file_id=${encodeURIComponent(file.id)}&printer=${encodeURIComponent(printerId)}`);
  } catch (e) {
    dlg.innerHTML = `<h2>Can't slice right now</h2><div class="notice error">${esc(e.message)}</div>
      <div class="dialog-actions"><button class="ghost" data-close>Close</button></div>`;
    dlg.querySelector("[data-close]").onclick = () => dlg.close();
    return;
  }

  // Temperatures saved with "Remember" for a filament preset + plate on this printer.
  const savedTemps = new Map();
  try {
    for (const t of (await api(`/api/slicer/temps?printer=${encodeURIComponent(printerId)}`)).temps) {
      savedTemps.set(`${t.filament}\n${t.plate}`, t);
    }
  } catch { /* none */ }

  const proj = o.project;
  const embedded = file.kind === "sliced3mf";
  let saveCopy = !!ctx.reslice;
  // ctx.made: what the reopened G-code was sliced with (GET /api/slicer/made-with).
  const made = saveCopy && !embedded && ctx.made?.found ? ctx.made : null;
  const replaces = saveCopy ? ctx.replaces || null : null;
  const last = embedded ? {} : made ? { start: "presets", machine: made.machine, process: made.process,
    bed_type: made.bed_type, bedV: 2, filaments: made.filaments } : loadLast(printerId);
  const has = (list, v) => v && list.includes(v);
  const machineNames = o.machines.map((m) => m.name);
  const d = { ...o.defaults };
  // "Start from": the author's profile (the 3MF's own settings) or one of our
  // process presets. On another printer the author's settings go on top of
  // that printer's process preset.
  const hasOwn = proj.kind === "3mf" && !!proj.printer_model;
  d.start = hasOwn ? "author" : "presets";
  if (hasOwn && (last.start === "author" || last.start === "presets")) d.start = last.start;
  if (has(machineNames, last.machine)) d.machine = last.machine;
  if (has((o.processes[d.machine] || {}).names || [], last.process)) d.process = last.process;
  // A remembered plate counts only from the time the presets had temperatures for every
  // plate (bedV 2); before that, Smooth PEI was often forced on the U1's textured plate.
  if (last.bedV === 2 && has(o.bed_types.map((b) => b.name), last.bed_type)) d.bed_type = last.bed_type;
  const slots = proj.filaments.length ? proj.filaments.map((f) => ({ ...f })) : [{ type: "PLA", colour: "" }];
  let baseCount = slots.length;
  const tooMany = slots.length > o.printer.max_filaments;
  const printerName = printerById(printerId)?.name || printerId;
  const canPrintAfter = !!printerById(printerId)?.can_print;
  const listed = slots.length;  // filaments the project lists (before dropping unused ones)
  const isU1 = printerId === "u1";
  let heads = printerById(printerId)?.status?.toolheads || [];
  const head = (i) => heads.find((h) => h.index === i);
  // Filament n prints from toolhead Tn on the U1, and from AMS slot n (A1..A4)
  // on the P1S unless that slot holds another material, so the preset follows
  // what's loaded there.
  const amsSlots = !!printerById(printerId)?.ams_mapping;
  const loadedType = (i) => { const h = head(i); return h && h.loaded !== false ? (h.type || "").trim() : ""; };
  const loadedVendor = (i) => { const h = head(i); return h && h.loaded !== false ? (h.vendor || "").trim() : ""; };
  const headColour = (i) => { const h = head(i); return h && h.loaded !== false && h.color ? h.color : ""; };
  const slotColour = (i) => headColour(i) || slots[i]?.colour || PALETTE[i % PALETTE.length];
  const slotTag = (i) => (isU1 ? `T${i + 1}`
    : amsSlots ? (head(i)?.label || `${"ABCD"[Math.floor(i / 4)] || "#"}${(i % 4) + 1}`) : `${i + 1}`);
  const siblings = (ctx.siblings || []).filter((s) => s.id !== file.id);
  // Per-object state, filled by loadObjects().
  const objs = { items: [], assign: {}, together: new Set(), keep: null, active: false, overlapping: false,
    compact: false, copies: 1, max: 1, counts: {}, mainCount: 1, scale: [1, 1, 1], lock: true };
  // A build set (ctx.set = {name, parts: [{id, qty}]}): those STLs and counts on the plate.
  const kit = ctx.set || null;
  if (kit) {
    for (const p of kit.parts) {
      if (p.id === file.id) objs.mainCount = Math.max(1, p.qty || 1);
      else if (siblings.some((x) => x.id === p.id)) { objs.together.add(p.id); objs.counts[p.id] = Math.max(1, p.qty || 1); }
    }
    objs.keep = false;  // separate parts: the slicer lays them out
  }
  // Every extra STL as the slicer gets it: repeated once per extra copy.
  const extraList = () => [
    ...Array(objs.mainCount - 1).fill(file.id),
    ...[...objs.together].flatMap((id) => Array(objs.counts[id] || 1).fill(id)),
  ];
  const plates = proj.plates > 1
    ? `<label class="field"><span>Plates</span><select data-plate>${option(0, `All ${proj.plates} plates`, true)}${
      Array.from({ length: proj.plates }, (_, i) => option(i + 1, `Plate ${i + 1} only`)).join("")}</select></label>`
    : "";

  // Laid out as: title, then the plate (preview + colours) beside the
  // settings on wide screens, then a footer with the buttons that's always
  // in view (the body scrolls, not the dialog).
  dlg.innerHTML = `
    <header class="slice-head">
      <h2 class="with-state">${saveCopy ? "Edit &amp; re-slice" : "Slice"} for ${esc(o.printer.name)} ${printerById(o.printer.id) ? stateBadge(printerById(o.printer.id)) : ""}</h2>
      <p class="sub"><strong>${esc(file.name)}</strong>${proj.printer_model ? ` · set up for ${esc(proj.printer_model)}` : ""}</p>
    </header>
    <div class="slice-body">
      <div data-toomany>${tooMany ? `<div class="notice">Checking which of the project's ${slots.length} filaments its objects use...</div>` : ""}</div>
      <div class="slice-cols">
        <section class="slice-plate" data-objects></section>
        <section class="plate-opts"><div data-copies></div><div data-scale></div><div data-orient></div></section>
        <section class="slice-settings">
          ${saveCopy ? `<small class="muted" data-reslice-note>${embedded ? "Using the models and settings saved in this 3MF. Check any layer pauses before slicing." : made
            ? `Settings filled in from <strong>${esc(replaces?.name || "the old print file")}</strong>. It doesn't record scale, way up, layer pauses or custom skin, so check those.`
            : "This print file doesn't hold its settings, so these are your usual ones. Check them and the parts."}</small>` : ""}
          ${hasOwn ? `<div class="field"><span>Start from</span><div class="seg" role="radiogroup">
              <label><input type="radio" name="start" value="author"${d.start === "author" ? " checked" : ""}><span>${embedded ? "Saved slice" : "Author's profile"}</span></label>
              <label><input type="radio" name="start" value="presets"${d.start === "presets" ? " checked" : ""}><span>Our preset</span></label>
            </div></div>` : ""}
          <div data-presets>
            <div class="field-pair">
              <label class="field"><span>Printer</span><select data-machine>${o.machines.map((m) =>
                option(m.name, m.user ? `${m.name} (yours)` : m.name, m.name === d.machine)).join("")}</select></label>
              <label class="field"><span>Plate</span><select data-bed>${o.bed_types.map((b) =>
                option(b.name, b.label, b.name === d.bed_type)).join("")}</select></label>
            </div>
            <label class="field"><span>Process</span><select data-process></select></label>
            <div class="field"><span>Filaments</span><div class="fil-rows" data-fil-rows></div></div>
            ${Object.keys(o.calibrated || {}).length ? `<div class="field"><span></span><small class="hint">✓ = uses the flow ratio you calibrated on the Printers page.</small></div>` : ""}
          </div>
          <div data-temps></div>
          <div data-own></div>
          <div data-process-panel></div>
          <div class="field-pair"><label class="field" title="The printer stops before printing each of these layers (layer numbers as OrcaSlicer's preview and the printer's screen show them, counting from 1), so you can swap filament or drop in magnets or nuts. Resume on the printer. P1S uses M400 U1, U1 uses its pause (M600).">
            <span>Pauses</span><input type="text" data-pauses inputmode="numeric" placeholder="Pause at layers, e.g. 12, 30" aria-label="Pause at layers" autocomplete="off"></label>${plates}</div>
          <div data-prime></div>
        </section>
      </div>
    </div>
    <footer class="slice-foot">
      <div data-warn></div>
      <div data-progress></div>
      <div class="dialog-actions">${canPrintAfter ? `<label class="check print-after" title="Sends the sliced file to ${esc(printerName)} as soon as it's ready. You can close this window.">
          <input type="checkbox" data-print-after> Print when sliced <small class="muted">(bed is clear)</small></label>` : ""}
        ${replaces ? `<label class="check" title="Once the new slice is ready it takes the place of ${esc(replaces.name)}, which is deleted. If slicing fails the old file stays.">
          <input type="checkbox" data-replace> Replace old file</label>` : ""}
        <button class="ghost" data-close>Cancel</button>
        <button class="ghost" data-trial title="Slice the current settings to inspect fuzzy skin, walls and infill without saving or printing"${tooMany ? " disabled" : ""}>Preview layers</button>
        <button data-go${tooMany ? " disabled" : ""}>${saveCopy ? "Slice new copy" : "Slice"}</button></div>
    </footer>`;

  const $ = (sel) => dlg.querySelector(sel);
  const machineSel = $("[data-machine]"), processSel = $("[data-process]"), bedSel = $("[data-bed]");
  const filSels = () => [...dlg.querySelectorAll("[data-fil]")];
  const filRowsBox = $("[data-fil-rows]"), objBox = $("[data-objects]");
  let chosen = [];  // filament preset per row, kept while rows come and go
  const byHand = new Set();  // rows whose preset the user picked; the rest follow the loaded spool

  // What's in slot i, as loaded on the printer, else as the file says:
  // material on one line, the spool's brand under it.
  function rowParts(s, i) {
    const lt = loadedType(i);
    const h = head(i);
    const fileHad = !isStl && !s.extra && s.type ? s.type : "";  // an STL has no filament of its own
    if (lt) {
      const had = fileHad && fileHad.toUpperCase() !== lt.toUpperCase() ? `file had ${fileHad}` : "";
      return [lt, loadedVendor(i), had];
    }
    if (h && h.loaded === false) return ["empty", "", fileHad ? `file had ${fileHad}` : ""];
    return [fileHad ? `file had ${fileHad}` : "not set", "", ""];
  }
  function rowLabel(s, i) {
    const many = slots.length > 1 || objs.active;
    const tag = many ? `<b>${esc(slotTag(i))}</b>` : "";
    const [what, brand, had] = rowParts(s, i);
    const under = [brand, had].filter(Boolean).join(" · ");
    const col = headColour(i) || (objs.active || s.extra ? slotColour(i) : s.colour);
    return `${tag}${swatch(col)}<span class="slot-txt"><span>${esc(what)}</span>${under ? `<small>${esc(under)}</small>` : ""}</span>`;
  }
  function labelRows() {
    filRowsBox.querySelectorAll(".fil-row .slot").forEach((el, i) => {
      if (!slots[i]) return;
      el.innerHTML = rowLabel(slots[i], i);
      el.title = `${amsSlots ? `AMS slot ${slotTag(i)}` : slotTag(i)}: ${rowParts(slots[i], i).filter(Boolean).join(" · ")}. The preset beside it is what gets sliced.`;
    });
  }
  // Filament slots some piece prints from (all of them when pieces are painted).
  function usedSlots() {
    if (!objs.active || objs.items.some((it) => it.painted)) return null;
    return new Set(objs.items.filter((it) => !isOff(it)).map(slotOf));
  }
  function markUnused() {
    const used = usedSlots();
    filRowsBox.querySelectorAll(".fil-row").forEach((row, i) => {
      const off = !!used && !used.has(i + 1);
      row.classList.toggle("unused", off);
      row.title = off ? `No piece prints from ${slotTag(i)}, so this filament isn't used.` : "";
    });
    dlg.querySelectorAll("[data-temp-row]").forEach((el) => el.classList.toggle("unused", !!used && !used.has(Number(el.dataset.tempRow) + 1)));
  }
  function renderFilRows() {
    filRowsBox.innerHTML = slots.map((_, i) => `
        <label class="fil-row"><span class="slot"></span>
          <select data-fil="${i}"></select></label>`).join("");
    labelRows();
    markUnused();
    filSels().forEach((sel) => (sel.onchange = () => {
      chosen[Number(sel.dataset.fil)] = sel.value;
      byHand.add(Number(sel.dataset.fil));
      check();
    }));
  }
  // Print settings saved for the parts on the plate (the model page's "Print
  // settings"). Each goes on its own part, over the settings below.
  const own = { byId: {}, use: true, seq: 0 };
  const plateIds = () => [...new Set([file.id, ...objs.together])];
  const ownList = () => plateIds().filter((id) => hasSettings(own.byId[id]))
    .map((id) => ({ s: own.byId[id], name: (id === file.id ? file : siblings.find((x) => x.id === id))?.name || "" }));
  const ownSets = () => (own.use ? ownList().map((x) => x.s.overrides || {}) : []);
  async function loadOwn() {
    try { own.byId = await api(`/api/print-settings?ids=${encodeURIComponent(plateIds().join(","))}`); } catch { own.byId = {}; }
    await renderOwn();
  }
  async function renderOwn() {
    const box = $("[data-own]"), list = ownList(), seq = ++own.seq;
    if (!box) return;
    if (!list.length) { box.innerHTML = ""; return; }
    const rows = await Promise.all(list.map(async ({ s, name }) => `<li>${plateIds().length > 1 ? `${esc(stlStem(name))}: ` : ""}${await summaryHtml(s)}${
      s.note ? `<small class="ps-note">${esc(s.note)}</small>` : ""}</li>`));
    // The part's value wins, so say so when the same setting was changed below.
    let changed = {};
    try { changed = panel?.overrides() || {}; } catch { /* a value being typed */ }
    const both = Object.keys(changed).filter((k) => list.some(({ s }) => k in (s.overrides || {})));
    const names = await Promise.all(both.map(settingLabel));
    const used = usedSlots();
    const types = slots.map((x, i) => (!used || used.has(i + 1)
      ? (mode() === "presets" && (o.filaments[machineSel.value] || []).find((f) => f.name === filSels()[i]?.value)?.type) || loadedType(i) || x.type || "" : "")).filter(Boolean);
    const wrong = [...new Set(list.map(({ s }) => s.filament).filter((f) => f && types.length && !types.some((t) => sameMaterial(f, t))))];
    if (seq !== own.seq) return;
    box.innerHTML = `<div class="field"><span>Part settings</span><div class="own-settings">
      <label class="check"><input type="checkbox" data-use-own${own.use ? " checked" : ""}> Use the settings saved for ${plateIds().length > 1 ? "each part" : "this part"}</label>
      <ul class="${own.use ? "" : "off"}">${rows.join("")}</ul>
      ${own.use && names.length ? `<small class="hint">${esc(names.join(", "))}: also changed below. The part's own value is used. Untick this to use yours.</small>` : ""}
      ${wrong.length ? `<div class="notice warn">Meant for ${esc(wrong.join(" and "))}, but this prints with ${esc([...new Set(types)].join(" and "))}.</div>` : ""}</div></div>`;
    box.querySelector("[data-use-own]").onchange = (e) => {
      own.use = e.target.checked;
      renderOwn();
      if (objs.items.length) { renderCopies(); paintObjects(); }
    };
  }
  const presetsBox = $("[data-presets]"), warnBox = $("[data-warn]"), progress = $("[data-progress]");
  const go = $("[data-go]");
  const isStl = proj.kind === "stl";
  const isOff = (it) => objs.assign[it.key] === 0;  // left off the plate
  // Changing what's on the plate of a project needs presets (the slicer gets a re-made file).
  const reshaped = () => !isStl && (objs.together.size > 0 || objs.items.some(isOff) || objs.compact || objs.copies > 1
    || objs.items.some((it) => slotOf(it) > Math.max(1, baseCount)));
  const start = () => dlg.querySelector('input[name="start"]:checked')?.value || "presets";
  // "project": the slicer uses the 3MF as it is. Changing what's on the plate
  // needs presets, with the author's settings carried over (author()).
  const mode = () => (start() === "author" && o.project_matches && !reshaped() ? "project" : "presets");
  const author = () => start() === "author" && mode() === "presets";

  function fillFor(machine, keep) {
    const procs = o.processes[machine] || { names: [], user: [], default: "" };
    const wantProc = keep && procs.names.includes(processSel.value) ? processSel.value : (machine === d.machine ? d.process : procs.default);
    // Short names, unless two presets would read the same.
    const labels = procs.names.map((n) => (procs.user.includes(n) ? `${presetShort(n)} (yours)` : processLabel(n)));
    const label = (n, i) => (labels.indexOf(labels[i]) !== labels.lastIndexOf(labels[i]) ? n : labels[i]);
    processSel.innerHTML = procs.names.map((n, i) => option(n,
      `${label(n, i)}${n === procs.default && !procs.user.includes(n) ? " · recommended" : ""}`, n === wantProc)).join("");
    processSel.title = `${processSel.value}. The mm is layer height, not nozzle size.`;
    const fils = o.filaments[machine] || [];
    filSels().forEach((sel, i) => {
      // A preset the user picked stays; otherwise follow the material loaded on
      // the toolhead (or, if the printer doesn't say, the file's): last time's
      // pick for this toolhead if it's that material, then the last pick for
      // that material, then the slicer's suggestion, then the closest preset of
      // it. Never another material: then it's left for the user to pick.
      const prev = keep && byHand.has(i) ? (sel.value || chosen[i] || "") : "";
      const slotType = loadedType(i) || slots[i].type || "";
      const pick = (prev && fils.some((f) => f.name === prev) && prev) || pickPreset(fils, { type: slotType, vendor: loadedVendor(i),
        remembered: [last.filaments?.[i], last.byType?.[slotType.toUpperCase()]], suggested: d.filaments[i] });
      const cal = o.calibrated || {};
      sel.innerHTML = (pick ? "" : option("", `Pick a preset (none for ${slotType})`, true)) + fils.map((f) => option(f.name,
        `${presetShort(f.name)}${f.user ? " (yours)" : ""}${cal[f.name] ? ` · flow ${cal[f.name]} ✓` : ""}`, f.name === pick)).join("");
      sel.title = sel.value;
      chosen[i] = sel.value;
    });
    if (!procs.names.length || !fils.length) warnBox.innerHTML = `<div class="notice warn">No process or filament presets for ${esc(machine)}.</div>`;
  }

  // Slots a piece prints from that have no preset picked.
  const unpicked = () => {
    const used = usedSlots();
    return filSels().map((s, i) => (!s.value && (!used || used.has(i + 1)) ? i : -1)).filter((i) => i >= 0);
  };
  const unpickedText = (list) => list.map((i) => `${slotTag(i)} has no preset for ${loadedType(i) || slots[i]?.type || "its filament"}. Pick one under Filaments.`).join(" ");
  function check() {
    const usePresets = mode() === "presets";
    presetsBox.hidden = !usePresets;
    processSel.closest(".field").querySelector("span").textContent = author() ? "Base preset" : "Process";
    panel?.refresh();
    renderTemps();
    renderOwn();
    if (!usePresets) { warnBox.innerHTML = ""; return; }
    const fils = o.filaments[machineSel.value] || [];
    const cold = filSels().map((s, i) => [i, fils.find((f) => f.name === s.value)])
      .filter(([i, f]) => f && !(tempDefaults(i).bed > 0) && !(tempEdits[i]?.bed > 0)).map(([, f]) => f);
    warnBox.innerHTML = cold.length
      ? `<div class="notice warn">${cold.map((f) => esc(f.name)).join(", ")} ${cold.length > 1 ? "have" : "has"} no bed temperature for this plate, so the bed won't heat. Pick another plate.</div>`
      : "";
    const none = unpicked();
    if (none.length) warnBox.innerHTML += `<div class="notice warn">${esc(unpickedText(none))}</div>`;
    // A reopened file's filament that no longer fits what's loaded.
    const swapped = (made?.used || []).filter((n) => {
      const now = filSels()[n - 1]?.value;
      return now && made.filaments[n - 1] && now !== made.filaments[n - 1] && !byHand.has(n - 1);
    });
    if (swapped.length) warnBox.innerHTML += `<small class="muted">${esc(swapped.map((n) => `${slotTag(n - 1)}: the old file used ${presetShort(made.filaments[n - 1])}, now ${presetShort(filSels()[n - 1].value)} to match what's loaded.`).join(" "))}</small>`;
  }

  // ------------------------------------------------ temperatures
  // Nozzle, first layer nozzle, bed and first layer bed per filament, filled
  // in from the filament preset (for the picked plate) or the project's own
  // settings. What's typed here goes to this slice only, unless "Remember" is
  // ticked: then it's saved for that filament preset + plate on this printer
  // and fills in next time (Settings page lists them all).
  const TEMP_FIELDS = [["nozzle", "Nozzle", 150, 350], ["nozzle_first", "Nozzle 1st layer", 150, 350],
    ["bed", "Bed", 0, 130], ["bed_first", "Bed 1st layer", 0, 130]];
  const tempEdits = [];  // per slot: {field: °C} that differ from the preset
  const tempFor = [];  // the preset each slot's edits were typed for
  const remember = [];  // per slot: save these temperatures for the preset + plate
  const madeTemps = [];  // per slot: the reopened file's temperatures were filled in
  const rememberTouched = [];
  const rememberFor = [];  // the preset + plate each Remember tick was set for
  let tempSig = "";
  const tempKey = (i) => (mode() === "project" ? "" : `${filSels()[i]?.value || ""}\n${bedSel.value}`);
  const savedFor = (i) => (tempKey(i) && savedTemps.get(tempKey(i))) || null;
  // The preset's own values (what the slicer uses if nothing is sent).
  function baseTemps(i) {
    if (mode() === "project") return slots[i]?.temps || {};
    const f = (o.filaments[machineSel.value] || []).find((x) => x.name === filSels()[i]?.value);
    if (!f) return {};
    return { nozzle: f.nozzle, nozzle_first: f.nozzle_first, bed: f.beds?.[bedSel.value], bed_first: f.beds_first?.[bedSel.value] };
  }
  // What the boxes start at: remembered values win over the preset's.
  function tempDefaults(i) {
    const base = baseTemps(i), mine = savedFor(i) || {};
    const out = { ...base };
    for (const [k] of TEMP_FIELDS) if (mine[k] != null) out[k] = mine[k];
    return out;
  }
  function renderTemps() {
    const box = $("[data-temps]");
    if (!box) return;
    slots.forEach((_, i) => {
      const preset = mode() === "project" ? "project" : (filSels()[i]?.value || "");
      if (tempFor[i] !== undefined && tempFor[i] !== preset) delete tempEdits[i];  // another filament: start from its preset
      tempFor[i] = preset;
      // Only for the filament they were made with.
      if (made && !madeTemps[i] && preset && preset === made.filaments[i]) {
        madeTemps[i] = true;
        const def = tempDefaults(i);
        for (const [k] of TEMP_FIELDS) {
          const v = made.temps[i]?.[k];
          if (v != null && v !== def[k]) (tempEdits[i] ||= {})[k] = v;
        }
      }
      if (rememberFor[i] !== tempKey(i)) { remember[i] = !!savedFor(i); rememberFor[i] = tempKey(i); }
    });
    tempEdits.length = Math.min(tempEdits.length, slots.length);
    const defs = slots.map((_, i) => tempDefaults(i));
    const mines = slots.map((_, i) => savedFor(i) || {});
    const canRemember = mode() === "presets";
    const sig = JSON.stringify([mode(), defs, mines, slots.map((_, i) => slotColour(i)), objs.active]);
    if (sig === tempSig && box.firstChild) return;  // unchanged: keep what's being typed
    tempSig = sig;
    const many = slots.length > 1 || objs.active;
    const tip = `°C, from ${mode() === "project" ? "the project's own settings" : "the filament preset for this plate"}.${
      mines.some((m) => Object.keys(m).length) ? " Underlined = yours, remembered for this filament and plate." : ""} ${
      canRemember ? "Tick Remember to keep them for this filament and plate next time (edit them all under Settings); otherwise changes count for this slice only." : "Changes count for this slice only and show in bold."}`;
    box.innerHTML = `<div class="field temps"><span>Temperatures <span class="info-tip" tabindex="0" role="note" title="${esc(tip)}" aria-label="${esc(tip)}">ⓘ</span></span><div>
        <div class="temp-grid${canRemember ? " remember" : ""}">
          ${many ? "<span></span>" : ""}${TEMP_FIELDS.map(([, label]) => `<small class="head">${label}</small>`).join("")}${
            canRemember ? `<small class="head">Remember</small>` : ""}
          ${slots.map((_, i) => `${many ? `<span class="slot" data-temp-row="${i}"><b>${esc(slotTag(i))}</b>${swatch(slotColour(i))}</span>` : ""}${
            TEMP_FIELDS.map(([k, label, lo, hi]) => {
              const ed = tempEdits[i] || {};
              const v = ed[k] ?? defs[i][k];
              const cls = k in ed ? "changed" : (mines[i][k] != null ? "yours" : "");
              return `<input type="number" inputmode="numeric" step="1" min="${lo}" max="${hi}" data-temp="${i}" data-temp-row="${i}" data-k="${k}"
                aria-label="${esc(`${many ? slotTag(i) + " " : ""}${label} °C`)}" value="${v ?? ""}" placeholder="–"${cls ? ` class="${cls}"` : ""}${
                cls === "yours" ? ` title="Yours (preset says ${baseTemps(i)[k] ?? "–"})"` : ""}>`;
            }).join("")}${canRemember ? `<label class="remember-tick" data-temp-row="${i}" title="Save these temperatures for ${esc(filSels()[i]?.value || "this filament")} on this plate. They fill in next time.">
              <input type="checkbox" data-remember="${i}"${remember[i] ? " checked" : ""}></label>` : ""}`).join("")}
        </div>
      </div></div>`;
    box.querySelector(".temp-grid").classList.toggle("many", many);
    markUnused();
    box.querySelectorAll("[data-temp]").forEach((inp) => {
      inp.oninput = () => {
        const i = Number(inp.dataset.temp), k = inp.dataset.k;
        const def = tempDefaults(i)[k];
        const v = inp.value.trim();
        tempEdits[i] = tempEdits[i] || {};
        if (v === "" || Number(v) === def) delete tempEdits[i][k];
        else tempEdits[i][k] = Number(v);
        inp.classList.toggle("changed", k in tempEdits[i]);
      };
      inp.onchange = () => check();
    });
    box.querySelectorAll("[data-remember]").forEach((cb) => {
      cb.onchange = () => { remember[Number(cb.dataset.remember)] = cb.checked; rememberTouched[Number(cb.dataset.remember)] = true; };
    });
  }
  // Save (or forget) the ticked rows' temperatures for their preset + plate.
  async function saveRemembered() {
    if (mode() !== "presets") return;
    const jobs = slots.map(async (_, i) => {
      const filament = filSels()[i]?.value;
      if (!filament) return;
      if (made && !rememberTouched[i]) return;  // an old file's temperatures don't change the remembered ones
      const key = tempKey(i), had = savedTemps.get(key);
      const vals = { ...tempDefaults(i), ...(tempEdits[i] || {}) };
      if (remember[i]) {
        const same = had && TEMP_FIELDS.every(([k]) => (had[k] ?? null) === (vals[k] ?? null));
        if (same) return;
        const t = await api("/api/slicer/temps", { method: "PUT", headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ printer: printerId, filament, plate: bedSel.value, ...vals }) });
        savedTemps.set(key, t);
      } else if (had) {
        await api(`/api/slicer/temps?printer=${encodeURIComponent(printerId)}&filament=${encodeURIComponent(filament)}&plate=${encodeURIComponent(bedSel.value)}`, { method: "DELETE" });
        savedTemps.delete(key);
      }
    });
    await Promise.allSettled(jobs);
  }
  // Only the changed ones, per filament slot; throws on a value out of range.
  function tempsBody() {
    for (const inp of dlg.querySelectorAll("[data-temp]")) {
      const [, label, lo, hi] = TEMP_FIELDS.find((f) => f[0] === inp.dataset.k);
      const i = Number(inp.dataset.temp);
      if (!(inp.dataset.k in (tempEdits[i] || {}))) continue;
      const n = Number(inp.value);
      if (!Number.isFinite(n) || n < lo || n > hi) {
        throw new Error(`${slots.length > 1 ? slotTag(i) + ": " : ""}${label} must be ${lo} to ${hi} °C`);
      }
    }
    const out = slots.map((_, i) => {
      const base = baseTemps(i), want = { ...tempDefaults(i), ...(tempEdits[i] || {}) }, t = {};
      for (const [k] of TEMP_FIELDS) if (want[k] != null && want[k] !== base[k]) t[k] = want[k];
      return t;
    });
    return out.some((t) => Object.keys(t).length) ? out : null;
  }

  let panel = null;
  renderFilRows();
  fillFor(machineSel.value, false);
  check();
  // Spools loaded or swapped while the dialog is open show up here within seconds.
  stopHeads = watchToolheads(printerId, (now) => {
    heads = now;
    slots.forEach((s, i) => { if (s.extra) s.type = loadedType(i); });
    labelRows();
    fillFor(machineSel.value, true);
    check();
    if (objs.active && objBox.querySelector("[data-obj-dynamic]")) objectsChanged();
  }, heads);
  panel = createProcessPanel($("[data-process-panel]"), {
    printerId, fileId: file.id,
    reslice: saveCopy, made: made?.values, customSkinSupported: isStl,
    base: () => ({ mode: start() === "author" ? "project" : "presets", process: processSel.value, machine: machineSel.value }),
  });
  // Copies (Max, layout, "Print by object") follow the panel's Print sequence and brim.
  let lastSeq = null;
  panel.onChange = () => {
    renderPrime();
    renderOwn();
    const v = [panel.value("print_sequence"), brimMargin(), JSON.stringify(brimSpec())].join("|");
    if (v === lastSeq) return;
    lastSeq = v;
    if (typeof renderCopies === "function" && objs.items.length) { renderCopies(); paintObjects(); }
  };
  machineSel.onchange = () => { fillFor(machineSel.value, true); check(); };
  processSel.onchange = () => { processSel.title = `${processSel.value}. The mm is layer height, not nozzle size.`; check(); };
  bedSel.onchange = check;
  dlg.querySelectorAll('input[name="start"]').forEach((r) => (r.onchange = () => { check(); objectsChanged(); }));

  // ------------------------------------------------ objects, each with its own toolhead
  // A painted project keeps its own filaments (repainting isn't possible here).
  // Any toolhead can be picked: a project whose objects move to a toolhead it
  // has no filament for is sliced with presets (the author's settings carried over).
  const choices = () => (objs.items.some((it) => it.painted) && !isStl ? Math.max(1, baseCount)
    : Math.min(o.printer.max_filaments, Math.max(4, baseCount)));
  const loadedCount = () => Math.max(1, heads.filter((h) => h.loaded !== false && h.index < choices()).length || 1);
  // Filament slot of a piece (1-based); 0 = left off the plate.
  const slotOf = (it) => (objs.assign[it.key] === 0 ? 0 : Math.min(objs.assign[it.key] || it.extruder || 1, choices()));
  function forcePresets() {
    check();  // mode() turns to presets (keeping the author's settings) once the plate changes
  }
  // What's on the plate, remembered per file in this browser.
  const PLATE_KEY = "pp.slice.plate";
  // ctx.only: the STLs ticked on the model page when a project 3MF is sliced.
  // Just those go on the plate, this time only (the file's remembered plate stays).
  const only = !isStl && ctx.only?.length ? ctx.only : null;
  function savePlate() {
    if (only) return;
    try {
      const all = JSON.parse(localStorage.getItem(PLATE_KEY) || "{}");
      all[file.id] = { together: [...objs.together], off: objs.items.filter(isOff).map((it) => it.key) };
      localStorage.setItem(PLATE_KEY, JSON.stringify(all));
    } catch { /* private mode */ }
  }
  const savedPlate = saveCopy || only ? null : (() => { try { return JSON.parse(localStorage.getItem(PLATE_KEY) || "{}")[file.id] || null; } catch { return null; } })();
  if (savedPlate && !kit) savedPlate.together.filter((id) => siblings.some((x) => x.id === id)).forEach((id) => objs.together.add(id));
  // Parts of one Customize design ("Sign - custom - SignWhite.stl" with
  // "... - SignBase.stl") go on the plate together, in place, so the letters
  // print on their backplate. Same rule as the Customize dialog's guess: part
  // names sharing a 3+ letter start belong together; a "Clip" does not.
  // ctx.with: the model page's "Slice ... together" button; ctx.alone: its "Slice only this".
  if (ctx.with) {
    objs.together.clear();
    ctx.with.filter((id) => siblings.some((x) => x.id === id)).forEach((id) => objs.together.add(id));
    // Kept in place only when they fit together (colours of one model);
    // separate pieces (a lid and its box) get laid out apart, as printed.
  } else if (ctx.alone) objs.together.clear();
  else if (!kit && isStl && !savedPlate?.together?.length) customizePartners(file, siblings).forEach((s) => objs.together.add(s.id));

  // Reopened G-code: as many of each part as it had.
  if (made && isStl) {
    const count = (f) => Object.entries(made.parts).find(([n]) => pieceKey(n) === pieceKey(f.name))?.[1] || 1;
    if (!objs.together.size) objs.copies = count(file);
    else {
      objs.mainCount = count(file);
      objs.together.forEach((id) => (objs.counts[id] = count(siblings.find((s) => s.id === id))));
    }
  }

  // Filament rows: as many as the highest toolhead in use (a 3MF keeps all its own).
  function syncRows() {
    const want = Math.max(isStl && objs.items.length ? 1 : baseCount, ...objs.items.map(slotOf), 1);
    const before = slots.length;
    while (slots.length < want) {
      const h = head(slots.length);
      slots.push({ type: h && h.loaded !== false ? h.type || "" : "", colour: "", extra: true });
    }
    while (slots.length > want && slots[slots.length - 1].extra) slots.pop();
    if (slots.length !== before || objs.active) {
      chosen = filSels().map((s) => s.value).concat(chosen.slice(filSels().length));
      renderFilRows();
      fillFor(machineSel.value, true);
      check();
    }
    const over = slots.length > o.printer.max_filaments;
    go.disabled = $("[data-trial]").disabled = over;
    $("[data-toomany]").innerHTML = over
      ? `<div class="notice error">This project uses ${slots.length} filaments, but the ${esc(o.printer.name)} has ${o.printer.max_filaments} toolheads.</div>`
      : objs.compact ? `<div class="notice">The file lists ${listed} filaments, but its objects only use ${slots.length}, so only ${slots.length > 1 ? "those are" : "that one is"} sliced.</div>` : "";
    renderPrime();
  }

  function paintObjects() {
    objBox.querySelectorAll("[data-row]").forEach((row) => {
      const it = objs.items[Number(row.dataset.row)];
      const slot = slotOf(it);
      row.classList.toggle("off", isOff(it));
      row.style.setProperty("--c", isOff(it) ? "transparent" : slotColour(slot - 1));
      row.querySelectorAll("[data-set]").forEach((b) => b.setAttribute("aria-pressed", String(Number(b.dataset.set) === slot)));
    });
    objBox.querySelectorAll("[data-row]").forEach((row) => row.classList.toggle("picked", Number(row.dataset.row) === objs.picked));
    viewer?.setColours(objs.items.map((it) => (isOff(it) ? null : slotColour(slotOf(it) - 1))));
    markUnused();
    // The slicer lays out separate objects itself when it gets a plain file
    // (STLs, a plain 3MF, or a project with pieces added or left off).
    const arranged = isStl || reshaped() || !proj.printer_model;
    const groups = groupsOf();
    viewer?.setScale(objs.scale, scaleGroups());
    // Separate pieces (or copies) spread over the bed as the slice will have
    // them apart; side by side in a row if they don't fit (the note says so).
    const apart = objs.copies > 1 || new Set(groups.filter((g) => g !== "off")).size > 1;
    viewer?.layout(arranged || objs.copies > 1 ? groups : null, arranged && apart ? placesFor(groups) : null);
    renderPlaceNote(groups, arranged);
    viewer?.setBrim(brimSpec(), groups);
    renderPrime();
    renderScale();
  }
  // Which pieces stay together as one object on the plate (as the slicer gets them).
  function groupsOf() {
    const keepStls = (objs.keep ?? objs.overlapping) && (isStl ? 1 : 0) + extraList().length > 1;
    return objs.items.map((it) => (isOff(it) ? "off" : keepStls && it.group.startsWith("f") ? "stl" : it.group));
  }
  // Where separate pieces go on the bed (centres from the middle), or null when they don't fit.
  function placesFor(groups) {
    return spreadCopies(footprints(groups), objs.copies, bedSize(), copyGap());
  }
  // Whether separate pieces fit on the bed: a clear error when they don't,
  // and what Auto-orient did when it worked.
  function renderPlaceNote(groups, arranged = true) {
    const box = objBox.querySelector("[data-place-note]");
    if (!box) return;
    // Each STL as many times as asked for (the list and preview show it once).
    const ids = [...new Set([...(isStl ? [file.id] : []), ...objs.together])];
    const qty = (g) => {
      const m = /^f(\d+)$/.exec(g);
      const id = m && isStl ? ids[Number(m[1])] : null;
      return !id ? 1 : id === file.id ? objs.mainCount : objs.counts[id] || 1;
    };
    const rects = footprints(groups).flatMap((r) => Array(qty(r.g)).fill(0).map((_, k) => ({ ...r, g: `${r.g}.${k}` })));
    const apart = arranged && (rects.length > 1 || objs.copies > 1);
    const bed = bedSize();
    if (apart && bed && !spreadCopies(rects, objs.copies, bed, copyGap())) {
      const area = rects.reduce((a, r) => a + r.w * r.d, 0) * objs.copies;
      const pieces = rects.length * objs.copies;
      box.innerHTML = `<div class="notice error">These ${pieces} pieces don't fit on the ${esc(o.printer?.name || "printer")}'s ${bed.map(mm).join(" × ")} mm bed laid out apart${
        area > bed[0] * bed[1] ? ` (they cover about ${Math.round(area / 100)} cm², the bed is ${Math.round(bed[0] * bed[1] / 100)} cm²)` : ""}. Leave some off and print them on another plate${objs.copies > 1 ? ", or print fewer copies" : ""}.</div>`;
      return;
    }
    box.innerHTML = objs.placeNote ? `<small class="muted">${esc(objs.placeNote)}</small>` : "";
  }
  // "Auto-orient": every STL on the plate onto its best flat face (least
  // overhang, saved as its way up), laid out apart so none overlap.
  async function autoPlace() {
    const ids = [...new Set([...(isStl ? [file.id] : []), ...objs.together])];
    const btn = objBox.querySelector("[data-auto-place]");
    if (btn) btn.disabled = true;
    objs.placeNote = "Finding each part's best face...";
    renderPlaceNote(groupsOf());
    try {
      for (const id of ids) {
        const { matrix } = await api(`/api/slicer/orient?file_id=${encodeURIComponent(id)}`);
        await api(`/api/files/${encodeURIComponent(id)}/orientation`, {
          method: "PUT", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ matrix: matrix || IDENTITY3.slice() }),
        });
      }
    } catch (e) {
      objs.placeNote = "";
      if (btn) btn.disabled = false;
      const box = objBox.querySelector("[data-place-note]");
      if (box) box.innerHTML = `<div class="notice error">Auto-orient failed: ${esc(e.message)}</div>`;
      return;
    }
    objs.keep = false;  // separate parts, laid out apart
    objs.placeNote = `Auto-oriented: ${ids.length} part${ids.length === 1 ? "" : "s"} flat on their best face, laid out apart.`;
    if (isStl) fetchOrient();
    loadObjects();
  }
  // mm a brim adds around each piece (same as layout.brim in the slicer).
  function brimMargin() {
    // The widest one: a part's own brim settings, or the plate's.
    return Math.max(...[{}, ...ownSets()].map((s) => {
      const value = (k) => s[k] ?? panel?.value(k);
      if (["no_brim", "inner_only", "brim_ears"].includes(value("brim_type") || "auto_brim")) return 0;
      return Math.max(0, Number(value("brim_width")) || 0) + Math.max(0, Number(value("brim_object_gap")) || 0);
    }));
  }
  // What the plate preview draws as the brim (null: none outside the pieces).
  // "Auto" (Orca's default) is left out: the slicer works out its own width per
  // object from height, footprint and speed, and leaves it off most pieces, so
  // only a brim that was actually picked is drawn.
  function brimSpec() {
    const mine = ownSets().find((s) => "brim_type" in s) || {};
    const value = (k) => mine[k] ?? panel?.value(k);
    const kind = value("brim_type") || "auto_brim";
    const width = Math.max(0, Number(value("brim_width")) || 0);
    if (["no_brim", "inner_only", "auto_brim"].includes(kind) || !width) return null;
    return {
      kind, width,
      gap: Math.max(0, Number(value("brim_object_gap")) || 0),
      ears: Number(value("brim_ears_max_angle")) || 125,
    };
  }
  function footprints(groups) {
    const boxes = {};
    objs.items.forEach((it, i) => {
      const g = groups[i];
      if (g === "off" || !it.box) return;
      const b = boxes[g] || (boxes[g] = [Infinity, Infinity, -Infinity, -Infinity]);
      const [sx, sy] = objs.scale;
      b[0] = Math.min(b[0], it.box[0] * sx); b[1] = Math.min(b[1], it.box[1] * sy);
      b[2] = Math.max(b[2], it.box[2] * sx); b[3] = Math.max(b[3], it.box[3] * sy);
    });
    const m = 2 * brimMargin();
    return Object.entries(boxes).map(([g, b]) => ({ g, w: b[2] - b[0] + m, d: b[3] - b[1] + m }));
  }
  // Which pieces scale together, about the middle of their footprint (as the
  // slicer scales them: each object where it stands, STLs kept together as one).
  function scaleGroups() {
    const keepStls = (objs.keep ?? objs.overlapping) && (isStl ? 1 : 0) + extraList().length > 1;
    return objs.items.map((it) => (keepStls && it.group.startsWith("f") ? "stl" : it.group));
  }
  // A piece's size (x, y, z mm) at the chosen scale.
  const sizeOf = (it) => (it.size || [0, 0, 0]).map((v, k) => v * objs.scale[k]);
  const scaled = () => objs.scale.some((v) => Math.abs(v - 1) > 1e-6);
  // "Scale": x / y / z in %, locked together by default; shows the size it
  // comes to and warns when that doesn't fit on the bed. Per slice only.
  function renderScale() {
    const box = $("[data-scale]");
    if (!box) return;
    if (!objs.items.length) { box.innerHTML = ""; return; }
    if (!box.querySelector("[data-scale-ax]")) {
      const ax = (k, n) => `<label class="scale-ax">${n} <input type="number" data-scale-ax="${k}" min="1" max="1000" step="1" aria-label="Scale ${n} %"></label>`;
      box.innerHTML = `<div class="field"><span>Scale</span><div><div class="copies scale">
        ${ax(0, "X")}${ax(1, "Y")}${ax(2, "Z")}<span>%</span>
        <button type="button" class="ghost" data-scale-lock aria-label="Keep proportions"></button>
        <button type="button" class="ghost" data-scale-reset title="Back to the file's own size">100%</button>
        </div><small class="hint scale-note" data-scale-note></small><div data-scale-warn></div></div></div>`;
      const inputs = [...box.querySelectorAll("[data-scale-ax]")];
      inputs.forEach((inp) => {
        inp.onchange = () => {
          const k = Number(inp.dataset.scaleAx);
          const v = Math.max(1, Math.min(1000, Number(inp.value) || 100)) / 100;
          if (objs.lock) {
            const r = v / (objs.scale[k] || 1);
            objs.scale = objs.scale.map((x, j) => (j === k ? v : Math.max(0.01, Math.min(10, x * r))));
          } else {
            objs.scale[k] = v;
          }
          scaleChanged();
        };
      });
      box.querySelector("[data-scale-lock]").onclick = () => { objs.lock = !objs.lock; renderScale(); };
      box.querySelector("[data-scale-reset]").onclick = () => { objs.scale = [1, 1, 1]; scaleChanged(); };
    }
    box.querySelectorAll("[data-scale-ax]").forEach((inp) => {
      if (document.activeElement !== inp) inp.value = Math.round(objs.scale[Number(inp.dataset.scaleAx)] * 1000) / 10;
    });
    const lock = box.querySelector("[data-scale-lock]");
    lock.textContent = objs.lock ? "🔒" : "🔓";
    lock.title = objs.lock ? "Locked: change one and the others follow. Click to size X, Y and Z on their own." : "Free: X, Y and Z change on their own. Click to keep proportions.";
    lock.setAttribute("aria-pressed", String(objs.lock));
    box.querySelector("[data-scale-reset]").disabled = !scaled();
    // Size of each object on the plate (pieces that print together count as one).
    const groups = groupsOf();
    const sizes = {};
    objs.items.forEach((it, i) => {
      const g = groups[i];
      if (g === "off" || !it.box) return;
      const b = sizes[g] || (sizes[g] = { lo: [Infinity, Infinity], hi: [-Infinity, -Infinity], z: 0, name: it.name.split(" · ")[0] });
      b.lo = [Math.min(b.lo[0], it.box[0]), Math.min(b.lo[1], it.box[1])];
      b.hi = [Math.max(b.hi[0], it.box[2]), Math.max(b.hi[1], it.box[3])];
      b.z = Math.max(b.z, it.size?.[2] || 0);
    });
    const objsz = Object.values(sizes).map((b) => ({ name: b.name,
      dims: [(b.hi[0] - b.lo[0]) * objs.scale[0], (b.hi[1] - b.lo[1]) * objs.scale[1], b.z * objs.scale[2]] }));
    const fmt = (d) => d.map(mm).join(" × ") + " mm";
    const biggest = objsz.slice().sort((a, b) => b.dims[0] * b.dims[1] - a.dims[0] * a.dims[1])[0];
    box.querySelector("[data-scale-note]").textContent = !biggest ? ""
      : objsz.length === 1 ? `Size: ${fmt(biggest.dims)}` : `${objsz.length} objects, biggest ${fmt(biggest.dims)}`;
    // Too big for the bed (with the brim around it)?
    const bed = bedSize();
    const spec = brimSpec();
    const m = spec && spec.kind !== "brim_ears" ? 2 * (spec.width + spec.gap) : 0;
    const over = bed ? objsz.filter((o) => Math.max(o.dims[0] + m - bed[0], o.dims[1] + m - bed[1]) > 0.01) : [];
    box.querySelector("[data-scale-warn]").innerHTML = over.length
      ? `<div class="notice warn">${over.length === 1 && objsz.length === 1 ? "At this scale it doesn't" : `${esc(over.map((o) => o.name).join(", "))} ${over.length > 1 ? "don't" : "doesn't"}`} fit on the ${bed.map(mm).join(" × ")} mm bed${m ? " (with its brim)" : ""}. Make it smaller.</div>`
      : "";
  }
  function scaleChanged() {
    renderScale();
    renderObjects(false);  // piece sizes, Copies (Max)
    paintObjects();
  }
  // "Copies": 1 up to as many as fit on this bed, spread over the whole plate.
  // "Print by object": each copy (object) printed whole, one after another;
  // then they need the toolhead's clearance around them, so fewer fit.
  const bedSize = () => o.bed?.size || BEDS[printerId];
  const clearance = () => o.bed?.clearance || { radius: 73, rod: 27 };
  const byObject = () => panel?.value("print_sequence") === "by object";
  const copyGap = () => (byObject() ? Math.max(8, clearance().radius + 1) : 8);
  // Tallest object (mm): by object, only one may be taller than the gantry.
  function tallest() {
    const tops = {};
    const groups = groupsOf();
    objs.items.forEach((it, i) => { if (groups[i] !== "off") tops[groups[i]] = Math.max(tops[groups[i]] || 0, sizeOf(it)[2]); });
    return Object.values(tops);
  }
  function renderCopies() {
    renderScale();
    const box = $("[data-copies]");
    const bed = bedSize();
    const painted = !isStl && objs.items.some((it) => it.painted);
    if (!objs.items.length || !bed || painted) { box.innerHTML = ""; return; }
    const byObj = byObject();
    const cl = clearance();
    const heights = tallest();
    const tall = byObj ? heights.filter((h) => h > cl.rod).length : 0;
    objs.max = tall ? 1 : maxCopies(footprints(groupsOf()), bed, copyGap());
    if (objs.copies > objs.max) objs.copies = objs.max;
    // By layer needs no toolhead room, so it's the way to more copies.
    const byLayer = byObj ? maxCopies(footprints(groupsOf()), bed, 8) : 0;
    const limit = `${Math.round(cl.rod * 10) / 10} mm`;  // 27.5, not a rounded 28
    const more = byLayer > objs.max
      ? ` <button type="button" class="link-btn" data-bylayer title="Unticks Print by object: all copies print together, layer by layer">Print by layer</button> to fit up to ${byLayer}.` : "";
    const note = !byObj ? ""
      : tall > 1 ? `Several pieces are over ${limit}, the tallest this printer can move past, so they can't print one at a time.${more}`
      : tall ? `Only 1 copy by object: this part is ${Math.round(Math.max(...heights) * 10) / 10} mm tall and the printhead clears ${limit}.${more}`
      : `Each copy prints whole, one after another, with ${mm(copyGap())} mm around it for the toolhead.${more}`;
    box.innerHTML = `<div class="field"><span>Copies</span><div class="copies">
      <input type="number" data-copy min="1" max="${objs.max}" value="${objs.copies}" aria-label="Copies">
      <button type="button" class="ghost" data-copy-max${objs.max < 2 ? " disabled" : ""}>Max (${objs.max})</button>
      <label class="check" title="Each object (or copy) is printed whole before the next starts: no travel between pieces on every layer, less stringing, and one failed copy doesn't spoil the rest. They need room around them for the toolhead, so fewer fit. Also lets one piece be solid black and another solid white with no colour changes between layers."><input type="checkbox" data-byobj${byObj ? " checked" : ""}> Print by object</label>
      </div>${note ? `<small class="hint">${note}</small>` : ""}</div>`;
    const byBox = box.querySelector("[data-byobj]");
    byBox.onchange = () => { panel?.set("print_sequence", byBox.checked ? "by object" : "by layer"); renderCopies(); paintObjects(); };
    const layerBtn = box.querySelector("[data-bylayer]");
    if (layerBtn) layerBtn.onclick = () => { byBox.checked = false; byBox.onchange(); $("[data-copy]")?.focus(); };
    const input = box.querySelector("[data-copy]");
    const set = (n) => {
      objs.copies = Math.max(1, Math.min(objs.max, Math.round(Number(n)) || 1));
      input.value = objs.copies;
      forcePresets();
      if (objs.copies > 1 && !objs.active) { objs.active = true; showObjects(); return; }
      paintObjects();
    };
    input.onchange = () => set(input.value);
    box.querySelector("[data-copy-max]").onclick = () => set(objs.max);
  }
  // "Skip prime tower when one filament": OrcaSlicer builds the tower whenever
  // more than one filament is loaded, even if every piece prints from the same
  // toolhead. With one toolhead there are no tool changes, so no tower and no
  // flushing are needed. On by default, remembered in this browser.
  const TOWER_KEY = "pp.slice.skipTower";
  let skipTower = true;
  try { skipTower = localStorage.getItem(TOWER_KEY) !== "0"; } catch { /* private mode */ }
  if (embedded) skipTower = false;
  // Toolheads this slice prints from, or 0 when that can't be told (painted colours).
  function headsUsed() {
    const plate = Number($("[data-plate]")?.value || 0);
    const items = objs.items.filter((it) => !isOff(it) && (!plate || !it.plate || it.plate === plate));
    if (!items.length) return slots.length;
    if (!isStl && items.some((it) => it.painted)) return 0;
    return new Set(items.map(slotOf)).size;
  }
  // The tower is left to the panel when Prime tower > Enable was set there by hand.
  const towerByHand = () => { try { return "enable_prime_tower" in (panel?.overrides() || {}); } catch { return false; } };
  const towerOff = () => skipTower && headsUsed() === 1 && !towerByHand();
  function renderPrime() {
    const box = $("[data-prime]");
    if (!box) return;
    const n = headsUsed();
    const note = !skipTower ? ""
      : towerByHand() ? "Prime tower is set in the settings below, so that wins."
      : n === 1 ? "Only one toolhead is used, so this slice has no prime tower."
      : n > 1 ? `Uses ${n} toolheads, so the prime tower stays.` : "Painted colours: the prime tower stays.";
    // One line: the note shows on hover (it used to take a line of its own).
    const tip = `With one filament there are no colour changes, so the prime tower (and the flushing it holds) only wastes filament and time.${note ? ` ${note}` : ""}`;
    box.innerHTML = `<div class="field"><span>Prime tower</span><label class="check" title="${esc(tip)}">
      <input type="checkbox" data-skip-tower${skipTower ? " checked" : ""}> Skip when one filament</label></div>`;
    box.querySelector("[data-skip-tower]").onchange = (e) => {
      skipTower = e.target.checked;
      try { localStorage.setItem(TOWER_KEY, skipTower ? "1" : "0"); } catch { /* private mode */ }
      renderPrime();
    };
  }
  // "Auto-orient STLs": each STL goes on the bed on the side with the least
  // overhang, unless it has a print orientation saved on the model page
  // (that one wins). On by default, remembered in this browser.
  const ORIENT_KEY = "pp.slice.autoOrient";
  try { objs.auto = localStorage.getItem(ORIENT_KEY) !== "0"; } catch { objs.auto = true; }
  // This STL's saved way up (the model page's Print orientation): undefined =
  // not fetched yet, null = not set (auto-orient decides), identity = as the file lies.
  objs.orient = undefined;
  async function fetchOrient() {
    try { objs.orient = (await api(`/api/files/${encodeURIComponent(file.id)}/orientation`)).matrix || null; } catch { objs.orient = null; }
    renderOrient();
  }
  async function saveOrient(matrix, note) {
    objs.orientNote = "Saving...";
    renderOrient();
    try {
      objs.orient = (await api(`/api/files/${encodeURIComponent(file.id)}/orientation`, {
        method: "PUT", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ matrix }),
      })).matrix || null;
      objs.orientNote = note || "";
      loadObjects();  // the preview (and what gets sliced) turns
    } catch (e) { objs.orientNote = `Not saved: ${e.message}`; }
    renderOrient();
  }
  // Way up on the bed for the STL itself: Auto, as the file lies, or tipped a quarter turn.
  function orientRow(check) {
    if (!isStl) return check;
    const m = objs.orient;
    const kept = !!m && isIdentity(m), turned = !!m && !kept;
    // Auto and As file show on their button; only a tipped part needs words.
    const note = objs.orientNote || (turned ? "Saved way up" : "");
    const btn = (act, label, on, tip) => `<button type="button" class="small${on ? "" : " ghost"}" data-orient-act="${act}" aria-pressed="${on}" title="${esc(tip)}">${label}</button>`;
    return `<div class="orient-row" title="How ${esc(file.name)} goes on the bed. Saved for this STL (the model page's Print orientation), so it's used every time.">
      ${btn("auto", "Auto", !m && objs.auto, "Turn it to the side with the least overhang")}
      ${btn("file", "As file", kept || (!m && !objs.auto), "Print it the way the file lies, e.g. base flat on the bed")}
      ${btn("x", "Tip ↕", false, "Tip it over a quarter turn (front to back)")}
      ${btn("y", "Tip ↔", false, "Tip it over a quarter turn (side to side)")}
      ${check}</div>${note ? `<small class="hint">${esc(note)}</small>` : ""}`;
  }
  async function orientAct(act) {
    if (act === "file") return saveOrient(IDENTITY3.slice());
    // Auto and tips start from what the preview shows now.
    let now = objs.orient;
    if ((act === "auto" || !now) && (act === "auto" || objs.auto)) {
      objs.orientNote = "Finding the side with the least overhang...";
      renderOrient();
      try { now = (await api(`/api/slicer/orient?file_id=${encodeURIComponent(file.id)}`)).matrix; } catch (e) {
        objs.orientNote = `Auto-orient failed: ${e.message}`; renderOrient(); return;
      }
      if (act === "auto") return saveOrient(now || IDENTITY3.slice());
    }
    return saveOrient(mulM(turnM(act, 90), now || IDENTITY3));
  }
  function renderOrient() {
    const box = $("[data-orient]");
    if (!box) return;
    if (!isStl && !extraList().length) { box.innerHTML = ""; return; }
    const check = `<label class="check" title="Turns each STL so it prints with the least overhang (the way it lies in the file isn't always the way to print it). A print orientation saved on the model page always wins. Off: STLs print the way they lie in the file, or their saved print orientation.">
      <input type="checkbox" data-auto-orient${objs.auto ? " checked" : ""}> Auto-orient STLs</label>`;
    box.innerHTML = `<div class="field"><span>Way up</span>${orientRow(check)}</div>`;
    box.querySelector("[data-auto-orient]").onchange = (e) => {
      objs.auto = e.target.checked;
      try { localStorage.setItem(ORIENT_KEY, objs.auto ? "1" : "0"); } catch { /* private mode */ }
      renderOrient();
      loadObjects(); // the pieces (and the preview) turn
    };
    box.querySelectorAll("[data-orient-act]").forEach((b) => (b.onclick = () => orientAct(b.dataset.orientAct)));
  }
  if (isStl) fetchOrient();
  function objectsChanged() {
    if (!objs.active) return;
    renderObjects(false);
    syncRows();
    paintObjects();
  }

  // What's on toolhead i (0-based): colour, material and the spool's brand.
  function headInfo(i) {
    const h = head(i);
    const colour = slotColour(i);
    if (h && h.loaded === false) return { colour, empty: true, type: "Empty", detail: "nothing loaded" };
    const type = (h?.type || "").trim() || slots[i]?.type || "";
    const detail = (h?.spool || "").trim() || (h?.vendor || "").trim() || (!h && slots[i]?.type ? "as in the file" : "");
    return { colour, type: type || "Not set", detail };
  }
  const headTitle = (i) => { const k = headInfo(i); return [slotTag(i), k.type, k.detail].filter(Boolean).join(" · "); };
  // Pieces on the plate first; with many files the rest fold away.
  function sibRows(qty) {
    const row = (s) => `<label class="check"><input type="checkbox" data-with="${esc(s.id)}"${objs.together.has(s.id) ? " checked" : ""}> ${esc(s.name)}${objs.together.has(s.id) ? ` ${qty(s.id, objs.counts[s.id] || 1)}` : ""}</label>`;
    const on = siblings.filter((s) => objs.together.has(s.id));
    const off = siblings.filter((s) => !objs.together.has(s.id));
    const fold = off.length && on.length && (kit || siblings.length > 10);
    return on.map(row).join("") + (fold
      ? `<details class="others"><summary>Add other files (${off.length})</summary>${off.map(row).join("")}</details>`
      : off.map(row).join(""));
  }
  function renderObjects(withPreview) {
    const n = choices();
    const stlCount = (isStl ? 1 : 0) + extraList().length;
    const qty = (id, n) => `<input type="number" class="qty" min="1" max="20" value="${n}" data-qty="${esc(id)}" aria-label="How many" title="How many">`;
    const together = siblings.length ? `<details class="together"${objs.together.size || kit ? " open" : ""}><summary>${kit ? `Build set: <b>${esc(kit.name)}</b> · ${stlCount} pieces` : `Also put on the plate${
      objs.together.size ? ` (${objs.together.size})` : ""}`}</summary>${isStl ? `<label class="check main">${esc(file.name)} ${qty(file.id, objs.mainCount)}</label>` : ""}${sibRows(qty)}
      ${stlCount > 1 ? `<div class="place-row"><label class="check"><input type="checkbox" data-keep${(objs.keep ?? objs.overlapping) ? " checked" : ""}> Keep their positions (they fit together as one model)</label>
        <button type="button" class="small" data-auto-place title="Turn every part onto its best flat face (least overhang) and lay them out apart on the bed. Saves that way up for each STL.">Auto-orient</button></div>
        <div data-place-note></div>` : ""}</details>` : "";
    const many = objs.items.length > 1;
    const painted = objs.items.some((it) => it.painted);
    const box = objBox.querySelector("[data-obj-dynamic]");
    // Small swatches on each piece's row: click one to put the piece on that toolhead.
    const sws = Array.from({ length: n }, (_, i) => {
      const c = slotColour(i);
      return `<button type="button" class="sw${headInfo(i).empty ? " empty" : ""}" data-set="${i + 1}" style="--c:${esc(c)};--on:${inkOn(c)}" title="${esc(headTitle(i))}">${esc(slotTag(i))}</button>`;
    }).join("") + (many ? `<button type="button" class="sw off" data-set="0" title="Don't print this piece">✕</button>` : "");
    const dynamic = `
      <div class="head-key">${Array.from({ length: n }, (_, i) => {
        const k = headInfo(i), c = slotColour(i);
        const cname = k.empty ? "" : colorName((c || "").slice(0, 7));
        return `<span class="key" title="${esc(headTitle(i))}"><span class="sw${k.empty ? " empty" : ""}" style="--c:${esc(c)};--on:${inkOn(c)}">${esc(slotTag(i))}</span>`
          + `<span><b>${esc([cname, k.empty ? "Empty" : k.type].filter(Boolean).join(" "))}</b><small>${esc(k.detail || "")}</small></span></span>`;
      }).join("")}</div>
      <small class="brush-hint">${many ? `Pick each piece's ${amsSlots ? "AMS slot" : isU1 ? "toolhead" : "filament"} on its row. Click a piece in the preview to find its row.`
        : `Print this piece from ${amsSlots ? "AMS slot" : isU1 ? "toolhead" : "filament"}:`}</small>
      <div class="obj-rows">${objs.items.map((it, i) => `
        <div class="obj-row" data-row="${i}">
          <span class="obj-name">${esc(it.name)}<small>${sizeOf(it).map(mm).join(" × ")} mm${proj.plates > 1 && it.plate ? ` · plate ${it.plate}` : ""}${it.painted ? " · painted" : ""}</small></span>
          <span class="sws" role="group" aria-label="Toolhead for ${esc(it.name)}">${sws}</span></div>`).join("")}</div>
      ${painted ? `<small class="hint">Painted pieces keep their painted colours; the toolhead here is for the unpainted rest.</small>` : ""}`;
    if (!withPreview) renderCopies();
    if (box && !withPreview) {
      const top = box.querySelector(".obj-rows")?.scrollTop || 0;
      box.innerHTML = dynamic;
      box.querySelector(".obj-rows").scrollTop = top;
    } else {
      objBox.innerHTML = `<div class="plate-head"><h3>Colours</h3>${together}</div>
        <div class="obj-preview" data-preview title="Build plate${BEDS[printerId] ? ` (${BEDS[printerId].join(" × ")} mm)` : ""}. Drag to turn, scroll to zoom${many ? ", click a piece to colour it" : ""}. The slicer centres the model, or lays pieces out when they print separately or as copies."><small class="muted">Loading preview...</small></div>
        ${objs.onlyNote || ""}
        <small class="muted">Layout only. <button type="button" class="link-btn" data-plate-layers>Preview layers</button> to see skin, walls and infill.</small>
        <div data-obj-dynamic>${dynamic}</div>`;
      objBox.querySelector("[data-plate-layers]").onclick = () => $("[data-trial]").click();
      objBox.querySelectorAll("[data-with]").forEach((c) => (c.onchange = () => {
        if (c.checked) objs.together.add(c.dataset.with); else objs.together.delete(c.dataset.with);
        forcePresets();
        savePlate();
        loadObjects();
      }));
      objBox.querySelectorAll("[data-qty]").forEach((q) => {
        q.onclick = (e) => e.stopPropagation();
        q.onchange = () => {
          const n = Math.max(1, Math.min(20, Math.round(Number(q.value)) || 1));
          if (q.dataset.qty === file.id) objs.mainCount = n; else objs.counts[q.dataset.qty] = n;
          forcePresets();
          loadObjects();
        };
      });
      const keep = objBox.querySelector("[data-keep]");
      if (keep) keep.onchange = () => { objs.keep = keep.checked; objs.placeNote = ""; paintObjects(); };
      const auto = objBox.querySelector("[data-auto-place]");
      if (auto) auto.onclick = () => autoPlace();
    }
    const dyn = objBox.querySelector("[data-obj-dynamic]");
    dyn.onclick = (e) => {
      const set = e.target.closest("[data-set]");
      if (!set) return;
      const piece = objs.items[Number(set.closest("[data-row]").dataset.row)];
      if (!piece) return;
      const before = choices();
      objs.assign[piece.key] = Number(set.dataset.set);
      forcePresets();
      savePlate();
      syncRows();
      if (choices() !== before) renderObjects(false);
      paintObjects();
    };
    dyn.onmouseover = (e) => { const r = e.target.closest("[data-row]"); viewer?.highlight(r ? Number(r.dataset.row) : null); };
    dyn.onmouseleave = () => viewer?.highlight(objs.picked ?? null);
  }

  let loadSeq = 0;
  async function loadObjects() {
    const seq = ++loadSeq;
    const extra = extraList().join(",");
    const q = `file_id=${encodeURIComponent(file.id)}&extra=${encodeURIComponent(extra)}&auto=${objs.auto ? 1 : 0}`;
    renderOrient();
    let data;
    try {
      [data] = await Promise.all([api(`/api/slicer/objects?${q}`), loadOwn()]);
    } catch (e) {
      if (siblings.length) objBox.innerHTML = `<div class="notice warn">Couldn't list the pieces: ${esc(e.message)}</div>`;
      syncRows();
      return;
    }
    if (seq !== loadSeq) return;
    objs.items = data.items;
    objs.overlapping = data.overlapping;
    // STL pieces start on different loaded toolheads; a 3MF keeps what the file says.
    // Added STLs too.
    const loaded = loadedCount();
    for (const it of objs.items) {
      if (it.key.startsWith("f") && !(it.key in objs.assign)) objs.assign[it.key] = kit ? 1
        : made?.used.length === 1 ? made.used[0] : ((it.extruder - 1) % loaded) + 1;
    }
    if (only && !objs.restored) {
      objs.restored = true;
      const names = (list) => list.map(stlStem).join(", ");
      const { off, missing } = pickPieces(objs.items, only.map((x) => x.name));
      if (missing.length === only.length) {
        objs.onlyNote = `<div class="notice warn">Couldn't find ${esc(names(missing))} by name in this file, so everything in it is on the plate. Use ✕ to leave pieces off.</div>`;
      } else {
        off.forEach((key) => (objs.assign[key] = 0));
        objs.onlyNote = `<small class="muted">Only your ticked parts are on the plate: ${esc(names(only.map((x) => x.name)))}.${
          missing.length ? ` ${esc(names(missing))} ${missing.length > 1 ? "aren't" : "isn't"} in this file, so ${missing.length > 1 ? "their STLs were" : "its STL was"} added.` : ""}</small>`;
        if (missing.length) {
          only.filter((x) => missing.includes(x.name)).forEach((x) => objs.together.add(x.id));
          return loadObjects();
        }
      }
    }
    if (savedPlate && !objs.restored) {
      objs.restored = true;
      for (const it of objs.items) if (savedPlate.off.includes(it.key)) objs.assign[it.key] = 0;
    }
    compactFilaments();
    objs.picked = null;
    forcePresets();
    objs.active = objs.items.length > 0 || extraList().length > 0 || objs.copies > 1;
    objs.q = q;
    objs.mesh = null;
    showObjects();
  }

  // A project that lists more filaments than the printer has toolheads (a
  // Bambu project lists every AMS slot) but whose objects use few enough:
  // keep only the used ones, each object moved to its new number.
  function compactFilaments() {
    if (isStl || objs.compact || listed <= o.printer.max_filaments || objs.items.some((it) => it.painted)) return;
    const used = [...new Set(objs.items.map((it) => it.extruder))].sort((a, b) => a - b);
    if (!used.length || used.length > o.printer.max_filaments || used[used.length - 1] > listed) return;
    const keep = used.map((u) => slots[u - 1]);
    d.filaments = used.map((u) => d.filaments[u - 1]);
    slots.splice(0, slots.length, ...keep);
    baseCount = slots.length;
    objs.items.forEach((it) => { if (objs.assign[it.key] !== 0) objs.assign[it.key] = used.indexOf(it.extruder) + 1; });
    objs.compact = true;
    chosen = [];
    renderFilRows();
    fillFor(machineSel.value, false);
    check();
  }

  async function showObjects() {
    const seq = loadSeq, q = objs.q;
    viewer?.dispose();
    viewer = null;
    if (!objs.active) { objBox.innerHTML = ""; renderCopies(); syncRows(); return; }
    renderObjects(true);
    renderCopies();
    syncRows();
    paintObjects();
    const prev = objBox.querySelector("[data-preview]");
    if (!prev) return;
    try {
      if (!objs.mesh) {
        const res = await fetch(`/api/slicer/objects/mesh?${q}`);
        if (!res.ok) throw new Error(res.statusText);
        objs.mesh = await res.arrayBuffer();
      }
      const buf = objs.mesh.slice(0);
      if (seq !== loadSeq || !prev.isConnected) return;
      prev.innerHTML = "";
      viewer = createPartsViewer(prev, buf, {
        bed: BEDS[printerId],
        onLook: (side) => {
          prev.querySelectorAll(".view-btns [data-look]").forEach((b) => b.setAttribute("aria-pressed", "false"));
          const note = prev.querySelector(".view-note");
          if (note) note.hidden = side !== "bottom";
        },
        // Clicking a piece lights up its row (click it again to let go); its toolhead is picked there.
        onPick: (i) => {
          if (!objs.items[i] || objs.items.length < 2) return;
          objs.picked = objs.picked === i ? null : i;
          viewer?.highlight(objs.picked);
          paintObjects();
          if (objs.picked !== null) objBox.querySelector(`[data-row="${i}"]`)?.scrollIntoView({ block: "nearest" });
        },
      });
      paintObjects();
      viewButtons(prev);
    } catch (e) {
      prev.innerHTML = `<small class="muted">No preview (${esc(e.message)})</small>`;
    }
  }
  // Top / Underneath buttons on the preview. Pieces printed face down under
  // another one (text in a coaster's bottom) can't be seen from above, so the
  // preview opens from underneath and says why.
  function viewButtons(prev) {
    const v = viewer;
    if (!v) return;
    let hidden = [];
    try { hidden = v.covered(); } catch { hidden = []; }
    const names = hidden.map((i) => objs.items[i]?.name).filter(Boolean);
    const bar = document.createElement("div");
    bar.className = "view-btns";
    bar.innerHTML = `<button type="button" data-look="above" title="Angled view from above">3D</button>
      <button type="button" data-look="below" title="Angled view from under the bed: the face that prints on the plate">Underneath</button>`;
    const set = (where) => {
      v.look(where);
      const note = prev.querySelector(".view-note");
      if (note) note.hidden = where !== "below";
      bar.querySelectorAll("[data-look]").forEach((b) => b.setAttribute("aria-pressed", String(b.dataset.look === where)));
    };
    bar.onclick = (e) => { const b = e.target.closest("[data-look]"); if (b) set(b.dataset.look); };
    prev.append(bar);
    if (hidden.length) {
      const note = document.createElement("small");
      note.className = "view-note";
      note.textContent = `Seen from underneath: ${names.length > 2 ? `${hidden.length} pieces` : names.join(" and ")} print${hidden.length === 1 ? "s" : ""} face down under other pieces.`;
      prev.append(note);
      set("below");
    } else {
      set("above");
    }
  }
  loadObjects();
  $("[data-close]").onclick = () => dlg.close();
  $("[data-plate]")?.addEventListener("change", renderPrime);
  const printAfter = $("[data-print-after]");
  const goLabel = () => (printAfter?.checked ? "Slice & print" : $("[data-replace]")?.checked ? "Slice & replace" : saveCopy ? "Slice new copy" : "Slice");
  if (printAfter) printAfter.onchange = () => { go.textContent = goLabel(); };
  if ($("[data-replace]")) $("[data-replace]").onchange = () => { go.textContent = goLabel(); };

  $("[data-trial]").onclick = () => slice(true);
  go.onclick = () => slice(false);
  async function slice(trial) {
    let overrides, temps, customSkin;
    let pauseLayers = [];
    try {
      overrides = panel.overrides(); temps = tempsBody();
      customSkin = panel.customSkin();
      if (customSkin && (!isStl || extraList().length)) throw new Error("Custom Skin requires a single STL. Remove the extra STL files from the plate, or clear the Custom Skin image.");
      pauseLayers = parsePauses($("[data-pauses]")?.value || "");
      const none = mode() === "presets" ? unpicked() : [];
      if (none.length) throw new Error(unpickedText(none));
    } catch (e) {
      progress.innerHTML = `<div class="notice error">${esc(e.message)}</div>`;
      return;
    }
    const body = {
      file_id: file.id, printer: printerId, mode: mode(),
      machine: machineSel.value, process: processSel.value, bed_type: bedSel.value,
      // An unused slot without a preset still needs one for the slicer to load.
      filaments: filSels().map((s) => s.value || filSels().find((x) => x.value)?.value || s.options[1]?.value || ""), plate: Number($("[data-plate]")?.value || 0),
      overrides, author_profile: author(), auto_orient: !!objs.auto, part_settings: own.use,
    };
    if (saveCopy) body.save_copy = true;
    if (!trial && $("[data-replace]")?.checked) body.replace_file = replaces.id;
    if (towerOff()) body.overrides = { ...overrides, enable_prime_tower: "0" };
    if (customSkin) body.custom_skin = customSkin;
    if (temps) body.temps = temps;
    // A lone piece left on its own toolhead slices the file as it is.
    const lone = objs.items.length === 1 && !extraList().length && !siblings.length && !objs.compact && objs.copies === 1
      && slotOf(objs.items[0]) === objs.items[0].extruder;
    if (objs.active && !lone) {
      const assign = {};
      objs.items.forEach((it) => {
        const slot = slotOf(it);
        // A 3MF only gets the changes; STLs are rebuilt, so every piece counts
        // (and every object of a project whose unused filaments were dropped).
        if (isStl || objs.compact || it.key.startsWith("f") || slot !== it.extruder) assign[it.key] = slot;
      });
      body.assign = assign;
      body.extra_files = extraList();
      body.keep_positions = objs.keep ?? objs.overlapping;
      body.colours = slots.map((s, i) => (headColour(i) || (objs.compact ? s.colour || "" : "")).slice(0, 7));
    }
    // The sliced file carries the loaded spools' colours, so its card picture,
    // the Print dialog and the plate preview show what this dialog showed.
    if (!body.colours) {
      const cols = slots.map((_, i) => headColour(i).slice(0, 7));
      if (cols.some(Boolean)) body.colours = cols;
    }
    if (objs.copies > 1) body.copies = objs.copies;
    if (pauseLayers.length) body.pause_layers = pauseLayers;
    if (scaled()) body.scale = objs.scale.map((v) => Math.round(v * 1e5) / 1e5);
    if (trial) {
      if (proj.plates > 1 && !body.plate) {
        progress.innerHTML = '<div class="notice">Choose a single plate under Plates to preview it.</div>';
        $("[data-plate]")?.focus();
        return;
      }
      progress.replaceChildren();
      const colours = Object.fromEntries(slots.map((_, i) => [i, slotColour(i)]));
      return showLayers(file.name + " · Trial slice", colours, { body });
    }
    go.disabled = $("[data-trial]").disabled = true;
    go.textContent = "Slicing...";
    await saveRemembered();
    const enabled = [...dlg.querySelectorAll("select:enabled, input:enabled")];
    enabled.forEach((x) => (x.disabled = true));
    if (printAfter?.checked) body.print_after = true;
    const byType = {};
    body.filaments.forEach((n, i) => {
      const t = loadedType(i) || slots[i]?.type;
      if (t) byType[t.toUpperCase()] = n;
    });
    saveLast(printerId, { start: hasOwn ? start() : last.start, machine: body.machine,
      process: body.process, bed_type: body.bed_type, bedV: 2, filaments: body.filaments, byType });
    progress.innerHTML = `<div class="notice">Sending to the slicer...</div>`;
    let job;
    try {
      job = await api("/api/slicer/jobs", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
    } catch (e) {
      progress.innerHTML = `<div class="notice error">${esc(e.message)}</div>`;
      go.disabled = false;
      go.textContent = goLabel();
      $("[data-trial]").disabled = false; enabled.forEach((x) => (x.disabled = false));
      return;
    }
    running = job;
    if (body.print_after) {
      // Nothing left to watch here: the printer card shows the slice and the send.
      progress.innerHTML = `<div class="notice success">Slicing in the background. It goes to ${esc(printerName)} when it's done.</div>`;
      loadPrinters();
      setTimeout(() => dlg.open && dlg.close(), 1200);
      return;
    }
    const started = Date.now();
    const poll = async () => {
      try { job = await api(`/api/slicer/jobs/${job.id}`); } catch (e) { job = { ...job, message: e.message }; }
      const secs = Math.round((Date.now() - started) / 1000);
      if (job.state === "done" || job.state === "failed") running = null;
      if (job.state === "done") {
        // Kept short (filament, pauses and warnings share the result box) so the
        // dialog still fits on one screen after slicing.
        const warn = job.warnings?.length ? `<ul class="slice-warns">${job.warnings.map((w) => `<li>${esc(w)}</li>`).join("")}</ul>` : "";
        const paused = job.pauses?.length ? `<span class="used">⏸ Pauses before layer ${job.pauses.map((p) => `${p.layer}${p.z != null ? ` (${p.z} mm)` : ""}`).join(", ")}</span>` : "";
        const used = (job.usage || []).map((g, i) => (g > 0 ? `<span class="used">${swatch(slotColour(i))} ${esc(slotTag(i))} ${g < 10 ? g.toFixed(1) : Math.round(g)} g</span>` : "")).join("");
        progress.innerHTML = `<div class="notice success"><span class="notice-icon">✓</span><div class="notice-body"><strong>Done in ${secs} s!</strong> Saved ${job.outputs.map((p) => `<code>${esc(p.split("/").pop())}</code>`).join(", ")}.${used || paused ? `<div class="usage">${used}${paused}</div>` : ""}${warn}</div></div>`;
        go.textContent = "Edit & re-slice";
        go.disabled = false;
        // The file this window was opened from is gone: start again from the new one.
        go.hidden = !!body.replace_file;
        go.onclick = () => {
          saveCopy = true;
          enabled.forEach((x) => (x.disabled = false));
          if (printAfter) printAfter.checked = false;
          const toggle = $("[data-process-panel] [data-toggle]");
          if (toggle?.getAttribute("aria-expanded") === "false") toggle.click();
          progress.innerHTML = '<small class="muted">The next slice will be saved as a new copy.</small>';
          go.textContent = "Slice new copy";
          go.onclick = () => slice(false);
          $("[data-trial]").disabled = false;
          $("[data-temps]").scrollIntoView({ block: "nearest" });
        };
        $("[data-close]").textContent = "Close";
        dlg.onclose = () => onDone?.(job);
        return;
      }
      if (job.state === "failed") {
        progress.innerHTML = `<div class="notice error">${esc(job.message)}${job.log ? `<details><summary>Slicer log</summary><pre>${esc(job.log.slice(-2000))}</pre></details>` : ""}</div>`;
        go.textContent = goLabel();
        go.disabled = $("[data-trial]").disabled = false;
        enabled.forEach((x) => (x.disabled = false));
        return;
      }
      progress.innerHTML = `<div class="notice">${esc(job.state === "queued" ? "Waiting for another slice to finish..." : job.message || "Slicing...")} ${secs} s
        <small class="muted">· You can close this window; it keeps slicing.</small></div>`;
      timer = setTimeout(poll, 1500);
    };
    poll();
  }
}
