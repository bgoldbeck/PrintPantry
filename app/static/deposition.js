import * as THREE from "three";

const palette = {
  "Inner wall": "#ffd62e", "Outer wall": "#ff852a", "Overhang wall": "#5655ff",
  "Sparse infill": "#c34238", "Internal solid infill": "#ae61d7",
  "Top surface": "#ff464c", "Bottom surface": "#6965d6", Bridge: "#498ed6",
  "Internal bridge": "#3582b8", "Gap infill": "#f5f4ef", Skirt: "#00a383", Brim: "#06b997",
  Support: "#51cf65", "Support interface": "#148640", "Prime tower": "#ceae69",
  Custom: "#62cca5", Travel: "#5681eb", Retract: "#ff37cb", Unretract: "#41d1ed",
  Wipe: "#eeff1e", Seams: "#ffffff", Ironing: "#f786b1",
};
const motions = ["Travel", "Retract", "Unretract", "Wipe", "Custom"];
const markers = ["Seams", "Retract", "Unretract"];

export function readFeatures(dv, offset, segments, parts) {
  const tag = (at, name) => at + 4 <= dv.byteLength &&
    [...name].every((c, i) => dv.getUint8(at + i) === c.charCodeAt(0));
  if (!tag(offset, "TYPE")) return null;
  const size = dv.getUint32(offset + 4, true);
  const types = JSON.parse(new TextDecoder().decode(new Uint8Array(dv.buffer, offset + 8, size)));
  const start = offset + 8 + size;
  const dims = tag(start + segments, "DIMS");
  let n = 0;
  for (const part of parts) {
    // The server appends segments chronologically within each tool bucket.
    const count = part.pos.length / 6;
    part.roles = new Uint8Array(dv.buffer, start + n, count);
    if (dims) part.dims = new Uint8Array(dv.buffer, start + segments + 4 + n * 2, count * 2);
    n += count;
  }
  return types.map((type, id) => ({ ...type, id, visible: !motions.includes(type.name),
    colour: Object.hasOwn(palette, type.name) ? palette[type.name] : "hsl(" + (id * 137 % 360) + ",65%,60%)" }));
}

// One shared cross section, instanced along each move. Keep the actual endpoints
// and widths on the GPU so scrubbing a layer never rebuilds the model.
export function deposition(parts, scene, types, viewer) {
  const colours = new Uint8Array(256 * 4);
  const texture = new THREE.DataTexture(colours, 256, 1);
  const scheme = { value: viewer.closest(".plate-view") ? 1 : 0 };
  const lines = parts.map((part) => {
    const count = part.pos.length / 6;
    const shape = new THREE.CylinderGeometry(1, 1, 1, 8);
    const geo = new THREE.InstancedBufferGeometry();
    geo.index = shape.index;
    geo.setAttribute("position", shape.attributes.position);
    geo.setAttribute("normal", shape.attributes.normal);
    const positions = new THREE.InstancedInterleavedBuffer(part.pos, 6);
    geo.setAttribute("a", new THREE.InterleavedBufferAttribute(positions, 3, 0));
    geo.setAttribute("b", new THREE.InterleavedBufferAttribute(positions, 3, 3));
    const props = new Uint8Array(count * 4);
    const box = new THREE.Box3(), p = new THREE.Vector3();
    for (let i = 0; i < count; i++) {
      const id = part.roles[i], name = types[id].name;
      const marker = markers.includes(name), motion = motions.includes(name);
      props[i * 4] = id;
      props[i * 4 + 1] = marker ? 65 : motion ? 9 : part.dims?.[2 * i] || 42;
      props[i * 4 + 2] = marker ? 65 : motion ? 9 : part.dims?.[2 * i + 1] || 20;
      props[i * 4 + 3] = marker ? 1 : motion ? 2 : 0;
      if (!motion && !marker && name !== "Prime tower" && name !== "Wipe tower") {
        box.expandByPoint(p.fromArray(part.pos, i * 6));
        box.expandByPoint(p.fromArray(part.pos, i * 6 + 3));
      }
    }
    geo.setAttribute("info", new THREE.InstancedBufferAttribute(props, 4));
    geo.instanceCount = count;
    const material = new THREE.ShaderMaterial({
      uniforms: { lookup: { value: texture }, scheme, filament: { value: new THREE.Color("#e9a23b") }, first: { value: 0 } },
      vertexShader: `
        attribute vec3 a, b;
        attribute vec4 info;
        uniform sampler2D lookup;
        uniform vec3 filament;
        uniform float first, scheme;
        varying vec3 colour;
        void main() {
          vec4 swatch = texture2D(lookup, vec2((info.x + .5) / 256., .5));
          if (swatch.a < .5 || float(gl_InstanceID) < first) {
            gl_Position = vec4(2., 2., 2., 1.);
            return;
          }
          vec3 delta = b - a;
          float len = length(delta);
          vec3 axis = len > .0001 ? delta / len : vec3(1.,0.,0.);
          vec3 side = abs(axis.y) > .999 ? vec3(1.,0.,0.) : normalize(cross(axis, vec3(0.,1.,0.)));
          vec3 up = cross(side, axis);
          vec3 centre = (a+b)*.5;
          bool dotMove = info.w == 1.;
          centre.y += dotMove ? .1 : info.w == 2. ? 0. : -info.z * .005;
          vec3 point = centre + axis * position.y * (dotMove ? .56 : len + .025)
            + side * position.x * info.y * .005 + up * position.z * info.z * .005;
          vec3 norm = normal.x * side + normal.y * axis + normal.z * up;
          float light = .52 + .48 * max(0., dot(norm, normalize(vec3(.35,.9,.26))));
          colour = (scheme > .5 && info.w == 0. ? filament : swatch.rgb) * light;
          gl_Position = projectionMatrix * modelViewMatrix * vec4(point,1.);
        }`,
      fragmentShader: `
        varying vec3 colour;
        void main() {
          gl_FragColor = vec4(colour, 1.);
          #include <colorspace_fragment>
        }`,
    });
    const mesh = new THREE.Mesh(geo, material);
    mesh.frustumCulled = false;
    mesh.userData = { tool: part.tool, box };
    scene.add(mesh);
    return mesh;
  });
  function refresh() {
    for (const type of types) {
      const c = new THREE.Color(type.colour);
      colours.set([c.r * 255, c.g * 255, c.b * 255, type.visible ? 255 : 0], type.id * 4);
    }
    texture.needsUpdate = true;
  }
  refresh();
  addLegend(viewer, types, scheme, refresh);
  return { lines, dispose: () => texture.dispose() };
}

function addLegend(viewer, types, scheme, refresh) {
  const panel = document.createElement("details");
  panel.className = "path-legend";
  panel.open = !scheme.value && window.innerWidth >= 900;
  panel.innerHTML = `<summary>Slicing result</summary>
    <label>Color scheme <select aria-label="Color scheme">
    <option>Line Type</option><option>Filament</option></select></label>
    <div class="type-row type-head"><span>Line type</span><span>Time*</span><span>Share</span><span>Filament</span><span>Show</span></div>`;
  viewer.append(panel);
  const select = panel.querySelector("select");
  select.selectedIndex = scheme.value;
  select.onchange = () => { scheme.value = select.selectedIndex; };
  const order = Object.keys(palette);
  const total = types.reduce((s, t) => s + t.seconds, 0);
  const filament = types.reduce((s, t) => s + t.filament, 0);
  const time = (s) => Math.round(s) < 60 ? Math.round(s) + "s" : Math.floor(Math.round(s) / 60) + "m " + Math.round(s) % 60 + "s";
  const length = (mm) => mm ? (mm / 1000).toFixed(2) + " m" : "—";
  // Grams from 1.75 mm filament length at 1.24 g/cm³ (PLA; PETG is about 2% more).
  const grams = (mm) => {
    if (!mm) return "—";
    const g = mm * Math.PI * 0.875 ** 2 * 1.24 / 1000;
    return (g < 10 ? g.toFixed(1) : Math.round(g)) + " g";
  };
  for (const type of [...types].sort((a, b) => order.indexOf(a.name) - order.indexOf(b.name))) {
    const row = document.createElement("label");
    row.className = "type-row";
    for (const value of [type.name, time(type.seconds), (100 * type.seconds / (total || 1)).toFixed(1) + "%", grams(type.filament)]) {
      const cell = document.createElement("span");
      cell.textContent = value;
      row.append(cell);
    }
    if (type.filament) row.children[3].title = length(type.filament);
    row.style.setProperty("--role", type.colour);
    const toggle = document.createElement("input");
    toggle.type = "checkbox";
    toggle.checked = type.visible;
    toggle.setAttribute("aria-label", type.name);
    toggle.onchange = () => { type.visible = toggle.checked; refresh(); };
    row.append(toggle);
    panel.append(row);
  }
  const note = document.createElement("small");
  note.textContent = "Total path · " + grams(filament) + " filament (" + length(filament) + ") · " + time(total) +
    " motion*\n*Estimated from commanded speeds. Excludes heating, acceleration and waits. Grams assume PLA density.";
  panel.append(note);
}
