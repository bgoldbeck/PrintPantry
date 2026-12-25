import test from "node:test";
import assert from "node:assert/strict";
import { groupStls, matchesPartQuery, naturalCompare, pickPieces, stlStem, stlSubdir } from "../app/static/parts.js";
import { pickPreset } from "../app/static/presetnames.js";

const file = (name, subdir = "") => ({
  id: name.toLowerCase().replace(/[^a-z0-9]+/g, "_"),
  name,
  path: subdir ? `Tools/Winder/${subdir}/${name}` : `Tools/Winder/${name}`,
  size: 1024,
});

test("stlStem removes trailing .stl case-insensitively", () => {
  assert.equal(stlStem("Axis 20mm.stl"), "Axis 20mm");
  assert.equal(stlStem("GEAR.STL"), "GEAR");
  assert.equal(stlStem("plain"), "plain");
});

test("stlSubdir extracts subfolders while skipping type dirs", () => {
  assert.equal(stlSubdir(file("Axis.stl"), "Tools/Winder"), "");
  assert.equal(stlSubdir(file("Axis.stl", "stls"), "Tools/Winder"), "");
  assert.equal(stlSubdir(file("Sign - v1.stl", "generated"), "Tools/Winder"), "generated");
  assert.equal(stlSubdir(file("Adapter.stl", "stls/Heavy Load"), "Tools/Winder"), "Heavy Load");
  assert.equal(stlSubdir({ path: "Tools/Loose.stl", name: "Loose.stl" }, "Tools#Loose"), "");
});

test("naturalCompare sorts numeric sizes in human order", () => {
  const sorted = ["Washer 10.0 mm", "Washer 2.0 mm", "Washer 7.6 mm"].sort(naturalCompare);
  assert.deepEqual(sorted, ["Washer 2.0 mm", "Washer 7.6 mm", "Washer 10.0 mm"]);
});

test("groupStls keeps small flat models ungrouped and naturally sorted", () => {
  const stls = [file("Part 10.stl"), file("Base.stl"), file("Part 2.stl")];
  const res = groupStls(stls, "Tools/Winder");
  assert.equal(res.grouped, false);
  assert.deepEqual(res.sorted.map((f) => f.name), ["Base.stl", "Part 2.stl", "Part 10.stl"]);
});

test("groupStls organizes large multi-part models into prefix groups", () => {
  const names = [
    "45mm Axis driveless.stl",
    "Adapter hexagon for electric drill Heavy Load.stl",
    "Adapter hexagon for electric drill.stl",
    "Axis 20mm.stl",
    "Axis 39 mm.stl",
    "Axis 45mm.stl",
    "Axis 47 mm no slip version.stl",
    "Axis 47 mm.stl",
    "Axis 88 mm.stl",
    "Donor Spool Holder Axle without Gear.stl",
    "Donor Spool Holder Frame.stl",
    "Filament Guide Carriage.stl",
    "Filament Guide Sled.stl",
    "Filament Guide.stl",
    "Gear 25 teeth.stl",
    "Gear 60 teeth Filament Guide no slip version.stl",
    "Gear 60 teeth Filament Guide.stl",
    "Gear linear for filament carriage.stl",
    "Gear with 50 teeths.stl",
    "Gear Worm.stl",
    "Handle main body Heavy Load.stl",
    "Rotary handle - twist grip - axis.stl",
    "Rotary handle - twist grip - cap.stl",
    "Rotary handle - twist grip - knob.stl",
    "Rotary handle - twist grip - main body with hexagon.stl",
    "Screw knob M3 x 6.stl",
    "Spooler Centering Disc for Bambu Lab Spools 55 mm.stl",
    "Spooler Centering Disc for foreign Spools 50 mm.stl",
    "Spooler Centering Disc for foreign Spools 60 mm.stl",
    "Spooler Centering Disc for foreign Spools 65 mm.stl",
    "Washer 2.0 x 8.5 mm.stl",
    "Washer 3.0 x 8.5 mm.stl",
    "Washer 4.1 x 8.5 mm.stl",
    "Washer 7.6 x 8.5 mm.stl",
    "Winder and Donor Right Hand Spool Axle Nut.stl",
    "Winder Right Hand Spool Axle with Gear 25 teeth.stl",
    "Winder Spool Holder Axle Geared heavy load.stl",
    "Winder Spool holder main body.stl",
  ];
  const res = groupStls(names.map((n) => file(n)), "Tools/Winder");
  assert.equal(res.grouped, true);
  assert.deepEqual(
    res.groups.map((g) => [g.label, g.items.length]),
    [
      ["Adapter hexagon", 2],
      ["Axis", 6],
      ["Donor Spool Holder", 2],
      ["Filament Guide", 3],
      ["Gear", 6],
      ["Rotary handle", 4],
      ["Spooler Centering Disc", 4],
      ["Washer", 4],
      ["Winder", 4],
      ["Other", 3],
    ],
  );
  assert.equal(res.sorted.length, names.length);
});

test("groupStls avoids redundant headers when everything is in one group", () => {
  const unique = ["Base.stl", "Clip.stl", "Door.stl", "Foot.stl", "Hook.stl", "Knob.stl"].map((n) => file(n));
  assert.equal(groupStls(unique, "Tools/Winder").grouped, false);

  const samePrefix = ["Tray 1.stl", "Tray 2.stl", "Tray 3.stl", "Tray 4.stl", "Tray 5.stl", "Tray 6.stl"].map((n) => file(n));
  assert.equal(groupStls(samePrefix, "Tools/Winder").grouped, false);
});

test("groupStls separates generated subfolder after main parts", () => {
  const stls = [
    file("Sign - Bob.stl", "generated"),
    file("Stand.stl"),
    file("Base.stl"),
  ];
  const res = groupStls(stls, "Tools/Winder");
  assert.equal(res.grouped, true);
  assert.deepEqual(res.groups.map((g) => g.label), ["Main", "Generated"]);
  assert.deepEqual(res.groups[0].items.map((f) => f.name), ["Base.stl", "Stand.stl"]);
});

test("groupStls ignores pure unit tokens when forming prefix clusters", () => {
  const stls = [
    file("10mm_washer.stl"),
    file("10mm_spacer.stl"),
    file("Arm_left.stl"),
    file("Arm_right.stl"),
    file("Clip_a.stl"),
    file("Clip_b.stl"),
  ];
  const res = groupStls(stls, "Tools/Winder");
  assert.deepEqual(res.groups.map((g) => g.label), ["Arm", "Clip", "Other"]);
  assert.deepEqual(res.groups[2].items.map((f) => f.name), ["10mm_spacer.stl", "10mm_washer.stl"]);
});

test("matchesPartQuery requires all space-separated tokens across name and subdir", () => {
  const f = file("Spooler Centering Disc for foreign Spools 60 mm.stl", "Heavy Load");
  assert.equal(matchesPartQuery(f, "Heavy Load", ""), true);
  assert.equal(matchesPartQuery(f, "Heavy Load", "spool 60"), true);
  assert.equal(matchesPartQuery(f, "Heavy Load", "heavy disc"), true);
  assert.equal(matchesPartQuery(f, "Heavy Load", "spool 55"), false);
});

test("pickPieces leaves off everything but the ticked parts", () => {
  const items = ["Frame", "Hub lid", "Strap"].map((name, i) => ({ key: `o${i}`, name }));
  assert.deepEqual(pickPieces(items, ["Frame.stl"]), { off: ["o1", "o2"], missing: [] });
  assert.deepEqual(pickPieces(items, ["Hub_lid.stl", "Strap.stl"]), { off: ["o0"], missing: [] });
  assert.deepEqual(pickPieces(items, ["Frame.stl", "Frame loose.stl"]), { off: ["o1", "o2"], missing: ["Frame loose.stl"] });
});

test("pickPieces needs the whole name, and knows parts and copies", () => {
  const items = ["Pen fit test - strap", "Sign · Text", "Sign · Base", "Clip (2)"].map((name, i) => ({ key: `o${i}`, name }));
  assert.deepEqual(pickPieces(items, ["Strap.stl"]).missing, ["Strap.stl"]);
  assert.deepEqual(pickPieces(items, ["Sign.stl"]).off, ["o0", "o3"]);
  assert.deepEqual(pickPieces(items, ["Text.stl", "Clip.stl"]).off, ["o0", "o2"]);
});

test("pickPreset stays with the loaded material", () => {
  const f = (name, type, user = false) => ({ name, type, user });
  const u1 = [f("Fiberon PETG-ESD @Snapmaker U1", "PETG"), f("Panchroma CoPE @Snapmaker U1", "PLA"), f("PolyLite PETG @Snapmaker U1", "PETG"),
    f("Snapmaker PETG @U1", "PETG"), f("Snapmaker PETG-CF @U1", "PETG-CF"), f("Snapmaker PLA @U1", "PLA")];
  const hf = { type: "PETG HF", vendor: "Generic" };
  assert.equal(pickPreset(u1, { ...hf, remembered: ["Panchroma CoPE @Snapmaker U1"] }), "Snapmaker PETG @U1");
  assert.equal(pickPreset(u1, { ...hf, remembered: [undefined, "PolyLite PETG @Snapmaker U1"] }), "PolyLite PETG @Snapmaker U1");
  assert.equal(pickPreset(u1, { type: "PETG-CF" }), "Snapmaker PETG-CF @U1");
  assert.equal(pickPreset(u1, { type: "TPU" }), "");
  assert.equal(pickPreset(u1, {}), "Snapmaker PLA @U1");
  const p1s = [f("DeepLee PLA PLA+ @Bambu Lab P1S 0.4 nozzle", "PLA", true), f("Generic PETG", "PETG"), f("Generic PETG HF @BBL X1C", "PETG"), f("Generic PLA", "PLA")];
  assert.equal(pickPreset(p1s, hf), "Generic PETG HF @BBL X1C");
  assert.equal(pickPreset(p1s, { type: "PETG", vendor: "Generic" }), "Generic PETG");
  assert.equal(pickPreset(p1s, { type: "PLA+", vendor: "Generic", suggested: "Generic PLA" }), "DeepLee PLA PLA+ @Bambu Lab P1S 0.4 nozzle");
});
