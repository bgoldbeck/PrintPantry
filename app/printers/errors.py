"""Plain-language explanations for printer errors.

The Snapmaker U1's Klipper puts its last error in ``print_stats.exception`` as
``{id, index, code, message, level}``; ``index`` is the toolhead (0 = T1) for
toolhead errors. The codes below come from the U1's own Klipper source
(Snapmaker/u1-klipper, checked Nov 2026): ``id`` 523 is a toolhead/filament
problem, 531 a print-job problem, 522/526/527 the mainboard or heaters, 529 a
bad G-code command, 530 bed levelling. The 532-2 camera alert was observed on a live U1.

A problem is a dict the UI can show as is:
``{title, detail, fix: [steps], head: int | None, code, raw, action}``, where
``action`` names a button the app can offer ("set_filament").
"""

from __future__ import annotations

import json
import re
from pathlib import Path

# (id, code) -> (title, detail, fix steps, action). "{t}" is the toolhead name (T1..T4).
U1_CODES: dict[tuple[int, int], tuple[str, str, list[str], str]] = {
    (532, 2): (
        "Possible spaghetti detected",
        "The U1 camera spotted what looks like loose filament. A stray strand in the background "
        "can look similar, so this may be a false alarm.",
        ["Check the camera view for loose loops or a shifted part. If the view is unclear, inspect in person.",
         "Cancel the print if the part has lifted or shifted, or filament is piling up.",
         "If paused, choose Resume only if the part is secure, the layers look intact and the nozzle path is clear. "
         "Watch the next few layers. If the alert returns, inspect again before resuming."],
        "",
    ),
    (523, 0): (
        "{t} ran out of filament",
        "The filament sensor on {t} stopped seeing filament, so the printer paused.",
        ["Load a new spool on {t} (Filament page on the printer, or feed it by hand).",
         "Check the filament type and colour for {t} are set.",
         "Press Resume."],
        "",
    ),
    (523, 38): (
        "{t} filament looks tangled",
        "The tangle sensor on {t} saw the nozzle pull filament but the spool didn't turn, "
        "so it paused. Usually the spool is snagged, crossed over itself, or the spool holder is stuck.",
        ["Check the {t} spool turns freely and the filament isn't crossed or caught.",
         "Pull a little filament off the spool by hand so it feeds freely.",
         "Make sure {t} has a filament type set (the U1 won't resume without one).",
         "Press Resume. If it keeps stopping with nothing wrong, lower the tangle sensitivity in Settings."],
        "",
    ),
    (523, 39): (
        "{t} has no filament type set",
        "This print uses {t}, but the printer doesn't know what filament is in it "
        "(no RFID tag and none picked on the screen). The U1 refuses to start or resume until it's set.",
        ["Set the filament for {t} with the button below (or on the printer's Filament page).",
         "Press Resume."],
        "set_filament",
    ),
    (523, 48): (
        "Toolhead contacts lost connection",
        "The printer saw the pogo-pin contacts between a toolhead and the carriage drop out during the print.",
        ["Wipe the toolhead and carriage contacts clean.",
         "Make sure each toolhead is seated properly.",
         "Press Resume, or cancel and restart the print if it won't continue."],
        "",
    ),
    (523, 2): (
        "{t} heater problem",
        "The printer lost contact with the heater or temperature sensor on {t}.",
        ["Check {t} is seated and its contacts are clean.", "Restart the printer if the error stays."],
        "",
    ),
    (523, 3): (
        "{t} isn't heating properly",
        "{t}'s temperature didn't follow its heater (heater or sensor fault, or a draft/blob on the nozzle).",
        ["Check {t} for a filament blob around the nozzle and its sock.", "Restart the printer, then try again."],
        "",
    ),
    (523, 9000): ("Flow calibration failed", "Flow calibration stopped with an error.",
                  ["Check the filament on the toolhead it was calibrating, then try again."], ""),
    (523, 9001): ("Flow calibration not allowed", "The printer won't run flow calibration right now.",
                  ["Make sure the printer is idle and the filament is set, then try again."], ""),
    (531, 10): ("Can't read the print file", "The printer couldn't read the G-code file.",
                ["Send the print again from Print Pantry."], ""),
    (531, 21): ("Filament is still loading", "Auto feeding is in progress, so the print can't start yet.",
                ["Wait for loading to finish on the printer, then start again."], ""),
    (531, 26): ("Nothing to resume", "The printer isn't paused, so there's nothing to resume.", [], ""),
    (531, 27): ("Nothing to pause", "The printer isn't printing, so it can't pause.", [], ""),
    (530, 29): ("Bed levelling failed", "Probing the bed for the mesh failed.",
                ["Clear the bed and clean the build plate.", "Run Bed mesh calibration again."], ""),
    (522, 14): ("Mainboard error", "The printer's mainboard reported a fault.",
                ["Restart the printer from its screen or power switch."], ""),
    (522, 15): ("Heater safety stop", "A heater didn't behave as expected and the printer shut it off.",
                ["Let it cool, check for blobs on the nozzles, then restart the printer."], ""),
    (526, 0): ("Mainboard stopped responding", "Klipper lost contact with the mainboard.",
               ["Restart the printer."], ""),
    (526, 1): ("Bed heater problem", "The bed's temperature didn't follow its heater.",
               ["Restart the printer, then try again."], ""),
    (527, 0): ("Toolhead board stopped responding", "Klipper lost contact with a toolhead board.",
               ["Check the toolheads are seated, then restart the printer."], ""),
}
LEVELS = {1: "warning", 2: "error", 3: "error"}

NOT_EDITED = re.compile(r"\be(\d)\s+not\s+edit\s+filament", re.I)
RUNOUT = re.compile(r"\be(\d)_filament\s+runout", re.I)
TANGLED = re.compile(r"extruder\[(\d)\].*tangled|tangled", re.I)


def head_name(index) -> str:
    return f"T{int(index) + 1}" if isinstance(index, int) and index >= 0 else "a toolhead"


def _fill(text: str, t: str) -> str:
    return text.replace("{t}", t)


def problem(code_id: int, code: int, index, raw: str, level: int | None = None) -> dict:
    t = head_name(index)
    title, detail, fix, action = U1_CODES.get((code_id, code), ("", "", [], ""))
    if not title:
        title = raw.strip().rstrip("!").capitalize() or "Printer error"
        detail = "The printer reported an error Print Pantry doesn't have an explanation for yet."
        fix = ["Check the printer's screen for details."]
    head = int(index) if isinstance(index, int) and index >= 0 and code_id == 523 else None
    if (code_id, code) == (523, 39) and head is None:
        title = title.replace("{t}", "A toolhead")
    return {
        "title": _fill(title, t),
        "detail": _fill(detail, t),
        "fix": [_fill(f, t) for f in fix],
        "head": head,
        "code": f"{code_id}-{code}",
        "raw": raw,
        "level": LEVELS.get(level or 2, "error"),
        "action": action,
    }


def u1_exception(exc) -> dict | None:
    """``print_stats.exception`` (or one entry of ``exception_manager.exceptions``) to a problem."""
    if not isinstance(exc, dict) or not exc:
        return None
    try:
        code_id, code = int(exc.get("id")), int(exc.get("code"))
    except (TypeError, ValueError):
        return None
    index = exc.get("index")
    index = int(index) if isinstance(index, (int, float)) else None
    return problem(code_id, code, index, str(exc.get("message") or ""), exc.get("level"))


def u1_text(text: str) -> dict | None:
    """Recognise a U1 error message (e.g. a refused RESUME) without a code."""
    if not text:
        return None
    if re.search(r"\bdetected (?:noodles?|spaghetti)\b|\bspaghetti detected\b", text, re.I):
        return problem(532, 2, None, text)
    if m := NOT_EDITED.search(text):
        return problem(523, 39, int(m.group(1)), text)
    if m := RUNOUT.search(text):
        return problem(523, 0, int(m.group(1)), text)
    if TANGLED.search(text):
        m = re.search(r"\[(\d)\]", text)
        return problem(523, 38, int(m.group(1)) if m else None, text)
    return None


def unset_heads_blocker(heads: list[int]) -> dict:
    """The print uses toolheads with no filament type, which blocks resume."""
    names = ", ".join(head_name(i) for i in heads)
    p = problem(523, 39, heads[0], f"e{heads[0]} not edit filament")
    if len(heads) > 1:
        p["title"] = f"{names} have no filament type set"
        p["detail"] = (f"This print uses {names}, but the printer doesn't know what filament is in them. "
                       "The U1 won't resume until each one is set.")
        p["fix"] = [f"Set the filament for {names} with the button below (or on the printer's Filament page).",
                    "Press Resume."]
    p["heads"] = heads
    return p


# ---------------------------------------------------------------- Bambu (P1S)
# The P1S reports a stop as ``print_error`` (an int shown as e.g. 0700-8011) and
# its live warnings as ``hms`` entries ``{attr, code}`` (shown as
# 0700_2000_0002_0001). Bambu's own text for both comes from its public list
# (tools/update_bambu_codes.py saves it to bambu_codes.json). On top of that,
# BAMBU_PLAIN gives the common stops a short title and concrete steps.
BAMBU_WIKI_HMS = "https://wiki.bambulab.com/en/x1/troubleshooting/hmscode/{}"
BAMBU_LOOKUP = "https://e.bambulab.com/index.php?e={}"  # Bambu's own code -> wiki redirect
RESUME = "Press Resume when it's fixed, or Cancel."

_RUNOUT_AMS = ("Filament ran out", [
    "Put a new spool in the same AMS slot and push the end in until the AMS grabs it.",
    "Press Resume.",
])
_RUNOUT_EXT = ("Filament ran out", [
    "Cut the end of the new filament at an angle and feed it into the tube on the back "
    "until the extruder grabs it.",
    "Press Resume.",
])
# "XXXX-XXXX" -> (title, fix steps, level)
BAMBU_PLAIN: dict[str, tuple[str, list[str], str]] = {
    "0300-8004": (*_RUNOUT_AMS, "error"),
    "07FF-8011": (*_RUNOUT_EXT, "error"),
    "0300-4006": ("Nozzle is clogged", [
        "Heat the nozzle and push filament through by hand, or do a cold pull.",
        "If nothing comes out, cancel the print and clear the nozzle (the wiki link has the steps).",
    ], "error"),
    "0300-8016": ("Nozzle is clogged", [
        "Watch the nozzle: heat it and push filament through by hand, or do a cold pull.",
        "If filament flows again press Resume, otherwise Cancel and clear the nozzle.",
    ], "error"),
    "0300-800D": ("Extruder isn't pushing filament", [
        "Check the spool turns freely and the filament isn't tangled or snapped in the tube.",
        "Look for a clog: heat the nozzle and push filament through by hand.",
        RESUME,
    ], "error"),
    "0300-8002": ("First layer looks wrong", [
        "Look at the first layer (camera or in person).",
        "If it's stuck down and even, press Resume. If not, Cancel, clean the plate and print again.",
    ], "warning"),
    "0300-8003": ("Print looks like spaghetti", [
        "Check the camera: if the print came loose, Cancel and clear the bed.",
        "If it looks fine, press Resume (lower the AI sensitivity if this keeps happening).",
    ], "warning"),
    "0300-800A": ("Filament piled up at the waste chute", [
        "Clear the purged filament from the chute at the back left.",
        "Press Resume.",
    ], "error"),
    "0300-8005": ("Toolhead front cover fell off", [
        "Clip the front cover back onto the toolhead.",
        "Check the print still looks okay, then press Resume.",
    ], "error"),
    "0300-8017": ("Something is on the bed", [
        "Remove whatever is on the build plate (old print, purge blob, tools).",
        "Press Resume.",
    ], "error"),
    "0300-8019": ("Build plate not detected", [
        "Seat the build plate flat against the back pins, with nothing under it.",
        "Press Resume.",
    ], "error"),
    "0300-800C": ("Toolhead skipped steps", [
        "Check nothing is blocking the toolhead (a curled-up print, a blob, a cable).",
        "Check the print: if it shifted, Cancel. Otherwise press Resume.",
    ], "error"),
    "0300-8001": ("Paused from the printer or app", ["Press Resume to carry on."], "warning"),
    "0300-8013": ("Paused by the file", ["This pause was added in the slicer (e.g. to swap colour). Do that, then press Resume."], "warning"),
    "0300-8000": ("Paused", ["Check the print looks okay, then press Resume."], "warning"),
    "0300-4000": ("Z homing failed", [
        "Clear anything under the nozzle and clean the build plate.",
        "Start the print again.",
    ], "error"),
    "0300-4002": ("Bed levelling failed", [
        "Clean the plate and the nozzle tip, and make sure the plate sits flat.",
        "Start the print again.",
    ], "error"),
    "0300-4008": ("AMS couldn't change filament", [
        "Check the filament from the AMS isn't tangled or snapped in the tubes.",
        "Try loading that slot from the printer's screen, then press Resume.",
    ], "error"),
}
for _ams in range(4):
    BAMBU_PLAIN[f"070{_ams}-8011"] = (*_RUNOUT_AMS, "error")

_codes: dict | None = None


def bambu_codes() -> dict:
    global _codes
    if _codes is None:
        try:
            _codes = json.loads((Path(__file__).with_name("bambu_codes.json")).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            _codes = {"error": {}, "hms": {}}
    return _codes


def _sentences(text: str) -> list[str]:
    return [s.strip() for s in re.split(r"(?<=[.!?;])\s+", text) if s.strip()]


def _plain_steps(text: str) -> tuple[str, list[str]]:
    """Bambu's text -> (what happened, the steps it asks for)."""
    said, steps = [], []
    for s in _sentences(text):
        s = s.rstrip(";") + ("" if s.endswith((".", "!", "?")) else ".")
        m = re.match(r"(?i)(please|you can)\s+(.*)", s)
        if m:
            steps.append(m.group(2)[:1].upper() + m.group(2)[1:])
        else:
            said.append(s)
    return " ".join(said), steps


def _rest(said: str, title: str) -> str:
    """What Bambu said, minus the sentence already used as the title."""
    return " ".join(x for x in _sentences(said) if not x.rstrip(".;!? ").startswith(title)).strip()


def _title(text: str) -> str:
    first = _sentences(text)[0] if text else ""
    first = re.split(r";\s*please|, please", first, flags=re.I)[0]
    return first.rstrip(".;! ")


def hms_code(entry: dict) -> str | None:
    """One ``hms`` entry -> "0700200000020001"."""
    try:
        return f"{int(entry['attr']):08X}{int(entry['code']):08X}"
    except (KeyError, TypeError, ValueError):
        return None


def hms_label(code: str) -> str:
    return "_".join(code[i:i + 4] for i in range(0, 16, 4))


def bambu_hms(entry: dict) -> dict | None:
    """One live HMS warning -> a problem, or None if it's unknown."""
    code = hms_code(entry)
    text = bambu_codes()["hms"].get(code or "")
    if not text:
        return None
    said, steps = _plain_steps(text)
    severity = int(code[8:12], 16)  # 1 fatal, 2 serious, 3 common, 4 info
    return {
        "title": _title(text), "detail": _rest(said, _title(text)),
        "fix": steps, "head": None, "code": hms_label(code), "raw": text,
        "level": "error" if severity <= 2 else "warning", "action": "",
        "link": BAMBU_WIKI_HMS.format(hms_label(code)), "link_label": "Bambu wiki",
    }


def bambu_error(err: int, hms: list | None = None, state: str = "paused") -> tuple[dict, list[dict]]:
    """A P1S ``print_error`` (plus its live HMS list) -> (problem, other HMS problems).

    The HMS entry from the same part of the printer (e.g. 0700_2000_0002_0001 for
    AMS run-out 0700-8011) usually names the exact slot and has its own wiki page,
    so it is folded into the main problem; the rest come back as extra warnings.
    """
    hex8 = f"{err:08X}"
    code = f"{hex8[:4]}-{hex8[4:]}"
    text = bambu_codes()["error"].get(hex8, "")
    extra = [p for p in (bambu_hms(e) for e in (hms or []) if isinstance(e, dict)) if p]
    match = next((p for p in extra if p["code"][:2] == hex8[:2]), None)
    if match:
        extra.remove(match)

    said, steps = _plain_steps(text)
    plain = BAMBU_PLAIN.get(code)
    if plain:
        title, steps, level = plain[0], list(plain[1]), plain[2]
    elif text:
        title, level = _title(text), "error"
    else:
        title, level = f"Printer error {code}", "error"
        said = "Print Pantry doesn't know this code yet. The printer's screen shows the full message."
        steps = ["Read the message on the printer's screen and fix what it asks for."]
    detail = match["title"] + "." if match else _rest(said, title)
    if state == "paused" and not any("resume" in s.lower() for s in steps):
        steps.append(RESUME)
    return {
        "title": title, "detail": detail, "fix": steps, "head": None, "code": code,
        "raw": text or code, "level": level, "action": "",
        "link": match["link"] if match else BAMBU_LOOKUP.format(hex8),
        "link_label": "Bambu wiki",
    }, extra
