"""Refresh app/printers/bambu_codes.json from Bambu Lab's public error-code list.

Bambu Studio and the Handy app look codes up at e.bambulab.com/query.php; this
saves the English text so Print Pantry can explain P1S errors offline.

    python tools/update_bambu_codes.py
"""

from __future__ import annotations

import json
import sys
import urllib.request
from pathlib import Path

URL = "https://e.bambulab.com/query.php?lang=en"
OUT = Path(__file__).resolve().parents[1] / "app" / "printers" / "bambu_codes.json"


def main() -> int:
    req = urllib.request.Request(URL, headers={"User-Agent": "PrintPantry"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        data = json.load(resp)["data"]

    def table(key: str) -> dict[str, str]:
        rows = data[key]["en"]
        return {r["ecode"].upper(): " ".join(r["intro"].split()) for r in rows if r.get("intro", "").strip()}

    out = {"ver": data["device_error"].get("ver"), "error": table("device_error"), "hms": table("device_hms")}
    OUT.write_text(json.dumps(out, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n", encoding="utf-8")
    print(f"{OUT.name}: {len(out['error'])} print errors, {len(out['hms'])} HMS codes (ver {out['ver']})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
