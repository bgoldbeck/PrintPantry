// Print Pantry single-page UI. Routes:
//   #/                 category tiles (+ recently changed)
//   #/c/<category>     models in a category
//   #/m/<model id>     model page with 3D viewer and print files
//   #/search/<query>   search results
//   #/printers         live printer status and cameras
//   #/history          every print, on every printer
//   #/spools           spool inventory and cost settings
//   #/usage            filament used per colour per month
//   #/settings         remembered temperatures per filament and plate
import { createViewer, renderThumbnail, renderMeshThumbnail, renderToolpathThumbnail, mulM, turnM, downM, isIdentity, IDENTITY3 } from "./viewer.js";
import { canPrintOn, loadPrinters, openPrintDialog, printerById, printersPage, startPrinterDock, startPrinterStrip, stateBadge } from "./printers.js";
import { loadSlicer, openSliceDialog, showLayers, slicerPrinters } from "./slicing.js";
import { openCustomizeDialog, parametricInfo, customizeScope, madeWithSettings, colourPartners } from "./parametric.js";
// STL id -> its source and part scope, for "Customize <part>" on the model page.
const CUSTOMIZE_SCOPES = new Map();
import { swatchHtml } from "./filament.js";
import { historyPage, historyPanel } from "./history.js";
import { guidePanel } from "./guide.js";
import { showAllParts } from "./assembly.js";
import { wikiPage } from "./wiki.js";
import { costHtml, loadPricing, spoolsPage } from "./spools.js";
import { settingsPage } from "./temps.js";
import { usagePage } from "./usage.js";
import { matchesPartQuery, pieceKey, sectionedGroups, stlStem, stlSubdir, UNSORTED } from "./parts.js";
import { openPictures } from "./pictures.js";
import { hasSettings, openPartSettings, settingsOf, summaryHtml } from "./partsettings.js";

const view = document.getElementById("view");
const statusEl = document.getElementById("status");
const searchInput = document.getElementById("search");
let ICONS = {};
let LIB = null;
let cleanup = null;

// ---------------------------------------------------------------- helpers
const esc = (s) =>
  String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]);

function icon(name, cls = "") {
  const inner = ICONS[name] || ICONS["shapes"] || "";
  return `<svg class="${cls}" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">${inner}</svg>`;
}

async function api(path, opts) {
  const res = await fetch(path, opts);
  if (res.status === 401) { location.href = "/login"; throw new Error("login"); }
  if (!res.ok) throw new Error((await res.json().catch(() => ({}))).detail || res.statusText);
  return res.json();
}

function fmtTime(sec) {
  if (sec == null) return "";
  const h = Math.floor(sec / 3600), m = Math.round((sec % 3600) / 60);
  return h ? `${h}h ${String(m).padStart(2, "0")}m` : `${m}m`;
}
const fmtGrams = (g) => (g == null ? "" : `${g >= 100 ? Math.round(g) : g.toFixed(1)} g`);
function fmtSize(b) {
  if (b < 1024) return `${b} B`;
  if (b < 1048576) return `${(b / 1024).toFixed(0)} KB`;
  return `${(b / 1048576).toFixed(1)} MB`;
}
function fmtAgo(ts) {
  const s = Date.now() / 1000 - ts;
  if (s < 90) return "just now";
  if (s < 3600) return `${Math.round(s / 60)} min ago`;
  if (s < 86400) return `${Math.round(s / 3600)} h ago`;
  return new Date(ts * 1000).toLocaleDateString();
}
const plural = (n, one, many = one + "s") => `${n} ${n === 1 ? one : many}`;
const printer = (id) => LIB?.printers.find((p) => p.id === id);
function printerBadge(id) {
  const p = printer(id);
  return p ? `<span class="badge printer" style="--c:${p.color}">${esc(p.name)}</span>` : "";
}
const fileUrl = (id, download) => `/api/files/${id}/raw${download ? "?download=1" : ""}`;
// Versioned URL for showing a file: changes when the file is replaced, so the
// browser never shows an old copy from its cache.
const viewUrl = (f) => `/api/files/${f.id}/raw?v=${Math.floor(f.mtime || 0)}-${f.size || 0}`;

function setTitle(t) { document.title = t ? `${t} · Print Pantry` : "Print Pantry"; }

async function refreshLibrary() {
  LIB = await api("/api/library");
  const when = LIB.scanned_at ? `scanned ${fmtAgo(LIB.scanned_at)}` : "first scan running";
  statusEl.textContent = `${plural(LIB.model_count, "model")} · ${plural(LIB.file_count, "file")} · ${when} · v${LIB.version}`;
  return LIB;
}

// ---------------------------------------------------------------- cards
// Address of a file's picture as a small copy (w pixels across); the full-size
// picture stays behind links to fileUrl(). v lets the browser keep the copy.
const CARD_PX = 480;
const thumbUrl = (id, { v = "", plate = 0, w = CARD_PX } = {}) =>
  `/api/files/${id}/thumb?w=${w}${plate ? `&plate=${plate}` : ""}${v ? `&v=${v}` : ""}`;
function coverHtml(m) {
  const c = m.cover;
  if (c && (c.type === "image" || c.type === "plate")) {
    return `<img loading="lazy" alt="" src="${thumbUrl(c.file, c)}">`;
  }
  if (c && c.type === "stl") {
    return `<img loading="lazy" alt="" data-stl="${c.file}" data-v="${esc(c.v || "")}" src="${thumbUrl(c.file, c)}">`;
  }
  return `<span class="ph">${icon("cuboid")}</span>`;
}

function modelCard(m, showCategory = false) {
  const bits = [];
  if (showCategory) bits.push(esc(m.category));
  if (m.counts.stl) bits.push(plural(m.counts.stl, "STL"));
  if (m.counts.sliced) bits.push(plural(m.counts.sliced, "print file"));
  return `<a class="card" href="#/m/${m.id}">
    <div class="cover">${coverHtml(m)}</div>
    <div class="body">
      <div class="name">${esc(m.name)}</div>
      <div class="meta">${bits.join(" · ")} ${m.printers.map(printerBadge).join("")}</div>
      ${(m.tags || []).length ? `<div class="card-tags">${m.tags.slice(0, 4).map((t) => `<span class="tag">${esc(t)}</span>`).join("")}</div>` : ""}
    </div></a>`;
}

// Sliced files without their own thumbnail: draw what the slicer made (the
// toolpath) once in the browser and store it, so the card shows that plate and
// not the model's general picture.
function hydrateToolpathThumbs(root) {
  hydrateMeshThumbs(root);
  root.querySelectorAll("img[data-toolpath]").forEach((img) => {
    img.addEventListener("error", async () => {
      const id = img.dataset.toolpath, plate = img.dataset.plate || 1;
      const colours = JSON.parse(img.dataset.cols || "{}");
      img.removeAttribute("data-toolpath");
      const ph = document.createElement("span");
      ph.className = "ph";
      ph.innerHTML = icon("cuboid");
      img.replaceWith(ph);
      try {
        const res = await fetch(`/api/files/${id}/toolpath?plate=${plate}`);
        if (!res.ok) throw new Error(`toolpath ${res.status}`);
        const blob = await renderToolpathThumbnail(await res.arrayBuffer(), colours);
        if (!blob) return;
        const pic = document.createElement("img");
        pic.alt = "";
        pic.src = URL.createObjectURL(blob);
        ph.replaceWith(pic);
        fetch(`/api/files/${id}/thumb?plate=${plate}`, { method: "PUT", body: blob, headers: { "Content-Type": "image/png" } });
      } catch (e) {
        console.warn("toolpath picture failed", id, e);
      }
    }, { once: true });
  });
}

// Project 3MFs without a plate picture (made by tools that save none, or
// plain 3MF exports): draw their meshes once in the browser and store it.
let meshQueue = Promise.resolve();
function hydrateMeshThumbs(root) {
  root.querySelectorAll("img[data-mesh]").forEach((img) => {
    img.addEventListener("error", () => {
      const id = img.dataset.mesh;
      img.removeAttribute("data-mesh");
      const ph = document.createElement("span");
      ph.className = "ph";
      ph.innerHTML = icon("cuboid");
      img.replaceWith(ph);
      // One at a time: the slicer reads each project's meshes.
      meshQueue = meshQueue.then(async () => {
        try {
          const res = await fetch(`/api/slicer/objects/mesh?file_id=${encodeURIComponent(id)}&extra=&auto=0`);
          if (!res.ok) throw new Error(`mesh ${res.status}`);
          const blob = await renderMeshThumbnail(await res.arrayBuffer());
          if (!blob) return;
          const pic = document.createElement("img");
          pic.alt = "";
          pic.src = URL.createObjectURL(blob);
          ph.replaceWith(pic);
          fetch(`/api/files/${id}/thumb?plate=1`, { method: "PUT", body: blob, headers: { "Content-Type": "image/png" } });
        } catch (e) {
          console.warn("project picture failed", id, e);
        }
      });
    }, { once: true });
  });
}

// STLs without a stored preview: render once in the browser, store on the server.
function hydrateStlCovers(root) {
  hydrateToolpathThumbs(root);
  root.querySelectorAll("img[data-stl]").forEach((img) => {
    img.addEventListener("error", async () => {
      const id = img.dataset.stl;
      img.removeAttribute("data-stl");
      const holder = img.parentElement;
      holder.innerHTML = `<span class="ph">${icon("cuboid")}</span>`;
      try {
        const blob = await renderThumbnail(`${fileUrl(id)}${img.dataset.v ? `?v=${img.dataset.v}` : ""}`);
        if (!blob) return;
        const url = URL.createObjectURL(blob);
        holder.innerHTML = `<img alt="" src="${url}">`;
        fetch(`/api/files/${id}/thumb`, { method: "PUT", body: blob, headers: { "Content-Type": "image/png" } });
      } catch (e) {
        console.warn("thumbnail failed", id, e);
      }
    }, { once: true });
  });
}

// ---------------------------------------------------------------- prompt dialog
function promptDialog({ title, label, value = "", placeholder = "", actionLabel = "Save" }) {
  return new Promise((resolve) => {
    const dlg = document.createElement("dialog");
    dlg.className = "prompt-dialog";
    dlg.innerHTML = `
      <h2>${esc(title)}</h2>
      <form method="dialog">
        <label for="prompt-input" style="display:block;margin-bottom:6px;font-weight:600">${esc(label)}</label>
        <input id="prompt-input" type="text" style="width:100%;margin-bottom:16px;padding:8px 12px;border-radius:8px;border:1px solid var(--line);background:var(--bg)" value="${esc(value)}" placeholder="${esc(placeholder)}" required>
        <div class="dialog-actions">
          <button type="button" class="ghost" data-cancel>Cancel</button>
          <button type="submit">${esc(actionLabel)}</button>
        </div>
      </form>`;
    document.body.appendChild(dlg);
    const input = dlg.querySelector("#prompt-input");
    dlg.querySelector("[data-cancel]").onclick = () => { dlg.close(); resolve(null); };
    dlg.querySelector("form").onsubmit = (e) => {
      e.preventDefault();
      const val = input.value.trim();
      dlg.close();
      resolve(val || null);
    };
    dlg.addEventListener("close", () => dlg.remove());
    dlg.showModal();
    input.focus();
    input.select();
  });
}

function confirmDialog({ title, text, actionLabel = "Delete" }) {
  return new Promise((resolve) => {
    const dlg = document.createElement("dialog");
    dlg.className = "prompt-dialog";
    dlg.innerHTML = `<h2>${esc(title)}</h2><p style="margin:0 0 16px">${text}</p>
      <div class="dialog-actions"><button type="button" class="ghost" data-cancel>Cancel</button>
      <button type="button" class="danger" data-ok>${esc(actionLabel)}</button></div>`;
    document.body.appendChild(dlg);
    let answer = false;
    dlg.querySelector("[data-cancel]").onclick = () => dlg.close();
    dlg.querySelector("[data-ok]").onclick = () => { answer = true; dlg.close(); };
    dlg.addEventListener("close", () => { dlg.remove(); resolve(answer); });
    dlg.showModal();
  });
}

// ---------------------------------------------------------------- part sections
// Pick the section for one or more parts. Resolves to the section name,
// "" to take them out of their section, or null when cancelled.
function sectionDialog({ names, order, current = "" }) {
  return new Promise((resolve) => {
    const dlg = document.createElement("dialog");
    dlg.className = "prompt-dialog section-dialog";
    const what = names.length === 1 ? `<strong>${esc(names[0])}</strong>` : `${names.length} parts`;
    dlg.innerHTML = `
      <h2>Move to section</h2>
      <p class="muted" style="margin:0 0 12px">${what}${names.length > 1 && names.length <= 6 ? `: ${names.map(esc).join(", ")}` : ""}</p>
      <form method="dialog">
        ${order.length ? `<div class="section-choices">${order.map((o) =>
          `<button type="button" class="small${o === current ? "" : " ghost"}" data-pick="${esc(o)}">${esc(o)}</button>`).join("")}</div>` : ""}
        <label for="section-new" style="display:block;margin:12px 0 6px;font-weight:600">${order.length ? "Or a new section" : "New section"}</label>
        <div class="section-new-row">
          <input id="section-new" type="text" maxlength="60" placeholder="e.g. Single gang" autocomplete="off">
          <button type="submit">Make &amp; move</button>
        </div>
        <div class="dialog-actions">
          ${current ? `<button type="button" class="ghost" data-pick="" title="Put back under Unsorted">Take out of ${esc(current)}</button>` : ""}
          <button type="button" class="ghost" data-cancel>Cancel</button>
        </div>
      </form>`;
    document.body.appendChild(dlg);
    let answer = null;
    const input = dlg.querySelector("#section-new");
    dlg.querySelector("[data-cancel]").onclick = () => dlg.close();
    dlg.querySelectorAll("[data-pick]").forEach((b) => (b.onclick = () => { answer = b.dataset.pick; dlg.close(); }));
    dlg.querySelector("form").onsubmit = (e) => {
      e.preventDefault();
      const v = input.value.trim();
      if (!v) { input.focus(); return; }
      answer = v;
      dlg.close();
    };
    dlg.addEventListener("close", () => { dlg.remove(); resolve(answer); });
    dlg.showModal();
    if (!order.length) input.focus();
  });
}

// Heading of a group of parts; hand-made sections get Rename / Remove.
function partGroupHeadHtml(g) {
  return `<div class="part-group-bar">
    <button type="button" class="part-group-head" aria-expanded="true">
      <span class="chev" aria-hidden="true">▾</span>
      <span class="part-group-name">${esc(g.label)}</span>
      <span class="part-group-count">${g.items.length}</span>
    </button>
    ${g.section ? `<span class="section-tools">
      <button type="button" class="link-btn" data-section-rename="${esc(g.section)}" title="Rename this section">Rename</button>
      <button type="button" class="link-btn" data-section-remove="${esc(g.section)}" title="Remove this section. Its parts go back to Unsorted; no file is deleted">Remove</button>
    </span>` : ""}
  </div>`;
}

// ---------------------------------------------------------------- tags
const tagHref = (t) => `#/search/${encodeURIComponent(`tag:${t.replaceAll(" ", "_")}`)}`;
function tagCloud(list, active = []) {
  return `<div class="tag-cloud">${list.map(({ tag, count }) =>
    `<a class="tag${active.includes(tag) ? " on" : ""}" href="${tagHref(tag)}">${esc(tag)}${count != null ? ` <span class="n">${count}</span>` : ""}</a>`).join("")}</div>`;
}

function tagEditor(m, holder) {
  let tags = [...(m.tags || [])];
  let known = [];
  api("/api/tags").then((r) => { known = r.tags.map((t) => t.tag); draw(); }).catch(() => {});
  async function save(next) {
    try {
      const r = await api(`/api/models/${m.id}/tags`, {
        method: "PUT", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ tags: next }),
      });
      tags = r.tags;
    } catch (e) { flash(`Couldn't save tags: ${esc(e.message || e)}`); }
    draw(true);
  }
  function draw(focus) {
    const suggestions = known.filter((t) => !tags.includes(t));
    const selectHtml = suggestions.length
      ? `<select class="tag-select" aria-label="Add existing tag">
          <option value="">+ Add existing tag...</option>
          ${suggestions.map((t) => `<option value="${esc(t)}">${esc(t)}</option>`).join("")}
         </select>`
      : "";
    holder.innerHTML = `${tags.map((t) => `<span class="tag">
        <a href="${tagHref(t)}">${esc(t)}</a><button type="button" class="x" data-untag="${esc(t)}" aria-label="Remove tag ${esc(t)}">×</button></span>`).join("")}
      ${selectHtml}
      <form class="tag-add"><input list="tag-list" placeholder="${tags.length ? "New tag..." : "New tag, like kitchen or gift"}" aria-label="Add a tag" maxlength="40">
        <datalist id="tag-list">${suggestions.map((t) => `<option value="${esc(t)}">`).join("")}</datalist></form>`;
    const sel = holder.querySelector(".tag-select");
    if (sel) {
      sel.onchange = () => {
        if (sel.value) save([...tags, sel.value]);
      };
    }
    const input = holder.querySelector("input");
    holder.querySelector("form").onsubmit = (e) => {
      e.preventDefault();
      const add = input.value.split(",").map((x) => x.trim()).filter(Boolean);
      if (add.length) save([...tags, ...add]);
    };
    holder.querySelectorAll("[data-untag]").forEach((b) =>
      b.addEventListener("click", () => save(tags.filter((t) => t !== b.dataset.untag))));
    if (focus) input.focus();
  }
  draw();
}

// ---------------------------------------------------------------- pages
async function homePage() {
  setTitle("");
  await refreshLibrary();
  if (LIB.error) {
    view.innerHTML = `<div class="notice error"><strong>Can't read the library.</strong><br>${esc(LIB.error)}</div>`;
    return;
  }
  if (!LIB.categories.length) {
    view.innerHTML = `<h1>Your pantry is empty</h1>
      <div class="notice">${LIB.scanning || !LIB.scanned_at ? "Scanning the library folder..." :
        `Add folders to the library share, one per category (for example <code>Tools</code>), with one folder per model inside.
         Then press <strong>Rescan</strong>.`}</div>`;
    if (LIB.scanning || !LIB.scanned_at) setTimeout(() => route(), 2000);
    return;
  }
  const tiles = LIB.categories.map((c) => `
    <a class="tile" href="#/c/${encodeURIComponent(c.id)}" style="--c:${c.color}">
      <div class="icon">${icon(c.icon)}</div>
      <div>
        <div class="label">${esc(c.name)}</div>
        <div class="count">${plural(c.model_count, "model")}${c.sliced_count ? ` · ${plural(c.sliced_count, "print file")}` : ""}</div>
      </div>
      <button class="edit" data-edit="${esc(c.id)}" title="Change icon and colour" aria-label="Change icon for ${esc(c.name)}">${icon("pencil")}</button>
    </a>`).join("");
  view.innerHTML = `<div class="tiles">${tiles}</div>
    <div id="home-tags"></div>
    <div class="section-head"><h2>Recently changed</h2></div>
    <div class="cards" id="recent"></div>`;
  api("/api/tags").then(({ tags }) => {
    const el = document.getElementById("home-tags");
    if (el && tags.length) el.innerHTML = `<div class="section-head"><h2>Tags</h2></div>${tagCloud(tags.slice(0, 40))}`;
  }).catch(() => {});
  view.querySelectorAll("[data-edit]").forEach((b) =>
    b.addEventListener("click", (e) => { e.preventDefault(); editCategory(b.dataset.edit); }));
  const recent = await api("/api/models?sort=recent&limit=8");
  const el = document.getElementById("recent");
  if (el) { el.innerHTML = recent.models.map((m) => modelCard(m, true)).join(""); hydrateStlCovers(el); }
}

async function categoryPage(name) {
  if (!LIB) await refreshLibrary();
  const cat = await api(`/api/categories/${encodeURIComponent(name)}`);
  setTitle(cat.name);
  view.innerHTML = `
    <div class="crumbs"><a href="#/">All categories</a></div>
    <div class="section-head">
      <h1 style="display:flex;gap:12px;align-items:center"><span style="color:${cat.color};display:inline-flex">${icon(cat.icon)}</span>${esc(cat.name)}</h1>
      <button class="ghost small" id="edit-cat">Change icon</button>
    </div>
    <p class="sub">${plural(cat.model_count, "model")}</p>
    ${cat.models.length ? `<div class="cards">${cat.models.map((m) => modelCard(m)).join("")}</div>`
      : `<div class="notice">No models here yet. Put a folder per model inside <code>${esc(cat.name)}</code> and press Rescan.</div>`}`;
  view.querySelector("h1 svg").style.cssText = "width:36px;height:36px";
  document.getElementById("edit-cat").onclick = () => editCategory(cat.id);
  hydrateStlCovers(view);
}

async function searchPage(q) {
  if (!LIB) await refreshLibrary();
  setTitle(`Search: ${q}`);
  searchInput.value = q;
  const [res, all] = await Promise.all([api(`/api/models?q=${encodeURIComponent(q)}`), api("/api/tags").catch(() => ({ tags: [] }))]);
  const active = q.toLowerCase().split(/\s+/).filter((w) => w.startsWith("tag:")).map((w) => w.slice(4).replaceAll("_", " "));
  const words = q.toLowerCase().split(/\s+/).filter((w) => w && !w.startsWith("tag:"));
  const cats = LIB.categories.filter((c) => words.length && words.every((w) => c.name.toLowerCase().includes(w)));
  // Tags in the results, to narrow down further.
  const inResults = new Map();
  res.models.forEach((m) => (m.tags || []).forEach((t) => inResults.set(t, (inResults.get(t) || 0) + 1)));
  const narrow = [...inResults].filter(([t]) => !active.includes(t)).sort((a, b) => b[1] - a[1]).slice(0, 20)
    .map(([tag, count]) => ({ tag, count }));
  const matchingTags = all.tags.filter((t) => words.length && words.every((w) => t.tag.includes(w)) && !active.includes(t.tag));
  const title = active.length && !words.length ? `Tagged ${active.map((t) => `"${esc(t)}"`).join(" and ")}` : `Results for "${esc(q)}"`;
  view.innerHTML = `<div class="crumbs"><a href="#/">All categories</a></div>
    <h1>${title}</h1><p class="sub">${plural(res.total, "model")}${active.length ? ` · <a href="#/search/${encodeURIComponent(words.join(" "))}">clear tag filter</a>` : ""}</p>
    ${cats.length ? `<div class="tiles small">${cats.map((c) => `<a class="tile" href="#/c/${encodeURIComponent(c.id)}" style="--c:${c.color}">
      <div class="icon">${icon(c.icon)}</div><div><div class="label">${esc(c.name)}</div><div class="count">${plural(c.model_count, "model")}</div></div></a>`).join("")}</div>` : ""}
    ${matchingTags.length ? `<p class="sub">Tags: ${tagCloud(matchingTags)}</p>` : ""}
    ${narrow.length > 1 ? `<div class="narrow"><span class="muted">Narrow down:</span>${narrow.map(({ tag, count }) =>
      `<a class="tag" href="#/search/${encodeURIComponent(`${q} tag:${tag.replaceAll(" ", "_")}`)}">${esc(tag)} <span class="n">${count}</span></a>`).join("")}</div>` : ""}
    ${res.models.length ? `<div class="cards">${res.models.map((m) => modelCard(m, true)).join("")}</div>` : `<div class="notice">Nothing matched.</div>`}`;
  hydrateStlCovers(view);
}

// "Pot Ladle Clip_U1_plate_2.gcode" -> "Pot Ladle Clip"
const sourceName = (name) => name.replace(/(\.gcode)?(\.3mf)?$/i, "").replace(/_(U1|P1S)(_plate_\d+)?$/i, "");

// The plate's picture: the slicer's own thumbnail, else (sliced files) one drawn
// from the toolpath in the browser and stored on the NAS.
function plateThumb(f, p, fallback = "") {
  const cols = Object.fromEntries((p.filaments || []).map((fl) => [fl.slot - 1, fl.color || "#e9a23b"]));
  return p.has_thumbnail
    ? `<img loading="lazy" alt="" src="${thumbUrl(f.id, { v: f.v, plate: p.index })}">`
    : ["gcode", "sliced3mf"].includes(f.kind)
      ? `<img loading="lazy" alt="" data-toolpath="${f.id}" data-plate="${p.index}" data-cols="${esc(JSON.stringify(cols))}" src="${thumbUrl(f.id, { v: f.v, plate: p.index })}">`
      : fallback;
}

function plateHtml(f, p, count, fallback) {
  const thumb = plateThumb(f, p, fallback);
  const facts = [fmtTime(p.seconds), fmtGrams(p.grams), costHtml(f.printer, p)].filter(Boolean).map((t) => `<span>${t}</span>`).join("");
  const sw = p.filaments.map((fl) => swatchHtml(fl.type, fl.color, fl.grams ? fmtGrams(fl.grams) : "", `Toolhead ${fl.slot}`)).join("");
  const title = [sourceName(f.name), printer(f.printer)?.name, count > 1 ? `Plate ${p.index} of ${count}` : ""].filter(Boolean).join(" · ");
  return `<div class="plate${thumb ? "" : " no-thumb"}">${thumb}<div>
      <div class="title">${esc(title)}</div>
      <button type="button" class="small ghost" data-layers="${f.id}" data-index="${p.index}">View layers</button>
      <div class="facts">${facts || "<span>No time or weight info</span>"}</div>
      ${sw ? `<div class="swatches">${sw}</div>` : ""}
    </div></div>`;
}

function slicedFileHtml(f, fallback = "", sources = []) {
  const count = (f.plates || []).length;
  const sub = [f.printer_model || "Unknown printer", f.slicer, fmtSize(f.size)].filter(Boolean).map(esc).join(" · ");
  return `<div class="file">
    <div class="file-head">
      <span class="file-name">${esc(f.name)}</span>
      <button type="button" class="ghost icon-btn rename-btn" data-rename-file="${f.id}" data-file-name="${esc(f.name)}" title="Rename file">✎</button>
    </div>
    <div class="file-sub">${sub}${f.error ? ` · <span style="color:#c0392b">${esc(f.error)}</span>` : ""}</div>
    ${(f.plates || []).length ? `<div class="plates">${f.plates.map((p) => plateHtml(f, p, count, fallback)).join("")}</div>` : ""}
    <div class="file-actions">
      ${slicerPrinters().some((p) => p.id === f.printer) ? (f.kind === "sliced3mf" || sources.length
        ? `<button type="button" class="small ghost" data-reslice="${f.id}">Edit &amp; re-slice</button>`
        : '<small class="muted">Add the original STL or project 3MF to change print settings.</small>') : ""}
      ${canPrintOn(f.printer) ? `<button class="small" data-print="${f.id}" data-printer="${f.printer}">Print on ${esc(printer(f.printer)?.name || f.printer)}</button>
        <span class="print-state" data-print-state="${esc(f.printer)}">${stateBadge(printerById(f.printer))}</span>` : ""}
      <a class="button small ghost" href="${fileUrl(f.id, true)}">Download</a>
      <button type="button" class="small ghost danger-text" data-delete-file="${f.id}" data-file-name="${esc(f.name)}" title="Delete this sliced file (print history stays)">Delete</button></div>
  </div>`;
}

// ---------------------------------------------------------------- desktop slicers
// A web page can't start programs, so we hand the slicer a URL through its link
// handler. Snapmaker Orca downloads any http(s) link it is given. Bambu Studio only
// accepts MakerWorld links, so for it we go through the small "printpantry://"
// helper from scripts\install-slicer-links.cmd, which downloads the file and
// starts Bambu Studio with it.
const SLICERS = {
  snapmaker: { name: "Snapmaker Orca", link: (u) => `snapmaker-orca://open?file=${encodeURIComponent(u)}` },
  bambu: { name: "Bambu Studio", link: (u) => `printpantry://open?slicer=bambu&file=${encodeURIComponent(u)}` },
};
let PREFS = null;
async function loadPrefs() {
  if (!PREFS) PREFS = await api("/api/prefs").catch(() => ({ slicer: "snapmaker" }));
  return PREFS;
}
const slicerName = () => SLICERS[PREFS?.slicer || "snapmaker"].name;

// ready: the 3MF with the part's print settings in it, instead of the file itself.
async function openInSlicer(fileId, button, ready = false) {
  const s = SLICERS[PREFS?.slicer] || SLICERS.snapmaker;
  if (button) button.disabled = true;
  try {
    const { path } = await api(`/api/files/${fileId}/link${ready ? "?ready=1" : ""}`, { method: "POST" });
    location.href = s.link(new URL(path, location.href).href);
    const tip = PREFS?.slicer === "bambu"
      ? `Opening in Bambu Studio. If nothing happens, run <code>scripts\\install-slicer-links.cmd</code> once on this PC, or use Download.`
      : `Opening in Snapmaker Orca. If nothing happens, check Snapmaker Orca is installed, or use Download.`;
    flash(tip);
  } catch (e) {
    flash(`Couldn't make a link: ${esc(e.message || e)}`);
  } finally {
    if (button) setTimeout(() => (button.disabled = false), 1500);
  }
}

function flash(html) {
  let el = document.getElementById("flash");
  if (!el) {
    el = document.createElement("div");
    el.id = "flash";
    el.className = "flash";
    el.setAttribute("role", "status");
    document.body.appendChild(el);
  }
  el.innerHTML = html;
  el.classList.add("show");
  clearTimeout(el._t);
  el._t = setTimeout(() => el.classList.remove("show"), 8000);
}

function slicerPicker() {
  return `<label class="slicer-pick">Open in
    <select id="slicer-pick">${Object.entries(SLICERS).map(([id, s]) =>
      `<option value="${id}" ${PREFS?.slicer === id ? "selected" : ""}>${s.name}</option>`).join("")}</select></label>`;
}

// "Slice for U1" (first, it's the main printer) and "Slice for P1S" buttons.
function sliceButtons(f) {
  return slicerPrinters().map((p, i) =>
    `<button class="small${i ? " ghost" : ""}" data-slice="${f.id}" data-printer="${p.id}">Slice for ${esc(p.name)}</button>`).join("");
}

function projectFileHtml(f) {
  return `<div class="file">
    <div class="file-head">
      <span class="file-name">${esc(f.name)}</span>
      <button type="button" class="ghost icon-btn rename-btn" data-rename-file="${f.id}" data-file-name="${esc(f.name)}" title="Rename 3MF file">✎</button>
    </div>
    <div class="file-sub">${[f.slicer, plural((f.plates || []).length || 1, "plate"), fmtSize(f.size)].filter(Boolean).map(esc).join(" · ")}</div>
    <div class="file-actions">
      ${sliceButtons(f)}
      <button class="small${slicerPrinters().length ? " ghost" : ""}" data-open="${f.id}">Open in<span class="slicer-name">${esc(slicerName())}</span></button>
      <a class="button small ghost" href="${fileUrl(f.id, true)}">Download</a>
      <button type="button" class="small ghost danger-text" data-delete-file="${f.id}" data-file-name="${esc(f.name)}" title="Delete this file (print history stays)">Delete</button>
    </div>
    <div class="print-settings" data-settings-for="${f.id}"></div></div>`;
}

// OpenSCAD / FreeCAD sources: the Customize dialog renders STLs on the NAS.
let SHOW_FILE = null;
function parametricFileHtml(f, section = null) {
  const tool = f.kind === "scad" ? "OpenSCAD" : "FreeCAD";
  return `<div class="file">
    <div class="file-head">${section !== null ? `<input type="checkbox" class="src-tick" data-src-tick="${f.id}" aria-label="Tick ${esc(f.name)}" title="Tick several, then Move ticked to section">` : ""}<span class="file-name">${esc(f.name)}</span></div>
    <div class="file-sub">${tool} · ${fmtSize(f.size)}</div>
    <div class="file-actions">
      <button class="small" data-customize="${f.id}" title="Change the parameters and make an STL on the NAS">Customize</button>
      <a class="button small ghost" href="${fileUrl(f.id, true)}">Download</a>
      ${section !== null ? `<button type="button" class="small ghost" data-section-files="${f.id}" data-file-name="${esc(f.name)}" data-current="${esc(section)}" title="Sort this design into a section. STLs made from it follow it">${section ? `Section: ${esc(section)}` : "Move to section"}</button>` : ""}
      <button type="button" class="small ghost danger-text" data-delete-file="${f.id}" data-file-name="${esc(f.name)}" title="Delete this file (print history stays)">Delete</button>
    </div></div>`;
}

// ---------------------------------------------------------------- compact file lists
// A model with many project 3MFs or print files (openGrid boards 2x2 .. 10x10)
// used to repeat every button under every file. With two or more files we show
// small preview tiles (filter + sort when long) and one card with the actions for
// the selected file. A single file keeps its full card.
const PICKERS = new Map(); // key -> { byId, detail }
const PICKED = new Map(); // key -> selected file id, kept across re-renders
const PICK_SORT = new Map(); // key -> sort id
const natural = new Intl.Collator(undefined, { numeric: true, sensitivity: "base" });
const PICK_SORTS = {
  name: { label: "Name", cmp: (a, b) => natural.compare(a.name, b.name) },
  newest: { label: "Newest", cmp: (a, b) => (b.mtime || 0) - (a.mtime || 0) || natural.compare(a.name, b.name) },
  size: { label: "Largest", cmp: (a, b) => (b.size || 0) - (a.size || 0) || natural.compare(a.name, b.name) },
};
const PICK_FILTER_AT = 6;

function pickTileThumb(f) {
  const plates = f.plates || [];
  const p = plates.find((x) => x.has_thumbnail) || (["gcode", "sliced3mf"].includes(f.kind) ? plates[0] : null);
  if (p) return plateThumb(f, p);
  if (f.kind === "project3mf") {
    return `<img loading="lazy" alt="" data-mesh="${f.id}" src="${thumbUrl(f.id, { v: f.v, plate: 1 })}">`;
  }
  return `<span class="ph">${icon("cuboid")}</span>`;
}

function pickTileMeta(f) {
  const plates = f.plates || [];
  if (f.kind === "gcode" || f.kind === "sliced3mf") {
    const sec = plates.reduce((t, p) => t + (p.seconds || 0), 0);
    const g = plates.reduce((t, p) => t + (p.grams || 0), 0);
    return [sec ? fmtTime(sec) : "", g ? fmtGrams(g) : ""].filter(Boolean).join(" · ") || fmtSize(f.size);
  }
  return [plates.length > 1 ? plural(plates.length, "plate") : "", fmtSize(f.size)].filter(Boolean).join(" · ");
}

const pickLabel = (f) => f.name.replace(/(\.gcode)?(\.3mf)?$/i, "");

function filePicker(key, files, detail, defaultSort = "name") {
  if (files.length < 2) return files.map(detail).join("");
  const sortId = PICK_SORT.get(key) || defaultSort;
  const sorted = [...files].sort(PICK_SORTS[sortId].cmp);
  const sel = sorted.find((f) => f.id === PICKED.get(key)) || sorted[0];
  PICKERS.set(key, { byId: new Map(files.map((f) => [f.id, f])), detail });
  return `<div class="fpick" data-fpick="${esc(key)}">
    <div class="fpick-tools">
      ${files.length >= PICK_FILTER_AT
        ? `<input type="search" class="fpick-filter" placeholder="Filter ${files.length} files…" aria-label="Filter files" autocomplete="off">`
        : ""}
      <label class="fpick-sort-l">Sort <select class="fpick-sort" aria-label="Sort files">${Object.entries(PICK_SORTS).map(([id, o]) =>
        `<option value="${id}"${id === sortId ? " selected" : ""}>${o.label}</option>`).join("")}</select></label>
    </div>
    <div class="fpick-list${files.length > 8 ? " many" : ""}" role="listbox" aria-label="Files">
      ${sorted.map((f) => `<button type="button" class="fpick-tile" role="option" data-pick="${f.id}" aria-selected="${f.id === sel.id}" title="${esc(f.name)}">
        <span class="fpick-thumb">${pickTileThumb(f)}</span>
        <span class="fpick-name">${esc(pickLabel(f))}</span>
        <span class="fpick-meta">${esc(pickTileMeta(f))}</span>
      </button>`).join("")}
    </div>
    <p class="empty fpick-empty" hidden>No files match.</p>
    <div class="fpick-detail">${detail(sel)}</div>
  </div>`;
}

function pickFile(tile) {
  const box = tile.closest("[data-fpick]");
  const picker = PICKERS.get(box?.dataset.fpick);
  const f = picker?.byId.get(tile.dataset.pick);
  if (!f) return;
  PICKED.set(box.dataset.fpick, f.id);
  box.querySelectorAll("[data-pick]").forEach((t) => t.setAttribute("aria-selected", String(t === tile)));
  const detail = box.querySelector(".fpick-detail");
  detail.innerHTML = picker.detail(f);
  hydrateToolpathThumbs(detail);
  box.dispatchEvent(new CustomEvent("fpick", { bubbles: true }));
}

view.addEventListener("click", (e) => {
  const tile = e.target.closest("[data-pick]");
  if (tile) pickFile(tile);
});
view.addEventListener("input", (e) => {
  if (!e.target.classList.contains("fpick-filter")) return;
  const box = e.target.closest("[data-fpick]");
  const words = e.target.value.toLowerCase().split(/\s+/).filter(Boolean);
  let shown = 0;
  box.querySelectorAll("[data-pick]").forEach((t) => {
    const name = (t.getAttribute("title") || "").toLowerCase();
    t.hidden = !words.every((w) => name.includes(w));
    if (!t.hidden) shown++;
  });
  const empty = box.querySelector(".fpick-empty");
  empty.hidden = shown > 0;
  empty.textContent = `No files match "${e.target.value.trim()}".`;
});
view.addEventListener("change", (e) => {
  if (!e.target.classList.contains("fpick-sort")) return;
  const box = e.target.closest("[data-fpick]");
  const picker = PICKERS.get(box.dataset.fpick);
  PICK_SORT.set(box.dataset.fpick, e.target.value);
  const list = box.querySelector(".fpick-list");
  const cmp = PICK_SORTS[e.target.value].cmp;
  [...list.children].sort((a, b) => cmp(picker.byId.get(a.dataset.pick), picker.byId.get(b.dataset.pick)))
    .forEach((t) => list.appendChild(t));
});
view.addEventListener("keydown", (e) => {
  const tile = e.target.closest?.("[data-pick]");
  if (!tile || !["ArrowLeft", "ArrowRight", "ArrowUp", "ArrowDown", "Home", "End"].includes(e.key)) return;
  const tiles = [...tile.parentElement.querySelectorAll("[data-pick]:not([hidden])")];
  const i = tiles.indexOf(tile);
  const cols = Math.max(1, Math.round(tile.parentElement.clientWidth / (tile.offsetWidth || 1)));
  const step = { ArrowLeft: -1, ArrowRight: 1, ArrowUp: -cols, ArrowDown: cols }[e.key];
  const j = e.key === "Home" ? 0 : e.key === "End" ? tiles.length - 1 : Math.min(tiles.length - 1, Math.max(0, i + step));
  e.preventDefault();
  if (tiles[j] && j !== i) { tiles[j].focus(); pickFile(tiles[j]); }
});

// What history rows need from the rest of the UI.
async function historyCtx(models) {
  const printers = await loadPrinters();
  const byId = new Map((models || []).map((m) => [m.id, m]));
  return {
    printers: LIB?.printers || [],
    printerBadge,
    model: (id) => byId.get(id),
    canCamera: (id) => !!printers.find((p) => p.id === id && p.can_camera),
  };
}

let modelPageClick = null;

async function modelPage(id) {
  if (!LIB) await refreshLibrary();
  const [m] = await Promise.all([api(`/api/models/${id}`), loadPrinters(), loadPrefs(), loadSlicer(), loadPricing()]);
  setTitle(m.name);
  const cat = LIB.categories.find((c) => c.id === m.category);
  const rawStls = m.files.filter((f) => f.kind === "stl");
  const projects = m.files.filter((f) => f.kind === "project3mf");
  const sliced = m.files.filter((f) => f.kind === "sliced3mf" || f.kind === "gcode");
  const images = m.files.filter((f) => f.kind === "image");
  const parametric = m.files.filter((f) => f.kind === "scad" || f.kind === "fcstd");
  const orients = m.orientation || {};
  const links = m.stl_links || {};
  const wantedId = showStlNext || SHOW_FILE || null;
  SHOW_FILE = null;
  showStlNext = null;
  const sections = m.sections || { order: [], files: {} };
  const sectionOf = (f) => sections.files?.[f.id]?.section || "";
  const { grouped: stlGrouped, groups: stlGroups, sorted: stls } = sectionedGroups(rawStls, sections, m.path);
  // Customizable sources sorted into the same sections (one flat list with none).
  const paramGroups = parametric.length > 1 ? sectionedGroups(parametric, sections, "") : null;
  const initialStl = (wantedId && stls.find((f) => f.id === wantedId)) || stls[0] || null;

  const partButtonHtml = (f, selectedId) => {
    const dir = stlSubdir(f, m.path);
    const hasProj = (links[f.id]?.projects?.length || 0) > 0;
    const hasOrient = !!orients[f.id];
    const tip = `${dir ? `${dir}/` : ""}${f.name} · ${fmtSize(f.size)}${hasProj ? " · Has project 3MF" : ""}${hasOrient ? " · Saved orientation" : ""}`;
    return `<div class="part-item">
      <label class="part-check" title="Tick to slice this part (tick several to print them together). Ctrl+click a card ticks it too.">
        <input type="checkbox" data-tick="${f.id}" aria-label="Slice ${esc(stlStem(f.name))}">
      </label>
      <button type="button" class="part-btn" data-part="${f.id}" data-dir="${esc(dir)}" aria-pressed="${f.id === selectedId}" title="${esc(tip)}">
      <span class="part-name">${esc(stlStem(f.name))}</span>
      <span class="part-meta">
        <span class="part-orient" title="Saved print orientation"${hasOrient ? "" : " hidden"}></span>
        ${hasProj ? `<span class="part-tag" title="Has editable project 3MF">3MF</span>` : ""}
        <span class="part-tag" data-settings-tag="${f.id}" title="Has its own print settings"${hasSettings(settingsOf(m.print_settings, f.id)) ? "" : " hidden"}>Settings</span>
        <span class="part-size">${fmtSize(f.size)}</span>
      </span>
    </button></div>`;
  };

  const partsHtml = stls.length > 1 ? `
    <div class="parts-head">
      <div class="parts-title">
        <h2>Parts <span class="n" id="parts-count">${stls.length}</span></h2>
      </div>
      ${stls.length >= 6 ? `
        <div class="parts-filter">
          <input type="search" id="parts-filter" placeholder="Filter parts…" aria-label="Filter STL parts" autocomplete="off">
        </div>` : ""}
      <button type="button" class="small ghost" data-all-parts title="Every STL of this model in one 3D view, a colour each${m.assembly ? ", or put together" : ""}">All parts in 3D</button>
      <button type="button" class="small ghost" data-add-stl title="Upload another STL from your computer into this model">+ Add STL</button>
    </div>
    <div class="parts-wrap${stls.length >= 6 ? " many" : ""}" id="parts">
      ${stlGrouped
        ? stlGroups.map((g) => `
          <div class="part-group" data-group="${esc(g.key)}">
            ${partGroupHeadHtml(g)}
            <div class="parts-grid">${g.items.map((f) => partButtonHtml(f, initialStl?.id)).join("")}</div>
          </div>`).join("")
        : `<div class="parts-grid">${stls.map((f) => partButtonHtml(f, initialStl?.id)).join("")}</div>`}
      <p class="empty parts-empty" id="parts-empty" hidden>No parts match.</p>
    </div>` : "";

  // Picture for print files without their own thumbnail.
  const plateFallback = m.cover ? coverHtml(m).replace(/^<span class="ph">.*$/s, "") : "";

  // Group print files by printer, known printers first.
  const groups = new Map();
  for (const p of LIB.printers) groups.set(p.id, []);
  groups.set("", []);
  for (const f of sliced) (groups.get(f.printer) || groups.get("")).push(f);
  const printPanels = [...groups.entries()].filter(([, fs]) => fs.length).map(([pid, fs]) => {
    const p = printer(pid);
    return `<section class="panel"><h2>${p ? `<span class="badge printer" style="--c:${p.color}">${esc(p.name)}</span>` : "Other printers"}
      <span class="n">${plural(fs.length, "file")}</span></h2>${filePicker(`print:${m.id}:${pid}`, fs, (f) => slicedFileHtml(f, plateFallback, [...projects, ...rawStls]), "newest")}</section>`;
  }).join("");

  const cats = (LIB.categories || []);
  view.innerHTML = `
    <div class="model-head-bar">
      <div class="crumbs"><a href="#/">All categories</a> / <a href="#/c/${encodeURIComponent(m.category)}">${esc(m.category)}</a></div>
      <div class="model-category-picker">
        <label for="cat-select" class="muted">Category:</label>
        <select id="cat-select" aria-label="Change category">
          ${cats.map((c) => `<option value="${esc(c.name)}"${c.name === m.category ? " selected" : ""}>${esc(c.name)}</option>`).join("")}
        </select>
        <button type="button" class="small ghost" id="btn-add-cat" title="Create a new category and move this model to it">+ New Category</button>
      </div>
    </div>
    <div class="model-title-row">
      <h1>${esc(m.name)}</h1>
      ${!m.path.startsWith("#") ? `<button type="button" class="ghost icon-btn rename-btn" id="btn-rename-model" title="Rename model" aria-label="Rename model">
        <svg viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M12 20h9M16.5 3.5a2.121 2.121 0 0 1 3 3L7 19l-4 1 1-4L16.5 3.5z"/></svg>
      </button>` : ""}
      <button type="button" class="small ghost danger-text" id="btn-delete-model" title="Delete this model and all its files (print history stays)">Delete model</button>
    </div>
    <p class="sub">${esc(m.path.replace(/#.*/, ""))}${m.source ? ` · from <a href="${esc(m.source.url)}" target="_blank" rel="noopener">${esc(m.source.site)}</a>${m.source.author ? ` by ${esc(m.source.author)}` : ""}${m.source.license ? ` · ${esc(m.source.license)}` : ""}` : ""}</p>
    <div class="tags-edit" id="tags"></div>
    ${m.source?.summary || m.source?.description ? `<details class="source-summary"><summary>Description from ${esc(m.source.site)}</summary><p>${esc(m.source.description || m.source.summary).replaceAll("\n", "<br>")}</p></details>` : ""}
    ${m.extras?.length ? `<nav class="panel file-actions" aria-label="Project resources">
      ${m.extras.includes("simulator") ? `<a class="button" href="/api/models/${m.id}/extras/simulator" target="_blank" rel="noopener noreferrer">Run simulator ↗</a>` : ""}
      ${m.extras.includes("kit") ? `<a class="button ghost" href="/api/models/${m.id}/extras/kit" download>Download full kit (ZIP)</a>` : ""}
      ${m.extras.includes("trials") ? `<a class="button ghost" href="/api/models/${m.id}/extras/trials" download>Trial results (CSV)</a>` : ""}
    </nav>` : ""}
    <section class="panel builds" id="builds" hidden></section>
    <section class="panel guide" id="guide"></section>
    <div class="model-layout">
      <div class="viewer-wrap">
        <div class="viewer" id="viewer"></div>
        ${stls.length ? `<section class="panel stl-panel" id="stl-panel">
          ${partsHtml}
          <div class="stl-actions${stls.length > 1 ? " with-parts" : ""}" id="stl-actions"></div>
        </section>` : ""}
        ${!stls.length && projects.length ? `<section class="panel src-panel"><h2>Editable source <span class="n">${plural(projects.length, "project 3MF")}</span></h2>
          <div class="panel-tools">${slicerPicker()}</div>${filePicker(`src:${m.id}:all`, projects, projectFileHtml)}</section>` : ""}
      </div>
      <div>
        ${parametric.length ? `<section class="panel params-panel" id="params-panel"><h2>Customizable <span class="n">${parametric.length > 1 ? plural(parametric.length, "design") : parametric[0].kind === "scad" ? "OpenSCAD" : "FreeCAD"}</span>
          ${paramGroups ? `<button type="button" class="small ghost params-move" data-section-ticked disabled title="Tick designs below, then sort them into a section">Move ticked to section</button>` : ""}</h2>
          ${paramGroups ? `<p class="muted params-hint">Each design makes its own STL: Customize, then Make STL. ${stls.length ? `${plural(stls.length, "STL")} made so far.` : "No STLs made yet."}</p>` : ""}
          ${paramGroups?.grouped
            ? paramGroups.groups.map((g) => `<div class="part-group params-group">${partGroupHeadHtml(g)}<div class="params-list">${g.items.map((f) => parametricFileHtml(f, sectionOf(f))).join("")}</div></div>`).join("")
            : parametric.map((f) => parametricFileHtml(f, paramGroups ? sectionOf(f) : null)).join("")}</section>` : ""}
        ${stls.length ? `<section class="panel" id="sources"></section>` : ""}
        ${printPanels || `<section class="panel"><h2>Print files</h2><p class="empty">Nothing sliced yet. ${slicerPrinters().length
          ? "Use a Slice button to slice it here, or save"
          : "Slice the model and save"} the <code>.gcode.3mf</code> (P1S) or <code>.gcode</code> (U1) into this model's folder.</p></section>`}
        <section class="panel" id="history" hidden></section>
        ${images.length ? `<section class="panel"><h2>Pictures</h2><div class="gallery">${images.map((f) =>
          `<a href="${fileUrl(f.id)}" target="_blank" rel="noopener"><img loading="lazy" alt="${esc(f.name)}" src="${thumbUrl(f.id, f)}"></a>`).join("")}</div></section>` : ""}
      </div>
    </div>`;

  tagEditor(m, document.getElementById("tags"));
  guidePanel(document.getElementById("guide"), m, {
    buildsEl: document.getElementById("builds"),
    slicers: slicerPrinters(),
    hydrate: hydrateStlCovers,
    // "Slice this set": the set's first STL opens the Slice dialog with the rest (and the counts) on the plate.
    slice: (build, printerId) => {
      const parts = build.parts.filter((p) => p.id && p.kind === "stl");
      const main = m.files.find((x) => x.id === parts[0]?.id);
      if (!main) return;
      openSliceDialog(main, printerId, async () => { await refreshLibrary(); route(); }, {
        siblings: m.files.filter((x) => x.kind === "stl" && x.id !== main.id),
        set: { name: build.name, parts: parts.map((p) => ({ id: p.id, qty: p.qty })) },
      });
    },
  });
  // Each part's print settings: what it should be printed with (partsettings.js).
  async function paintSettings() {
    view.querySelectorAll("[data-settings-tag]").forEach((el) =>
      (el.hidden = !hasSettings(settingsOf(m.print_settings, el.dataset.settingsTag))));
    for (const el of view.querySelectorAll("[data-settings-for]")) {
      const id = el.dataset.settingsFor, s = settingsOf(m.print_settings, id), has = hasSettings(s);
      const text = has ? await summaryHtml(s) : "";
      el.innerHTML = `<span class="ps-text"><span class="ps-title">Print settings</span> ${has
        ? `${text}${s.source === "model" ? ' <small class="muted">for every part</small>' : ""}${s.note ? `<small class="ps-note">${esc(s.note)}</small>` : ""}`
        : `<small class="muted">None. Whatever preset you slice with.</small>`}</span>
        <button type="button" class="small ghost" data-edit-settings="${id}" title="Walls, infill, brim and more for this part. Used every time it's sliced">${has ? "Edit" : "Add settings"}</button>
        ${has && slicerPrinters().length ? `<button type="button" class="small ghost" data-open="${id}" data-ready title="Open it in your slicer with these settings already on the part">Open in <span class="slicer-name">${esc(slicerName())}</span> with settings</button>
        <a class="button small ghost" href="/api/files/${id}/ready" title="A 3MF with these settings on the part, lying as saved under Print orientation (else as the file lies)">Download .3mf with settings</a>` : ""}`;
    }
  }
  paintSettings();
  view.querySelector(".model-layout").addEventListener("fpick", paintSettings);
  view.querySelector(".model-layout").addEventListener("click", (e) => {
    const b = e.target.closest("[data-edit-settings]");
    const f = b && m.files.find((x) => x.id === b.dataset.editSettings);
    if (f) openPartSettings({ file: f, model: m, all: m.print_settings, several: rawStls.length + projects.length > 1,
      onSaved: (fresh) => { m.print_settings = fresh; paintSettings(); } });
  });
  hydrateStlCovers(view);
  historyCtx([m]).then((ctx) => historyPanel(document.getElementById("history"), m.id, ctx));
  // A picture opens large over the page; Ctrl/middle click still opens the original in a tab.
  view.querySelector(".gallery")?.addEventListener("click", (e) => {
    const link = e.target.closest("a");
    if (!link || e.ctrlKey || e.metaKey || e.shiftKey) return;
    e.preventDefault();
    openPictures(images.map((f) => ({ name: f.name, src: thumbUrl(f.id, { v: f.v, w: 1280 }) })),
      [...link.parentElement.children].indexOf(link));
  });
  // Selecting another tile replaces the file card, so handle its actions on the layout.
  view.querySelector(".model-layout").addEventListener("click", async (e) => {
    const print = e.target.closest("[data-print]");
    if (print) {
      openPrintDialog(print.dataset.print, print.dataset.printer);
      return;
    }
    const edit = e.target.closest("[data-reslice]");
    if (edit) {
      const output = sliced.find((x) => x.id === edit.dataset.reslice);
      if (!output) return;
      // A set of per-plate files isn't replaced one by one.
      const replaces = /_plate_\d+\.gcode$/i.test(output.name) ? null : output;
      const again = (source, more = {}) => openSliceDialog(source, output.printer, async (job) => {
        await refreshLibrary();
        const updated = await api(`/api/models/${m.id}`);
        const result = updated.files.find((f) => f.path === job.outputs?.[0]);
        if (result) PICKED.set(`print:${m.id}:${output.printer}`, result.id);
        route();
      }, { reslice: true, siblings: rawStls, alone: true, replaces, ...more });
      if (output.kind === "sliced3mf") return again(output);
      const made = await api(`/api/slicer/made-with?file_id=${output.id}`).catch(() => null);
      // Its parts by name: all of them STLs here = that's the plate to rebuild.
      const names = Object.keys(made?.parts || {}).map(pieceKey);
      const hits = names.map((n) => rawStls.find((f) => pieceKey(f.name) === n));
      const plate = names.length && hits.every(Boolean) ? hits : [];
      const start = (source) => again(source, { made, with: plate.length > 1 && source === plate[0] ? plate.slice(1).map((f) => f.id) : null });
      // Plain G-code has no editable geometry. Let the user confirm a source
      // even on a name match, since the original plate may contain other STLs.
      const choices = [...projects, ...rawStls];
      const dlg = document.createElement("dialog");
      dlg.className = "prompt-dialog";
      const stem = sourceName(output.name).replace(/ - edit \d+$/, "").toLowerCase();
      if (choices.length === 1) return start(choices[0]);
      const same = choices.find((f) => f.name.replace(/\.(stl|3mf)$/i, "").toLowerCase() === stem);
      const pre = plate[0] || same;
      dlg.innerHTML = `<h2>Choose a source</h2><p>${made?.found ? "The old settings get filled in, but this" : "This"} print file doesn't hold the 3D model${
        plate.length ? `. It was made from ${esc(plate.map((f) => stlStem(f.name)).join(", "))}` : names.length ? `. Its parts: ${esc(Object.keys(made.parts).join(", "))}` : ""}. Pick the file to slice again.</p>
        <select aria-label="Source file">${choices.map((f) =>
          `<option value="${f.id}"${f === pre ? " selected" : ""}>${esc(f.name)}${f === plate[0] && plate.length > 1 ? ` + ${plate.length - 1} more` : ""}</option>`).join("")}</select>
        <div class="dialog-actions"><button class="ghost" data-cancel>Cancel</button><button data-edit>Edit settings</button></div>`;
      document.body.appendChild(dlg);
      dlg.onclose = () => dlg.remove();
      dlg.querySelector("[data-cancel]").onclick = () => dlg.close();
      dlg.querySelector("[data-edit]").onclick = () => {
        const source = choices.find((x) => x.id === dlg.querySelector("select").value);
        dlg.close();
        if (source) start(source);
      };
      dlg.showModal();
      return;
    }
    const layers = e.target.closest("[data-layers]");
    if (layers) {
      const f = m.files.find((item) => item.id === layers.dataset.layers);
      const plate = f.plates.find((p) => String(p.index) === layers.dataset.index);
      const colours = Object.fromEntries(plate.filaments.map((fl) => [fl.slot - 1, fl.color || "#e9a23b"]));
      showLayers(f.name + " · Plate " + plate.index, colours, {
        url: `/api/files/${f.id}/toolpath?plate=${plate.index}&detail=true`,
      });
      return;
    }
    const c = e.target.closest("[data-customize]");
    if (c) {
      const pf = m.files.find((x) => x.id === c.dataset.customize);
      const scope = c.dataset.scopeFor ? CUSTOMIZE_SCOPES.get(c.dataset.scopeFor)?.scope || null : null;
      if (pf) openCustomizeDialog(pf, async (job) => {
        SHOW_FILE = job.output_ids?.[0] || null;
        await refreshLibrary();
        await route();
        // "Colours & slice": straight on to the slice dialog for the new 3MF.
        if (job.next) {
          const i = job.outputs.indexOf(job.next.file);
          const id = job.output_ids?.[i];
          const fresh = await api(`/api/models/${m.id}`).catch(() => null);
          const f = fresh?.files.find((x) => x.id === id);
          if (f) openSliceDialog(f, job.next.printer, async () => { await refreshLibrary(); route(); });
        }
      }, scope);
      return;
    }
    const b = e.target.closest("[data-slice]");
    if (!b) return;
    const f = m.files.find((x) => x.id === b.dataset.slice);
    // A project 3MF holds several parts: with parts ticked, only those go on the plate.
    const tickedIds = [...view.querySelectorAll("[data-tick]:checked")].map((x) => x.dataset.tick);
    const only = f?.kind === "project3mf" ? rawStls.filter((x) => tickedIds.includes(x.id)) : [];
    if (f) openSliceDialog(f, b.dataset.printer, async () => { await refreshLibrary(); route(); },
      { only, siblings: m.files.filter((x) => x.kind === "stl" && x.id !== f.id),
        with: b.dataset.with ? b.dataset.with.split(",") : null,
        alone: !!b.dataset.alone });
  });

  const catSelect = document.getElementById("cat-select");
  if (catSelect) {
    catSelect.onchange = async () => {
      const newCat = catSelect.value;
      if (!newCat || newCat === m.category) return;
      try {
        const r = await api(`/api/models/${m.id}/category`, {
          method: "PUT", headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ category: newCat }),
        });
        await refreshLibrary();
        location.hash = `#/m/${r.id}`;
      } catch (err) {
        alert(err.message);
        catSelect.value = m.category;
      }
    };
  }

  const addCatBtn = document.getElementById("btn-add-cat");
  if (addCatBtn) {
    addCatBtn.onclick = async () => {
      const newCat = await promptDialog({
        title: "New Category", label: "Category name", value: "", placeholder: "e.g. Workshop", actionLabel: "Create & Move",
      });
      if (!newCat) return;
      try {
        const r = await api(`/api/models/${m.id}/category`, {
          method: "PUT", headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ category: newCat }),
        });
        await refreshLibrary();
        location.hash = `#/m/${r.id}`;
      } catch (err) {
        alert(err.message);
      }
    };
  }

  document.getElementById("btn-delete-model").onclick = async () => {
    const ok = await confirmDialog({ title: "Delete model?",
      text: `<strong>${esc(m.name)}</strong> and its ${plural(m.files.length, "file")} will be deleted from the library on the NAS. Print history keeps its entries.` });
    if (!ok) return;
    try {
      await api(`/api/models/${m.id}`, { method: "DELETE" });
      await refreshLibrary();
      location.hash = `#/c/${encodeURIComponent(m.category)}`;
    } catch (err) {
      alert(err.message);
    }
  };
  const renameModelBtn = document.getElementById("btn-rename-model");
  if (renameModelBtn) {
    renameModelBtn.onclick = async () => {
      const newName = await promptDialog({
        title: "Rename Model", label: "Model name", value: m.name, actionLabel: "Rename",
      });
      if (!newName || newName === m.name) return;
      try {
        const r = await api(`/api/models/${m.id}/rename`, {
          method: "PUT", headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ name: newName }),
        });
        await refreshLibrary();
        location.hash = `#/m/${r.id}`;
      } catch (err) {
        alert(err.message);
      }
    };
  }

  // One handler per model page: visiting several models used to stack them
  // (each one acting with its own model).
  if (modelPageClick) view.removeEventListener("click", modelPageClick);
  const putSections = async (body) => {
    try {
      await api(`/api/models/${m.id}/sections`, {
        method: "PUT", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
      });
      route();
    } catch (err) {
      alert(err.message);
    }
  };
  const paramsPanel = document.getElementById("params-panel");
  if (paramsPanel) {
    paramsPanel.addEventListener("change", (e) => {
      if (!e.target.closest("[data-src-tick]")) return;
      const n = paramsPanel.querySelectorAll("[data-src-tick]:checked").length;
      const b = paramsPanel.querySelector("[data-section-ticked]");
      if (b) {
        b.disabled = !n;
        b.textContent = n ? `Move ${n} ticked to section` : "Move ticked to section";
      }
    });
    paramsPanel.addEventListener("click", (e) => {
      const head = e.target.closest(".part-group-head");
      if (!head) return;
      const open = head.getAttribute("aria-expanded") !== "false";
      head.setAttribute("aria-expanded", String(!open));
      head.querySelector(".chev").textContent = open ? "▸" : "▾";
      const list = head.closest(".part-group").querySelector(".params-list");
      if (list) list.hidden = open;
    });
  }
  modelPageClick = async (e) => {
    const secBtn = e.target.closest("[data-section-files], [data-section-ticked]");
    if (secBtn) {
      let ids, names, current = "";
      if (secBtn.dataset.sectionTicked !== undefined) {
        ids = [...view.querySelectorAll("[data-src-tick]:checked")].map((b) => b.dataset.srcTick);
        names = ids.map((id) => m.files.find((x) => x.id === id)?.name || id);
        const cur = new Set(ids.map((id) => sections.files?.[id]?.section || ""));
        if (cur.size === 1) current = [...cur][0];
      } else {
        ids = secBtn.dataset.sectionFiles.split(",").filter(Boolean);
        names = secBtn.dataset.fileName.split("\n");
        current = secBtn.dataset.current || "";
      }
      if (!ids.length) return;
      const pick = await sectionDialog({ names, order: sections.order || [], current });
      if (pick === null) return;
      await putSections({ action: "move", file_ids: ids, section: pick });
      return;
    }
    const secRename = e.target.closest("[data-section-rename]");
    if (secRename) {
      const old = secRename.dataset.sectionRename;
      const name = await promptDialog({ title: "Rename section", label: "Section name", value: old, actionLabel: "Rename" });
      if (name && name !== old) await putSections({ action: "rename", section: old, new_name: name });
      return;
    }
    const secRemove = e.target.closest("[data-section-remove]");
    if (secRemove) {
      const name = secRemove.dataset.sectionRemove;
      const ok = await confirmDialog({ title: "Remove section?",
        text: `The section <strong>${esc(name)}</strong> goes away and its parts move back to ${UNSORTED}. No file is deleted.`,
        actionLabel: "Remove section" });
      if (ok) await putSections({ action: "remove", section: name });
      return;
    }
    const del = e.target.closest("[data-delete-file]");
    if (del) {
      // One id, or several (comma-separated) when parts are ticked.
      const ids = del.dataset.deleteFile.split(",").filter(Boolean);
      const names = del.dataset.fileName.split("\n");
      const many = ids.length > 1;
      const ok = await confirmDialog({ title: many ? `Delete ${ids.length} files?` : "Delete file?",
        text: many
          ? `These ${ids.length} files will be deleted from the library on the NAS. Print history keeps its entries.<br><br>${names.map((n) => `<strong>${esc(n)}</strong>`).join("<br>")}`
          : `<strong>${esc(names[0])}</strong> will be deleted from the library on the NAS. Print history keeps its entries.`,
        actionLabel: many ? `Delete ${ids.length} files` : "Delete" });
      if (!ok) return;
      const failed = [];
      for (const [i, id] of ids.entries()) {
        try {
          await api(`/api/files/${id}`, { method: "DELETE" });
        } catch (err) {
          failed.push(`${names[i] || id}: ${err.message}`);
        }
      }
      // Re-rendering the page also clears the ticks.
      await refreshLibrary();
      route();
      if (failed.length) alert(`Couldn't delete:\n${failed.join("\n")}`);
      return;
    }
    const add = e.target.closest("[data-add-stl]");
    if (add) {
      addStl(m.id, add);
      return;
    }
    const rep = e.target.closest("[data-replace-file]");
    if (rep) {
      replaceStl(rep.dataset.replaceFile, rep.dataset.fileName, rep);
      return;
    }
    const btn = e.target.closest("[data-rename-file]");
    if (!btn) return;
    const fileId = btn.dataset.renameFile;
    const oldName = btn.dataset.fileName;
    const newName = await promptDialog({
      title: "Rename File", label: "File name", value: oldName, actionLabel: "Rename",
    });
    if (!newName || newName === oldName) return;
    try {
      await api(`/api/files/${fileId}/rename`, {
        method: "PUT", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ name: newName }),
      });
      await refreshLibrary();
      route();
    } catch (err) {
      alert(err.message);
    }
  };
  view.addEventListener("click", modelPageClick);

  const holder = document.getElementById("viewer");
  if (!stls.length) {
    const pic = m.cover && m.cover.type !== "stl"
      ? `<img class="preview-img" alt="" src="${thumbUrl(m.cover.file, { ...m.cover, w: 1280 })}">`
      : `<div class="loading">${parametric.length ? "Press Customize to make an STL" : "No STL in this model"}</div>`;
    holder.innerHTML = pic;
    return;
  }

  holder.innerHTML = `<div class="loading" id="viewer-loading">Loading 3D view...</div>
    <div class="overlay"><span class="dims" id="dims"></span><span class="parts-legend" id="parts-legend" hidden></span>
      <span class="tools"><button class="small ghost" id="spin" title="Start or stop spinning">${icon("rotate-3d")}Spin</button>
      <button class="small ghost" id="reset" title="Reset the camera">Reset</button>
      ${stls.length > 1 ? `<button class="small ghost" id="all-parts" title="Every STL of this model in one 3D view, a colour each${m.assembly ? ", or put together" : ""}">All parts</button>` : ""}</span></div>
    <div class="orient-bar" id="orient-bar"></div>`;
  // Print orientation: how the STL goes on the bed when sliced. Saved per STL
  // (the file isn't changed); without one the slicer auto-orients.
  let current = null; // the STL shown
  let laying = false;
  const viewer = createViewer(holder, {
    onFace: (n) => {
      if (!current) return;
      laying = false;
      viewer.setPicking(false);
      saveOrientation(mulM(downM(n), orients[current.id] || IDENTITY3));
    },
    color: cat?.color || "#e9a23b",
    onInfo: (i) => {
      document.getElementById("dims").textContent =
        `${i.x.toFixed(1)} × ${i.y.toFixed(1)} × ${i.z.toFixed(1)} mm · ${Math.round(i.triangles).toLocaleString()} triangles`;
    },
  });
  cleanup = () => viewer.dispose();
  document.getElementById("spin").onclick = () => viewer.toggleSpin();
  document.getElementById("reset").onclick = () => viewer.resetView();
  // Big 3D view: every STL (or the highlighted one) with show/hide, wireframe,
  // sizes, and assembly.json's layout when the model folder has one.
  const open3d = (focus = null) => showAllParts({
    title: focus ? stls.find((x) => x.id === focus)?.name : m.name,
    parts: (focus ? stls.filter((x) => x.id === focus) : stls).map((x) => ({ id: x.id, name: x.name, url: viewUrl(x) })),
    assembly: focus ? null : m.assembly || null,
    focus,
  });
  const allBtn = document.getElementById("all-parts");
  if (allBtn) allBtn.onclick = () => open3d();
  const allBtn2 = document.querySelector("[data-all-parts]");
  if (allBtn2) allBtn2.onclick = () => open3d();
  const orientBar = document.getElementById("orient-bar");
  function renderOrientBar(note = "") {
    if (!current) { orientBar.innerHTML = ""; return; }
    const o = orients[current.id];
    const saved = !isIdentity(o), kept = !!o && isIdentity(o);  // kept: as the file lies, auto-orient off
    orientBar.innerHTML = `<span class="orient-label">Print orientation</span>
      <button class="small${laying ? "" : " ghost"}" data-orient="lay" aria-pressed="${laying}" title="Click a face of the model to put it down on the bed">Lay face flat</button>
      <button class="small ghost" data-orient="x" title="Tip it over a quarter turn (front to back)">Tip ↕</button>
      <button class="small ghost" data-orient="y" title="Tip it over a quarter turn (side to side)">Tip ↔</button>
      <button class="small ghost" data-orient="auto" title="Pick the side with the least overhang, the way auto-orient does when slicing">Auto</button>
      <button class="small${kept ? "" : " ghost"}" data-orient="clear" aria-pressed="${kept}" title="Print it the way the file lies (auto-orient leaves it alone)">As file</button>
      <small class="orient-note">${esc(note || (laying ? "Click the face that should go on the bed" : saved ? "Saved: slicing prints it this way"
        : kept ? "Saved: slicing prints it the way the file lies" : "Not set: slicing auto-orients it (least overhang)"))}</small>`;
  }
  const partsEl = document.getElementById("parts");
  async function saveOrientation(matrix, note = "") {
    const f = current;
    // The identity is saved too: "as the file lies", which auto-orient leaves alone.
    const m9 = matrix ? (isIdentity(matrix) ? IDENTITY3.slice() : matrix) : null;
    viewer.setOrientation(isIdentity(m9) ? null : m9);
    if (m9) orients[f.id] = m9; else delete orients[f.id];
    const orientDot = partsEl?.querySelector(`[data-part="${f.id}"] .part-orient`);
    if (orientDot) orientDot.hidden = !m9;
    renderOrientBar("Saving...");
    try {
      await api(`/api/files/${f.id}/orientation`, {
        method: "PUT", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ matrix: m9 }),
      });
      if (current === f) renderOrientBar(note);
    } catch (err) {
      if (current === f) renderOrientBar(`Not saved: ${err.message}`);
    }
  }
  orientBar.onclick = async (e) => {
    const b = e.target.closest("[data-orient]");
    if (!b || !current) return;
    const act = b.dataset.orient;
    const now = orients[current.id] || IDENTITY3;
    if (act === "lay") { laying = !laying; viewer.setPicking(laying); renderOrientBar(); return; }
    laying = false;
    viewer.setPicking(false);
    if (act === "x") return saveOrientation(mulM(turnM("x", 90), now));
    if (act === "y") return saveOrientation(mulM(turnM("y", 90), now));
    if (act === "clear") return saveOrientation(IDENTITY3.slice(), "Saved: slicing prints it the way the file lies");
    if (act === "auto") {
      const f = current;
      renderOrientBar("Finding the side with the least overhang...");
      try {
        // auto-orient works on the STL as the file is
        const r = await api(`/api/slicer/orient?file_id=${f.id}`);
        if (current === f) saveOrientation(r.matrix, isIdentity(r.matrix) ? "Auto: the file's own way up is best" : "Auto: saved");
      } catch (err) {
        if (current === f) renderOrientBar(`Auto-orient failed: ${err.message}`);
      }
    }
  };

  const actions = document.getElementById("stl-actions");
  const sources = document.getElementById("sources");
  const linked = new Set(Object.values(links).flatMap((l) => l.projects));
  const unlinked = projects.filter((f) => !linked.has(f.id));
  function showSources(f) {
    const mine = (links[f.id]?.projects || []).map((pid) => projects.find((p) => p.id === pid)).filter(Boolean);
    sources.innerHTML = `<h2>Editable source <span class="n">${stls.length > 1 ? `for ${esc(f.name)}${mine.length ? " · " : ""}` : ""}${mine.length ? plural(mine.length, "project 3MF") : ""}</span></h2>
      <div class="panel-tools">${slicerPicker()}</div>
      ${mine.length ? filePicker(`src:${m.id}:${f.id}`, mine, projectFileHtml)
        : `<p class="empty">No project 3MF for this STL yet. Press <strong>Create New Source</strong> to open it in your slicer,
           then save the project next to the STL.</p>`}
      ${unlinked.length ? `<h3 class="sub-head">Other project files in this model</h3>${filePicker(`src:${m.id}:other`, unlinked, projectFileHtml)}` : ""}`;
    hydrateToolpathThumbs(sources);
    paintSettings();
  }
  // Ticked parts slice together (and show together in the preview, a colour
  // each). The highlighted tile is the one the buttons below act on.
  let onPlate = new Set();
  const partName = (x) => stlStem(x.name).split(" - ").pop();
  const PRINTER_KEY = "pp.model.printer";
  const pickedPrinter = () => {
    const list = slicerPrinters();
    let id = "";
    try { id = localStorage.getItem(PRINTER_KEY) || ""; } catch { /* private mode */ }
    return (list.find((p) => p.id === id) || list[0])?.id || "";
  };
  // The ticked parts, the highlighted one first.
  const ticked = () => (current && onPlate.has(current.id) ? [current] : []).concat(stls.filter((x) => onPlate.has(x.id) && x.id !== current?.id));
  // What Slice prints: the ticked parts, or the highlighted part when none is ticked.
  // A two-colour part's partners (Price tag + Price text): shown with it and
  // sliced with it when nothing is ticked.
  const partnersOf = (f) => (f && CUSTOMIZE_SCOPES.get(f.id)?.partners) || [];
  const toSlice = () => (onPlate.size ? ticked() : current ? [current] : []);
  const sliceSet = () => (onPlate.size ? ticked() : current ? [current, ...partnersOf(current)] : []);
  function sliceRowHtml(f) {
    const printers = slicerPrinters();
    if (!printers.length) return "";
    const sel = sliceSet();
    const main = sel[0] || f;
    const others = sel.slice(1);
    // One part with a project 3MF slices that 3MF (the author's settings);
    // the one picked under "Editable source", else the same-named one.
    let target = main;
    if (!others.length && links[main.id]?.projects?.length) {
      const mine = links[main.id].projects.map((pid) => projects.find((p) => p.id === pid)).filter(Boolean);
      const stem = stlStem(main.name).toLowerCase();
      target = mine.find((p) => p.id === PICKED.get(`src:${m.id}:${main.id}`))
        || mine.find((p) => p.name.replace(/\.3mf$/i, "").toLowerCase() === stem) || mine[0] || main;
    }
    const label = others.length ? (sel.length <= 3 ? `Slice ${sel.map(partName).join(" + ")}` : `Slice ${sel.length} ticked parts`) : `Slice ${partName(main)}`;
    const tip = others.length ? `Put ${sel.map(partName).join(" + ")} on the plate together and pick a colour for each`
      : `Slice ${target.name}`;
    const pid = pickedPrinter();
    return `<span class="slice-group">
        <button class="small" data-slice="${target.id}" data-with="${others.map((x) => x.id).join(",")}" data-alone="${others.length ? "" : "1"}" data-printer="${pid}" title="${esc(tip)}">${esc(label)}</button>
        ${printers.length > 1 ? `<select class="slice-printer" data-slice-printer aria-label="Printer to slice for">${printers.map((p) =>
          `<option value="${esc(p.id)}"${p.id === pid ? " selected" : ""}>for ${esc(p.name)}</option>`).join("")}</select>` : `<span class="muted">for ${esc(printers[0].name)}</span>`}
      </span>`;
  }
  function paintTicks() {
    partsEl?.querySelectorAll("[data-part]").forEach((btn) => {
      const on = onPlate.has(btn.dataset.part);
      btn.classList.toggle("on-plate", on);
      btn.setAttribute("aria-pressed", String(btn.dataset.part === current?.id));
      const box = btn.parentElement.querySelector("[data-tick]");
      if (box) box.checked = on;
    });
  }
  // What the action card acts on: the ticked parts, said in words.
  function selectedInfoHtml(f) {
    return `<span class="stl-selected-label">${stls.length > 1 ? "Selected" : "STL"}</span>
      <strong class="stl-selected-name" title="${esc(f.name)}">${esc(f.name)}</strong>
      <span class="stl-selected-size">${fmtSize(f.size)}</span>`;
  }
  function paintSelected() {
    const el = actions.querySelector("[data-selected-info]");
    if (el && current) el.innerHTML = selectedInfoHtml(current);
  }
  // Picking another source 3MF changes what the Slice button above slices.
  sources.addEventListener("fpick", () => paintSliceRow());
  function paintSliceRow() {
    const row = actions.querySelector("[data-slice-row]");
    if (row && current) row.innerHTML = sliceRowHtml(current);
    const del = actions.querySelector("[data-delete-row]");
    if (del && current) del.innerHTML = deleteBtnHtml();
    const secRow = actions.querySelector("[data-section-row]");
    if (secRow && current) secRow.innerHTML = sectionBtnHtml();
  }
  // A part made by Customize gets its own Customize: that part's settings
  // only, starting from what it was made with, and only it is made again.
  const scadInfo = new Map(); // source id -> its parameters (renders change after Customize)
  function customizeBtnHtml(f) {
    const hit = CUSTOMIZE_SCOPES.get(f.id);
    if (hit?.scope?.parts.length) {
      return `<button class="small" data-customize="${hit.source.id}" data-scope-for="${f.id}" title="Change ${esc(hit.scope.label)}'s settings and make just it again (${esc(hit.scope.variant)}); the other parts stay">Customize ${esc(hit.scope.label)}</button>`;
    }
    const pf = (hit?.source) || parametric[0];
    return `<button class="small" data-customize="${pf.id}" title="Change the parameters (text, sizes...) and make new STLs on the NAS">Customize ${esc(pf.kind === "scad" ? "(OpenSCAD)" : "text, size...")}</button>`;
  }
  async function findCustomizeScope(f) {
    const stem = (x) => x.name.replace(/\.[^.]+$/, "").toLowerCase();
    const source = parametric.find((p) => f.name.toLowerCase().startsWith(`${stem(p)} - `));
    if (!source) return;
    try {
      if (!scadInfo.has(source.id)) scadInfo.set(source.id, parametricInfo(source.id, true));
      const info = await scadInfo.get(source.id);
      const scope = customizeScope(source, info, f.name);
      const partners = colourPartners(source, info, scope, stls);
      CUSTOMIZE_SCOPES.set(f.id, { source, scope, made: madeWithSettings(info, scope), partners });
    } catch { return; }
    if (current !== f) return;
    if (partnersOf(f).length) { preview(); paintSliceRow(); }
    const slot = actions.querySelector("[data-customize-slot]");
    if (slot) slot.innerHTML = customizeBtnHtml(f);
    paintMadeWith(f);
  }
  // "Made with": the settings this part was built with, by tab; the ones
  // changed from the file's defaults stand out.
  const MADE_OPEN = "pp.model.madeWith";
  function paintMadeWith(f) {
    const el = actions.querySelector("[data-made-with]");
    const hit = CUSTOMIZE_SCOPES.get(f.id);
    if (!el) return;
    const rows = hit?.made;
    if (!rows?.length) {
      el.hidden = !hit?.scope;
      el.innerHTML = hit?.scope ? `<p class="muted">Settings for ${esc(hit.scope.label || f.name)} weren't recorded (made before Print Pantry kept them). Make it again with Customize to keep them.</p>` : "";
      return;
    }
    let open = true;
    try { open = localStorage.getItem(MADE_OPEN) !== "0"; } catch { /* private mode */ }
    const byGroup = new Map();
    for (const r of rows) (byGroup.get(r.group) || byGroup.set(r.group, []).get(r.group)).push(r);
    el.hidden = false;
    el.innerHTML = `<details${open ? " open" : ""}><summary>Made with <span class="muted">${esc(hit.scope.label || "")}${hit.scope.label ? " · " : ""}${esc(hit.scope.variant)}${rows[0].from ? " · from the saved set" : ""}</span></summary>
      <div class="made-with-edit"><button type="button" class="small ghost" data-customize="${hit.source.id}" data-scope-for="${f.id}" title="Open these settings, change them and make ${esc(hit.scope.label || "it")} again">Edit &amp; remake ${esc(hit.scope.label || "")}</button></div>
      <div class="made-with-groups">${[...byGroup].map(([g, rs]) => `<div class="made-with-group"><h4>${esc(g)}</h4><dl>${rs.map((r) =>
        `<dt>${esc(r.label)}</dt><dd${r.changed ? ' class="changed"' : ""} title="${r.changed ? "Changed from the file's default" : "The file's default"}">${esc(r.value)}</dd>`).join("")}</dl></div>`).join("")}</div></details>`;
    el.querySelector("details").addEventListener("toggle", (e) => {
      try { localStorage.setItem(MADE_OPEN, e.target.open ? "1" : "0"); } catch { /* private mode */ }
    });
  }
  // Delete follows the same rule as Slice: the ticked parts, or the
  // highlighted part when none is ticked. Named on the button.
  // Move to section follows the same rule as Slice and Delete.
  function sectionBtnHtml() {
    const sel = toSlice();
    if (!sel.length) return "";
    const own = sel.length === 1 ? sections.files?.[sel[0].id] : null;
    const label = sel.length > 1 ? `Move ${sel.length} ticked to section` : own?.section ? `Section: ${own.section}` : "Move to section";
    const tip = own?.inherited ? `In ${own.section} because the design it was made from is. Move it to put it somewhere else` : "Sort the ticked parts (or this part) into a section";
    return `<button type="button" class="small ghost" data-section-files="${sel.map((x) => x.id).join(",")}" data-file-name="${esc(sel.map((x) => stlStem(x.name)).join("\n"))}" data-current="${esc(own?.inherited ? "" : own?.section || "")}" title="${esc(tip)}">${esc(label)}</button>`;
  }
  function deleteBtnHtml() {
    const sel = toSlice();
    if (!sel.length) return "";
    const label = sel.length === 1 ? (stls.length > 1 ? `Delete ${partName(sel[0])}` : "Delete") : sel.length <= 3 ? `Delete ${sel.map(partName).join(" + ")}` : `Delete ${sel.length} ticked parts`;
    const tip = sel.length === 1 ? `Delete ${sel[0].name} (print history stays)` : `Delete ${sel.length} STLs: ${sel.map((x) => x.name).join(", ")} (print history stays)`;
    return `<button type="button" class="small ghost danger-text" data-delete-file="${sel.map((x) => x.id).join(",")}" data-file-name="${esc(sel.map((x) => x.name).join("\n"))}" title="${esc(tip)}">${esc(label)}</button>`;
  }
  actions.addEventListener("click", (e) => {
    const b = e.target.closest("[data-view3d]");
    if (b) open3d(b.dataset.view3d);
  });
  actions.addEventListener("change", (e) => {
    const sel = e.target.closest("[data-slice-printer]");
    if (!sel) return;
    try { localStorage.setItem(PRINTER_KEY, sel.value); } catch { /* private mode */ }
    actions.querySelectorAll("[data-slice]").forEach((b) => (b.dataset.printer = sel.value));
  });
  // The preview: the highlighted part (ticks only pick what Slice prints).
  let previewKey = "";
  async function preview() {
    const sel = [current, ...partnersOf(current)];
    const key = sel.map((x) => x.id).join(",");
    if (key === previewKey) return;
    previewKey = key;
    const loading = document.getElementById("viewer-loading");
    loading.style.display = "grid";
    loading.textContent = sel.length > 1 ? `Loading ${sel.length} parts...` : `Loading ${sel[0].name} (${fmtSize(sel[0].size)})...`;
    // One STL with a same-named project 3MF (Customize's "Together as one
    // object": sign letters + backplate): show the 3MF's parts, a colour each.
    if (sel.length === 1 && slicerPrinters().length) {
      const stem = sel[0].name.replace(/\.stl$/i, "").toLowerCase();
      const twin = (links[sel[0].id]?.projects || []).map((pid) => projects.find((p) => p.id === pid))
        .find((p) => p && p.name.replace(/\.3mf$/i, "").toLowerCase() === stem);
      if (twin) {
        try {
          const res = await fetch(`/api/slicer/objects/mesh?file_id=${encodeURIComponent(twin.id)}`);
          if (!res.ok) throw new Error(res.statusText);
          const buf = await res.arrayBuffer();
          if (previewKey !== key) return;
          const pieces = new DataView(buf).getUint32(0, true);
          if (pieces > 1) {
            viewer.loadBlob(buf, orients[sel[0].id] || null);
            loading.style.display = "none";
            let names = [];
            try { names = (await api(`/api/slicer/objects?file_id=${encodeURIComponent(twin.id)}`)).items.map((it) => it.name.split(" · ").pop()); } catch { /* colours only */ }
            if (previewKey === key) paintLegend(names.length === pieces ? names : Array.from({ length: pieces }, (_, i) => `Part ${i + 1}`));
            return;
          }
        } catch { /* fall back to the STL */ }
      }
    }
    try {
      await viewer.load(viewUrl(sel[0]), orients[sel[0].id] || null, sel.slice(1).map(viewUrl));
      if (previewKey === key) loading.style.display = "none";
    } catch (e) {
      loading.textContent = `Couldn't open ${sel[0].name}: ${e.message || e}`;
    }
    paintLegend(sel.map(partName));
  }
  function paintLegend(names) {
    const el = document.getElementById("parts-legend");
    if (!el) return;
    const colours = viewer.extraColours();
    el.hidden = names.length < 2;
    el.innerHTML = names.length < 2 ? "" : names.map((x, i) => `<span class="legend-item"><i style="background:${esc(i ? colours[i - 1] : cat?.color || "#e9a23b")}"></i>${esc(x)}</span>`).join("");
  }
  function toggleOnPlate(id, on = !onPlate.has(id)) {
    // Ticks pick what Slice prints. They never move the highlight or the preview.
    if (on) onPlate.add(id); else onPlate.delete(id);
    paintTicks();
    paintSliceRow();
  }
  async function show(f, keepTicks = false) {
    // Clicking a card highlights it and previews it. Ticks stay as they are:
    // only the tick boxes (or Ctrl+click on a card) change them.
    current = f;
    const sliceHtml = `<span class="slice-row" data-slice-row>${sliceRowHtml(f)}</span>`;
    // Made from a parametric source: changing text / sizes is the first thing you want.
    paintTicks();
    actions.innerHTML = `
      <div class="stl-actions-head">
        <div class="stl-selected">
          <span data-selected-info>${selectedInfoHtml(f)}</span>
        </div>
        ${stls.length === 1 ? `<button type="button" class="small ghost" data-add-stl title="Upload another STL from your computer into this model">+ Add STL</button>` : ""}
      </div>
      <div class="stl-action-rows">
        <div class="stl-actions-primary">
          ${parametric.length ? `<span data-customize-slot>${customizeBtnHtml(f)}</span>` : ""}
          <button class="small${parametric.length ? " ghost" : ""}" data-open="${f.id}" title="Open this STL in your slicer to make a new project 3MF">Create New Source
            <span class="muted">in <span class="slicer-name">${esc(slicerName())}</span></span></button>
          ${sliceHtml}
        </div>
        <div class="stl-actions-manage">
          <button type="button" class="small ghost" data-view3d="${f.id}" title="Open ${esc(f.name)} in a big 3D view with wireframe and size">3D view</button>
          <a class="button small ghost" href="${fileUrl(f.id, true)}" title="Download ${esc(f.name)}" aria-label="Download ${esc(f.name)}">Download</a>
          <button type="button" class="small ghost" data-rename-file="${f.id}" data-file-name="${esc(f.name)}" title="Rename this STL file">Rename</button>
          <button type="button" class="small ghost" data-replace-file="${f.id}" data-file-name="${esc(f.name)}" title="Swap in a new STL from your computer. Name, matched 3MFs, tags and history stay">Replace</button>
          <span data-section-row>${sectionBtnHtml()}</span>
          <span class="stl-delete-btn" data-delete-row>${deleteBtnHtml()}</span>
        </div>
      </div>
      <div class="print-settings" data-settings-for="${f.id}"></div>
      <div class="made-with" data-made-with hidden></div>`;
    showSources(f);
    paintSettings();
    findCustomizeScope(f);
    current = f;
    laying = false;
    viewer.setPicking(false);
    renderOrientBar();
    previewKey = "";
    await preview();
  }
  if (partsEl) {
    const fileById = new Map(stls.map((f) => [f.id, f]));
    partsEl.addEventListener("click", (e) => {
      if (e.target.closest(".part-check")) return; // the tick box: see "change" below
      const partBtn = e.target.closest("[data-part]");
      if (partBtn && (e.ctrlKey || e.metaKey)) {
        toggleOnPlate(partBtn.dataset.part);
        return;
      }
      if (partBtn) {
        const next = fileById.get(partBtn.dataset.part);
        if (next) show(next);
        return;
      }
      const headBtn = e.target.closest(".part-group-head");
      if (headBtn) {
        const expanded = headBtn.getAttribute("aria-expanded") !== "false";
        headBtn.setAttribute("aria-expanded", String(!expanded));
        const chev = headBtn.querySelector(".chev");
        if (chev) chev.textContent = expanded ? "▸" : "▾";
        const grid = headBtn.closest(".part-group")?.querySelector(".parts-grid");
        if (grid) grid.hidden = expanded;
      }
    });

    partsEl.addEventListener("change", (e) => {
      const box = e.target.closest("[data-tick]");
      if (box) toggleOnPlate(box.dataset.tick, box.checked);
    });

    const filterInput = document.getElementById("parts-filter");
    const countEl = document.getElementById("parts-count");
    const emptyEl = document.getElementById("parts-empty");
    if (filterInput) {
      const applyFilter = () => {
        const q = filterInput.value;
        const hasQ = !!q.trim();
        let shown = 0;
        partsEl.querySelectorAll("[data-part]").forEach((btn) => {
          const match = matchesPartQuery(fileById.get(btn.dataset.part), btn.dataset.dir, q);
          btn.parentElement.hidden = !match;
          if (match) shown++;
        });
        partsEl.querySelectorAll(".part-group").forEach((grp) => {
          const all = grp.querySelectorAll("[data-part]");
          const visible = [...all].filter((b) => !b.parentElement.hidden).length;
          grp.hidden = visible === 0;
          const cnt = grp.querySelector(".part-group-count");
          if (cnt) cnt.textContent = hasQ ? `${visible}/${all.length}` : String(all.length);
          if (hasQ && visible > 0) {
            const head = grp.querySelector(".part-group-head");
            const grid = grp.querySelector(".parts-grid");
            if (head) {
              head.setAttribute("aria-expanded", "true");
              const chev = head.querySelector(".chev");
              if (chev) chev.textContent = "▾";
            }
            if (grid) grid.hidden = false;
          }
        });
        if (countEl) countEl.textContent = hasQ ? `${shown} / ${stls.length}` : String(stls.length);
        if (emptyEl) {
          emptyEl.hidden = shown > 0;
          if (!shown) emptyEl.textContent = `No parts match "${q.trim()}".`;
        }
      };
      filterInput.addEventListener("input", applyFilter);
      filterInput.addEventListener("keydown", (e) => {
        if (e.key === "Escape" && filterInput.value) {
          e.preventDefault();
          filterInput.value = "";
          applyFilter();
        }
      });
    }
  }
  if (initialStl) {
    if (wantedId && partsEl) {
      const activeBtn = partsEl.querySelector(`[data-part="${initialStl.id}"]`);
      activeBtn?.scrollIntoView({ block: "nearest" });
    }
    show(initialStl);
  }
}

// Pick an STL on this computer and upload it over the library file (same name).
let showStlNext = null;

function uploadWithProgress(url, file, onProgress, method = "PUT") {
  return new Promise((resolve, reject) => {
    const xhr = new XMLHttpRequest();
    xhr.open(method, url);
    xhr.setRequestHeader("Content-Type", "application/octet-stream");
    xhr.upload.onprogress = (e) => { if (e.lengthComputable) onProgress(e.loaded / e.total); };
    xhr.onload = () => {
      if (xhr.status === 401) { location.href = "/login"; return reject(new Error("login")); }
      let body = {};
      try { body = JSON.parse(xhr.responseText); } catch { /* not JSON */ }
      if (xhr.status >= 200 && xhr.status < 300) resolve(body);
      else reject(new Error(body.detail || `${xhr.status} ${xhr.statusText || "upload failed"}`));
    };
    xhr.onerror = () => reject(new Error("Network error while uploading"));
    xhr.send(file);
  });
}

function replaceStl(fileId, name, btn) {
  const input = document.createElement("input");
  input.type = "file";
  input.accept = ".stl,model/stl";
  input.onchange = async () => {
    const file = input.files[0];
    if (!file) return;
    const ok = await confirmDialog({ title: "Replace STL?", actionLabel: "Replace",
      text: `<strong>${esc(name)}</strong> on the NAS will be overwritten with <strong>${esc(file.name)}</strong> (${fmtSize(file.size)}).
             It keeps its name, matched project 3MFs, tags and print history.` });
    if (!ok) return;
    const label = btn.textContent;
    btn.disabled = true;
    btn.textContent = "Uploading 0%";
    flash(`Uploading <strong>${esc(file.name)}</strong> (${fmtSize(file.size)})...`);
    try {
      const r = await uploadWithProgress(`/api/files/${fileId}/content`, file, (p) => {
        btn.textContent = p < 1 ? `Uploading ${Math.round(p * 100)}%` : "Saving on the NAS...";
      });
      if (r.size !== file.size) throw new Error(`The NAS saved ${fmtSize(r.size)}, expected ${fmtSize(file.size)}. Try again.`);
      showStlNext = fileId;
      await refreshLibrary();
      route();
      const when = new Date((r.mtime || Date.now() / 1000) * 1000).toLocaleTimeString([], { hour: "numeric", minute: "2-digit" });
      flash(`<strong>Replaced ${esc(name)}</strong> with ${esc(file.name)}: ${fmtSize(r.size)}, saved on the NAS at ${when}. The 3D view now shows the new file.`);
    } catch (err) {
      flash(`<strong>Replace failed.</strong> ${esc(err.message || err)}. ${esc(name)} was not changed.`);
      btn.disabled = false;
      btn.textContent = label;
    }
  };
  input.click();
}

// Pick one or more STLs on this computer and upload them into this model.
function addStl(modelId, btn) {
  const input = document.createElement("input");
  input.type = "file";
  input.accept = ".stl,model/stl";
  input.multiple = true;
  input.onchange = async () => {
    const files = [...input.files];
    if (!files.length) return;
    const label = btn.textContent;
    btn.disabled = true;
    const added = [];
    let lastId = null;
    try {
      for (const [i, file] of files.entries()) {
        const n = files.length > 1 ? ` (${i + 1}/${files.length})` : "";
        btn.textContent = `Uploading${n} 0%`;
        flash(`Uploading <strong>${esc(file.name)}</strong> (${fmtSize(file.size)})...`);
        const r = await uploadWithProgress(`/api/models/${encodeURIComponent(modelId)}/stl?name=${encodeURIComponent(file.name)}`, file, (p) => {
          btn.textContent = p < 1 ? `Uploading${n} ${Math.round(p * 100)}%` : "Saving on the NAS...";
        }, "POST");
        if (r.size !== file.size) throw new Error(`The NAS saved ${fmtSize(r.size)} of ${esc(file.name)}, expected ${fmtSize(file.size)}`);
        modelId = r.model_id;
        lastId = r.id;
        added.push(r.name);
      }
      showStlNext = lastId;
      await refreshLibrary();
      if (location.hash !== `#/m/${modelId}`) location.hash = `#/m/${modelId}`;
      else route();
      flash(`<strong>Added ${added.map(esc).join(", ")}</strong> to this model on the NAS.`);
    } catch (err) {
      if (added.length) {
        showStlNext = lastId;
        await refreshLibrary();
        if (location.hash !== `#/m/${modelId}`) location.hash = `#/m/${modelId}`;
        else route();
      } else {
        btn.disabled = false;
        btn.textContent = label;
      }
      flash(`<strong>Add STL failed.</strong> ${esc(err.message || err)}.${added.length ? ` Added before that: ${added.map(esc).join(", ")}.` : ""}`);
    }
  };
  input.click();
}

// ---------------------------------------------------------------- category editor
function editCategory(name) {
  const cat = LIB.categories.find((c) => c.id === name);
  if (!cat) return;
  let chosenIcon = cat.icon, chosenColor = cat.color;
  const colors = ["#E4572E", "#F2A900", "#4CB944", "#2E86AB", "#7B61FF", "#E84A9B", "#17BEBB", "#F17105", "#6A994E", "#3D5A80", "#8D6E63", "#546E7A"];
  const dlg = document.createElement("dialog");
  dlg.innerHTML = `<h2>${esc(cat.name)}</h2>
    <div class="dialog-row"><strong>Colour</strong><div class="colors">${colors.map((c) =>
      `<button type="button" style="--c:${c}" data-color="${c}" aria-label="${c}" aria-pressed="${c.toLowerCase() === chosenColor.toLowerCase()}"></button>`).join("")}</div></div>
    <strong>Icon</strong>
    <div class="icon-grid">${Object.keys(ICONS).sort().map((n) =>
      `<button type="button" data-icon="${n}" title="${n}" aria-label="${n}" aria-pressed="${n === chosenIcon}">${icon(n)}</button>`).join("")}</div>
    <div class="dialog-actions" style="margin-top:16px"><button type="button" class="ghost" data-close>Cancel</button><button type="button" data-save>Save</button></div>`;
  document.body.appendChild(dlg);
  dlg.addEventListener("click", async (e) => {
    const b = e.target.closest("button");
    if (!b) return;
    if (b.dataset.icon) {
      chosenIcon = b.dataset.icon;
      dlg.querySelectorAll("[data-icon]").forEach((x) => x.setAttribute("aria-pressed", String(x === b)));
    } else if (b.dataset.color) {
      chosenColor = b.dataset.color;
      dlg.querySelectorAll("[data-color]").forEach((x) => x.setAttribute("aria-pressed", String(x === b)));
    } else if ("close" in b.dataset) {
      dlg.close();
    } else if ("save" in b.dataset) {
      b.disabled = true;
      try {
        await api(`/api/categories/${encodeURIComponent(name)}`, {
          method: "PUT", headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ icon: chosenIcon, color: chosenColor }),
        });
        dlg.close();
        route();
      } catch (err) { alert(err.message); b.disabled = false; }
    }
  });
  dlg.addEventListener("close", () => dlg.remove());
  dlg.showModal();
}

// ---------------------------------------------------------------- import from Printables / MakerWorld / Thingiverse
function openImport(prefill = "", resume = null) {
  const dlg = document.createElement("dialog");
  dlg.className = "import-dialog";
  document.body.appendChild(dlg);
  let plan = null, timer = null, autoHelper = false;
  const windowsHelper = /Windows/.test(navigator.userAgent) && location.host === "192.168.1.140:8484";
  dlg.addEventListener("close", () => { clearTimeout(timer); dlg.remove(); });

  function step1(err = "") {
    dlg.innerHTML = `<h2>Import a model</h2>
      <form id="imp-form">
        <label for="imp-url">Printables, MakerWorld or Thingiverse link</label>
        <input id="imp-url" type="url" required placeholder="https://www.printables.com/model/..." value="${esc(prefill)}">
        ${err ? `<div class="notice error">${esc(err)}</div>` : ""}
        <div class="import-logins">
          <button type="button" class="ghost small" data-mw>Sign in to MakerWorld</button>
          <button type="button" class="ghost small" data-tv>Thingiverse token</button></div>
        <div class="dialog-actions" style="margin-top:16px">
          <button type="button" class="ghost" data-close>Cancel</button><button type="submit">Look up</button></div>
      </form>`;
    const input = dlg.querySelector("#imp-url");
    input.focus();
    dlg.querySelector("[data-close]").onclick = () => dlg.close();
    dlg.querySelector("[data-mw]").onclick = () => mwLogin();
    dlg.querySelector("[data-tv]").onclick = () => tvToken();
    dlg.querySelector("form").onsubmit = async (e) => {
      e.preventDefault();
      prefill = input.value.trim();
      dlg.querySelector("button[type=submit]").disabled = true;
      dlg.querySelector("button[type=submit]").textContent = "Looking up...";
      try {
        plan = await api("/api/import/preview", {
          method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ url: prefill }),
        });
        step2();
      } catch (e2) { step1(e2.message || String(e2)); }
    };
  }

  // MakerWorld uses the Bambu Lab account: email + password, then maybe an emailed code.
  async function mwLogin(back = step1) {
    const st = await api("/api/import/settings").catch(() => ({}));
    let pending = null; // {step, message, tfa_key}
    let email0 = st.makerworld_account || "";
    function draw(err = "") {
      dlg.innerHTML = `<h2>Sign in to MakerWorld</h2>
        <p class="muted">MakerWorld only gives files to signed-in accounts. Use your MakerWorld / Bambu Lab account.
        Only the sign-in token is kept (on your NAS), never the password.</p>
        ${st.makerworld_token ? `<div class="notice">Signed in${email0 ? ` as ${esc(email0)}` : ""}. Sign in again if downloads stop working.</div>` : ""}
        <form id="mw-form">
          <label for="mw-email">Email</label>
          <input id="mw-email" type="email" autocomplete="username" required value="${esc(email0)}" ${pending ? "readonly" : ""}>
          ${pending ? `<label for="mw-code">${pending.step === "tfa" ? "Authenticator code" : "Code from the email"}</label>
              <input id="mw-code" inputmode="numeric" autocomplete="one-time-code" required>
              <p class="hint">${esc(pending.message)}</p>`
            : `<label for="mw-pass">Password</label><input id="mw-pass" type="password" autocomplete="current-password" required>`}
          ${err ? `<div class="notice error">${esc(err)}</div>` : ""}
          <div class="dialog-actions" style="margin-top:16px">
            ${st.makerworld_token ? `<button type="button" class="ghost" data-clear>Sign out</button>` : ""}
            <button type="button" class="ghost" data-paste>Paste a token instead</button><span style="flex:1"></span>
            <button type="button" class="ghost" data-back>Back</button><button type="submit">${pending ? "Finish" : "Sign in"}</button></div>
        </form>`;
      (dlg.querySelector("#mw-code") || dlg.querySelector(email0 ? "#mw-pass" : "#mw-email")).focus();
      dlg.querySelector("[data-back]").onclick = () => back();
      dlg.querySelector("[data-paste]").onclick = () => pasteToken(back);
      const clear = dlg.querySelector("[data-clear]");
      if (clear) clear.onclick = async () => {
        await api("/api/import/settings", { method: "PUT", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ makerworld_token: "" }) });
        flash("Signed out of MakerWorld."); back();
      };
      dlg.querySelector("form").onsubmit = async (e) => {
        e.preventDefault();
        const btn = dlg.querySelector("button[type=submit]");
        btn.disabled = true; btn.textContent = "Signing in...";
        const email = dlg.querySelector("#mw-email").value.trim();
        email0 = email;
        const body = { email };
        if (!pending) body.password = dlg.querySelector("#mw-pass").value;
        else if (pending.step === "tfa") Object.assign(body, { tfa_key: pending.tfa_key, tfa_code: dlg.querySelector("#mw-code").value });
        else body.code = dlg.querySelector("#mw-code").value;
        try {
          const r = await api("/api/import/makerworld-login", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
          if (r.step) { pending = r; draw(); return; }
          flash(`Signed in to MakerWorld as ${esc(email)}.`);
          back();
        } catch (err) { draw(err.message || String(err)); }
      };
    }
    draw();
  }

  function pasteToken(back) {
    dlg.innerHTML = `<h2>Paste a MakerWorld token</h2>
      <p class="muted">Only if signing in doesn't work: log in at makerworld.com, press F12, open Application (Chrome/Edge)
      or Storage (Firefox) &gt; Cookies &gt; https://makerworld.com and copy the cookie named <code>token</code>.</p>
      <input id="mw-token" type="password" autocomplete="off" placeholder="Paste the token">
      <div class="dialog-actions" style="margin-top:16px"><button type="button" class="ghost" data-back>Back</button><button type="button" data-save>Save</button></div>`;
    dlg.querySelector("[data-back]").onclick = () => mwLogin(back);
    dlg.querySelector("[data-save]").onclick = async () => {
      await api("/api/import/settings", { method: "PUT", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ makerworld_token: dlg.querySelector("#mw-token").value.trim() }) });
      flash("MakerWorld token saved."); back();
    };
  }

  // Thingiverse's API needs a (free) App Token for everything, even the details.
  async function tvToken(back = step1) {
    const st = await api("/api/import/settings").catch(() => ({}));
    dlg.innerHTML = `<h2>Thingiverse App Token</h2>
      <p class="muted">Thingiverse only answers apps that have a token. Getting one is free and takes a minute:</p>
      <ol class="muted">
        <li>Open <a href="https://www.thingiverse.com/apps/create" target="_blank" rel="noopener">thingiverse.com/apps/create</a>
          (sign in to Thingiverse if it asks) and choose <strong>Web App</strong>.</li>
        <li>Give it any name (e.g. Print Pantry), tick the terms, and save.</li>
        <li>Copy the <strong>App Token</strong> it shows and paste it here.</li>
      </ol>
      ${st.thingiverse_token ? `<div class="notice">A token is saved. Paste a new one to replace it.</div>` : ""}
      <p><a class="button ghost small" href="https://www.thingiverse.com/apps/create" target="_blank" rel="noopener">Create a Thingiverse token ↗</a></p>
      <input id="tv-token" type="password" autocomplete="off" placeholder="Paste the App Token">
      <div class="dialog-actions" style="margin-top:16px">
        ${st.thingiverse_token ? `<button type="button" class="ghost" data-clear>Remove token</button>` : ""}
        <span style="flex:1"></span>
        <button type="button" class="ghost" data-back>Back</button><button type="button" data-save>Save</button></div>`;
    dlg.querySelector("#tv-token").focus();
    dlg.querySelector("[data-back]").onclick = () => back();
    const clear = dlg.querySelector("[data-clear]");
    if (clear) clear.onclick = async () => {
      await api("/api/import/settings", { method: "PUT", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ thingiverse_token: "" }) });
      flash("Thingiverse token removed."); back();
    };
    dlg.querySelector("[data-save]").onclick = async () => {
      const token = dlg.querySelector("#tv-token").value.trim();
      if (!token) { dlg.querySelector("#tv-token").focus(); return; }
      await api("/api/import/settings", { method: "PUT", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ thingiverse_token: token }) });
      flash("Thingiverse token saved."); back();
    };
  }

  // Look the link up again (after signing in) and show the preview.
  async function relook() {
    try {
      plan = await api("/api/import/preview", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ url: prefill }) });
      step2();
    } catch (e) { step1(e.message || String(e)); }
  }

  function step2() {
    const cats = plan.categories || [];
    const pick = plan.suggested_category || "";
    const total = plan.files.reduce((n, f) => n + (f.size || 0), 0);
    dlg.innerHTML = `<h2>Import from ${esc(plan.site)}</h2>
      <div style="display:flex;gap:14px;align-items:flex-start">
        ${plan.pictures[0] ? `<img src="${esc(plan.pictures[0])}" alt="" style="width:110px;height:110px;object-fit:cover;border-radius:12px;flex:none" referrerpolicy="no-referrer">` : ""}
        <div><strong>${esc(plan.title)}</strong>
          <div class="muted">${[plan.author && `by ${esc(plan.author)}`, esc(plan.license), plan.site_categories.length ? esc(plan.site_categories.join(" / ")) : ""].filter(Boolean).join(" · ")}</div>
          <div class="muted">${plan.files.length ? `${plural(plan.files.length, "file")}${total ? `, ${fmtSize(total)}` : ""}` : "No files"} · ${plural(plan.picture_count, "picture")}</div>
          ${plan.tags.length ? `<div class="card-tags">${plan.tags.slice(0, 12).map((t) => `<span class="tag">${esc(t)}</span>`).join("")}</div>` : ""}
        </div>
      </div>
      ${plan.files.length ? `<ul class="files">${plan.files.map((f) => `<li>${esc(f.name)}${f.size ? ` (${fmtSize(f.size)})` : ""}</li>`).join("")}</ul>` : ""}
      ${plan.profile ? `<p class="muted">Print profile: <strong>${esc(plan.profile)}</strong></p>` : ""}
      ${plan.note ? `<div class="notice">${esc(plan.note)}${plan.needs_login ? `<div style="margin-top:8px"><button type="button" class="small" data-signin>${plan.site === "Thingiverse" ? "Add Thingiverse token" : "Sign in to MakerWorld"}</button></div>` : ""}</div>` : ""}
      <label for="imp-cat">Category</label>
      <select id="imp-cat">
        ${pick ? "" : `<option value="" selected disabled>Pick a category</option>`}
        ${cats.map((c) => `<option ${c === pick ? "selected" : ""}>${esc(c)}</option>`).join("")}
        <option value="__new">New category...</option></select>
      <input id="imp-newcat" placeholder="New category name" style="display:none;margin-top:6px"
        value="${esc(plan.site_categories[plan.site_categories.length - 1] || "")}">
      <label for="imp-name">Model name <span class="hint">(the folder it goes in)</span></label>
      <input id="imp-name" value="${esc(plan.title)}">
      ${windowsHelper && plan.site === "Printables" ? `<label class="hint">
        <input type="checkbox" data-auto-helper checked>
        If verification is required, use the Windows helper to open Edge and import the ZIP automatically.
      </label>` : ""}
      <div class="dialog-actions" style="margin-top:16px">
        <button type="button" class="ghost" data-back>Back</button><button type="button" data-go>Import</button></div>`;
    const sel = dlg.querySelector("#imp-cat"), newcat = dlg.querySelector("#imp-newcat");
    sel.onchange = () => { newcat.style.display = sel.value === "__new" ? "" : "none"; if (sel.value === "__new") newcat.focus(); };
    dlg.querySelector("[data-back]").onclick = () => step1();
    const signin = dlg.querySelector("[data-signin]");
    if (signin) signin.onclick = () => (plan.site === "Thingiverse" ? tvToken(relook) : mwLogin(relook));
    dlg.querySelector("[data-go]").onclick = async (e) => {
      const category = sel.value === "__new" ? newcat.value.trim() : sel.value;
      if (!category) { sel.focus(); return; }
      const btn = e.currentTarget;
      btn.disabled = true;
      btn.textContent = "Starting...";
      try {
        autoHelper = !!dlg.querySelector("[data-auto-helper]")?.checked;
        const job = await api("/api/import", {
          method: "POST", headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ url: plan.url, category, name: dlg.querySelector("#imp-name").value.trim() }),
        });
        watchImports();
        progress(job);
      } catch (err) {
        // Show it in the dialog: a toast would sit behind the modal.
        btn.disabled = false;
        btn.textContent = "Import";
        let box = dlg.querySelector(".import-error");
        if (!box) {
          box = document.createElement("div");
          box.className = "notice error import-error";
          dlg.querySelector(".dialog-actions").before(box);
        }
        box.textContent = `Couldn't start the import: ${err.message || err}`;
      }
    };
  }

  function progress(job) {
    const pct = Math.round((job.progress ?? 0) * 100);
    const bytes = job.phase === "files" && job.bytes_done
      ? `${fmtSize(job.bytes_done)}${job.bytes_total ? ` of ${fmtSize(job.bytes_total)}` : ""}` : "";
    const secs = Math.round(((job.finished || Date.now() / 1000) - job.started));
    const doneHtml = () => `<p>Saved to <code>${esc(job.folder)}</code>${job.done_files.length ? ` with ${plural(job.done_files.length, "file")}` : ""}${job.pictures_total ? ` and ${plural(job.pictures_total, "picture")}` : ""}${job.skipped.length ? ` (${plural(job.skipped.length, "file")} already there)` : ""} in ${secs}s.</p>
      ${job.note ? `<div class="notice">${esc(job.note)}</div>` : ""}`;
    dlg.innerHTML = `<h2>${job.state === "done" ? "Imported" : job.archive_url ? "Finish Printables import" : job.state === "error" ? "Import failed" : "Importing..."}</h2>
      <p><strong>${esc(job.title || plan?.title || "")}</strong></p>
      ${job.state === "running" ? `<div class="progress" role="progressbar" aria-valuenow="${pct}" aria-valuemin="0" aria-valuemax="100"><span style="width:${pct}%"></span></div>
        <p class="muted progress-text"><span>${esc(job.step)}</span><span>${bytes ? `${bytes} · ` : ""}${pct}% · ${secs}s</span></p>
        <p class="muted">${autoHelper ? "Keep this dialog open so Edge can handle a verification request." : "The import continues if you close this dialog."}</p>` : ""}
      ${job.state === "error" ? `<div class="notice error">${esc(job.error)}</div>` : ""}
      ${job.archive_url && windowsHelper ? `<div class="notice">
        <p role="status" data-helper-status>Use the installed Print Pantry helper on this PC.</p>
        <button type="button" data-helper>Open helper</button>
      </div>` : ""}
      ${job.archive_url ? `<div class="notice">
        <p>${windowsHelper ? "Manual option · " : ""}<a href="${esc(job.archive_url)}" target="_blank" rel="noopener noreferrer">Open Printables files ↗</a>
        and select <strong>All model files</strong>. Return here with the downloaded ZIP.</p>
        <label>Import ZIP (up to 256 MB) <input type="file" accept=".zip,application/zip" data-archive></label>
        <div role="status" data-archive-status></div></div>` : ""}
      ${job.state === "done" ? doneHtml() : ""}
      <div class="dialog-actions" style="margin-top:16px">
        <button type="button" class="ghost" data-close>${job.state === "running" ? "Hide" : "Close"}</button>
        ${job.state === "done" ? `<button type="button" data-another class="ghost">Import another</button><button type="button" data-open-model>Open model</button>` : ""}</div>`;
    dlg.querySelector("[data-close]").onclick = () => dlg.close();
    const helper = dlg.querySelector("[data-helper]");
    if (helper) {
      let pendingLink;
      const message = dlg.querySelector("[data-helper-status]");
      let attempt = 0;
      async function follow(id, stopAt, current) {
        if (!helper.isConnected || current !== attempt) return;
        try {
          const parent = await api("/api/import/" + id);
          if (!helper.isConnected || current !== attempt) return;
          if (parent.next_id) {
            const next = await api("/api/import/" + parent.next_id);
            if (helper.isConnected && current === attempt) {
              watchImports();
              progress(next);
            }
            return;
          }
          if (parent.helper_status === "failed" || Date.now() > stopAt) {
            pendingLink = null;
            message.textContent = "The helper did not finish. Try again or use the ZIP option below.";
            helper.disabled = false;
            return;
          }
          if (parent.helper_status === "browser") {
            message.textContent = "Waiting for Printables in Edge. Complete any verification there. If needed, select All model files.";
            helper.disabled = true;
          } else if (parent.helper_status === "uploading") {
            message.textContent = "Uploading the model ZIP…";
            helper.disabled = true;
          }
        } catch (err) {
          pendingLink = null;
          message.textContent = err.message;
          helper.disabled = false;
          return;
        }
        timer = setTimeout(() => follow(id, stopAt, current), 1500);
      }
      async function launch() {
        clearTimeout(timer);
        const current = ++attempt;
        pendingLink = null;
        helper.disabled = true;
        try {
          const { ticket } = await api(`/api/import/${job.id}/helper`, { method: "POST" });
          if (!helper.isConnected) return;
          message.textContent = "Allow the browser to open the Print Pantry helper. If nothing opens, use the button below.";
          helper.disabled = false;
          const link = document.createElement("a");
          link.href = "pantryimport://open/" + ticket;
          pendingLink = link;
          link.click();
          follow(job.id, Date.now() + 600000, current);
        } catch (err) {
          message.textContent = err.message;
          helper.disabled = false;
        }
      }
      helper.onclick = () => pendingLink ? pendingLink.click() : launch();
      if (autoHelper && !job.helper_status) launch();
      autoHelper = false;
    }
    const archive = dlg.querySelector("[data-archive]");
    if (archive) archive.onchange = async () => {
      const file = archive.files[0];
      if (!file) return;
      archive.disabled = true;
      const status = dlg.querySelector("[data-archive-status]");
      status.textContent = "Uploading ZIP…";
      try {
        const next = await api(`/api/import/${job.id}/archive`, { method: "POST", body: file });
        watchImports();
        if (dlg.open && archive.isConnected) progress(next);
      } catch (err) {
        status.textContent = err.message;
        archive.value = "";
        archive.disabled = false;
      }
    };
    if (job.state === "running") {
      timer = setTimeout(async () => {
        try { progress(await api(`/api/import/${job.id}`)); } catch { timer = setTimeout(() => progress(job), 2000); }
      }, 700);
      return;
    }
    if (job.state === "done") {
      refreshLibrary().catch(() => {});
      dlg.querySelector("[data-another]").onclick = () => { prefill = ""; step1(); };
      dlg.querySelector("[data-open-model]").onclick = () => { dlg.close(); location.hash = `#/m/${job.model_id}`; };
    }
  }

  if (resume) progress(resume); else step1();
  dlg.showModal();
}

// The Import button shows a running import's progress, and reopens it when clicked.
const importBtn = document.getElementById("import");
let importWatch = null, runningImport = null;
async function watchImports() {
  clearTimeout(importWatch);
  try {
    const { jobs } = await api("/api/import");
    runningImport = jobs.find((j) => j.state === "running") || null;
  } catch { runningImport = null; }
  importBtn.textContent = runningImport ? `Importing ${Math.round(runningImport.progress * 100)}%` : "Import";
  importBtn.classList.toggle("busy", !!runningImport);
  if (runningImport) importWatch = setTimeout(watchImports, 1500);
}

importBtn.addEventListener("click", () => openImport("", runningImport));
watchImports();

// ---------------------------------------------------------------- router
// After a deploy, a tab left open keeps running the old code until it is
// reloaded. Check (at most every 30 s, on page changes) and reload when the
// server has restarted with new code.
let bootBuild = null, buildCheckedAt = 0;
async function reloadIfDeployed() {
  if (Date.now() - buildCheckedAt < 30000) return false;
  buildCheckedAt = Date.now();
  try {
    const { build } = await (await fetch("/healthz", { cache: "no-store" })).json();
    if (bootBuild === null) bootBuild = build;
    else if (build && build !== bootBuild) { location.reload(); return true; }
  } catch { /* offline: carry on with this code */ }
  return false;
}

async function route() {
  if (await reloadIfDeployed()) return;
  if (cleanup) { cleanup(); cleanup = null; }
  const hash = decodeURIComponent(location.hash.slice(1) || "/");
  const [, kind, ...rest] = hash.split("/");
  const arg = rest.join("/");
  document.querySelectorAll(".top-nav a").forEach((a) => a.classList.remove("active"));
  if (kind === "printers") document.getElementById("nav-printers")?.classList.add("active");
  else if (kind === "history") document.getElementById("nav-history")?.classList.add("active");
  else if (kind === "spools") document.getElementById("nav-spools")?.classList.add("active");
  else if (kind === "usage") document.getElementById("nav-usage")?.classList.add("active");
  else if (kind === "wiki") document.getElementById("nav-wiki")?.classList.add("active");
  else if (kind === "settings") document.getElementById("nav-settings")?.classList.add("active");
  else if (!kind || kind === "c" || kind === "m") document.getElementById("nav-library")?.classList.add("active");
  try {
    if (kind === "c" && arg) await categoryPage(arg);
    else if (kind === "m" && arg) await modelPage(arg);
    else if (kind === "search" && arg) await searchPage(arg);
    else if (kind === "printers") cleanup = await printersPage(view);
    else if (kind === "history") {
      setTitle("History");
      if (!LIB) await refreshLibrary();
      const models = (await api("/api/models?limit=1000")).models;
      cleanup = await historyPage(view, await historyCtx(models));
    }
    else if (kind === "spools") await spoolsPage(view, await loadPrinters());
    else if (kind === "usage") await usagePage(view);
    else if (kind === "wiki") await wikiPage(view, arg, api, esc);
    else if (kind === "settings") await settingsPage(view, (await loadSlicer()).printers || []);
    else await homePage();
  } catch (e) {
    if (e.message === "login") return;
    view.innerHTML = `<div class="notice error">${esc(e.message || e)} · <a href="#/">Back to all categories</a></div>`;
  }
  if (!location.hash.startsWith("#/search")) searchInput.value = "";
  view.focus({ preventScroll: true });
}

document.getElementById("search-form").addEventListener("submit", (e) => {
  e.preventDefault();
  const q = searchInput.value.trim();
  location.hash = q ? `#/search/${encodeURIComponent(q)}` : "#/";
});

document.getElementById("rescan").addEventListener("click", async (e) => {
  const b = e.currentTarget;
  b.disabled = true;
  b.textContent = "Scanning...";
  try {
    await api("/api/rescan", { method: "POST" });
    const before = LIB?.scanned_at || 0;
    for (let i = 0; i < 120; i++) {
      await new Promise((r) => setTimeout(r, 1000));
      await refreshLibrary();
      if (!LIB.scanning && LIB.scanned_at > before) break;
    }
    await route();
  } finally {
    b.disabled = false;
    b.textContent = "Rescan";
  }
});

// Slicer buttons and the slicer picker live in panels that get re-rendered.
view.addEventListener("click", (e) => {
  const b = e.target.closest("[data-open]");
  if (b) openInSlicer(b.dataset.open, b, "ready" in b.dataset);
});
view.addEventListener("change", async (e) => {
  if (e.target.id !== "slicer-pick") return;
  PREFS = await api("/api/prefs", {
    method: "PUT", headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ slicer: e.target.value }),
  }).catch(() => ({ ...PREFS, slicer: e.target.value }));
  view.querySelectorAll(".slicer-name").forEach((el) => (el.textContent = slicerName()));
});

window.addEventListener("hashchange", () => { route(); window.scrollTo(0, 0); });

// Keep the "Printing 42%" badges next to Print buttons current.
window.addEventListener("printers:update", () => {
  document.querySelectorAll("[data-print-state]").forEach((el) => {
    el.innerHTML = stateBadge(printerById(el.dataset.printState));
  });
});

(async () => {
  ICONS = await fetch("/static/icons.json").then((r) => r.json()).catch(() => ({}));
  route();
  startPrinterDock(document.getElementById("printer-dock"));
})();
