import test from "node:test";
import assert from "node:assert/strict";

globalThis.localStorage = { getItem: () => null, setItem() {} };
globalThis.document = { addEventListener() {}, removeEventListener() {} };
globalThis.window = { addEventListener() {} };
const { jobSpools, sameMaterial, spoolRows, spoolsHtml } = await import("../app/static/printers.js");

const heads = [
  { index: 0, type: "PETG", color: "#000000", loaded: true },
  { index: 1, type: "PLA", color: "#FFFF00", loaded: true },
  { index: 2, type: "PLA", color: "#000000", loaded: false },
  { index: 3, type: "PETG HF", color: "#FFFFFF", loaded: true },
];
const src = { filaments: [{ slot: 3, type: "PETG", color: "#123456", grams: 33.3 }], tool_map: { 3: 3 } };

test("the running print shows the spool it really prints from", () => {
  const rows = jobSpools({ state: "printing", toolheads: heads }, src);
  assert.deepEqual(rows, [{ index: 3, label: "T4", color: "#FFFFFF", type: "PETG HF", grams: 33.3, warn: "" }]);
  assert.match(spoolsHtml(rows, "Printing in"), /--c:#FFFFFF.*T4 White PETG HF.*33 g/s);
});

test("nothing is claimed once it's done (the spool may be swapped) or for an unknown file", () => {
  assert.deepEqual(jobSpools({ state: "complete", toolheads: heads }, src), []);
  assert.deepEqual(jobSpools({ state: "printing", toolheads: heads }, null), []);
  assert.equal(spoolsHtml([], "Printing in"), "");
});

test("another toolhead than the file's slot, wrong material and an empty toolhead", () => {
  const pla = [{ slot: 0, type: "PLA", color: "#FFFFFF" }];
  assert.equal(spoolRows(pla, { 0: 1 }, heads)[0].label, "T2");
  assert.equal(spoolRows(pla, { 0: 1 }, heads)[0].warn, "");
  assert.equal(spoolRows(pla, { 0: 3 }, heads)[0].warn, "sliced for PLA");
  assert.equal(spoolRows(pla, { 0: 2 }, heads)[0].warn, "looks empty");
});

test("started on the printer itself: only what it was sliced for", () => {
  const [r] = spoolRows([{ slot: 1, type: "PLA", color: "#F2754E" }], null, heads);
  assert.equal(r.index, null);
  assert.equal(r.label, "");
  assert.equal(r.color, "");  // the slicer's placeholder orange isn't a real colour
  assert.match(spoolsHtml([r], "Sliced for"), /class="any"/);
});

test("materials match like on the server", () => {
  assert.ok(sameMaterial("PLA", "PLA+") && sameMaterial("PETG HF", "PETG") && sameMaterial("", "PLA"));
  assert.ok(!sameMaterial("PLA", "PETG"));
});
