import test from "node:test";
import assert from "node:assert/strict";

globalThis.localStorage = { getItem: () => null, setItem() {} };
globalThis.document = { addEventListener() {}, removeEventListener() {} };
globalThis.window = { addEventListener() {} };
const { printerState, sendHtml } = await import("../app/static/printers.js");

const p = (sending) => ({
  name: "Bambu P1S", configured: true, status: { online: true, state: "idle", temps: [] },
  sending: { file: "cube.gcode.3mf", age: 15, message: "", ...sending },
});
const BUTTON = /data-cancel-send/;

test("Cancel shows while the file is being sent or started", () => {
  for (const stage of ["sending", "starting", "started"]) assert.match(sendHtml(p({ state: "sending", stage })), BUTTON);
});

test("no second Cancel once it is on its way, and the badge says so", () => {
  for (const stage of ["cancelling", "stopping"]) {
    assert.doesNotMatch(sendHtml(p({ state: "sending", stage })), BUTTON);
    assert.equal(printerState(p({ state: "sending", stage })).label, "Cancelling…");
  }
});

test("the end says whether it was stopped", () => {
  assert.match(sendHtml(p({ state: "cancelled" })), /was not started/);
  assert.match(sendHtml(p({ state: "not_stopped", message: "Check the printer." })), /may still print.*Check the printer/s);
  for (const state of ["sent", "failed", "cancelled", "not_stopped"]) assert.doesNotMatch(sendHtml(p({ state })), BUTTON);
});
