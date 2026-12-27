// "Print settings" of a part: what it should be printed with (6 walls, 40%
// infill, PETG). Shown and edited on the model page, used by the Slice dialog,
// and written into the 3MF that goes to a desktop slicer. See app/part_settings.py.
import { acceptable, catalog, shown } from "./process.js";

const esc = (s) =>
  String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]);

async function api(path, opts) {
  const res = await fetch(path, opts);
  if (res.status === 401) { location.href = "/login"; throw new Error("login"); }
  if (!res.ok) throw new Error((await res.json().catch(() => ({}))).detail || res.statusText);
  return res.json();
}

// One-click settings, with the value they start at.
const COMMON = [["wall_loops", "4"], ["sparse_infill_density", "25%"], ["sparse_infill_pattern", "gyroid"], ["layer_height", "0.2"],
  ["brim_type", "outer_only"], ["enable_support", "0"], ["top_shell_layers", "5"], ["bottom_shell_layers", "4"]];
const FILAMENTS = ["PLA", "PETG", "TPU", "ABS", "ASA", "PC", "PA"];

/** A part's settings: its own, else the model's ("source" says which); null for none. */
export function settingsOf(all, fileId) {
  if (all?.parts?.[fileId]) return { ...all.parts[fileId], source: "part" };
  return all?.model ? { ...all.model, source: "model" } : null;
}
export const hasSettings = (s) => !!s && (!!s.filament || !!s.note || Object.keys(s.overrides || {}).length > 0);

function valueText(o, v) {
  v = shown(o, v);
  if (o.type === "bool") return v === "1" ? "on" : "off";
  if (o.type === "enum") return (o.choices.find((c) => c[0] === v) || [v, v])[1];
  return `${v}${o.type === "percent" ? "%" : o.unit && !/%/.test(o.unit) ? ` ${o.unit}` : ""}`;
}

/** "PETG · Wall loops 6 · Sparse infill density 40%", as HTML. */
export async function summaryHtml(s) {
  const { byKey } = await catalog();
  return [s.filament ? `<b>${esc(s.filament)}</b>` : "", ...Object.entries(s.overrides || {}).map(([k, v]) =>
    (byKey[k] ? `${esc(byKey[k].label.replace(/^Enable (.)/, (_, c) => c.toUpperCase()))} <b>${esc(valueText(byKey[k], v))}</b>` : ""))].filter(Boolean).join(" · ");
}
export const settingLabel = async (k) => (await catalog()).byKey[k]?.label || k;

/** Is this material what the part asks for? ("PETG" is met by "PETG HF".) */
export function sameMaterial(want, have) {
  const [a, b] = [want, have].map((x) => String(x || "").trim().toUpperCase());
  return !a || !b || a === b || b.split(/[^A-Z0-9+]+/)[0] === a || a.split(/[^A-Z0-9+]+/)[0] === b;
}

// file: the part; model: {id, name}; all: the model's print_settings; several: it has more parts.
export async function openPartSettings({ file, model, all, several, onSaved }) {
  const cat = await catalog();
  const now = settingsOf(all, file.id);
  const own = !!all?.parts?.[file.id];
  const where = {};
  cat.tabs.forEach((t) => t.groups.forEach((g) => g.options.forEach((o) => (where[o.key] = `${t.name} › ${g.name}`))));
  const usable = Object.values(cat.byKey).filter((o) => o.scope);
  const st = { values: { ...(now?.overrides || {}) }, error: "" };

  const dlg = document.createElement("dialog");
  dlg.className = "prompt-dialog part-settings-dialog";
  dlg.innerHTML = `<h2>Print settings</h2>
    <p class="sub">${esc(file.name)}</p>
    <p class="hint">These go on top of the preset you slice with, for this part only. Your printer and filament presets stay as they are.</p>
    <label class="field"><span>Filament</span><input type="text" data-filament maxlength="40" list="part-filaments" placeholder="Any" value="${esc(now?.filament || "")}"></label>
    <datalist id="part-filaments">${FILAMENTS.map((f) => `<option value="${f}">`).join("")}</datalist>
    <div data-rows></div>
    <div class="ps-common" data-common></div>
    <input type="search" class="ps-find" data-find placeholder="Add another setting: type to search" aria-label="Find a setting to add" autocomplete="off">
    <div class="ps-found" data-found></div>
    <label class="field"><span>Note</span><input type="text" data-note maxlength="300" placeholder="e.g. Print it standing up" value="${esc(now?.note || "")}"></label>
    ${several ? `<div class="field"><span>Use for</span><div>
      <label class="check"><input type="radio" name="ps-for" value="part"${now?.source === "model" ? "" : " checked"}> Just this part</label>
      <label class="check"><input type="radio" name="ps-for" value="model"${now?.source === "model" ? " checked" : ""}> Every part of ${esc(model.name)} without settings of its own, also ones made later</label>
    </div></div>` : ""}
    <div data-error></div>
    <div class="dialog-actions">
      ${own ? `<button type="button" class="ghost danger-text" data-clear>${all.model ? "Use the model's settings" : "Remove settings"}</button>`
        : now ? `<button type="button" class="ghost danger-text" data-clear-model>Remove from the model</button>` : ""}
      <button type="button" class="ghost" data-cancel>Cancel</button><button type="button" data-save>Save</button></div>`;
  const $ = (q) => dlg.querySelector(q);

  function control(o) {
    const v = shown(o, st.values[o.key]);
    if (o.type === "bool") return `<input type="checkbox" data-k="${o.key}" aria-label="${esc(o.label)}"${v === "1" ? " checked" : ""}>`;
    if (o.type === "enum") return `<select data-k="${o.key}" aria-label="${esc(o.label)}">${o.choices.map((c) =>
      `<option value="${esc(c[0])}"${c[0] === v ? " selected" : ""}>${esc(c[1])}</option>`).join("")}</select>`;
    const unit = o.type === "percent" ? "%" : o.unit || "";
    return `<span class="proc-num"><input type="text" inputmode="${o.type === "string" ? "text" : "decimal"}" data-k="${o.key}" aria-label="${esc(o.label)}" value="${esc(v)}">${unit ? `<small>${esc(unit)}</small>` : ""}</span>`;
  }
  function render() {
    const keys = Object.keys(st.values).filter((k) => cat.byKey[k]);
    $("[data-rows]").innerHTML = keys.map((k) => {
      const o = cat.byKey[k];
      return `<div class="proc-opt" title="${esc(o.tooltip || "")}"><span class="proc-label">${esc(o.label)}</span>
        <span class="proc-ctl">${control(o)}<button type="button" class="proc-reset" data-drop="${k}" title="Leave this to the preset" aria-label="Remove ${esc(o.label)}">✕</button></span></div>`;
    }).join("") || `<p class="hint">No settings yet. Add the ones that matter for this part.</p>`;
    $("[data-common]").innerHTML = COMMON.filter(([k]) => cat.byKey[k] && !(k in st.values)).map(([k]) =>
      `<button type="button" class="small ghost" data-add="${k}">+ ${esc(cat.byKey[k].label)}</button>`).join("");
    find();
    fail(st.error);
  }
  function find() {
    const q = $("[data-find]").value.trim().toLowerCase();
    const hits = q ? usable.filter((o) => !(o.key in st.values) && (o.label.toLowerCase().includes(q) || o.key.includes(q.replace(/ /g, "_")))) : [];
    $("[data-found]").innerHTML = !q ? "" : hits.slice(0, 12).map((o) =>
      `<button type="button" class="ghost" data-add="${o.key}" title="${esc(o.tooltip || "")}">${esc(o.label)} <small>${esc(where[o.key])}</small></button>`).join("")
      + (hits.length > 12 ? `<small class="hint">and ${hits.length - 12} more, keep typing</small>` : "")
      || `<small class="hint">Nothing by that name can be set per part. Settings for the whole plate, like the skirt, are in the slice window.</small>`;
  }
  function fail(msg) {
    st.error = msg || "";
    $("[data-error]").innerHTML = msg ? `<div class="notice error" role="alert">${esc(msg)}</div>` : "";
  }
  function add(k) {
    const o = cat.byKey[k];
    const start = COMMON.find((c) => c[0] === k)?.[1];
    st.values[k] = start ?? (o.type === "bool" ? "1" : o.type === "enum" ? o.choices[0][0] : "");
    $("[data-find]").value = "";
    render();
    const el = dlg.querySelector(`[data-rows] [data-k="${k}"]`);
    el?.focus();
    el?.select?.();
  }
  dlg.addEventListener("input", (e) => {
    if (e.target.matches("[data-find]")) return find();
    const k = e.target.dataset.k;
    if (!k) return;
    const o = cat.byKey[k], v = e.target.value.trim();
    st.values[k] = o.type === "bool" ? (e.target.checked ? "1" : "0") : o.type === "percent" && v ? `${v.replace(/%$/, "")}%` : v;
  });
  dlg.addEventListener("keydown", (e) => {
    if (e.key !== "Enter" || !e.target.matches("[data-find]")) return;
    e.preventDefault();
    $("[data-found] [data-add]")?.click();
  });
  const put = (kind, id, body) => api(`/api/${kind}/${encodeURIComponent(id)}/print-settings`, {
    method: "PUT", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
  async function done(work) {
    const buttons = [...dlg.querySelectorAll(".dialog-actions button")];
    buttons.forEach((b) => (b.disabled = true));
    try {
      await work();
      const fresh = (await api(`/api/models/${encodeURIComponent(model.id)}`)).print_settings;
      dlg.close();
      onSaved?.(fresh);
    } catch (err) {
      buttons.forEach((b) => (b.disabled = false));
      fail(err.message);
    }
  }
  dlg.addEventListener("click", (e) => {
    const b = e.target.closest("button");
    if (!b) return;
    if (b.dataset.add) return add(b.dataset.add);
    if (b.dataset.drop) { delete st.values[b.dataset.drop]; return render(); }
    if (b.matches("[data-cancel]")) return dlg.close();
    if (b.matches("[data-clear]")) return done(() => put("files", file.id, { clear: true }));
    if (b.matches("[data-clear-model]")) return done(() => put("models", model.id, { clear: true }));
    if (!b.matches("[data-save]")) return;
    const bad = Object.entries(st.values).filter(([k, v]) => cat.byKey[k] && !acceptable(cat.byKey[k], v));
    if (bad.length) return fail(`Check ${bad.map(([k]) => cat.byKey[k].label).join(", ")}`);
    const body = { overrides: st.values, filament: $("[data-filament]").value.trim(), note: $("[data-note]").value.trim() };
    const forModel = dlg.querySelector('[name="ps-for"]:checked')?.value === "model";
    // Nothing filled in is "no settings", unless the model has some this part shouldn't follow.
    const blank = !hasSettings(body);
    done(async () => {
      if (forModel) {
        await put("models", model.id, blank ? { clear: true } : body);
        if (own) await put("files", file.id, { clear: true });
      } else await put("files", file.id, blank && !all?.model ? { clear: true } : body);
    });
  });
  dlg.onclose = () => dlg.remove();
  document.body.appendChild(dlg);
  render();
  dlg.showModal();
}
