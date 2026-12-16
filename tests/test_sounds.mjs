import test from "node:test";
import assert from "node:assert/strict";

const notes = [];
const storage = new Map();
globalThis.localStorage = { getItem: k => storage.get(k), setItem: (k, v) => storage.set(k, v) };
globalThis.document = { addEventListener() {}, removeEventListener() {} };
const node = () => ({ connect: dest => dest });
globalThis.window = {
  AudioContext: class {
    state = "running";
    currentTime = 0;
    createDynamicsCompressor = node;
    createGain = () => ({ ...node(), gain: { setValueAtTime() {}, exponentialRampToValueAtTime() {} } });
    createOscillator = () => ({ ...node(), frequency: { setValueAtTime: f => notes.push(f) }, start() {}, stop() {} });
    createBiquadFilter = () => ({ ...node(), frequency: {} });
  },
};
const tab = await import("../app/static/sounds.js");
const other = await import("../app/static/sounds.js?other");
const report = (state, id = "u1", file = "shade") =>
  [{ id, configured: true, status: { file, state, online: state !== "offline" } }];

test("finish is distinct, once per printer across polls and tabs", () => {
  tab.playSound("finish", true);
  const finish = notes.splice(0);
  assert.ok(finish.length > 0);
  tab.playSound("start", true);
  assert.notDeepEqual(notes.splice(0), finish);
  other.playSound("finish", true);
  notes.length = 0;
  for (const t of [tab, other]) {
    for (const id of ["p1s", "u1"]) {
      for (const state of ["printing", "paused", "offline", "complete", "complete"])
        t.printerSounds(report(state, id));
    }
  }
  assert.deepEqual(notes.splice(0), [...finish, ...finish]);
  tab.printerSounds(report("printing", "direct"));
  tab.printerSounds(report("complete", "direct"));
  assert.deepEqual(notes.splice(0), finish);
});

test("no finish on page load, stale completion, cancellation or muted audio", () => {
  tab.printerSounds(report("complete", "old"));
  tab.printerSounds(report("printing", "cancel"));
  tab.printerSounds(report("cancelled", "cancel"));
  tab.printerSounds(report("complete", "cancel"));
  tab.printerSounds(report("printing", "different"));
  tab.printerSounds(report("complete", "different", "another file"));
  tab.printerSounds(report("printing", "mute"));
  storage.set("pp.sounds", "0");
  tab.printerSounds(report("complete", "mute"));
  assert.deepEqual(notes, []);
  assert.equal(tab.playSound("finish", true), true);
  assert.ok(notes.length);
});
