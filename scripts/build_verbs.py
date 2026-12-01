"""Snapshot a verb for every tool in the Arcade catalog into data/arcade_verbs.json.

    op run -- python scripts/build_verbs.py      # with ARCADE_API_KEY as an op:// reference

Reads ARCADE_API_KEY (and ARCADE_BASE_URL) from the environment only; never
prints it. Writes {"built": date, "count": n, "toolkits": {...}, "verbs": {"Gmail.SendEmail": "ship", ...}}.
"""

from __future__ import annotations

import importlib.util
import json
import os
import sys
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("afh_verbs", ROOT / "verbs.py")
verbs = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(verbs)


def main() -> None:
    if not os.environ.get("ARCADE_API_KEY"):
        sys.exit("ARCADE_API_KEY is not set (export it, e.g. op run -- python3 scripts/build_verbs.py)")
    from arcadepy import Arcade

    kwargs = {"api_key": os.environ["ARCADE_API_KEY"]}
    if os.environ.get("ARCADE_BASE_URL"):
        kwargs["base_url"] = os.environ["ARCADE_BASE_URL"]
    client = Arcade(**kwargs)
    out: dict[str, str] = {}
    toolkits: dict[str, int] = {}
    offset = 0
    while True:
        page = client.tools.list(limit=250, offset=offset)
        if not page.items:
            break
        for tool in page.items:
            d = tool.model_dump()
            name = d["qualified_name"]
            behavior = ((d.get("metadata") or {}).get("behavior")) or None
            out[name] = verbs.classify(name, behavior)
            tk = (d.get("toolkit") or {}).get("name") or name.split(".")[0]
            toolkits[tk] = toolkits.get(tk, 0) + 1
        offset += len(page.items)
        if offset >= (page.total_count or 0):
            break
    data = {"built": date.today().isoformat(), "count": len(out), "toolkits": dict(sorted(toolkits.items())),
            "verbs": dict(sorted(out.items()))}
    path = ROOT / "data" / "arcade_verbs.json"
    path.parent.mkdir(exist_ok=True)
    path.write_text(json.dumps(data, separators=(",", ":")) + "\n")
    counts = {v: list(out.values()).count(v) for v in ("look", "draft", "ship")}
    print(f"{len(out)} tools in {len(toolkits)} toolkits -> {path.relative_to(ROOT)}: {counts}")


if __name__ == "__main__":
    main()
