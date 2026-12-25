import test from "node:test";
import assert from "node:assert/strict";

globalThis.localStorage = { getItem: () => null, setItem() {} };
globalThis.document = { addEventListener() {}, removeEventListener() {} };
globalThis.window = { addEventListener() {} };
const { jobColours, jobHtml, jobSource } = await import("../app/static/printers.js");

const st = { file: "01 Fit_P1S.gcode.3mf", toolheads: [{ index: 1, color: "#000000", loaded: true }, { index: 2, color: "#FFFFFF", loaded: false }] };
const last = { job_file: st.file, file_id: "a", model_id: "m1", model_name: "Pen <b>", colors: { 0: "#FF0000", 1: "#00FF00" }, tool_map: { 0: 1, 1: 2 } };

test("only the file that is printing gets a picture", () => {
  assert.equal(jobSource(st, last), last);
  assert.equal(jobSource(st, { ...last, job_file: "other.gcode" }), null);
  assert.equal(jobSource(st, { ...last, replaced: true }), null);
  assert.equal(jobSource({ file: "" }, { ...last, job_file: "" }), null);
  assert.equal(jobSource(st, undefined), null);
});

test("colours are the loaded spools, else as sliced", () => {
  assert.deepEqual(jobColours(st, last), { 0: "#000000", 1: "#00FF00" });
  assert.deepEqual(jobColours(st, { ...last, tool_map: null }), last.colors);
});

test("name, model and picture show, and the name still shows without a picture", () => {
  const html = jobHtml(st, last, "blob:x", "");
  assert.match(html, /blob:x/);
  assert.match(html, />01 Fit</);
  assert.match(html, /Pen &lt;b&gt;/);
  assert.match(html, /#\/m\/m1/);
  const bare = jobHtml(st, null, null, "");
  assert.match(bare, />01 Fit</);
  assert.doesNotMatch(bare, /<img/);
});
