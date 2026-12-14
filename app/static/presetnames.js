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
