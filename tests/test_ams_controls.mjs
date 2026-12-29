import test from "node:test";
import assert from "node:assert/strict";

globalThis.localStorage = { getItem: () => null, setItem() {} };
globalThis.document = { addEventListener() {}, removeEventListener() {} };
globalThis.window = { addEventListener() {} };
const { amsControls, trayText } = await import("../app/static/printers.js");

const toolheads = [
  { index: 0, label: "A1", type: "PLA+", color: "#FFFFFF", loaded: true },
  { index: 1, label: "A2", type: "PETG", color: "#000000", loaded: true },
  { index: 2, label: "A3", type: "", color: "", loaded: false },
  { index: 3, label: "A4", type: "", color: "", loaded: true },
  { index: 254, label: "Ext", type: "TPU", color: "#161616", loaded: true },
];
const feed = { source: "None", sensor: 0, reason: "", can_abort: false, busy: false, slots: [0, 1, 3], unload: null };
const html = (f) => amsControls({ online: true, toolheads, ams_feed: { ...feed, ...f } });

test("each Load button says what is in the tray", () => {
  assert.deepEqual(toolheads.slice(0, 4).map(trayText), ["White PLA+", "Black PETG", "Empty", "Unknown filament"]);
  const out = html({});
  assert.match(out, /--c:#FFFFFF"><\/i><span>Load A1<small>White PLA\+/);
  assert.match(out, /data-feed="2"[^>]*disabled><i class="none">/);
  assert.doesNotMatch(out, /Load Ext/);
});

test("an empty toolhead only reads as normal when nothing is wrong", () => {
  assert.match(html({}), /normal between prints/);
  assert.doesNotMatch(html({ reason: "Check the warning on the P1S", slots: [] }), /normal between prints/);
  assert.doesNotMatch(html({ sensor: 1 }), /normal between prints/);
  assert.doesNotMatch(html({ busy: true }), /normal between prints/);
});

test("a loaded tray is named and can be unloaded", () => {
  const out = html({ source: "A1", sensor: 1, slots: [], unload: 0 });
  assert.match(out, /White PLA\+ is loaded in the toolhead/);
  assert.match(out, /Unload A1 · Cut & rewind/);
  assert.doesNotMatch(out, /A2/);
});
