// Three.js STL viewer (spin with mouse / touch) and an off-screen renderer that
// makes card thumbnails for STLs that have no picture yet.
import * as THREE from "three";
import { deposition, readFeatures } from "./deposition.js";
import { STLLoader } from "three/addons/STLLoader.js";
import { OrbitControls } from "three/addons/OrbitControls.js";

const loader = new STLLoader();

function cssVar(name, fallback) {
  const v = getComputedStyle(document.documentElement).getPropertyValue(name).trim();
  return v || fallback;
}

function prepareGeometry(geometry) {
  // STLs are Z-up; three.js is Y-up.
  geometry.rotateX(-Math.PI / 2);
  geometry.computeBoundingBox();
  const box = geometry.boundingBox;
  const center = new THREE.Vector3();
  box.getCenter(center);
  geometry.translate(-center.x, -box.min.y, -center.z); // sit on the bed, centred
  geometry.computeBoundingBox();
  // Always from the triangles: some STLs (merged or exported by some tools)
  // store all-zero facet normals, which light as solid black.
  geometry.computeVertexNormals();
  const size = new THREE.Vector3();
  geometry.boundingBox.getSize(size);
  return size;
}

// ---------------------------------------------------------------- print orientation
// A rotation is 9 numbers, a 3x3 matrix row by row (p' = R p), in the STL's
// own Z-up coordinates: the same as the server saves (app/orientation.py).
export const IDENTITY3 = [1, 0, 0, 0, 1, 0, 0, 0, 1];

export function mulM(a, b) {
  const out = [];
  for (let r = 0; r < 3; r++) for (let c = 0; c < 3; c++) {
    out.push(a[r * 3] * b[c] + a[r * 3 + 1] * b[3 + c] + a[r * 3 + 2] * b[6 + c]);
  }
  return out.map((v) => Math.round(v * 1e9) / 1e9 + 0);
}

/** A quarter (or any) turn about the bed's X or Y axis (or Z, turning it on the bed). */
export function turnM(axis, deg) {
  const t = (deg * Math.PI) / 180, c = Math.round(Math.cos(t) * 1e12) / 1e12, s = Math.round(Math.sin(t) * 1e12) / 1e12;
  if (axis === "x") return [1, 0, 0, 0, c, -s, 0, s, c];
  if (axis === "y") return [c, 0, s, 0, 1, 0, -s, 0, c];
  return [c, -s, 0, s, c, 0, 0, 0, 1];
}

/** The smallest turn that points unit vector d straight down at the bed. */
export function downM(d) {
  const [x, y, z] = d;
  const c = -z;
  if (c > 1 - 1e-9) return IDENTITY3.slice();
  if (c < -1 + 1e-9) return [1, 0, 0, 0, -1, 0, 0, 0, -1];
  const s = Math.hypot(x, y), ax = -y / s, ay = x / s, k = 1 - c;
  return [c + ax * ax * k, ax * ay * k, ay * s,
    ay * ax * k, c + ay * ay * k, -ax * s,
    -ay * s, ax * s, c];
}

export const isIdentity = (m) => !m || m.every((v, i) => Math.abs(v - IDENTITY3[i]) < 1e-9);

function orientGeometry(geometry, m) {
  if (isIdentity(m)) return;
  const m4 = new THREE.Matrix4().set(m[0], m[1], m[2], 0, m[3], m[4], m[5], 0, m[6], m[7], m[8], 0, 0, 0, 0, 1);
  geometry.applyMatrix4(m4);
}

function buildScene(color) {
  const scene = new THREE.Scene();
  scene.add(new THREE.HemisphereLight(0xffffff, 0x8a7a66, 2.2));
  const key = new THREE.DirectionalLight(0xffffff, 2.2);
  key.position.set(1, 2, 1.4);
  scene.add(key);
  const rim = new THREE.DirectionalLight(0xffffff, 0.8);
  rim.position.set(-1.5, 0.6, -1);
  scene.add(rim);
  const material = new THREE.MeshStandardMaterial({ color, roughness: 0.55, metalness: 0.05 });
  return { scene, material, key };
}

function frameCamera(camera, size, controls) {
  const radius = size.length() * 0.5 || 10; // bounding-sphere radius
  const dist = radius / Math.sin((camera.fov * Math.PI) / 360) * 1.05;
  const target = new THREE.Vector3(0, size.y / 2, 0);
  camera.position.set(target.x + dist * 0.75, target.y + dist * 0.55, target.z + dist * 0.85);
  camera.near = dist / 100;
  camera.far = dist * 100;
  camera.updateProjectionMatrix();
  camera.lookAt(target);
  if (controls) {
    controls.target.copy(target);
    controls.update();
  }
  return { radius, dist };
}

export function createViewer(container, { color = "#e9a23b", onInfo, onFace } = {}) {
  const renderer = new THREE.WebGLRenderer({ antialias: true, alpha: true });
  renderer.setPixelRatio(Math.min(window.devicePixelRatio, 2));
  container.appendChild(renderer.domElement);

  const { scene, material } = buildScene(new THREE.Color(color));
  const camera = new THREE.PerspectiveCamera(35, 1, 0.1, 10000);
  const controls = new OrbitControls(camera, renderer.domElement);
  controls.enableDamping = true;
  controls.autoRotateSpeed = 1.5;
  controls.addEventListener("start", () => (controls.autoRotate = false));

  let mesh = null;
  let grid = null;
  let frame = 0;
  let disposed = false;

  function resize() {
    const w = container.clientWidth || 400;
    const h = container.clientHeight || 300;
    renderer.setSize(w, h, false);
    camera.aspect = w / h;
    camera.updateProjectionMatrix();
  }
  const ro = new ResizeObserver(resize);
  ro.observe(container);
  resize();

  function tick() {
    if (disposed) return;
    frame = requestAnimationFrame(tick);
    controls.update();
    renderer.render(scene, camera);
  }
  tick();

  // Other parts shown with the main STL (ticked on the model page), each in
  // its own colour, placed as in their files.
  let extras = [];      // meshes
  let extraBases = [];  // geometries as loaded
  const EXTRA_COLOURS = ["#4f9ee8", "#f2f2f2", "#58c27d", "#e85d5d", "#a77be0", "#f2c94c", "#3cc7c0"];
  function clearMeshes() {
    if (mesh) { scene.remove(mesh); mesh.geometry.dispose(); mesh = null; }
    for (const m of extras) { scene.remove(m); m.geometry.dispose(); m.material.dispose(); }
    extras = [];
    if (grid) { scene.remove(grid); grid.geometry.dispose(); grid = null; }
  }
  function clear() { clearMeshes(); }

  let lastSize = null;
  let base = null; // the STL as loaded (its own coordinates), to turn for printing
  async function load(url, orientation = null, extraUrls = []) {
    clear();
    const [geometry, ...more] = await Promise.all([url, ...extraUrls].map((u) => loader.loadAsync(u)));
    if (disposed) { geometry.dispose(); more.forEach((g) => g.dispose()); return; }
    base?.dispose();
    extraBases.forEach((g) => g.dispose());
    base = geometry.clone();
    extraBases = more;
    return show(geometry, orientation, true);
  }

  /** Show the pieces of a mesh blob (see slicer objects.mesh_blob), each in its own colour. */
  function loadBlob(buffer, orientation = null) {
    clear();
    const dv = new DataView(buffer);
    const n = dv.getUint32(0, true);
    let off = 4;
    const geos = [];
    for (let i = 0; i < n; i++) {
      const t = dv.getUint32(off, true);
      off += 4;
      const pos = new Float32Array(buffer.slice(off, off + t * 36));
      off += t * 36;
      const g = new THREE.BufferGeometry();
      g.setAttribute("position", new THREE.BufferAttribute(pos, 3));
      geos.push(g);
    }
    if (!geos.length) return null;
    base?.dispose();
    extraBases.forEach((g) => g.dispose());
    base = geos[0].clone();
    extraBases = geos.slice(1);
    return show(geos[0], orientation, true);
  }

  function show(geometry, orientation, reframe) {
    clearMeshes();
    const geos = [geometry, ...extraBases.map((g) => g.clone())];
    let size;
    if (geos.length === 1) {
      orientGeometry(geometry, orientation);
      size = prepareGeometry(geometry);
    } else {
      // One shared shift for every part, so they keep their places.
      const box = new THREE.Box3();
      for (const g of geos) {
        orientGeometry(g, orientation);
        g.rotateX(-Math.PI / 2);
        g.computeBoundingBox();
        box.union(g.boundingBox);
      }
      const center = new THREE.Vector3();
      box.getCenter(center);
      for (const g of geos) {
        g.translate(-center.x, -box.min.y, -center.z);
        g.computeBoundingBox();
        g.computeVertexNormals();
      }
      size = new THREE.Vector3();
      box.getSize(size);
    }
    lastSize = size;
    mesh = new THREE.Mesh(geos[0], material);
    scene.add(mesh);
    geos.slice(1).forEach((g, i) => {
      const m = new THREE.Mesh(g, new THREE.MeshStandardMaterial({ color: EXTRA_COLOURS[i % EXTRA_COLOURS.length], roughness: 0.55, metalness: 0.05 }));
      scene.add(m);
      extras.push(m);
    });
    const span = Math.max(size.x, size.z, 40) * 1.6;
    const step = span > 300 ? 50 : 10;
    const cells = Math.ceil(span / step);
    grid = new THREE.GridHelper(cells * step, cells, cssVar("--ink-2", "#888"), cssVar("--line", "#ccc"));
    grid.material.transparent = true;
    grid.material.opacity = 0.6;
    scene.add(grid);
    if (reframe) {
      frameCamera(camera, size, controls);
      controls.autoRotate = true;
    } else {
      // keep the camera where it is, just aim at the model's new middle
      controls.target.set(0, size.y / 2, 0);
      controls.update();
    }
    const count = (g) => (g.index ? g.index.count / 3 : g.attributes.position.count / 3);
    const tris = geos.reduce((n, g) => n + count(g), 0);
    onInfo?.({ x: size.x, y: size.z, z: size.y, triangles: tris, parts: geos.length });
    return size;
  }

  // "Lay face flat": click a face; onFace gets its outward normal in the
  // turned STL's coordinates (Z up). A drag still turns the camera.
  let picking = false;
  let downAt = null;
  const ray = new THREE.Raycaster();
  renderer.domElement.addEventListener("pointerdown", (e) => { downAt = [e.clientX, e.clientY]; });
  renderer.domElement.addEventListener("pointerup", (e) => {
    if (!picking || !mesh || !downAt || Math.hypot(e.clientX - downAt[0], e.clientY - downAt[1]) > 5) return;
    const r = renderer.domElement.getBoundingClientRect();
    ray.setFromCamera(new THREE.Vector2(((e.clientX - r.left) / r.width) * 2 - 1, -((e.clientY - r.top) / r.height) * 2 + 1), camera);
    const hit = ray.intersectObject(mesh)[0];
    if (!hit?.face) return;
    const n = hit.face.normal; // three.js is Y-up: (x, y, z) here is (x, -z, y) in the STL
    onFace?.([n.x, -n.z, n.y].map((v) => v / Math.hypot(n.x, n.y, n.z)));
  });

  return {
    load,
    loadBlob,
    /** Show the STL turned by a rotation (9 numbers) or as the file is (null). */
    setOrientation(m) { if (base) show(base.clone(), m, false); },
    setPicking(on) {
      picking = !!on;
      renderer.domElement.style.cursor = picking ? "crosshair" : "";
      if (picking) controls.autoRotate = false;
    },
    resetView() { if (lastSize) frameCamera(camera, lastSize, controls); },
    toggleSpin() { controls.autoRotate = !controls.autoRotate; return controls.autoRotate; },
    setColor(c) { material.color.set(c); },
    /** Colours of the extra parts, in the order load() got them. */
    extraColours: () => extras.map((m) => "#" + m.material.color.getHexString()),
    dispose() {
      disposed = true;
      cancelAnimationFrame(frame);
      ro.disconnect();
      clear();
      base?.dispose();
      extraBases.forEach((g) => g.dispose());
      controls.dispose();
      material.dispose();
      renderer.dispose();
      renderer.domElement.remove();
    },
  };
}

// ---------------------------------------------------------------- thumbnails
let thumbRenderer = null;
let queue = Promise.resolve();

export function renderThumbnail(url, color = "#e9a23b", px = 384) {
  return renderGeometry(() => loader.loadAsync(url), color, px);
}

// A project 3MF without a plate picture: its pieces from
// /api/slicer/objects/mesh (uint32 count, then per piece uint32 triangles and
// 9 float32 each, mm, Z up) drawn as one model.
export function renderMeshThumbnail(buffer, color = "#e9a23b", px = 384) {
  return renderGeometry(async () => {
    const dv = new DataView(buffer);
    let off = 0;
    const count = dv.getUint32(off, true); off += 4;
    const parts = [];
    let total = 0;
    for (let i = 0; i < count; i++) {
      const n = dv.getUint32(off, true); off += 4;
      parts.push(new Float32Array(buffer.slice(off, off + n * 36)));
      off += n * 36;
      total += n * 9;
    }
    if (!total) throw new Error("no triangles");
    const pos = new Float32Array(total);
    let k = 0;
    for (const p of parts) { pos.set(p, k); k += p.length; }
    const g = new THREE.BufferGeometry();
    g.setAttribute("position", new THREE.BufferAttribute(pos, 3));
    return g;
  }, color, px);
}

function renderGeometry(getGeometry, color, px) {
  // Serialise: one off-screen WebGL context, one model at a time.
  const job = queue.then(async () => {
    if (!thumbRenderer) {
      thumbRenderer = new THREE.WebGLRenderer({ antialias: true, alpha: true, preserveDrawingBuffer: true });
    }
    thumbRenderer.setPixelRatio(1);
    thumbRenderer.setSize(px, px, false);
    const geometry = await getGeometry();
    const size = prepareGeometry(geometry);
    const { scene, material } = buildScene(new THREE.Color(color));
    const mesh = new THREE.Mesh(geometry, material);
    scene.add(mesh);
    const camera = new THREE.PerspectiveCamera(30, 1, 0.1, 10000);
    frameCamera(camera, size);
    thumbRenderer.setClearColor(0x000000, 0);
    thumbRenderer.render(scene, camera);
    const blob = await new Promise((res) => thumbRenderer.domElement.toBlob(res, "image/png"));
    geometry.dispose();
    material.dispose();
    return blob;
  });
  queue = job.catch(() => {});
  return job;
}

// ---------------------------------------------------------------- build set picture
// All the pieces of a build set laid out side by side (each copy), one colour
// per file, rendered to an image. Geometries are kept so sets sharing files
// (most of them) only download each STL once.
const setGeoms = new Map();
function setGeometry(url) {
  if (!setGeoms.has(url)) {
    setGeoms.set(url, loader.loadAsync(url).then((g) => { const size = prepareGeometry(g); g.computeVertexNormals(); return { g, size }; }));
  }
  return setGeoms.get(url);
}

/** parts: [{url, qty, color}] -> PNG blob of the pieces laid out on a bed. */
export function renderSet(parts, { width = 640, height = 400 } = {}) {
  const job = queue.then(async () => {
    if (!thumbRenderer) {
      thumbRenderer = new THREE.WebGLRenderer({ antialias: true, alpha: true, preserveDrawingBuffer: true });
    }
    thumbRenderer.setPixelRatio(1);
    thumbRenderer.setSize(width, height, false);
    const loaded = await Promise.all(parts.map(async (p) => ({ ...p, ...(await setGeometry(p.url)) })));
    // Biggest first, shelf-packed in rows about as wide as the set is deep.
    const pieces = loaded.flatMap((p) => Array.from({ length: Math.max(1, p.qty) }, () => p))
      .sort((a, b) => b.size.x * b.size.z - a.size.x * a.size.z);
    const gap = Math.max(4, Math.max(...pieces.map((p) => Math.max(p.size.x, p.size.z))) * 0.06);
    const area = pieces.reduce((n, p) => n + (p.size.x + gap) * (p.size.z + gap), 0);
    const rowWidth = Math.max(Math.sqrt(area) * 1.5, ...pieces.map((p) => p.size.x + gap));
    const { scene, key } = buildScene(new THREE.Color("#e9a23b"));
    const mats = [];
    let x = 0; let z = 0; let rowDepth = 0; let maxX = 0; let maxY = 0;
    for (const p of pieces) {
      if (x > 0 && x + p.size.x > rowWidth) { x = 0; z += rowDepth + gap; rowDepth = 0; }
      const mat = new THREE.MeshStandardMaterial({ color: new THREE.Color(p.color || "#e9a23b"), roughness: 0.55, metalness: 0.05 });
      mats.push(mat);
      const mesh = new THREE.Mesh(p.g, mat);
      mesh.position.set(x + p.size.x / 2, 0, z + p.size.z / 2);
      scene.add(mesh);
      x += p.size.x + gap;
      maxX = Math.max(maxX, x - gap);
      maxY = Math.max(maxY, p.size.y);
      rowDepth = Math.max(rowDepth, p.size.z);
    }
    const depth = z + rowDepth;
    scene.position.set(-maxX / 2, 0, -depth / 2);
    const size = new THREE.Vector3(maxX, maxY, depth);
    const camera = new THREE.PerspectiveCamera(30, width / height, 0.1, 100000);
    const radius = Math.max(size.x, size.z, size.y) * (pieces.length > 1 ? 0.46 : 0.6) || 10;
    const dist = radius / Math.sin((camera.fov * Math.PI) / 360);
    camera.position.set(dist * 0.1, dist * 0.78, dist * 0.62);
    camera.near = dist / 100;
    camera.far = dist * 100;
    camera.updateProjectionMatrix();
    camera.lookAt(0, 0, 0);
    key.position.set(0.6, 2, 1.2);
    thumbRenderer.setClearColor(0x000000, 0);
    thumbRenderer.render(scene, camera);
    const blob = await new Promise((res) => thumbRenderer.domElement.toBlob(res, "image/png"));
    mats.forEach((m) => m.dispose());
    return blob;
  });
  queue = job.catch(() => {});
  return job;
}

// ---------------------------------------------------------------- per-object preview
// Shows the pieces of a model (from /api/slicer/objects/mesh), each in the
// colour of the filament it will print with. Click a piece to pick it.
export function createPartsViewer(container, buffer, { onPick, onLook, bed = null } = {}) {
  const dv = new DataView(buffer);
  let off = 0;
  const count = dv.getUint32(off, true); off += 4;
  const geos = [];
  for (let i = 0; i < count; i++) {
    const n = dv.getUint32(off, true); off += 4;
    const src = new Float32Array(buffer.slice(off, off + n * 36)); off += n * 36;
    // Z-up mm -> three.js Y-up
    const pos = new Float32Array(src.length);
    for (let k = 0; k < src.length; k += 3) { pos[k] = src[k]; pos[k + 1] = src[k + 2]; pos[k + 2] = -src[k + 1]; }
    const g = new THREE.BufferGeometry();
    g.setAttribute("position", new THREE.BufferAttribute(pos, 3));
    g.computeVertexNormals();
    g.computeBoundingBox();
    geos.push(g);
  }
  const box = new THREE.Box3();
  geos.forEach((g) => box.union(g.boundingBox));
  const center = new THREE.Vector3();
  box.getCenter(center);
  geos.forEach((g) => g.translate(-center.x, -box.min.y, -center.z));
  const size = new THREE.Vector3();
  box.getSize(size);

  const renderer = new THREE.WebGLRenderer({ antialias: true, alpha: true });
  renderer.setPixelRatio(Math.min(window.devicePixelRatio, 2));
  container.appendChild(renderer.domElement);
  const { scene } = buildScene(new THREE.Color("#999"));
  const under = new THREE.DirectionalLight(0xffffff, 1.6);  // lights the underside view
  under.position.set(0.6, -2, 1.1);
  scene.add(under);
  const camera = new THREE.PerspectiveCamera(35, 1, 0.1, 10000);
  const controls = new OrbitControls(camera, renderer.domElement);
  controls.enableDamping = true;
  const meshes = geos.map((g, i) => {
    const m = new THREE.Mesh(g, new THREE.MeshStandardMaterial({ color: "#999", roughness: 0.55, metalness: 0.05, transparent: true }));
    m.userData.index = i;
    scene.add(m);
    return m;
  });
  // The build plate, when known: a plate-sized slab with a 10 mm grid, the
  // model in the middle (the slicer centres / arranges it the same way).
  let grid, plate = null;
  if (bed) {
    const [bw, bd] = bed;
    plate = new THREE.Mesh(new THREE.BoxGeometry(bw, 1, bd),
      new THREE.MeshStandardMaterial({ color: "#2e2e30", roughness: 0.9 }));  // dark like a PEI plate
    plate.position.y = -0.55;
    scene.add(plate);
    grid = new THREE.GridHelper(Math.max(bw, bd), Math.round(Math.max(bw, bd) / 10), "#777", "#4a4a4c");
    grid.scale.set(bw / Math.max(bw, bd), 1, bd / Math.max(bw, bd));
  } else {
    const span = Math.max(size.x, size.z, 40) * 1.6;
    const step = span > 300 ? 50 : 10;
    const cells = Math.ceil(span / step);
    grid = new THREE.GridHelper(cells * step, cells, cssVar("--ink-2", "#888"), cssVar("--line", "#ccc"));
  }
  grid.material.transparent = true;
  grid.material.opacity = 0.5;
  scene.add(grid);
  // Frame the model, but show enough of the plate to judge its size on it.
  const view = bed ? new THREE.Vector3(Math.max(size.x, bed[0] * 0.3), size.y, Math.max(size.z, bed[1] * 0.3)) : size;
  frameCamera(camera, view, controls);
  const homeCam = camera.position.clone();
  const cube = viewCube(container, camera, controls, (side) => { look(side); onLook?.(side); });

  function resize() {
    const w = container.clientWidth || 400;
    const h = container.clientHeight || 240;
    renderer.setSize(w, h, false);
    camera.aspect = w / h;
    camera.updateProjectionMatrix();
  }
  const ro = new ResizeObserver(resize);
  ro.observe(container);
  resize();
  let frame = 0, disposed = false;
  (function tick() {
    if (disposed) return;
    frame = requestAnimationFrame(tick);
    controls.update();
    // Looking from under the bed: drop the plate and grid so the
    // underside (face-down text, inlays) shows and can be clicked.
    const below = camera.position.y < controls.target.y - 0.01 && camera.position.y < 0;
    if (plate) plate.visible = !below;
    grid.visible = !below;
    renderer.render(scene, camera);
    cube.draw();
  })();

  // Pieces nothing can see from above: inlays printed face down under
  // another piece (text in the bottom of a coaster). Candidates sit inside
  // a taller piece's footprint; rays straight down then confirm no part of
  // them is the first thing hit.
  function covered() {
    scene.updateMatrixWorld(true);
    const boxes = meshes.map((m) => new THREE.Box3().setFromObject(m));
    const down = new THREE.Raycaster();
    const dir = new THREE.Vector3(0, -1, 0);
    const out = [];
    meshes.forEach((m, i) => {
      if (!m.visible) return;
      const b = boxes[i];
      const over = meshes.filter((o, j) => j !== i && o.visible && boxes[j].max.y > b.max.y + 0.01
        && boxes[j].min.x <= b.min.x + 0.01 && boxes[j].max.x >= b.max.x - 0.01
        && boxes[j].min.z <= b.min.z + 0.01 && boxes[j].max.z >= b.max.z - 0.01);
      if (!over.length) return;
      const N = 10, top = Math.max(...over.map((o) => boxes[meshes.indexOf(o)].max.y)) + 5;
      let seenUnder = false;
      for (let a = 0; a < N; a++) {
        for (let c = 0; c < N; c++) {
          const x = b.min.x + ((a + 0.5) / N) * (b.max.x - b.min.x);
          const z = b.min.z + ((c + 0.5) / N) * (b.max.z - b.min.z);
          down.set(new THREE.Vector3(x, top, z), dir);
          const hit = down.intersectObjects([m, ...over], false)[0];
          if (!hit) continue;
          if (hit.object === m) return;  // part of it shows from above
          if (down.intersectObject(m, false).length) seenUnder = true;
        }
      }
      if (seenUnder) out.push(i);
    });
    return out;
  }
  // Swing the camera to look from above (the usual) or from under the bed.
  // "above"/"below" are angled 3D views; top, bottom, front, back, left and
  // right look straight at that side (front = the bed's front edge).
  function look(where) {
    const t = controls.target;
    const p = homeCam.clone().sub(t);
    const d = p.length() * 0.8, e = d * 0.002;  // a hair off the pole keeps the orbit steady
    const sides = { top: [0, d, e], bottom: [0, -d, e], front: [0, 0, d], back: [0, 0, -d], left: [-d, 0, 0], right: [d, 0, 0] };
    if (where === "below") p.set(p.x * 0.45, -Math.abs(p.y) * 0.95, p.z * 0.45);
    else if (sides[where]) p.set(...sides[where]);
    camera.position.copy(t).add(p);
    camera.lookAt(t);
    controls.update();
  }

  // A click (not a drag) picks the piece under the pointer.
  const ray = new THREE.Raycaster();
  let down = null;
  const el = renderer.domElement;
  el.addEventListener("pointerdown", (e) => (down = [e.clientX, e.clientY]));
  el.addEventListener("pointerup", (e) => {
    if (!down || Math.hypot(e.clientX - down[0], e.clientY - down[1]) > 5) return;
    const r = el.getBoundingClientRect();
    ray.setFromCamera(new THREE.Vector2(((e.clientX - r.left) / r.width) * 2 - 1, -((e.clientY - r.top) / r.height) * 2 + 1), camera);
    const hit = ray.intersectObjects(meshes.filter((m) => m.visible), false)[0];
    if (hit) onPick?.(hit.object.userData.index);
  });

  let lit = null;
  function paint(colours) {
    meshes.forEach((m, i) => {
      const off = colours[i] === null;  // left off the plate: a faint ghost you can still click
      m.material.color.set(off ? "#999" : colours[i] || "#999");
      m.material.opacity = off ? 0.12 : lit === null || lit === i ? 1 : 0.18;
      m.material.depthWrite = !off && (lit === null || lit === i);
      m.material.emissive.set(lit === i ? "#333" : "#000");
    });
  }
  // Lay groups of pieces out side by side, the way the slicer arranges
  // separate objects; null puts everything back where the file has it.
  const home = geos.map(() => new THREE.Vector3());
  let clones = [];
  // ``places`` (copies): {c, g, x, y} per group per copy, centres in mm from
  // the middle of the bed; copy 0 moves the pieces, later copies are clones.
  function layout(groups, places = null) {
    clones.forEach((m) => scene.remove(m));
    clones = [];
    meshes.forEach((m, i) => m.position.copy(home[i]));
    if (!groups) return;
    const order = [...new Set(groups)];
    const boxes = order.map((g) => {
      const b = new THREE.Box3();
      meshes.forEach((m, i) => { if (groups[i] === g && m.visible) b.union(m.geometry.boundingBox); });
      return b;
    });
    if (places) {
      for (const p of places) {
        const b = boxes[order.indexOf(p.g)];
        if (!b || b.isEmpty()) continue;
        const dx = p.x - (b.min.x + b.max.x) / 2, dz = -p.y - (b.min.z + b.max.z) / 2, dy = -b.min.y;
        meshes.forEach((m, i) => {
          if (groups[i] !== p.g) return;
          let t = m;
          if (p.c > 0) {
            t = new THREE.Mesh(m.geometry, m.material);  // same colour as the original
            t.raycast = () => {};
            t.userData = { index: i, copy: p.c };
            t.visible = m.visible;
            scene.add(t);
            clones.push(t);
          }
          t.position.set(dx, dy, dz);
        });
      }
      return;
    }
    const gap = 8;
    const widths = boxes.map((b) => (b.isEmpty() ? 0 : b.max.x - b.min.x));
    const total = widths.reduce((a, w) => a + w, 0) + gap * Math.max(0, widths.filter(Boolean).length - 1);
    let x = -total / 2;
    order.forEach((g, k) => {
      const b = boxes[k];
      if (b.isEmpty()) return;
      const dx = x - b.min.x, dz = -(b.min.z + b.max.z) / 2, dy = -b.min.y;
      meshes.forEach((m, i) => { if (groups[i] === g) m.position.set(dx, dy, dz); });
      x += widths[k] + gap;
    });
  }
  // Brim: a flat translucent ring on the bed around each object (and copy),
  // drawn from its first-layer outline, in the colour it prints with.
  // spec: {kind, width, gap, ears} or null; groups: which pieces form one object.
  let brims = [];
  function setBrim(spec, groups) {
    brims.forEach((b) => { scene.remove(b); b.geometry.dispose(); b.material.dispose(); });
    brims = [];
    if (!spec || !(spec.width > 0) || !groups) return;
    const sets = new Map();
    [...meshes, ...clones].forEach((m) => {
      const i = m.userData.index;
      const g = groups[i];
      if (!m.visible || g === undefined || g === "off" || last[i] === null) return;
      const key = `${g}|${m.userData.copy || 0}`;
      const pts = footprintOf(m);
      if (!pts.length) return;
      const s = sets.get(key) || sets.set(key, { pts: [], colour: last[i] || "#999" }).get(key);
      for (const [x, z] of pts) s.pts.push([x + m.position.x, z + m.position.z]);
    });
    for (const { pts, colour } of sets.values()) {
      const hull = convexHull(pts);
      if (hull.length < 3) continue;
      const mat = new THREE.MeshBasicMaterial({ color: colour, transparent: true, opacity: 0.45, side: THREE.DoubleSide, depthWrite: false });
      let geo;
      if (spec.kind === "brim_ears") {
        geo = earsGeometry(hull, spec);
      } else {
        const shape = new THREE.Shape(grow(hull, spec.gap + spec.width).map(([x, z]) => new THREE.Vector2(x, z)));
        shape.holes.push(new THREE.Path(grow(hull, spec.gap).map(([x, z]) => new THREE.Vector2(x, z)).reverse()));
        geo = new THREE.ShapeGeometry(shape);
      }
      if (!geo) { mat.dispose(); continue; }
      geo.rotateX(Math.PI / 2);  // shape x/y -> bed x/z
      const b = new THREE.Mesh(geo, mat);
      b.position.y = 0.06;
      b.renderOrder = -1;
      b.raycast = () => {};
      scene.add(b);
      brims.push(b);
    }
  }
  // Scale (x, y, z on the bed's axes): each group of pieces about the middle
  // of its footprint, bottom on the bed, the way the slicer scales objects.
  const orig = geos.map((g) => g.attributes.position.array.slice());
  const origBoxes = geos.map((g) => g.boundingBox.clone());
  let scaleKey = JSON.stringify([[1, 1, 1], null]);
  function setScale(s, groups) {
    const key = JSON.stringify([s, groups || null]);
    if (key === scaleKey) return;
    scaleKey = key;
    const [sx, sy, sz] = s;
    const boxes = new Map();
    geos.forEach((g, i) => {
      const k = groups ? groups[i] : 0;
      (boxes.get(k) || boxes.set(k, new THREE.Box3()).get(k)).union(origBoxes[i]);
    });
    geos.forEach((g, i) => {
      const b = boxes.get(groups ? groups[i] : 0);
      const cx = (b.min.x + b.max.x) / 2, cz = (b.min.z + b.max.z) / 2, y0 = b.min.y;
      const src = orig[i], pos = g.attributes.position.array;
      // three.js: x = bed x, y = up (z), z = -bed y
      for (let k = 0; k < src.length; k += 3) {
        pos[k] = cx + (src[k] - cx) * sx;
        pos[k + 1] = y0 + (src[k + 1] - y0) * sz;
        pos[k + 2] = cz + (src[k + 2] - cz) * sy;
      }
      g.attributes.position.needsUpdate = true;
      g.computeVertexNormals();
      g.computeBoundingBox();
      g.computeBoundingSphere();
      g.userData.footprints = null;  // brim outline cache
    });
  }
  let last = [];
  return {
    layout,
    setBrim,
    setScale,
    setColours(colours) { last = colours; paint(colours); },
    highlight(i) { lit = i ?? null; paint(last); },
    covered,
    look,
    show(visible) { meshes.forEach((m, i) => (m.visible = visible[i] !== false)); },
    dispose() {
      disposed = true;
      cancelAnimationFrame(frame);
      ro.disconnect();
      controls.dispose();
      meshes.forEach((m) => { m.geometry.dispose(); m.material.dispose(); });
      brims.forEach((b) => { b.geometry.dispose(); b.material.dispose(); });
      grid.geometry.dispose();
      cube.dispose();
      if (plate) { plate.geometry.dispose(); plate.material.dispose(); }
      renderer.dispose();
      el.remove();
    },
  };
}

// ---------------------------------------------------------------- view cube
// A small cube in the preview's corner that turns with the camera, like the
// one in CAD programs. Click a face to look straight at that side.
const CUBE_FACES = ["right", "left", "top", "bottom", "front", "back"];  // BoxGeometry face order: +x -x +y -y +z -z
function faceTexture(label, hot) {
  const c = document.createElement("canvas");
  c.width = c.height = 128;
  const g = c.getContext("2d");
  g.fillStyle = hot ? "#e07b4c" : "#9aa0a8";
  g.fillRect(0, 0, 128, 128);
  g.strokeStyle = "#3d4249";
  g.lineWidth = 6;
  g.strokeRect(3, 3, 122, 122);
  g.fillStyle = hot ? "#fff" : "#1d2024";
  g.font = "bold 34px system-ui, sans-serif";
  g.textAlign = "center";
  g.textBaseline = "middle";
  g.fillText(label, 64, 66);
  const t = new THREE.CanvasTexture(c);
  t.colorSpace = THREE.SRGBColorSpace;
  return t;
}
function viewCube(container, camera, controls, onSide) {
  const size = 100;
  const r = new THREE.WebGLRenderer({ antialias: true, alpha: true });
  r.setPixelRatio(Math.min(window.devicePixelRatio, 2));
  r.setSize(size, size, false);
  const el = r.domElement;
  el.className = "view-cube";
  el.title = "Click a side to look straight at it";
  container.appendChild(el);
  const scene = new THREE.Scene();
  const cam = new THREE.PerspectiveCamera(30, 1, 0.1, 100);
  const labels = CUBE_FACES.map((f) => f[0].toUpperCase() + f.slice(1));
  const plain = labels.map((l) => faceTexture(l, false));
  const hot = labels.map((l) => faceTexture(l, true));
  const mats = plain.map((t) => new THREE.MeshBasicMaterial({ map: t }));
  const box = new THREE.Mesh(new THREE.BoxGeometry(2, 2, 2), mats);
  scene.add(box);
  const ray = new THREE.Raycaster();
  let over = -1;
  const faceAt = (e) => {
    const b = el.getBoundingClientRect();
    ray.setFromCamera(new THREE.Vector2(((e.clientX - b.left) / b.width) * 2 - 1, -((e.clientY - b.top) / b.height) * 2 + 1), cam);
    const hit = ray.intersectObject(box, false)[0];
    return hit ? hit.face.materialIndex : -1;
  };
  const setOver = (i) => {
    if (i === over) return;
    if (over >= 0) mats[over].map = plain[over];
    over = i;
    if (over >= 0) mats[over].map = hot[over];
    el.style.cursor = over >= 0 ? "pointer" : "default";
  };
  el.addEventListener("pointermove", (e) => setOver(faceAt(e)));
  el.addEventListener("pointerleave", () => setOver(-1));
  el.addEventListener("click", (e) => { const i = faceAt(e); if (i >= 0) onSide(CUBE_FACES[i]); });
  const dir = new THREE.Vector3();
  return {
    draw() {
      dir.copy(camera.position).sub(controls.target).normalize().multiplyScalar(7.5);
      cam.position.copy(dir);
      cam.up.copy(camera.up);
      cam.lookAt(0, 0, 0);
      r.render(scene, cam);
    },
    dispose() {
      box.geometry.dispose();
      mats.forEach((m) => m.dispose());
      [...plain, ...hot].forEach((t) => t.dispose());
      r.dispose();
      el.remove();
    },
  };
}

// ---------------------------------------------------------------- brim outline helpers
const FIRST_LAYER = 0.3;  // mm: what touches the bed (first layer) gets the brim
// Where a piece meets the bed: points (x, z, local to the mesh) of its
// cross-section at first-layer height, cached per geometry and height.
function footprintOf(mesh) {
  const g = mesh.geometry;
  const h = FIRST_LAYER - mesh.position.y;
  if (!g.boundingBox || g.boundingBox.min.y > h) return [];
  const key = Math.round(h * 100);
  const cache = g.userData.footprints || (g.userData.footprints = new Map());
  if (cache.has(key)) return cache.get(key);
  const p = g.attributes.position.array;
  const raw = [];
  for (let t = 0; t + 8 < p.length; t += 9) {
    const ys = [p[t + 1], p[t + 4], p[t + 7]];
    if (ys[0] > h && ys[1] > h && ys[2] > h) continue;
    for (let a = 0; a < 3; a++) {
      const b = (a + 1) % 3;
      const ya = ys[a], yb = ys[b];
      if (ya <= h) raw.push([p[t + a * 3], p[t + a * 3 + 2]]);
      if ((ya - h) * (yb - h) < 0) {
        const f = (h - ya) / (yb - ya);
        raw.push([p[t + a * 3] + f * (p[t + b * 3] - p[t + a * 3]), p[t + a * 3 + 2] + f * (p[t + b * 3 + 2] - p[t + a * 3 + 2])]);
      }
    }
  }
  const pts = convexHull(raw);  // only the outline matters, keep it small
  cache.set(key, pts);
  return pts;
}
/** Convex hull (monotone chain) of [x, z] points, counter-clockwise in x/z. */
export function convexHull(points) {
  const pts = points.slice().sort((a, b) => a[0] - b[0] || a[1] - b[1]);
  if (pts.length < 3) return pts;
  const cross = (o, a, b) => (a[0] - o[0]) * (b[1] - o[1]) - (a[1] - o[1]) * (b[0] - o[0]);
  const lower = [], upper = [];
  for (const p of pts) {
    while (lower.length >= 2 && cross(lower[lower.length - 2], lower[lower.length - 1], p) <= 0) lower.pop();
    lower.push(p);
  }
  for (let i = pts.length - 1; i >= 0; i--) {
    const p = pts[i];
    while (upper.length >= 2 && cross(upper[upper.length - 2], upper[upper.length - 1], p) <= 0) upper.pop();
    upper.push(p);
  }
  return lower.slice(0, -1).concat(upper.slice(0, -1));
}
/** A convex outline grown outward by r mm, with rounded corners. */
function grow(hull, r) {
  if (!(r > 0.01)) return hull;
  const ring = [];
  const n = 24;
  for (const [x, z] of hull) for (let k = 0; k < n; k++) ring.push([x + r * Math.cos((k / n) * 2 * Math.PI), z + r * Math.sin((k / n) * 2 * Math.PI)]);
  return convexHull(ring);
}
// Brim ears: a disc (radius = brim width) at each corner sharper than the max angle.
function earsGeometry(hull, { width, ears = 125 }) {
  const shapes = [];
  hull.forEach((p, i) => {
    const a = hull[(i + hull.length - 1) % hull.length], b = hull[(i + 1) % hull.length];
    const u = [a[0] - p[0], a[1] - p[1]], v = [b[0] - p[0], b[1] - p[1]];
    const cos = (u[0] * v[0] + u[1] * v[1]) / (Math.hypot(...u) * Math.hypot(...v) || 1);
    if ((Math.acos(Math.max(-1, Math.min(1, cos))) * 180) / Math.PI > ears) return;
    const s = new THREE.Shape();
    s.absarc(p[0], p[1], width, 0, Math.PI * 2, false);
    shapes.push(s);
  });
  return shapes.length ? new THREE.ShapeGeometry(shapes, 24) : null;
}

// ---------------------------------------------------------------- sliced toolpath preview
// Draws the extrusion lines of a sliced file (from /api/files/{id}/toolpath) on
// the build plate, each filament in the colour of the toolhead it prints with.
function parseToolpath(buffer, withLayers = false) {
  const dv = new DataView(buffer);
  if (String.fromCharCode(...new Uint8Array(buffer, 0, 4)) !== "PPTP") throw new Error("Not a toolpath");
  const [bx0, by0, bx1, by1] = [4, 8, 12, 16].map((o) => dv.getFloat32(o, true));
  const ntools = dv.getUint32(20, true);
  const cx = (bx0 + bx1) / 2, cy = (by0 + by1) / 2, bw = bx1 - bx0, bd = by1 - by0;
  let off = 24, maxZ = 1;
  const parts = [];
  let segments = 0;
  for (let t = 0; t < ntools; t++) {
    const tool = dv.getUint32(off, true), n = dv.getUint32(off + 4, true);
    off += 8;
    if (n > Math.floor((dv.byteLength - off) / 12)) throw new Error("Incomplete toolpath");
    const src = new Int16Array(buffer, off, n * 6);
    off += n * 12;
    segments += n;
    const pos = new Float32Array(n * 6);
    for (let k = 0; k < src.length; k += 3) {
      const z = src[k + 2] / 20;
      pos[k] = src[k] / 20 - cx; pos[k + 1] = z; pos[k + 2] = -(src[k + 1] / 20 - cy);
      if (z > maxZ) maxZ = z;
    }
    parts.push({ tool, pos });
  }
  const layers = withLayers ? readToolpathLayers(dv, off, segments, parts) : null;
  return { parts, bw, bd, maxZ, layers };
}

function toolpathTag(dv, off, tag) {
  return off + tag.length <= dv.byteLength &&
    [...tag].every((char, i) => dv.getUint8(off + i) === char.charCodeAt(0));
}

function readToolpathLayers(dv, off, segments, parts) {
  if (!toolpathTag(dv, off, "LYRS")) return null;
  const count = dv.getUint32(off + 4, true);
  const heightsStart = off + 8;
  const layersStart = heightsStart + count * 4;
  const sequenceTag = layersStart + segments * 4;
  if (sequenceTag > dv.byteLength) throw new Error("Incomplete toolpath layers");
  if (!count) return null;
  const heights = Float32Array.from({ length: count }, (_, i) => dv.getFloat32(heightsStart + i * 4, true));
  const counts = new Uint32Array(count);
  const sequenced = toolpathTag(dv, sequenceTag, "SEQS");
  if (sequenced && sequenceTag + 4 + segments * 4 > dv.byteLength) throw new Error("Incomplete toolpath sequence");

  let segment = 0;
  for (const part of parts) {
    // Bucket by layer, preserving each tool's extrusion order within a layer.
    // Both preview modes then use one contiguous draw range per tool.
    const length = part.pos.length / 6;
    const indexStart = layersStart + segment * 4;
    const sequenceStart = sequenceTag + 4 + segment * 4;
    const offsets = new Uint32Array(count + 1);
    for (let i = 0; i < length; i++) {
      const layer = dv.getUint32(indexStart + i * 4, true);
      if (layer >= count) throw new Error("Invalid toolpath layer");
      offsets[layer + 1]++;
      counts[layer]++;
    }
    for (let i = 1; i <= count; i++) offsets[i] += offsets[i - 1];
    const cursor = offsets.slice();
    const ordered = new Float32Array(part.pos.length);
    const sequence = sequenced ? new Uint32Array(length) : null;
    for (let i = 0; i < length; i++) {
      const layer = dv.getUint32(indexStart + i * 4, true);
      const dest = cursor[layer]++;
      for (let coord = 0; coord < 6; coord++) ordered[dest * 6 + coord] = part.pos[i * 6 + coord];
      if (sequence) sequence[dest] = dv.getUint32(sequenceStart + i * 4, true);
    }
    part.pos = ordered;
    part.layerOffsets = offsets;
    part.sequence = sequence;
    segment += length;
  }
  const types = sequenced ? readFeatures(dv, sequenceTag + 4 + segments * 4, segments, parts) : null;
  return { heights, counts, sequenced, types };
}


// Lower layers a little darker, so the shape reads without lighting.
function shadeLines(lines, colours, maxZ, fallback = "#999") {
  const c = new THREE.Color();
  lines.forEach((l) => {
    c.set(colours[l.userData.tool] || fallback);
    const pos = l.geometry.attributes.position.array, col = l.geometry.attributes.color.array;
    for (let k = 0; k < pos.length; k += 3) {
      const s = 0.55 + 0.45 * (pos[k + 1] / maxZ);
      col[k] = c.r * s; col[k + 1] = c.g * s; col[k + 2] = c.b * s;
    }
    l.geometry.attributes.color.needsUpdate = true;
  });
}

function toolpathLines(parts, scene) {
  return parts.map(({ tool, pos }) => {
    const g = new THREE.BufferGeometry();
    g.setAttribute("position", new THREE.BufferAttribute(pos, 3));
    g.setAttribute("color", new THREE.BufferAttribute(new Float32Array(pos.length), 3));
    const l = new THREE.LineSegments(g, new THREE.LineBasicMaterial({ vertexColors: true }));
    l.userData.tool = tool;
    scene.add(l);
    return l;
  });
}

/** Picture of what a sliced file prints (its toolpath), for print-file cards.
 *  colours: {filament index (0-based T number): css colour}. */
export function renderToolpathThumbnail(buffer, colours = {}, px = 384) {
  const job = queue.then(async () => {
    if (!thumbRenderer) {
      thumbRenderer = new THREE.WebGLRenderer({ antialias: true, alpha: true, preserveDrawingBuffer: true });
    }
    thumbRenderer.setPixelRatio(1);
    thumbRenderer.setSize(px, px, false);
    const { parts, maxZ } = parseToolpath(buffer);
    const scene = new THREE.Scene();
    const lines = toolpathLines(parts, scene);
    shadeLines(lines, colours, maxZ, "#e9a23b");
    const box = new THREE.Box3();
    lines.forEach((l) => { l.geometry.computeBoundingBox(); box.union(l.geometry.boundingBox); });
    if (box.isEmpty()) throw new Error("Nothing printed on this plate");
    const size = new THREE.Vector3(), mid = new THREE.Vector3();
    box.getSize(size); box.getCenter(mid);
    scene.position.set(-mid.x, 0, -mid.z);
    const camera = new THREE.PerspectiveCamera(30, 1, 0.1, 10000);
    // A little tighter than the STL pictures: toolpaths have no empty corners to frame.
    frameCamera(camera, new THREE.Vector3(Math.max(size.x, 1), Math.max(size.y, 0.4), Math.max(size.z, 1)).multiplyScalar(0.85));
    thumbRenderer.setClearColor(0x000000, 0);
    thumbRenderer.render(scene, camera);
    const blob = await new Promise((res) => thumbRenderer.domElement.toBlob(res, "image/png"));
    lines.forEach((l) => { l.geometry.dispose(); l.material.dispose(); });
    return blob;
  });
  queue = job.catch(() => {});
  return job;
}

/** Picture of the running print for the Printers page: close-up, wide, and lit
 *  by wall direction so the shape reads at a small size. Very dark filament is
 *  lifted a little so its shape shows. */
export function renderJobPicture(buffer, colours = {}, { width = 480, height = 360 } = {}) {
  const job = queue.then(async () => {
    if (!thumbRenderer) {
      thumbRenderer = new THREE.WebGLRenderer({ antialias: true, alpha: true, preserveDrawingBuffer: true });
    }
    const { parts, maxZ } = parseToolpath(buffer);
    if (!parts.some((p) => p.pos.length)) throw new Error("Nothing printed on this plate");
    const scene = new THREE.Scene();
    const lines = toolpathLines(parts, scene);
    const camera = new THREE.OrthographicCamera(-1, 1, 1, -1, 0.1, 10000);
    camera.position.set(1500, 1300, 1900);
    camera.lookAt(0, 0, 0);
    camera.updateMatrixWorld();
    // Fit the frame to the lines themselves, as seen by the camera.
    const e = camera.matrixWorldInverse.elements;
    let x0 = Infinity, x1 = -Infinity, y0 = Infinity, y1 = -Infinity;
    const c = new THREE.Color(), white = new THREE.Color("#fff");
    for (const l of lines) {
      c.set(colours[l.userData.tool] || "#e9a23b").lerp(white, 0.06);
      const pos = l.geometry.attributes.position.array, col = l.geometry.attributes.color.array;
      for (let k = 0; k < pos.length; k += 6) {
        const dx = pos[k + 3] - pos[k], dz = pos[k + 5] - pos[k + 2];
        const face = Math.abs(dx) / (Math.hypot(dx, dz) || 1); // 1 = wall facing the camera's right side
        for (let i = k; i < k + 6; i += 3) {
          const s = (0.6 + 0.4 * face) * (0.7 + 0.3 * (pos[i + 1] / maxZ));
          col[i] = c.r * s; col[i + 1] = c.g * s; col[i + 2] = c.b * s;
          const x = e[0] * pos[i] + e[4] * pos[i + 1] + e[8] * pos[i + 2];
          const y = e[1] * pos[i] + e[5] * pos[i + 1] + e[9] * pos[i + 2];
          x0 = Math.min(x0, x); x1 = Math.max(x1, x); y0 = Math.min(y0, y); y1 = Math.max(y1, y);
        }
      }
    }
    const half = Math.max((x1 - x0) / width, (y1 - y0) / height, 0.01) * 0.54;
    const mx = (x0 + x1) / 2, my = (y0 + y1) / 2;
    Object.assign(camera, { left: mx - half * width, right: mx + half * width, top: my + half * height, bottom: my - half * height });
    camera.updateProjectionMatrix();
    thumbRenderer.setPixelRatio(1);
    thumbRenderer.setSize(width, height, false);
    thumbRenderer.setClearColor(0x000000, 0);
    thumbRenderer.render(scene, camera);
    const blob = await new Promise((res) => thumbRenderer.domElement.toBlob(res, "image/png"));
    lines.forEach((l) => { l.geometry.dispose(); l.material.dispose(); });
    return blob;
  });
  queue = job.catch(() => {});
  return job;
}

function addToolpathControls(viewer, parts, lines, layers, setTopView) {
  const panel = document.createElement("div");
  panel.className = "toolpath-controls";
  panel.innerHTML = `
    <div class="layer-rail">
      <output data-layer-value></output>
      <div class="layer-track">
        <input type="range" aria-label="Bottom layer" aria-orientation="vertical" min="1" step="1" data-bottom>
        <input type="range" aria-label="Top layer" aria-orientation="vertical" min="1" step="1" data-layer>
      </div>
      <output data-bottom-value></output>
    </div>
    <label class="toolpath-range" data-path-row>
      <span>Layer path <span class="toolpath-value" data-path-value></span></span>
      <input type="range" aria-label="Layer path" min="0" step="1" data-path>
    </label>
    <div class="toolpath-view-options">
      <button type="button" aria-pressed="false" data-layer-only>Layer only</button>
      <button type="button" aria-pressed="false" data-top-view>Top view</button>
    </div>`;
  viewer.appendChild(panel);

  const layer = panel.querySelector("[data-layer]");
  const layerValue = panel.querySelector("[data-layer-value]");
  const path = panel.querySelector("[data-path]");
  const pathValue = panel.querySelector("[data-path-value]");
  const layerOnly = panel.querySelector("[data-layer-only]");
  const topView = panel.querySelector("[data-top-view]");
  const { heights, counts, sequenced } = layers;
  const hasProgress = sequenced || parts.filter(({ pos }) => pos.length > 0).length === 1;
  if (!hasProgress) panel.querySelector("[data-path-row]").remove();
  const bottom = panel.querySelector("[data-bottom]");
  const bottomValue = panel.querySelector("[data-bottom-value]");
  const rail = panel.querySelector(".layer-rail");
  viewer.append(rail);
  bottom.max = heights.length;
  bottom.value = 1;
  layer.max = heights.length;
  layer.value = heights.length;
  layer.disabled = heights.length === 1;
  let selected = heights.length - 1;
  let selectedSequence = null;

  function updateDrawRanges() {
    const count = counts[selected];
    const shown = hasProgress ? path.valueAsNumber : count;
    const cutoff = selectedSequence?.[shown - 1];
    const isolate = layerOnly.getAttribute("aria-pressed") === "true";
    const lower = isolate ? selected : bottom.valueAsNumber - 1;
    bottom.disabled = isolate || heights.length === 1;
    const label = (i) => (i + 1) + " / " + heights.length + "\n" + Number(heights[i].toFixed(3)) + " mm";
    layerValue.textContent = label(selected);
    bottomValue.textContent = label(lower);
    bottom.setAttribute("aria-valuetext", label(lower));
    const track = rail.querySelector(".layer-track");
    track.style.setProperty("--low", 100 * lower / (heights.length - 1 || 1) + "%");
    track.style.setProperty("--high", 100 * selected / (heights.length - 1 || 1) + "%");
    parts.forEach(({ layerOffsets, sequence }, i) => {
      const start = layerOffsets[selected];
      const end = layerOffsets[selected + 1];
      let stop = end;
      if (shown === 0) {
        stop = start;
      } else if (shown < count && sequence) {
        let lo = start, hi = end;
        while (lo < hi) {
          const mid = Math.floor((lo + hi) / 2);
          if (sequence[mid] <= cutoff) lo = mid + 1;
          else hi = mid;
        }
        stop = lo;
      } else if (shown < count) {
        stop = Math.min(end, start + shown);
      }
      const from = layerOffsets[lower];
      if (layers.types) {
        lines[i].material.uniforms.first.value = from;
        lines[i].geometry.instanceCount = stop;
      } else {
        lines[i].geometry.setDrawRange(from * 2, (stop - from) * 2);
      }
    });
    if (hasProgress) {
      pathValue.textContent = count ? `${Math.round(100 * shown / count)}%` : "—";
      path.setAttribute("aria-valuetext", `${shown} of ${count} extrusion segments`);
    }
  }

  function selectLayer() {
    selected = layer.valueAsNumber - 1;
    const z = Number(heights[selected].toFixed(3));
    if (bottom.valueAsNumber > selected + 1) bottom.value = selected + 1;
    layer.setAttribute("aria-valuetext", `${selected + 1} of ${heights.length}, Z ${z} millimeters`);
    if (hasProgress) {
      path.max = counts[selected];
      path.value = counts[selected];
      path.disabled = !counts[selected];
    }
    selectedSequence = null;
    updateDrawRanges();
  }

  // Let a click on the track jump the nearest handle, including on touch screens.
  rail.querySelector(".layer-track").addEventListener("pointerdown", (event) => {
    if (event.target !== event.currentTarget || heights.length < 2) return;
    const rect = event.currentTarget.getBoundingClientRect();
    const ratio = (rect.bottom - event.clientY - 9) / Math.max(1, rect.height - 18);
    const value = 1 + Math.round(ratio * (heights.length - 1));
    const handle = bottom.disabled || value >= (bottom.valueAsNumber + layer.valueAsNumber) / 2 ? layer : bottom;
    handle.value = value;
    handle.dispatchEvent(new Event("input", { bubbles: true }));
    handle.focus();
  });
  bottom.addEventListener("input", () => {
    if (bottom.valueAsNumber > layer.valueAsNumber) {
      layer.value = bottom.value;
      selectLayer();
    } else updateDrawRanges();
  });
  layer.addEventListener("input", selectLayer);
  path.addEventListener("input", () => {
    if (sequenced && !selectedSequence && path.valueAsNumber < counts[selected]) {
      selectedSequence = new Uint32Array(counts[selected]);
      let dest = 0;
      for (const { sequence, layerOffsets } of parts) {
        const slice = sequence.subarray(layerOffsets[selected], layerOffsets[selected + 1]);
        selectedSequence.set(slice, dest);
        dest += slice.length;
      }
      selectedSequence.sort();
    }
    updateDrawRanges();
  });
  layerOnly.addEventListener("click", () => {
    layerOnly.setAttribute("aria-pressed", layerOnly.getAttribute("aria-pressed") === "false");
    updateDrawRanges();
  });
  topView.addEventListener("click", () => {
    const on = topView.getAttribute("aria-pressed") === "false";
    topView.setAttribute("aria-pressed", on);
    setTopView(on);
  });
  selectLayer();
}

export function createToolpathViewer(container, buffer) {
  const { parts, bw, bd, maxZ, layers } = parseToolpath(buffer, true);

  if (!parts.some((p) => p.pos.length)) throw new Error("No printable moves on this plate");
  const renderer = new THREE.WebGLRenderer({ antialias: true, alpha: true });
  renderer.setPixelRatio(Math.min(window.devicePixelRatio, 2));
  const viewer = layers ? document.createElement("div") : container;
  const viewport = layers ? document.createElement("div") : container;
  if (layers) {
    viewer.className = "toolpath-viewer";
    viewport.className = "toolpath-viewport";
    viewer.appendChild(viewport);
    container.appendChild(viewer);
  }
  viewport.appendChild(renderer.domElement);
  const { scene, material } = buildScene(new THREE.Color("#999"));
  const plate = new THREE.Mesh(new THREE.BoxGeometry(bw, 1, bd), new THREE.MeshStandardMaterial({ color: "#2e2e30", roughness: 0.9 }));
  plate.position.y = -0.55;
  scene.add(plate);
  const span = Math.max(bw, bd, 10);
  const grid = new THREE.GridHelper(span, Math.round(span / 10), "#777", "#4a4a4c");
  grid.scale.set(bw / span, 1, bd / span);
  grid.material.transparent = true;
  grid.material.opacity = 0.5;
  scene.add(grid);

  const paths = layers?.types ? deposition(parts, scene, layers.types, viewer) : null;
  const lines = paths?.lines || toolpathLines(parts, scene);

  const camera = new THREE.PerspectiveCamera(35, 1, 0.1, 10000);
  const controls = new OrbitControls(camera, renderer.domElement);
  controls.enableDamping = true;
  // Frame the print, excluding the printer's start sequence and travel moves.
  const box = new THREE.Box3();
  lines.forEach((l) => {
    if (l.userData.box) box.union(l.userData.box);
    else { l.geometry.computeBoundingBox(); box.union(l.geometry.boundingBox); }
  });
  if (box.isEmpty()) box.set(new THREE.Vector3(-bw / 2, 0, -bd / 2), new THREE.Vector3(bw / 2, 1, bd / 2));
  const sz = new THREE.Vector3(), mid = new THREE.Vector3();
  box.getSize(sz); box.getCenter(mid);
  const view = new THREE.Vector3(Math.max(sz.x * 1.1, bw * 0.25), sz.y, Math.max(sz.z * 1.1, bd * 0.25));
  frameCamera(camera, view, controls);
  const offset = new THREE.Vector3(mid.x, 0, mid.z);
  camera.position.add(offset);
  controls.target.add(offset);
  controls.update();

  let topCamera = null, topControls = null, topView = false;
  if (layers) {
    const height = maxZ + Math.max(view.x, view.z, 10);
    topCamera = new THREE.OrthographicCamera(-1, 1, 1, -1, 0.1, height * 2);
    topCamera.up.set(0, 0, -1);
    topCamera.position.set(mid.x, height, mid.z);
    topControls = new OrbitControls(topCamera, renderer.domElement);
    topControls.target.set(mid.x, 0, mid.z);
    topControls.enableRotate = false;
    topControls.enabled = false;
    topControls.mouseButtons.LEFT = THREE.MOUSE.PAN;
    topControls.touches.ONE = THREE.TOUCH.PAN;
    topControls.update();
    addToolpathControls(viewer, parts, lines, layers, (on) => {
      topView = on;
      topControls.enabled = on;
      controls.enabled = !on;
    });
  }

  // See-through bed: hide the plate (grid stays faint) so the first layer
  // shows from underneath, e.g. text printed face down. "From below" turns
  // the 3D view to look up at it.
  let bedKeys = null;
  if (layers) {
    bedKeys = document.createElement("div");
    bedKeys.className = "bed-keys";
    bedKeys.innerHTML = `<label class="check" title="Hide the build plate so the first layer can be seen from underneath"><input type="checkbox" data-see-bed> See-through bed</label>
      <button type="button" class="small" data-from-below title="Look up at the first layer through the bed">From below</button>`;
    viewport.appendChild(bedKeys);
    const box = bedKeys.querySelector("[data-see-bed]");
    const seeThrough = (on) => { box.checked = on; plate.visible = !on; grid.material.opacity = on ? 0.2 : 0.5; invalidate(); };
    box.onchange = () => seeThrough(box.checked);
    bedKeys.querySelector("[data-from-below]").onclick = () => {
      seeThrough(true);
      if (topView) viewer.querySelector("[data-top-view]")?.click();
      const t = controls.target, p = camera.position.clone().sub(t);
      camera.position.set(t.x + p.x * 0.5, t.y - Math.max(Math.abs(p.y), p.length() * 0.6), t.z + p.z * 0.5);
      camera.lookAt(t);
      controls.update();
      invalidate();
    };
  }

  function resize() {
    const w = viewport.clientWidth || 400, h = viewport.clientHeight || 240;
    renderer.setSize(w, h, false);
    camera.aspect = w / h;
    camera.updateProjectionMatrix();
    if (topCamera) {
      const halfHeight = Math.max(view.z, view.x / camera.aspect, 1) * 0.55;
      topCamera.left = -halfHeight * camera.aspect;
      topCamera.right = halfHeight * camera.aspect;
      topCamera.bottom = -halfHeight;
      topCamera.top = halfHeight;
      topCamera.updateProjectionMatrix();
    }
  }
  // A large print can have millions of moves. Render on interaction and while
  // OrbitControls is damping, then leave the GPU idle.
  let dirty = true;
  const invalidate = () => { dirty = true; };
  controls.addEventListener("change", invalidate);
  topControls?.addEventListener("change", invalidate);
  for (const event of ["input", "change", "click"]) viewer.addEventListener(event, invalidate);
  const ro = new ResizeObserver(() => { resize(); invalidate(); });
  ro.observe(viewport);
  resize();
  let frame = 0, disposed = false;
  (function tick() {
    if (disposed) return;
    frame = requestAnimationFrame(tick);
    const activeControls = topView ? topControls : controls;
    activeControls.update();
    if (dirty) { renderer.render(scene, activeControls.object); dirty = false; }
  })();

  return {
    tools: parts.map((p) => p.tool),
    // colours: {filament index: css colour}
    setColours(colours) {
      invalidate();
      if (paths) lines.forEach((line) => line.material.uniforms.filament.value.set(colours[line.userData.tool] || "#e9a23b"));
      else shadeLines(lines, colours, maxZ);
    },
    dispose() {
      disposed = true;
      cancelAnimationFrame(frame);
      ro.disconnect();
      controls.dispose();
      topControls?.dispose();
      for (const event of ["input", "change", "click"]) viewer.removeEventListener(event, invalidate);
      paths?.dispose();
      lines.forEach((l) => { l.geometry.dispose(); l.material.dispose(); });
      grid.geometry.dispose(); grid.material.dispose();
      plate.geometry.dispose(); plate.material.dispose();
      material.dispose();
      renderer.dispose();
      if (layers) viewer.remove();
      else renderer.domElement.remove();
    },
  };
}
