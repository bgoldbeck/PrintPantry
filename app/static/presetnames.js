// Slicer preset names as people read them.

// Without their "@BBL X1C" / "@Bambu Lab P1S 0.4 nozzle" tail: the printer is
// picked beside them, and Bambu names the process presets it shares between
// the X1C, P1S and P1P after the X1C.
export const presetShort = (n) => String(n || "").replace(/\s+@[^@]*$/, "").trim() || String(n || "");

// "0.20mm Standard @BBL X1C" -> "Standard · 0.20 mm layers" (0.20 is the layer
// height, not the nozzle).
export function processLabel(n) {
  const s = presetShort(n);
  const m = /^(\d+(?:\.\d+)?)\s*mm\s+(.+)$/i.exec(s);
  return m ? `${m[2]} · ${m[1]} mm layers` : s;
}

// The filament preset to start from for a spool of `type` ("PETG HF"): one of
// that material, else of its base material ("PETG"), never of another one.
// `remembered` names (earlier picks) win when they fit; so does the slicer's
// suggestion (`suggested`) for the exact material. "" = nothing fits, so the person has to pick.
export function pickPreset(fils, { type = "", vendor = "", remembered = [], suggested = "" } = {}) {
  const typeOf = (f) => (f.type || "").toUpperCase();
  const want = type.trim().toUpperCase();
  const known = [...remembered, want && !fils.some((f) => typeOf(f) === want) ? "" : suggested].filter(Boolean);
  if (!want) {
    const any = known.find((n) => fils.some((f) => f.name === n));
    return any || pickPreset(fils, { type: "PLA" });
  }
  const base = want.split(/[\s+\-_/]/)[0];
  const exact = fils.filter((f) => typeOf(f) === want);
  const pool = exact.length ? exact : fils.filter((f) => typeOf(f) === base);
  const before = known.find((n) => pool.some((f) => f.name === n));
  if (before) return before;
  const maker = vendor.trim().toLowerCase();
  const score = (f) => {
    const name = presetShort(f.name).toUpperCase();
    return (maker && name.toLowerCase().includes(maker) ? 8 : 0)
      + (want !== base && name.includes(want) ? 8 : 0)
      + (f.user ? 4 : 0)
      + (name.split(" ").length === 2 && name.endsWith(` ${base}`) ? 2 : 0)
      + (/^(GENERIC|SNAPMAKER|BAMBU) /.test(name) ? 1 : 0)
      - (/SUPPORT|ESD/.test(name) ? 20 : 0);
  };
  return pool.reduce((best, f) => (!best || score(f) > score(best) ? f : best), null)?.name || "";
}
