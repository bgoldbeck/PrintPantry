// "All parts" 3D view: every STL of a model in one scene, a colour each, with
// a part list (show/hide), wireframe, fit, a build-plate grid and the picked
// part's size. With an assembly.json in the model folder the parts can also
// be shown put together ("Assembled"); otherwise they lie side by side.
import * as THREE from "three";
import { STLLoader } from "three/addons/STLLoader.js";
import { OrbitControls } from "three/addons/OrbitControls.js";

const loader = new STLLoader();
const PALETTE = ["#E4572E", "#2E86AB", "#F2A900", "#4CB944", "#7B61FF", "#E84A9B", "#17BEBB", "#F17105", "#6A994E", "#3D5A80", "#8D6E63", "#546E7A"];
const LAYOUT_KEY = "pp.allparts.layout";

const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]);
const stem = (n) => n.replace(/\.[^.]+$/, "").toLowerCase();
const mm = (v) => (Math.abs(v) >= 100 ? v.toFixed(0) : v.toFixed(1));

/** Match assembly.json entries to the model's STLs (by file name, then by name without extension). */
export function matchAssembly(parts, assembly) {
  const byPart = new Map();
  const missing = [];
  for (const a of assembly || []) {
    const want = a.file.split(/[\\/]/).pop().toLowerCase();
    const base = (p) => p.name.split(/[\\/]/).pop().toLowerCase();
    const hit = parts.find((p) => !byPart.has(p.id) && base(p) === want)
      || parts.find((p) => !byPart.has(p.id) && stem(base(p)) === stem(want));
    if (hit) byPart.set(hit.id, a); else missing.push(a.file);
  }
  return { byPart, missing };
}

/**
 * parts: [{id, name, url}] (STLs). assembly: [{file, position, rotation, color, opacity}] or null.
 * focus: a part id to show alone first ("3D view" of one STL).
 */
export function showAllParts({ title, parts, assembly = null, focus = null }) {
  const { byPart, missing } = matchAssembly(parts, assembly);
  const hasAssembly = byPart.size > 0;
  let layout = "flat";
  try { layout = localStorage.getItem(LAYOUT_KEY) || (hasAssembly ? "assembled" : "flat"); } catch { /* private mode */ }
  if (!hasAssembly) layout = "flat";

  const dlg = document.createElement("dialog");
  dlg.className = "layer-dialog allparts-dialog";
  dlg.setAttribute("aria-label", "3D view");
  dlg.innerHTML = `<header><div><h2>${focus && parts.length === 1 ? "3D view" : "All parts in 3D"}</h2><small class="muted">${esc(title)}</small></div>
      <button type="button" class="ghost" data-close>Close</button></header>
    <div class="allparts">
      <div class="allparts-scene"><span class="allparts-status" role="status">Loading ${parts.length === 1 ? esc(parts[0].name) : `${parts.length} parts`}…</span>
        <div class="allparts-tools">
          <button type="button" class="small ghost" data-act="fit" title="Fit the shown parts in view">Fit</button>
          <button type="button" class="small ghost" data-act="wire" aria-pressed="false" title="Show the triangles">Wireframe</button>
          <button type="button" class="small ghost" data-act="grid" aria-pressed="true" title="Show or hide the build plate grid">Grid</button>
          <button type="button" class="small ghost" data-act="spin" aria-pressed="false" title="Start or stop spinning">Spin</button>
        </div>
        <div class="allparts-dims" data-dims></div>
      </div>
      <aside class="allparts-side">
        ${hasAssembly ? `<div class="allparts-layout" role="group" aria-label="Layout">
          <button type="button" class="small${layout === "assembled" ? "" : " ghost"}" data-layout="assembled" aria-pressed="${layout === "assembled"}" title="Put together as in assembly.json">Assembled</button>
          <button type="button" class="small${layout === "flat" ? "" : " ghost"}" data-layout="flat" aria-pressed="${layout === "flat"}" title="Side by side, as the files lie">Side by side</button>
        </div>
        <label class="allparts-explode"${layout === "assembled" ? "" : " hidden"}>Explode <input type="range" min="0" max="100" value="0" data-explode></label>` : ""}
        <div class="allparts-listhead"><strong>${parts.length > 1 ? "Parts" : "Part"}</strong>
          <span${parts.length > 1 ? "" : " hidden"}><button type="button" class="small ghost" data-act="all">All</button><button type="button" class="small ghost" data-act="none">None</button></span></div>
        <ul class="allparts-list" data-list></ul>
        ${missing.length ? `<p class="muted allparts-missing">assembly.json names ${missing.map(esc).join(", ")}, not in this model.</p>` : ""}
        ${hasAssembly || parts.length < 2 ? "" : `<p class="muted allparts-hint">Add an <code>assembly.json</code> to the model folder to see the parts put together.</p>`}
      </aside>
    </div>`;
  document.body.appendChild(dlg);
  const sceneBox = dlg.querySelector(".allparts-scene");
  const status = dlg.querySelector(".allparts-status");
  const listEl = dlg.querySelector("[data-list]");
  const dimsEl = dlg.querySelector("[data-dims]");

  // ---- three.js scene
  const renderer = new THREE.WebGLRenderer({ antialias: true, alpha: true });
  renderer.setPixelRatio(Math.min(window.devicePixelRatio, 2));
  sceneBox.prepend(renderer.domElement);
  const scene = new THREE.Scene();
  scene.add(new THREE.HemisphereLight(0xffffff, 0x8a7a66, 2.2));
  const key = new THREE.DirectionalLight(0xffffff, 2.2);
  key.position.set(1, 2, 1.4);
  scene.add(key);
  const rim = new THREE.DirectionalLight(0xffffff, 0.8);
  rim.position.set(-1.5, 0.6, -1);
  scene.add(rim);
  const camera = new THREE.PerspectiveCamera(35, 1, 0.1, 10000);
  const controls = new OrbitControls(camera, renderer.domElement);
  controls.enableDamping = true;
  controls.autoRotateSpeed = 1.5;
  controls.addEventListener("start", () => { if (controls.autoRotate) setSpin(false); });
  // STL / OpenSCAD coordinates are Z-up; the world group turns them Y-up.
  const world = new THREE.Group();
  world.rotation.x = -Math.PI / 2;
  scene.add(world);
  let grid = null;
  let showGrid = true;

  const resize = () => {
    const w = sceneBox.clientWidth || 600, h = sceneBox.clientHeight || 400;
    renderer.setSize(w, h, false);
    camera.aspect = w / h;
    camera.updateProjectionMatrix();
  };
  const ro = new ResizeObserver(resize);
  ro.observe(sceneBox);
  let frame = 0, disposed = false;
  const tick = () => {
    if (disposed) return;
    frame = requestAnimationFrame(tick);
    controls.update();
    renderer.render(scene, camera);
  };

  // ---- parts
  const items = parts.map((p, i) => {
    const a = byPart.get(p.id) || null;
    const colour = new THREE.Color(a?.color || PALETTE[i % PALETTE.length]);
    const opacity = a?.opacity ?? 1;
    const material = new THREE.MeshStandardMaterial({
      color: colour, roughness: 0.55, metalness: 0.05,
      transparent: opacity < 1, opacity, depthWrite: opacity >= 1, side: THREE.DoubleSide,
    });
    // With an assembly, parts it leaves out (old versions...) start hidden.
    const visible = focus ? p.id === focus : hasAssembly && layout === "assembled" ? !!a : true;
    return { ...p, a, colour, material, mesh: null, box: null, visible };
  });
  let selected = items.find((it) => it.id === focus) || null;

  function paintList() {
    listEl.innerHTML = items.map((it) => `<li class="${it === selected ? "sel" : ""}">
      <label title="Show or hide"><input type="checkbox" data-show="${it.id}"${it.visible ? " checked" : ""}>
        <i style="background:#${it.colour.getHexString()}${it.material.opacity < 1 ? ";opacity:.6" : ""}"></i></label>
      <button type="button" class="ghost" data-pick="${it.id}" title="Select ${esc(it.name)}">${esc(it.name.replace(/\.stl$/i, ""))}${it.box ? "" : " <small class=\"muted\">…</small>"}</button></li>`).join("");
  }
  paintList();

  function paintDims() {
    const shown = items.filter((it) => it.visible && it.mesh);
    const all = boxOf(shown);
    const s = new THREE.Vector3();
    let html = "";
    if (selected?.box) {
      selected.box.getSize(s);
      html += `<strong>${esc(selected.name.replace(/\.stl$/i, ""))}</strong> ${mm(s.x)} × ${mm(s.y)} × ${mm(s.z)} mm`;
    }
    if (shown.length > 1 && !all.isEmpty()) {
      all.getSize(s);
      // world box is Y-up: x, -z, y back in STL terms
      html += `${html ? "<br>" : ""}<span class="muted">${shown.length} shown: ${mm(s.x)} × ${mm(s.z)} × ${mm(s.y)} mm</span>`;
    }
    dimsEl.innerHTML = html;
    dimsEl.hidden = !html;
  }

  function boxOf(list) {
    const b = new THREE.Box3();
    world.updateMatrixWorld(true);
    for (const it of list) if (it.mesh) b.expandByObject(it.mesh);
    return b;
  }

  let explode = 0;
  function place() {
    const ready = items.filter((it) => it.mesh);
    world.position.set(0, 0, 0);
    if (layout === "assembled") {
      const placed = ready.filter((it) => it.a);
      for (const it of placed) {
        const [rx, ry, rz] = it.a.rotation.map((d) => (d * Math.PI) / 180);
        // OpenSCAD rotate([x,y,z]) turns about X, then Y, then Z.
        it.mesh.rotation.set(rx, ry, rz, "ZYX");
        it.mesh.position.set(...it.a.position);
      }
      if (explode && placed.length > 1) {
        // Spread the parts apart along Z, stacked by where each one's bottom sits.
        const all = new THREE.Box3();
        const bottoms = new Map();
        for (const it of placed) {
          it.mesh.updateMatrix();
          const b = it.box.clone().applyMatrix4(it.mesh.matrix);
          all.union(b);
          bottoms.set(it, b.min.z);
        }
        const order = [...placed].sort((p, q) => bottoms.get(p) - bottoms.get(q));
        const step = (all.max.z - all.min.z) * 0.6 * (explode / 100);
        order.forEach((it, i) => { it.mesh.position.z += (i - (order.length - 1) / 2) * step; });
      }
      // Parts not in the assembly sit in a row beside it.
      const beside = ready.filter((it) => !it.a);
      const asm = new THREE.Box3();
      for (const it of placed) { it.mesh.updateMatrix(); asm.union(it.box.clone().applyMatrix4(it.mesh.matrix)); }
      let x = asm.isEmpty() ? 0 : asm.max.x + 15;
      const z0 = asm.isEmpty() ? 0 : asm.min.z;
      for (const it of beside) {
        it.mesh.rotation.set(0, 0, 0);
        const b = it.box, c = b.getCenter(new THREE.Vector3());
        const w = b.max.x - b.min.x;
        it.mesh.position.set(x - b.min.x, -c.y, z0 - b.min.z);
        x += w + 10;
      }
    } else {
      // Side by side: the files as they lie, each on the bed, shelf-packed.
      const visible = ready.filter((it) => it.visible);
      const rest = ready.filter((it) => !it.visible);
      const list = [...visible, ...rest];
      const gap = Math.max(5, Math.max(0, ...list.map((it) => Math.max(it.box.max.x - it.box.min.x, it.box.max.y - it.box.min.y))) * 0.12);
      const area = visible.reduce((n, it) => n + (it.box.max.x - it.box.min.x + gap) * (it.box.max.y - it.box.min.y + gap), 0);
      const rowW = Math.max(Math.sqrt(area) * 1.6, ...visible.map((it) => it.box.max.x - it.box.min.x + gap), 1);
      let x = 0, y = 0, rowD = 0;
      for (const it of list) {
        it.mesh.rotation.set(0, 0, 0);
        const b = it.box, w = b.max.x - b.min.x, d = b.max.y - b.min.y;
        if (!it.visible) { it.mesh.position.set(-b.min.x, -b.min.y, -b.min.z); continue; }
        if (x > 0 && x + w > rowW) { x = 0; y -= rowD + gap; rowD = 0; }
        it.mesh.position.set(x - b.min.x, y - b.max.y, -b.min.z);
        x += w + gap;
        rowD = Math.max(rowD, d);
      }
    }
    for (const it of ready) it.mesh.visible = it.visible;
    // Centre what's shown on the plate, its lowest point on the grid.
    const shown = boxOf(ready.filter((it) => it.visible));
    if (!shown.isEmpty()) {
      const c = shown.getCenter(new THREE.Vector3());
      world.position.set(-c.x, -shown.min.y, -c.z);
    }
    makeGrid(boxOf(ready.filter((it) => it.visible)));
    paintDims();
  }

  function makeGrid(box) {
    if (grid) { scene.remove(grid); grid.geometry.dispose(); grid.material.dispose(); grid = null; }
    const size = new THREE.Vector3();
    if (!box.isEmpty()) box.getSize(size);
    const span = Math.max(size.x, size.z, 60) * 1.5;
    const step = span > 400 ? 50 : 10;
    const cells = Math.ceil(span / step);
    const css = getComputedStyle(document.documentElement);
    grid = new THREE.GridHelper(cells * step, cells, css.getPropertyValue("--ink-2").trim() || "#888", css.getPropertyValue("--line").trim() || "#ccc");
    grid.material.transparent = true;
    grid.material.opacity = 0.6;
    grid.visible = showGrid;
    scene.add(grid);
  }

  function fit() {
    let box = boxOf(items.filter((it) => it.visible && it.mesh));
    if (box.isEmpty()) box = new THREE.Box3(new THREE.Vector3(-30, 0, -30), new THREE.Vector3(30, 30, 30));
    const size = box.getSize(new THREE.Vector3());
    const target = box.getCenter(new THREE.Vector3());
    const radius = size.length() * 0.5 || 10;
    const dist = (radius / Math.sin((camera.fov * Math.PI) / 360)) * 0.9;
    camera.position.set(target.x + dist * 0.75, target.y + dist * 0.55, target.z + dist * 0.85);
    camera.near = dist / 100;
    camera.far = dist * 100;
    camera.updateProjectionMatrix();
    controls.target.copy(target);
    controls.update();
  }

  function select(it) {
    selected = it;
    for (const x of items) x.material.emissive?.set(x === it ? 0x3a2a10 : 0x000000);
    paintList();
    paintDims();
  }

  function setSpin(on) {
    controls.autoRotate = on;
    const b = dlg.querySelector('[data-act="spin"]');
    b.setAttribute("aria-pressed", String(on));
    b.classList.toggle("ghost", !on);
  }

  // ---- events
  const close = () => dlg.close();
  dlg.querySelector("[data-close]").onclick = close;
  dlg.addEventListener("click", (e) => {
    const act = e.target.closest("[data-act]")?.dataset.act;
    if (act === "fit") fit();
    else if (act === "wire") {
      const b = e.target.closest("[data-act]");
      const on = b.getAttribute("aria-pressed") !== "true";
      b.setAttribute("aria-pressed", String(on));
      b.classList.toggle("ghost", !on);
      for (const it of items) it.material.wireframe = on;
    } else if (act === "grid") {
      const b = e.target.closest("[data-act]");
      showGrid = !showGrid;
      b.setAttribute("aria-pressed", String(showGrid));
      b.classList.toggle("ghost", !showGrid);
      if (grid) grid.visible = showGrid;
    } else if (act === "spin") setSpin(!controls.autoRotate);
    else if (act === "all" || act === "none") {
      for (const it of items) it.visible = act === "all";
      paintList(); place();
      if (act === "all") fit();
    }
    const pick = e.target.closest("[data-pick]");
    if (pick) select(items.find((it) => it.id === pick.dataset.pick));
    const lay = e.target.closest("[data-layout]");
    if (lay && lay.dataset.layout !== layout) {
      layout = lay.dataset.layout;
      try { localStorage.setItem(LAYOUT_KEY, layout); } catch { /* private mode */ }
      dlg.querySelectorAll("[data-layout]").forEach((b) => {
        const on = b.dataset.layout === layout;
        b.setAttribute("aria-pressed", String(on));
        b.classList.toggle("ghost", !on);
      });
      const ex = dlg.querySelector(".allparts-explode");
      if (ex) ex.hidden = layout !== "assembled";
      place(); fit();
    }
  });
  listEl.addEventListener("change", (e) => {
    const box = e.target.closest("[data-show]");
    if (!box) return;
    const it = items.find((x) => x.id === box.dataset.show);
    it.visible = box.checked;
    place();
  });
  dlg.querySelector("[data-explode]")?.addEventListener("input", (e) => { explode = +e.target.value; place(); });
  // Click a part in the scene to select it (a drag still turns the camera).
  const ray = new THREE.Raycaster();
  let downAt = null;
  renderer.domElement.addEventListener("pointerdown", (e) => { downAt = [e.clientX, e.clientY]; });
  renderer.domElement.addEventListener("pointerup", (e) => {
    if (!downAt || Math.hypot(e.clientX - downAt[0], e.clientY - downAt[1]) > 5) return;
    const r = renderer.domElement.getBoundingClientRect();
    ray.setFromCamera(new THREE.Vector2(((e.clientX - r.left) / r.width) * 2 - 1, -((e.clientY - r.top) / r.height) * 2 + 1), camera);
    const meshes = items.filter((it) => it.mesh?.visible).map((it) => it.mesh);
    const hit = ray.intersectObjects(meshes, false)[0];
    select(hit ? items.find((it) => it.mesh === hit.object) : null);
  });
  dlg.onclose = () => {
    disposed = true;
    cancelAnimationFrame(frame);
    ro.disconnect();
    for (const it of items) { it.mesh?.geometry.dispose(); it.material.dispose(); }
    if (grid) { grid.geometry.dispose(); grid.material.dispose(); }
    controls.dispose();
    renderer.dispose();
    dlg.remove();
  };

  dlg.showModal();
  resize();
  tick();
  fit();

  // ---- load the STLs (each shows up as it arrives)
  let done = 0, failed = [];
  let fitted = false;
  const loads = items.map(async (it) => {
    try {
      const g = await loader.loadAsync(it.url);
      if (disposed) { g.dispose(); return; }
      g.computeVertexNormals();
      g.computeBoundingBox();
      it.box = g.boundingBox.clone();
      it.mesh = new THREE.Mesh(g, it.material);
      world.add(it.mesh);
    } catch (err) {
      failed.push(`${it.name}: ${err.message || err}`);
    }
    done++;
    if (disposed) return;
    status.textContent = `Loading ${done} of ${items.length}…`;
    paintList();
    place();
    if (!fitted && items.filter((x) => x.visible).every((x) => x.mesh || failed.length)) { fit(); fitted = true; }
  });
  Promise.all(loads).then(() => {
    if (disposed) return;
    if (failed.length) {
      status.textContent = `Couldn't open ${failed.join("; ")}`;
      status.setAttribute("role", "alert");
    } else status.remove();
    place();
    fit();
    if (selected) select(selected);
  });
  return dlg;
}
