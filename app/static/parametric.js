// "Customize" dialog for parametric models: OpenSCAD (.scad) files with
// Customizer comments and FreeCAD (.FCStd) files with a parameter sheet.
// The form is built from the parameters the app reads out of the file; the
// NAS renders the STL (one job at a time, shared with slicing) into the
// model's "generated" folder, where it shows up like any other STL.
import { slicerPrinters } from "./slicing.js";
const esc = (s) =>
  String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]);

async function api(path, opts) {
  const res = await fetch(path, opts);
  if (res.status === 401) { location.href = "/login"; throw new Error("login"); }
  if (!res.ok) throw new Error((await res.json().catch(() => ({}))).detail || res.statusText);
  return res.json();
}
const json = (method, body) => ({ method, headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });

// "TextOffsetY" / "text_offset_y" -> "Text offset Y"
export function humanize(name) {
  const words = String(name).replace(/[_$]+/g, " ").replace(/([a-z0-9])([A-Z])/g, "$1 $2")
    .replace(/([A-Z]+)([A-Z][a-z])/g, "$1 $2").trim().split(/\s+/);
  return words.map((w, i) => (i === 0 ? w[0].toUpperCase() + w.slice(1)
    : /^[A-Z0-9]+$/.test(w) ? w : w.toLowerCase())).join(" ");
}

const fontName = (v) => String(v || "").split(/[\\/]/).pop();
// Bold, simple fonts that print cleanly on small signs (shown first, by name).
const MARKET_FONTS = {
  "BebasNeue-Regular.ttf": "Bebas Neue (tall caps)",
  "AlfaSlabOne-Regular.ttf": "Alfa Slab One (chunky slab)",
  "Fredoka-SemiBold.ttf": "Fredoka SemiBold (rounded)",
  "Ultra-Regular.ttf": "Ultra (heavy serif)",
  "Chewy-Regular.ttf": "Chewy (playful)",
  "Pacifico-Regular.ttf": "Pacifico (script)",
  "Lobster-Regular.ttf": "Lobster (script)",
  "LeckerliOne-Regular.ttf": "Leckerli One (script)",
};
const toolName = (kind) => (kind === "scad" ? "OpenSCAD" : "FreeCAD");
const decimals = (n) => (String(n).split(".")[1] || "").length;

// Saved sets hold every value as text (OpenSCAD's format); turn them back.
function fromSaved(p, raw) {
  if (raw === undefined) return p.value;
  if (p.type === "bool") return raw === true || raw === "true" || raw === "1" || raw === 1;
  if (Array.isArray(p.value)) {
    try { return JSON.parse(raw); } catch { return p.value; }
  }
  if (typeof p.value === "number") return Number(raw);
  return String(raw);
}

function inputHtml(p, value, fonts) {
  const id = `pp-${p.name}`;
  if (p.type === "bool") {
    return `<label class="check"><input type="checkbox" id="${id}" data-p="${esc(p.name)}"${value ? " checked" : ""}> ${esc(p.description || p.label)}</label>`;
  }
  if (p.type === "choice") {
    return `<select id="${id}" data-p="${esc(p.name)}">${p.options.map((o) =>
      `<option value="${esc(o.value)}"${String(o.value) === String(value) ? " selected" : ""}>${esc(o.label)}</option>`).join("")}</select>`;
  }
  if (p.type === "slider") {
    const step = p.step ?? (Number.isInteger(p.value) && Number.isInteger(p.min) && Number.isInteger(p.max) ? 1 : "any");
    return `<div class="range-row"><input type="range" data-range="${esc(p.name)}" min="${p.min}" max="${p.max}" step="${step}" value="${esc(value)}">
      <input type="number" class="num" id="${id}" data-p="${esc(p.name)}" step="${step}" value="${esc(value)}"></div>`;
  }
  if (p.type === "number") {
    const step = Number.isInteger(value) ? 1 : 10 ** -Math.max(1, decimals(value));
    return `<div class="range-row"><input type="number" class="num" id="${id}" data-p="${esc(p.name)}" step="${step}" value="${esc(value)}">${p.unit ? `<span class="muted">${esc(p.unit)}</span>` : ""}</div>`;
  }
  if (p.type === "font") {
    const current = fontName(value);
    const list = [...new Set([current, ...(fonts || [])])].filter(Boolean);
    const opt = (f) => `<option value="${esc(f)}"${f === current ? " selected" : ""}>${esc(MARKET_FONTS[f] || f)}${f === current && !(fonts || []).includes(f) ? " (not on the NAS yet)" : ""}</option>`;
    const market = Object.keys(MARKET_FONTS).filter((f) => list.includes(f));
    const rest = list.filter((f) => !MARKET_FONTS[f]);
    if (!market.length) return `<select id="${id}" data-p="${esc(p.name)}" data-font>${rest.map(opt).join("")}</select>`;
    return `<select id="${id}" data-p="${esc(p.name)}" data-font><optgroup label="Market sign fonts">${market.map(opt).join("")}</optgroup>
      <optgroup label="Other fonts">${rest.map(opt).join("")}</optgroup></select>`;
  }
  if (p.type === "vector") {
    return `<input type="text" id="${id}" data-p="${esc(p.name)}" data-vector value="${esc(value.join(", "))}">`;
  }
  return `<input type="text" id="${id}" data-p="${esc(p.name)}" value="${esc(value)}">`;
}

// Parts that belong in one multi-colour print usually share a name prefix
// ("SignBase", "SignWhite"); a "Clip" printed apart does not. Pick the largest
// such group as the default for the 3MF. Remembered per file after that.
function guessCombine(parts) {
  let best = [];
  for (const a of parts) {
    for (let n = Math.min(a.name.length, 12); n >= 3; n--) {
      const group = parts.filter((p) => p.name.slice(0, n).toLowerCase() === a.name.slice(0, n).toLowerCase());
      if (group.length >= 2) { if (group.length > best.length) best = group; break; }
    }
  }
  return best.map((p) => p.name);
}
// v2: parts in the set no longer default to their own STL. v3: new parts
// (clamp mount) were added to the sign, so older picks start over.
const PARTS_KEY = "pp.param.parts3";
function loadParts(fileId) {
  try { return JSON.parse(localStorage.getItem(PARTS_KEY) || "{}")[fileId] || null; } catch { return null; }
}
function saveParts(fileId, choice) {
  try {
    const all = JSON.parse(localStorage.getItem(PARTS_KEY) || "{}");
    all[fileId] = choice;
    localStorage.setItem(PARTS_KEY, JSON.stringify(all));
  } catch { /* private mode */ }
}

// ------------------------------------------------ one part's own Customize
// The parameters of a parametric file, fetched once per page (the model page
// asks for every highlighted part).
const INFO = new Map();
export function parametricInfo(fileId, fresh = false) {
  if (fresh || !INFO.has(fileId)) INFO.set(fileId, api(`/api/parametric/${encodeURIComponent(fileId)}`).catch((e) => { INFO.delete(fileId); throw e; }));
  return INFO.get(fileId);
}
const cleanName = (n) => String(n ?? "").replace(/[<>:"/\\|?*\x00-\x1f]/g, "").trim();

// Which part(s) of `source` an STL made by Customize is, from its name:
// "<source> - <variant> - <part>.stl" is that part; "<source> - <variant>.stl"
// is the parts put together as one object (or the only part asked for).
// Returns { variant, parts, combined, label } or null when it isn't one.
export function customizeScope(source, info, stlName) {
  const stem = source.name.replace(/\.[^.]+$/, "");
  const name = String(stlName).replace(/\.stl$/i, "");
  if (!name.toLowerCase().startsWith(`${stem} - `.toLowerCase())) return null;
  const rest = name.slice(stem.length + 3);
  const parts = info.parts || [];
  for (const p of parts) {
    const tail = ` - ${cleanName(p.label)}`;
    if (rest.toLowerCase().endsWith(tail.toLowerCase()) && rest.length > tail.length) {
      return { variant: rest.slice(0, -tail.length), parts: [p.name], combined: false, label: p.label };
    }
  }
  const variant = rest;
  if (!parts.length) return { variant, parts: [], combined: false, label: "" };
  const made = info.renders?.[variant] || {};
  const labelOf = (n) => parts.find((p) => p.name === n)?.label || n;
  const together = (made.combine?.parts || []).filter((n) => parts.some((p) => p.name === n));
  if (together.length > 1) return { variant, parts: together, combined: true, label: together.map(labelOf).join(" + ") };
  const single = Object.keys(made).find((k) => k && k !== "combine" && parts.some((p) => p.name === k));
  if (single) return { variant, parts: [single], combined: false, label: labelOf(single) };
  // Made before Print Pantry remembered: the parts usually put together.
  const saved = (loadParts(source.id)?.combine || []).filter((n) => parts.some((p) => p.name === n));
  const guess = saved.length > 1 ? saved : guessCombine(parts);
  if (guess.length > 1) return { variant, parts: guess, combined: true, label: guess.map(labelOf).join(" + ") };
  return null;
}

// Parts of one design printed in two colours (Price tag + Price text, Sign
// plate + Sign raised): same variant, and the file gives them the same
// settings tabs, fewer than all of them. Returns the partner STLs from `stls`.
export function colourPartners(source, info, scope, stls) {
  if (!scope || scope.combined || scope.parts.length !== 1) return [];
  const all = new Set((info.params || []).map((p) => p.group));
  const key = (n) => (info.part_groups?.[n] || []).join("|");
  const mine = key(scope.parts[0]);
  if (!mine || mine.split("|").length >= all.size) return [];
  return stls.filter((x) => {
    const s = customizeScope(source, info, x.name);
    return s && !s.combined && s.variant === scope.variant && s.parts.length === 1
      && s.parts[0] !== scope.parts[0] && key(s.parts[0]) === mine;
  });
}

// The settings a Customize part was made with, for its own tabs: [{group,
// label, value, changed}], or null when Print Pantry didn't record them.
export function madeWithSettings(info, scope) {
  if (!scope) return null;
  const made = info.renders?.[scope.variant] || {};
  const rec = scope.combined ? made.combine : made[scope.parts[0] ?? ""];
  const presets = info.presets || {};
  const preset = presets[scope.variant] || presets[scope.variant.replace(/\s+tags?$/i, "")];
  if (!rec?.values && !preset) return null;
  const allGroups = [...new Set(info.params.map((p) => p.group))];
  const tabs = scope.parts.length ? new Set(scope.parts.flatMap((n) => info.part_groups?.[n] || allGroups)) : new Set(allGroups);
  return info.params.filter((p) => tabs.has(p.group)).map((p) => {
    const v = rec?.values ? (p.name in rec.values ? rec.values[p.name] : p.value) : fromSaved(p, preset[p.name]);
    const opt = p.options?.find((o) => String(o.value) === String(v));
    const shown = p.type === "bool" ? (v ? "Yes" : "No") : p.type === "font" ? fontName(v) : Array.isArray(v) ? v.join(", ") : opt ? opt.label : String(v);
    return { group: p.group, label: p.label === p.name ? humanize(p.name) : p.label, value: shown === "" ? "(empty)" : shown,
      changed: JSON.stringify(v) !== JSON.stringify(p.value), from: rec?.values ? "" : "preset" };
  });
}

// scope (optional, from customizeScope): only that part's settings, its last
// values, and only that part is made again; the other parts stay as they are.
export async function openCustomizeDialog(file, onDone, scope = null) {
  const dlg = document.createElement("dialog");
  dlg.className = "slice-dialog param-dialog";
  dlg.innerHTML = `<h2>Reading ${esc(file.name)}...</h2>`;
  document.body.appendChild(dlg);
  let timer = null;
  let finished = null;
  dlg.addEventListener("close", () => { clearTimeout(timer); dlg.remove(); if (finished) onDone?.(finished); });
  dlg.showModal();

  let info;
  try {
    info = await parametricInfo(file.id, true);
  } catch (e) {
    dlg.innerHTML = `<h2>Can't customize this</h2><div class="notice error">${esc(e.message)}</div>
      <div class="dialog-actions"><button class="ghost" data-close>Close</button></div>`;
    dlg.querySelector("[data-close]").onclick = () => dlg.close();
    return;
  }
  const kind = info.file.kind;
  const tool = toolName(kind);
  const tools = info.tools || {};
  const toolOk = kind === "scad" ? tools.openscad : tools.freecad;
  const params = info.params;
  let presets = info.presets || {};
  let values = Object.fromEntries(params.map((p) => [p.name, p.value]));
  const allGroups = [...new Set(params.map((p) => p.group))];
  // A part's own Customize: its tabs only (the rest one click away), starting
  // from the values it was last made with.
  const partTabs = scope?.parts.length ? [...new Set(scope.parts.flatMap((n) => info.part_groups?.[n] || allGroups))] : allGroups;
  let groups = allGroups.filter((g) => partTabs.includes(g));
  if (!groups.length) groups = allGroups;
  let activeGroup = groups[0];
  let madeValues = null;
  if (scope) {
    const made = info.renders?.[scope.variant] || {};
    const rec = scope.combined ? made.combine : made[scope.parts[0] ?? ""];
    const preset = presets[scope.variant] || presets[scope.variant.replace(/\s+tags?$/i, "")];
    if (rec?.values) madeValues = Object.fromEntries(params.map((p) => [p.name, p.name in rec.values ? rec.values[p.name] : p.value]));
    else if (preset) madeValues = Object.fromEntries(params.map((p) => [p.name, fromSaved(p, preset[p.name])]));
    if (madeValues) values = { ...madeValues };
  }
  const allParts = info.parts.map((p) => p.name);
  const savedParts = loadParts(file.id);
  const partChoice = {
    combine: (savedParts?.combine || []).filter((n) => allParts.includes(n)),
  };
  // Nothing (or one part) put together: start from the guess, so a sign's
  // letters and backplate come out as one object unless unticked on purpose.
  if (partChoice.combine.length < 2) partChoice.combine = guessCombine(info.parts);
  // Parts printed together come out as one object (STL + multi-colour 3MF), so
  // by default only the parts left out of it get an STL of their own.
  partChoice.stl = (savedParts?.stl || allParts.filter((n) => !partChoice.combine.includes(n))).filter((n) => allParts.includes(n));

  function formHtml() {
    return groups.map((g) => `<fieldset class="param-group" data-group="${esc(g)}"${groups.length > 1 && g !== activeGroup ? " hidden" : ""}>
      ${params.filter((p) => p.group === g).map((p) => {
        const label = p.label === p.name ? humanize(p.name) : p.label;
        if (p.type === "bool") return `<div class="param bool"><label class="check"><input type="checkbox" id="pp-${esc(p.name)}" data-p="${esc(p.name)}"${values[p.name] ? " checked" : ""}>
          <span class="param-label">${esc(label)}</span></label>${p.description && p.description !== label ? `<small class="muted">${esc(p.description)}</small>` : ""}</div>`;
        return `<label class="param" for="pp-${esc(p.name)}"><span class="param-label">${esc(label)}</span>
          ${p.description && p.description !== label ? `<small class="muted">${esc(p.description)}</small>` : ""}
          ${inputHtml(p, values[p.name], tools.fonts)}</label>`;
      }).join("")}</fieldset>`).join("");
  }

  const presetNames = () => Object.keys(presets).sort((a, b) => a.localeCompare(b));
  const presetOptions = (sel = "") => `${madeValues ? `<option value="__made"${sel === "__made" ? " selected" : ""}>As ${esc(scope.label || "it")} was last made</option>` : ""}<option value="">Defaults from the file</option>${presetNames().map((n) =>
    `<option value="${esc(n)}"${n === sel ? " selected" : ""}>${esc(n)}</option>`).join("")}`;

  // Full Customize: the settings split into a section per part (parts with
  // the same tabs share one), above the tabs.
  const sections = [];
  if (!scope && info.parts.length > 1 && info.part_groups) {
    for (const p of info.parts) {
      const gs = allGroups.filter((g) => (info.part_groups[p.name] || allGroups).includes(g));
      const key = gs.join("|");
      const hit = sections.find((x) => x.key === key);
      if (hit) hit.labels.push(p.label); else sections.push({ key, labels: [p.label], groups: gs });
    }
    if (sections.length < 2 || sections.every((x) => x.groups.length === allGroups.length)) sections.length = 0;
  }
  let section = sections.length ? 0 : -1;
  if (section >= 0) { groups = sections[0].groups; activeGroup = groups[0]; }
  const sectionsHtml = () => sections.length ? `<div class="param-sections" role="tablist" data-sections><span class="muted">Part</span>${sections.map((x, i) =>
    `<button type="button" class="small${i === section ? "" : " ghost"}" data-section="${i}">${esc(x.labels.join(" + "))}</button>`).join("")}
    <button type="button" class="small${section === -1 ? "" : " ghost"}" data-section="-1">All settings</button></div>` : "";
  const tabsHtml = () => groups.length > 1 ? groups.map((g) =>
    `<button type="button" class="small${g === activeGroup ? "" : " ghost"}" data-tab="${esc(g)}">${esc(g)}</button>`).join("") : "";
  const scoped = !!scope?.parts.length;
  const narrowed = scoped && groups.length < allGroups.length;
  const goLabel = scoped ? `Make ${scope.label}` : "Make STL";
  dlg.innerHTML = `
    <h2>Customize ${scoped ? `${esc(scope.label)} <span class="muted">${esc(scope.variant)} · ${esc(file.name)}</span>` : `<span class="muted">${esc(file.name)}</span>`}</h2>
    ${scoped ? `<div class="notice param-scope">Only ${esc(scope.label)} is made again; the other parts stay as they are.
      ${narrowed ? `Showing ${esc(scope.label)}'s settings. <button type="button" class="small ghost" data-all-tabs>Show all settings</button>` : ""}</div>` : ""}
    ${toolOk ? "" : `<div class="notice warn">${tool} isn't ready on the NAS${tools.error ? ` (${esc(tools.error)})` : ""}. You can still change and save values.</div>`}
    ${params.length ? "" : `<div class="notice warn">No parameters found. ${kind === "scad"
      ? "Plain values at the top of the file (before the first module) become parameters, e.g. <code>width = 40; // [10:200]</code>."
      : "Give spreadsheet cells an alias (right-click a cell, Properties, Alias) and they become parameters."}</div>`}
    <div class="param-presets">
      <label class="field"><span>Parameter set</span><select data-preset>${presetOptions(madeValues ? "__made" : "")}</select></label>
      <div class="preset-tools"><button type="button" class="small ghost" data-save>Save as...</button>
        <button type="button" class="small ghost" data-delete hidden>Delete set</button></div>
    </div>
    ${sectionsHtml()}
    <div class="param-tabs" role="tablist" data-tabs${groups.length > 1 ? "" : " hidden"}>${tabsHtml()}</div>
    <form class="param-form" data-form>${formHtml()}</form>
    ${info.parts.length && !scoped ? `<div class="field parts-field"><span>Parts</span><div><table class="parts-table">
      <thead><tr><th></th>${info.parts.length > 1 ? `<th title="Ticked parts come out as one object (one STL plus a multi-colour 3MF with each part kept separate), so they print together and you pick a colour for each part when slicing">Together as one object</th>` : ""}<th title="Also save this part as its own STL">Own STL</th></tr></thead>
      <tbody>${info.parts.map((p) => `<tr><td>${esc(p.label)}</td>
        ${info.parts.length > 1 ? `<td><input type="checkbox" data-combine value="${esc(p.name)}"${partChoice.combine.includes(p.name) ? " checked" : ""} aria-label="${esc(p.label)} in the combined object"></td>` : ""}
        <td><input type="checkbox" data-part value="${esc(p.name)}"${partChoice.stl.includes(p.name) ? " checked" : ""} aria-label="${esc(p.label)} as its own STL"></td></tr>`).join("")}
      </tbody></table>${info.parts.length > 1 ? `<small class="muted">Parts ticked under "Together" become one object: you pick a colour for each part when slicing.</small>` : ""}</div></div>` : ""}
    <label class="field"><span>Save as</span><input type="text" data-variant value="${esc(scope?.variant || "custom")}" maxlength="60"
      title="Name added to the file: ${esc(file.name.replace(/\.[^.]+$/, ""))} - <name>.stl. The same name replaces the last one."></label>
    ${scoped ? "" : `<label class="check replace-check"><input type="checkbox" data-replace checked> Replace earlier versions (removes the STLs, 3MF and sliced files made from this file before)</label>`}
    <div data-progress></div>
    <div class="dialog-actions"><button class="ghost" data-close>Close</button>
      <button data-go${toolOk && params.length + info.parts.length ? "" : " disabled"}>${esc(goLabel)}</button></div>`;

  const $ = (sel) => dlg.querySelector(sel);
  const form = $("[data-form]"), progress = $("[data-progress]"), go = $("[data-go]");
  const presetSel = $("[data-preset]"), variant = $("[data-variant]"), del = $("[data-delete]");

  function read() {
    form.querySelectorAll("[data-p]").forEach((el) => {
      const p = params.find((x) => x.name === el.dataset.p);
      if (!p) return;
      if (el.type === "checkbox") values[p.name] = el.checked;
      else if (el.type === "number" || (p.type === "choice" && typeof p.value === "number")) values[p.name] = el.value === "" ? p.value : Number(el.value);
      else if ("vector" in el.dataset) values[p.name] = el.value.split(/[,\s]+/).filter(Boolean).map(Number);
      else values[p.name] = el.value;
    });
    return values;
  }
  function wire() {
    form.querySelectorAll("[data-range]").forEach((r) => {
      const box = form.querySelector(`[data-p="${CSS.escape(r.dataset.range)}"]`);
      r.oninput = () => { box.value = r.value; };
      box.oninput = () => { r.value = box.value; };
    });
  }
  function redraw() { form.innerHTML = formHtml(); wire(); }
  wire();

  const tabsEl = $("[data-tabs]");
  tabsEl.addEventListener("click", (e) => {
    const b = e.target.closest("[data-tab]");
    if (!b || b.disabled) return;
    activeGroup = b.dataset.tab;
    tabsEl.querySelectorAll("[data-tab]").forEach((x) => x.classList.toggle("ghost", x !== b));
    form.querySelectorAll("[data-group]").forEach((fs) => (fs.hidden = fs.dataset.group !== activeGroup));
  });
  $("[data-sections]")?.addEventListener("click", (e) => {
    const b = e.target.closest("[data-section]");
    if (!b || b.disabled) return;
    read();
    section = Number(b.dataset.section);
    groups = section >= 0 ? sections[section].groups : allGroups;
    if (!groups.includes(activeGroup)) activeGroup = groups[0];
    $("[data-sections]").querySelectorAll("[data-section]").forEach((x) => x.classList.toggle("ghost", x !== b));
    tabsEl.innerHTML = tabsHtml();
    tabsEl.hidden = groups.length < 2;
    redraw();
  });
  const allTabs = $("[data-all-tabs]");
  if (allTabs) allTabs.onclick = () => {
    read();
    groups = allGroups;
    tabsEl.innerHTML = tabsHtml();
    tabsEl.hidden = groups.length < 2;
    redraw();
    allTabs.replaceWith(Object.assign(document.createElement("span"), { textContent: "Settings shared with other parts only change this part." }));
  };

  presetSel.onchange = () => {
    if (presetSel.value === "__made") {
      values = { ...madeValues };
      del.hidden = true;
      redraw();
      return;
    }
    const set = presets[presetSel.value] || {};
    values = Object.fromEntries(params.map((p) => [p.name, presetSel.value ? fromSaved(p, set[p.name]) : p.value]));
    // A part's own Customize keeps its name, so it replaces just that part.
    if (!scoped) variant.value = presetSel.value || "custom";
    del.hidden = !presetSel.value;
    redraw();
  };
  $("[data-save]").onclick = async () => {
    const name = (prompt("Name for this parameter set", presetSel.value && presetSel.value !== "__made" ? presetSel.value : variant.value !== "custom" ? variant.value : "") || "").trim();
    if (!name) return;
    try {
      const r = await api(`/api/parametric/${encodeURIComponent(file.id)}/presets`, json("PUT", { name, values: read() }));
      presets = r.presets;
      presetSel.innerHTML = presetOptions(name);
      if (!scoped) variant.value = name;
      del.hidden = false;
      progress.innerHTML = `<div class="notice">Saved "${esc(name)}" next to ${esc(file.name)}.</div>`;
    } catch (e) { progress.innerHTML = `<div class="notice error">${esc(e.message)}</div>`; }
  };
  del.onclick = async () => {
    const name = presetSel.value;
    if (!name || !confirm(`Delete the parameter set "${name}"?`)) return;
    try {
      const r = await api(`/api/parametric/${encodeURIComponent(file.id)}/presets`, json("PUT", { name, values: null }));
      presets = r.presets;
      presetSel.innerHTML = presetOptions("");
      presetSel.onchange();
    } catch (e) { progress.innerHTML = `<div class="notice error">${esc(e.message)}</div>`; }
  };
  $("[data-close]").onclick = () => dlg.close();

  const lock = (on) => dlg.querySelectorAll("select, input, [data-save], [data-delete], [data-tab], [data-section]").forEach((x) => (x.disabled = on));
  go.onclick = async () => {
    const body = {
      file_id: file.id, values: read(), variant: variant.value.trim() || "custom",
      replace: !!$("[data-replace]")?.checked,
      parts: [...dlg.querySelectorAll("[data-part]:checked")].map((c) => c.value),
      combine: [...dlg.querySelectorAll("[data-combine]:checked")].map((c) => c.value),
    };
    if (scoped) {
      body.parts = scope.combined ? [] : [...scope.parts];
      body.combine = scope.combined ? [...scope.parts] : [];
    }
    if (body.combine.length < 2) body.combine = [];
    if (info.parts.length && !body.parts.length && !body.combine.length) {
      progress.innerHTML = `<div class="notice error">Tick at least one part (or two to put together).</div>`;
      return;
    }
    if (info.parts.length && !scoped) saveParts(file.id, { stl: body.parts, combine: body.combine });
    // Only send what differs from the file, so the file's own formulas and
    // unit handling stay in charge of everything else.
    const changed = {};
    for (const p of params) if (JSON.stringify(body.values[p.name]) !== JSON.stringify(p.value)) changed[p.name] = body.values[p.name];
    for (const p of params) if (p.type === "font" && p.name in changed) changed[p.name] = fontName(changed[p.name]);
    body.values = changed;
    go.disabled = true;
    go.textContent = "Working...";
    lock(true);
    progress.innerHTML = `<div class="notice">Sending to ${tool} on the NAS...</div>`;
    let job;
    try {
      job = await api("/api/parametric/jobs", json("POST", body));
    } catch (e) {
      progress.innerHTML = `<div class="notice error">${esc(e.message)}</div>`;
      go.disabled = false;
      go.textContent = goLabel;
      lock(false);
      return;
    }
    const started = Date.now();
    const poll = async () => {
      try { job = await api(`/api/parametric/jobs/${job.id}`); } catch (e) { job = { ...job, message: e.message }; }
      const secs = Math.round((Date.now() - started) / 1000);
      if (job.state === "done") {
        // The multi-colour 3MF (parts on their own filaments), when one was made.
        const three = job.outputs.find((p) => /\.3mf$/i.test(p)) || "";
        const warn = job.warnings?.length ? `<div class="notice warn"><ul>${job.warnings.map((w) => `<li>${esc(w)}</li>`).join("")}</ul></div>` : "";
        progress.innerHTML = `<div class="notice success"><span class="notice-icon">✓</span><div class="notice-body"><strong>Done in ${secs} s!</strong>
          Saved ${job.outputs.map((p) => `<code>${esc(p.split("/").pop())}</code>`).join(", ")}.${three ? "" : " Close to see it and slice it."}</div></div>${warn}
          ${three ? `<div class="next-step"><span>Next: pick a colour for each part and slice</span>${slicerPrinters().map((p, i) =>
            `<button type="button" class="small${i ? " ghost" : ""}" data-next="${esc(p.id)}">Colours &amp; slice for ${esc(p.name)}</button>`).join("")}</div>` : ""}`;
        finished = job;
        progress.querySelectorAll("[data-next]").forEach((b) => (b.onclick = () => {
          finished = { ...job, next: { printer: b.dataset.next, file: three } };
          dlg.close();
        }));
        go.textContent = goLabel;
        go.disabled = false;
        lock(false);
        $("[data-close]").textContent = "Show it";
        return;
      }
      if (job.state === "failed") {
        progress.innerHTML = `<div class="notice error">${esc(job.message)}${job.log ? `<details><summary>${tool} log</summary><pre>${esc(job.log.slice(-3000))}</pre></details>` : ""}</div>`;
        go.textContent = goLabel;
        go.disabled = false;
        lock(false);
        return;
      }
      const msg = job.state === "queued" ? "Waiting for the slicer to finish another job..." : job.message || "Rendering...";
      progress.innerHTML = `<div class="notice"><span class="spinner"></span> ${esc(msg)} <span class="muted">${secs} s</span></div>`;
      timer = setTimeout(poll, 1200);
    };
    poll();
  };
}
