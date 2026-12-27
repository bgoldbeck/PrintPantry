// "Process settings" in the Slice dialog: OrcaSlicer's process tab (Quality,
// Strength, Speed, Support, Multimaterial, Others) as changes on top of the
// picked process preset or the project's own settings, plus named presets of
// those changes, shared by all printers.
const esc = (s) =>
  String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]);

async function api(path, opts) {
  const res = await fetch(path, opts);
  if (res.status === 401) { location.href = "/login"; throw new Error("login"); }
  if (!res.ok) throw new Error((await res.json().catch(() => ({}))).detail || res.statusText);
  return res.json();
}

let CATALOG = null;
export async function catalog() {
  if (!CATALOG) {
    CATALOG = await api("/static/process_catalog.json");
    CATALOG.byKey = {};
    CATALOG.tabs.forEach((t) => t.groups.forEach((g) => g.options.forEach((o) => (CATALOG.byKey[o.key] = o))));
  }
  return CATALOG;
}

const PRINTER_NAMES = { u1: "U1", p1s: "P1S" };
const LAST_KEY = "pp.slice.processPreset";
const remembered = (printerId) => { try { return JSON.parse(localStorage.getItem(LAST_KEY) || "{}")[printerId] || ""; } catch { return ""; } };
function remember(printerId, name) {
  try {
    const all = JSON.parse(localStorage.getItem(LAST_KEY) || "{}");
    all[printerId] = name;
    localStorage.setItem(LAST_KEY, JSON.stringify(all));
  } catch { /* private mode */ }
}

// How a value is shown in its input ("15%" -> "15" for percent settings).
export function shown(opt, v) {
  if (v == null) return "";
  v = Array.isArray(v) ? v[0] : v;
  v = String(v);
  if (opt.type === "percent") return v.replace(/%$/, "");
  return v;
}
// Same value? ("0.20" == "0.2", "15" == "15%" for percent settings)
function same(opt, a, b) {
  a = shown(opt, a); b = shown(opt, b);
  if (a === b) return true;
  const na = Number(a.replace(/%$/, "")), nb = Number(b.replace(/%$/, ""));
  return a.endsWith("%") === b.endsWith("%") && a !== "" && b !== "" && !isNaN(na) && !isNaN(nb) && Math.abs(na - nb) < 1e-9;
}
// Would the app take this value? (A Bambu project can hold values OrcaSlicer rejects.)
export function acceptable(opt, v) {
  const s = shown(opt, v);
  if (opt.type === "enum") return (opt.choices || []).some((c) => c[0] === s);
  if (opt.type === "bool") return s === "0" || s === "1";
  if (opt.type === "string") return s.length <= 200 && !/[\r\n]/.test(s);
  const pct = opt.type === "floatpct" && s.endsWith("%");
  const n = Number(pct ? s.slice(0, -1) : s);
  if (s === "" || isNaN(n)) return false;
  if (opt.type === "int" && !Number.isInteger(n)) return false;
  if (!pct && opt.min != null && n < opt.min) return false;
  if (!pct && opt.max != null && n > opt.max) return false;
  return true;
}

// ctx: { printerId, fileId, base() -> { mode: "project" (the 3MF's own settings) | "presets", process, machine } }
export function createProcessPanel(box, ctx) {
  const state = { cat: null, base: {}, baseKey: "", overrides: {}, presets: [], loaded: "", open: !!ctx.reslice,
    tab: 0, advanced: false, filter: "", saving: false, error: "" };
  box.className = "field proc-field";
  box.innerHTML = `<span>Settings</span><div class="proc"><small class="muted">Loading settings...</small></div>`;
  const root = box.querySelector(".proc");
  // Per-dialog mesh treatment, deliberately separate from Orca preset overrides.
  const skin = { image: null, name: "", depth: "0.4", error: "", busy: false, selection: 0 };

  function skinEditor() {
    if (!ctx.customSkinSupported) return `<div class="notice"><strong>Custom Skin</strong><p>Custom Skin requires a single STL; 3MF projects are unsupported.</p></div>`;
    return `<div class="notice"><strong>Custom Skin · image relief</strong>
      <p class="hint">Adds raised detail to the near-horizontal top surfaces of one STL part. Black or transparent is flat. White is full height. The image fits once across the part.</p>
      <label class="proc-opt"><span class="proc-label">Pattern image (optional)</span><input type="file" data-skin-image accept="image/png,image/jpeg,image/webp"></label>
      <button type="button" class="ghost" data-skin-wood>Use Wood Grain</button>
      <small class="hint" role="status">${skin.busy ? "Reading image…" : skin.name ? esc(skin.name) : "PNG, JPEG or WebP, up to 10 MB"}</small>
      ${skin.image || skin.busy || skin.error ? `<button type="button" class="ghost" data-skin-clear>Clear image</button>` : ""}
      <label class="proc-opt"><span class="proc-label">Relief depth (mm)</span><input type="number" data-skin-depth min="0.1" max="0.6" step="0.05" value="${esc(skin.depth)}"></label>
      ${skin.error ? `<div class="notice error" role="alert">${esc(skin.error)}</div>` : ""}
      <small class="hint">For this slice only; images are not saved in process presets. Remove extra STL files before using Custom Skin.</small></div>`;
  }

  function woodGrain() {
    // Long curved growth rings, gently warped around an off-centre knot.
    const width = 128, height = 128;
    let pixels = "";
    for (let y = 0; y < height; y++) {
      for (let x = 0; x < width; x++) {
        const u = x / (width - 1), v = y / (height - 1);
        const dx = u - 0.64, dy = (v - 0.42) * 0.24;
        const knot = Math.exp(-(dx * dx / 0.025 + dy * dy / 0.008));
        const bend = 0.025 * Math.sin(v * 10) + 0.013 * Math.sin(v * 23 + u * 4);
        const growth = Math.sqrt(dx * dx + dy * dy + 0.0003) + bend;
        const rings = Math.sin(growth * 112 + 0.7 * Math.sin(growth * 29));
        const fine = Math.sin(u * 290 + 3 * Math.sin(v * 11) + knot * 6);
        const ridge = Math.pow((rings + 1) / 2, 3);
        const value = Math.round(255 * Math.max(0, Math.min(1, 0.08 + 0.78 * ridge + 0.07 * (fine + 1) / 2 - 0.04 * knot)));
        pixels += String.fromCharCode(value);
      }
    }
    ++skin.selection; // A late upload decode must not overwrite this choice.
    skin.image = { width, height, pixels: btoa(pixels) };
    skin.name = "Wood Grain"; skin.busy = false; skin.error = "";
    render();
  }

  async function readSkin(file) {
    const selection = ++skin.selection;
    skin.image = null; skin.name = ""; skin.error = ""; skin.busy = !!file; render();
    if (!file) return;
    let bitmap;
    try {
      if (!/^(image\/png|image\/jpeg|image\/webp)$/.test(file.type)) throw new Error("Choose a PNG, JPEG or WebP image.");
      if (!file.size || file.size > 10 * 1024 * 1024) throw new Error("Choose an image no larger than 10 MB.");
      bitmap = await createImageBitmap(file);
      if (selection !== skin.selection) return;
      const ratio = Math.min(1, 256 / Math.max(bitmap.width, bitmap.height));
      const width = Math.max(2, Math.round(bitmap.width * ratio));
      const height = Math.max(2, Math.round(bitmap.height * ratio));
      const canvas = document.createElement("canvas");
      canvas.width = width; canvas.height = height;
      const drawing = canvas.getContext("2d", { willReadFrequently: true });
      if (!drawing) throw new Error("Image decoding is unavailable in this browser.");
      drawing.drawImage(bitmap, 0, 0, width, height);
      const rgba = drawing.getImageData(0, 0, width, height).data;
      let pixels = "";
      for (let i = 0; i < rgba.length; i += 4) pixels += String.fromCharCode(Math.round((0.2126 * rgba[i] + 0.7152 * rgba[i + 1] + 0.0722 * rgba[i + 2]) * rgba[i + 3] / 255));
      skin.image = { width, height, pixels: btoa(pixels) }; skin.name = file.name;
    } catch (err) {
      if (selection === skin.selection) skin.error = `Couldn't read Custom Skin: ${err.message || "Invalid image"}`;
    } finally {
      bitmap?.close();
      if (selection === skin.selection) { skin.busy = false; render(); }
    }
  }

  const changedKeys = () => Object.keys(state.overrides);
  const label = (k) => state.cat?.byKey[k]?.label || k;
  const valueText = (k) => {
    const o = state.cat.byKey[k], v = shown(o, state.overrides[k]);
    if (o.type === "bool") return v === "1" ? "on" : "off";
    if (o.type === "enum") return (o.choices.find((c) => c[0] === v) || [v, v])[1];
    return `${v}${o.type === "percent" ? "%" : o.unit && !/%/.test(o.unit) ? ` ${o.unit}` : ""}`;
  };

  function summary() {
    const keys = changedKeys();
    if (!keys.length) return `<small class="hint">${state.open ? "" : "No changes. Edit for walls, infill, speeds, supports and more."}</small>`;
    const list = keys.slice(0, 6).map((k) => `${esc(label(k))} <b>${esc(valueText(k))}</b>`).join(" · ");
    return `<small class="hint proc-summary">${keys.length} changed: ${list}${keys.length > 6 ? ` · and ${keys.length - 6} more` : ""}</small>`;
  }

  function presetOptions() {
    const opts = [`<option value="">${changedKeys().length && !state.loaded ? "Your changes (not saved)" : "No saved preset"}</option>`];
    for (const p of state.presets) {
      const where = PRINTER_NAMES[p.printer] || p.printer;
      opts.push(`<option value="${esc(p.name)}"${p.name === state.loaded ? " selected" : ""}>${esc(p.name)} · ${Object.keys(p.overrides).length} setting${Object.keys(p.overrides).length === 1 ? "" : "s"}${where && where.toLowerCase() !== ctx.printerId ? ` · made on ${esc(where)}` : ""}</option>`);
    }
    return opts.join("");
  }

  function input(o) {
    const has = o.key in state.overrides;
    const v = shown(o, has ? state.overrides[o.key] : state.base[o.key]);
    const known = o.key in state.base || has;
    const tip = esc(o.tooltip || "");
    let ctl;
    if (o.type === "bool") {
      ctl = `<input type="checkbox" data-k="${o.key}"${v === "1" ? " checked" : ""}>`;
    } else if (o.type === "enum") {
      const choices = o.choices.some((c) => c[0] === v) || !v ? o.choices : [[v, v], ...o.choices];
      ctl = `<select data-k="${o.key}">${v ? "" : `<option value="" selected>(default)</option>`}${choices.map((c) =>
        `<option value="${esc(c[0])}"${c[0] === v ? " selected" : ""}>${esc(c[1])}</option>`).join("")}</select>`;
    } else {
      const unit = o.type === "percent" ? "%" : o.unit || "";
      ctl = `<span class="proc-num"><input type="text" inputmode="${o.type === "string" ? "text" : "decimal"}" data-k="${o.key}" value="${esc(v)}"${known ? "" : ` placeholder="default"`}>${unit ? `<small>${esc(unit)}</small>` : ""}</span>`;
    }
    const baseV = state.base[o.key];
    const was = has && baseV != null ? `<small class="proc-was">was ${esc(o.type === "bool" ? (shown(o, baseV) === "1" ? "on" : "off")
      : o.type === "enum" ? (o.choices.find((c) => c[0] === shown(o, baseV)) || [0, shown(o, baseV)])[1] : shown(o, baseV))}</small>` : "";
    return `<label class="proc-opt${has ? " changed" : ""}" title="${tip}"><span class="proc-label">${esc(o.label)}${o.advanced ? "" : ""}</span>
      <span class="proc-ctl">${ctl}${has ? `<button type="button" class="proc-reset" data-reset="${o.key}" title="Undo this change">↺</button>` : ""}</span>${was}</label>`;
  }

  function visible(o) {
    if (state.filter) {
      const f = state.filter.toLowerCase();
      return o.label.toLowerCase().includes(f) || o.key.includes(f) || (o.tooltip || "").toLowerCase().includes(f);
    }
    return state.advanced || !o.advanced || o.key in state.overrides;
  }

  function editor() {
    const cat = state.cat;
    const tabs = cat.tabs.map((t, i) => {
      const n = t.groups.reduce((a, g) => a + g.options.filter((o) => o.key in state.overrides).length, 0);
      return `<button type="button" class="proc-tab" data-tab="${i}" aria-pressed="${!state.filter && i === state.tab}">${esc(t.name)}${n ? ` <b>${n}</b>` : ""}</button>`;
    }).join("");
    const shownTabs = state.filter ? cat.tabs : [cat.tabs[state.tab]];
    const groups = shownTabs.flatMap((t) => t.groups.map((g) => {
      const opts = g.options.filter(visible);
      const custom = g.name === "Fuzzy Skin" && (!state.filter || /custom|skin|image|relief|pattern/.test(state.filter.toLowerCase()));
      return opts.length || custom ? `<fieldset class="proc-group"><legend>${state.filter ? `${esc(t.name)} › ` : ""}${esc(g.name)}</legend>${opts.map(input).join("")}${custom ? skinEditor() : ""}</fieldset>` : "";
    })).join("");
    return `<div class="proc-editor">
      <div class="proc-tabs">${tabs}</div>
      <div class="proc-tools">
        <input type="search" data-filter placeholder="Find a setting" value="${esc(state.filter)}">
        <label class="check"><input type="checkbox" data-adv${state.advanced ? " checked" : ""}> Advanced</label>
      </div>
      <div class="proc-groups">${groups || `<small class="hint">Nothing here${state.advanced ? "" : " without Advanced"}.</small>`}</div>
    </div>`;
  }

  function actions() {
    const n = changedKeys().length;
    return `<div class="proc-actions">
      ${state.saving ? `<input type="text" data-name maxlength="60" placeholder="Preset name" value="${esc(state.loaded)}"><button type="button" data-save-go>Save</button><button type="button" class="ghost" data-save-cancel>Cancel</button>`
        : `<button type="button" class="ghost" data-save${n ? "" : " disabled"}>Save as preset</button>
           ${state.loaded ? `<button type="button" class="ghost" data-delete>Delete "${esc(state.loaded)}"</button>` : ""}
           ${n ? `<button type="button" class="ghost" data-clear>Undo all changes</button>` : ""}`}
    </div>${state.error ? `<div class="notice error">${esc(state.error)}</div>` : ""}`;
  }

  function render() {
    if (!state.cat) return;
    api_.onChange?.();
    const scroll = root.querySelector(".proc-groups")?.scrollTop || 0;
    const focus = document.activeElement?.matches?.("[data-filter]");
    root.innerHTML = `
      <div class="proc-head">
        <select data-preset aria-label="Saved settings">${presetOptions()}</select>
        <button type="button" class="ghost" data-toggle aria-expanded="${state.open}">${state.open ? "Hide" : "Edit"}</button>
      </div>
      ${summary()}
      ${skin.image ? `<small class="hint" data-skin-summary>Custom Skin: ${esc(skin.name)} · ${esc(skin.depth)} mm relief (this slice only)</small>` : ""}
      ${state.open ? editor() + actions() : ""}`;
    const g = root.querySelector(".proc-groups");
    if (g) g.scrollTop = scroll;
    if (focus) { const f = root.querySelector("[data-filter]"); f.focus(); f.setSelectionRange(f.value.length, f.value.length); }
  }

  function setValue(k, v) {
    const o = state.cat.byKey[k];
    if (state.base[k] != null && same(o, v, state.base[k])) delete state.overrides[k];
    else state.overrides[k] = o.type === "percent" && v !== "" ? `${String(v).replace(/%$/, "")}%` : v;
    state.error = "";
  }

  root.addEventListener("change", (e) => {
    const t = e.target;
    if (t.matches("[data-skin-image]")) { readSkin(t.files?.[0]); return; }
    if (t.matches("[data-skin-depth]")) return;
    if (t.matches("[data-preset]")) return loadPreset(t.value);
    if (t.matches("[data-adv]")) { state.advanced = t.checked; return render(); }
    const k = t.dataset.k;
    if (!k) return;
    setValue(k, t.type === "checkbox" ? (t.checked ? "1" : "0") : t.value.trim());
    render();
  });
  root.addEventListener("input", (e) => {
    if (e.target.matches("[data-skin-depth]")) {
      skin.depth = e.target.value;
      const summary = root.querySelector("[data-skin-summary]");
      if (summary) summary.textContent = `Custom Skin: ${skin.name} · ${skin.depth} mm relief (this slice only)`;
    }
    if (e.target.matches("[data-filter]")) { state.filter = e.target.value.trim(); render(); }
  });
  root.addEventListener("keydown", (e) => {
    if (e.key === "Enter" && e.target.matches("[data-name]")) { e.preventDefault(); save(e.target.value); }
    else if (e.key === "Enter" && e.target.matches("[data-k]")) { e.preventDefault(); e.target.blur(); }
  });
  root.addEventListener("click", async (e) => {
    const b = e.target.closest("button");
    if (!b) return;
    if (b.matches("[data-skin-wood]")) return woodGrain();
    if (b.matches("[data-skin-clear]")) { ++skin.selection; skin.image = null; skin.name = ""; skin.busy = false; skin.error = ""; return render(); }
    if (b.matches("[data-toggle]")) { state.open = !state.open; render(); }
    else if (b.matches("[data-tab]")) { state.tab = Number(b.dataset.tab); state.filter = ""; render(); }
    else if (b.matches("[data-reset]")) { delete state.overrides[b.dataset.reset]; render(); }
    else if (b.matches("[data-clear]")) { state.overrides = {}; state.loaded = ""; remember(ctx.printerId, ""); render(); }
    else if (b.matches("[data-save]")) { state.saving = true; render(); root.querySelector("[data-name]")?.focus(); }
    else if (b.matches("[data-save-cancel]")) { state.saving = false; render(); }
    else if (b.matches("[data-save-go]")) save(root.querySelector("[data-name]").value);
    else if (b.matches("[data-delete]")) del();
  });

  async function save(name) {
    name = (name || "").trim();
    if (!name) { state.error = "Give the preset a name"; return render(); }
    const base = ctx.base();
    try {
      const p = await api("/api/slicer/process-presets", { method: "PUT", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ name, printer: ctx.printerId, process: base.mode === "project" ? "(project settings)" : base.process,
          machine: base.machine, overrides: state.overrides }) });
      state.presets = state.presets.filter((x) => x.name !== p.name).concat(p).sort((a, b) => a.name.localeCompare(b.name));
      state.loaded = p.name;
      state.overrides = { ...p.overrides };
      state.saving = false;
      state.error = "";
      remember(ctx.printerId, p.name);
    } catch (err) { state.error = err.message; }
    render();
  }
  async function del() {
    const name = state.loaded;
    try {
      await api(`/api/slicer/process-presets?name=${encodeURIComponent(name)}`, { method: "DELETE" });
      state.presets = state.presets.filter((x) => x.name !== name);
      state.loaded = "";
      remember(ctx.printerId, "");
    } catch (err) { state.error = err.message; }
    render();
  }
  function loadPreset(name) {
    const p = state.presets.find((x) => x.name === name);
    state.loaded = p ? p.name : "";
    state.overrides = p ? { ...p.overrides } : {};
    // Values that match this printer's preset aren't changes here.
    for (const k of Object.keys(state.overrides)) {
      const o = state.cat.byKey[k];
      if (!o) delete state.overrides[k];
      else if (state.base[k] != null && same(o, state.overrides[k], state.base[k])) delete state.overrides[k];
    }
    remember(ctx.printerId, state.loaded);
    render();
  }
  // The values shown come from the picked process preset (or the project).
  let seq = 0;
  async function refreshBase() {
    const b = ctx.base();
    const key = `${b.mode}|${b.process}`;
    if (key === state.baseKey || (!b.process && b.mode !== "project")) return;
    state.baseKey = key;
    const mine = ++seq;
    try {
      const get = (mode) => api(`/api/slicer/process?${new URLSearchParams({ printer: ctx.printerId, process: b.process || "", mode, file_id: ctx.fileId })}`);
      // The author's profile goes on top of the process preset (which fills in what the file lacks).
      const [preset, own] = await Promise.all([b.process ? get("presets") : { values: {} }, b.mode === "project" ? get("project") : null]);
      if (mine !== seq) return;
      state.base = { ...(preset.values || {}), ...(own?.values || {}) };
    } catch (err) {
      if (mine !== seq) return;
      state.base = {};
      state.error = `Couldn't read the preset's values: ${err.message}`;
    }
    // A change that now equals the base isn't a change.
    for (const k of Object.keys(state.overrides)) {
      const o = state.cat.byKey[k];
      if (state.base[k] != null && same(o, state.overrides[k], state.base[k]) && !state.loaded) delete state.overrides[k];
    }
    render();
  }

  (async () => {
    try {
      state.cat = await catalog();
      state.presets = (await api("/api/slicer/process-presets")).presets || [];
    } catch (err) {
      root.innerHTML = `<small class="hint">Process settings aren't available: ${esc(err.message)}</small>`;
      return;
    }
    await refreshBase();
    const want = ctx.reslice ? "" : remembered(ctx.printerId);
    if (want && state.presets.some((p) => p.name === want)) loadPreset(want);
    else {
      // Reopened G-code: what it was sliced with, as changes on top of the preset.
      for (const [k, v] of Object.entries(ctx.made || {})) {
        const o = state.cat.byKey[k];
        if (o && state.base[k] != null && !same(o, v, state.base[k])) state.overrides[k] = v;
      }
      render();
    }
  })();

  const api_ = {
    refresh: refreshBase,
    customSkin() {
      if (skin.busy) throw new Error("Wait for the Custom Skin image to finish loading.");
      if (skin.error) throw new Error(skin.error);
      if (!skin.image) return null;
      const depth = Number(skin.depth);
      if (!Number.isFinite(depth) || depth < 0.1 || depth > 0.6) throw new Error("Custom Skin relief depth must be 0.1–0.6 mm.");
      return { ...skin.image, depth };
    },
    // Settings to send with the slice; checks values the way the app will.
    overrides() {
      if (!state.cat) return {};
      const bad = Object.entries(state.overrides).filter(([k, v]) => !acceptable(state.cat.byKey[k], v));
      if (bad.length) throw new Error(`Check ${bad.map(([k]) => label(k)).join(", ")}`);
      return { ...state.overrides };
    },
    get name() { return state.loaded; },
    // One setting from outside the panel (e.g. "one object at a time" by Copies).
    value(k) { return k in state.overrides ? shown(state.cat?.byKey[k] || {}, state.overrides[k]) : shown({}, state.base[k]); },
    set(k, v) { if (state.cat?.byKey[k]) { setValue(k, v); render(); } },
    onChange: null,
  };
  return api_;
}
