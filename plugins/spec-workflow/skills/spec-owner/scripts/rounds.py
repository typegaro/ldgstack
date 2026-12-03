#!/usr/bin/env python3
"""Compare owner-mode pilot specs with the rest of the archive: wall clock, verify and fix rounds, and bugs.

    rounds.py --ids 191,192 [--root <project>] [--since 150] [--json]

Reads implementation/archive/*.json. A spec's wall clock runs from record creation to its last update. A round is
one assignment of that role. A fixed bug is one that went through a fix and a retest (status verified).
"""
from __future__ import annotations

import argparse
import json
import math
import statistics
import sys
from datetime import datetime
from pathlib import Path
from typing import Any


def minutes(start: str, end: str) -> float:
    parse = lambda value: datetime.fromisoformat(value.replace("Z", "+00:00"))
    return (parse(end) - parse(start)).total_seconds() / 60


def measure(record: dict[str, Any]) -> dict[str, Any]:
    roles = [item.get("role") for item in record.get("assignments", [])]
    bugs = record.get("bugs", [])
    return {
        "feature": record.get("feature"),
        "wall_minutes": minutes(record["created_at"], record["updated_at"]),
        "tester_rounds": roles.count("tester"),
        "fixer_rounds": roles.count("fixer"),
        "bugs": len(bugs),
        "fixed_bugs": sum(1 for bug in bugs if bug.get("status") == "verified"),
        "low_bugs": sum(1 for bug in bugs if bug.get("severity") == "low"),
    }


def summary(rows: list[dict[str, Any]]) -> dict[str, Any]:
    if not rows:
        return {"specs": 0}
    column = lambda key: [row[key] for row in rows]
    walls = sorted(column("wall_minutes"))
    return {
        "specs": len(rows),
        "wall_hours_median": round(statistics.median(walls) / 60, 1),
        "wall_hours_p90": round(walls[math.ceil(0.9 * len(walls)) - 1] / 60, 1),
        "tester_rounds_median": statistics.median(column("tester_rounds")),
        "fixer_rounds_median": statistics.median(column("fixer_rounds")),
        "bugs_mean": round(statistics.mean(column("bugs")), 1),
        "fixed_bugs_mean": round(statistics.mean(column("fixed_bugs")), 1),
        "low_share": round(sum(column("low_bugs")) / max(1, sum(column("bugs"))), 2),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--ids", required=True, help="comma-separated pilot spec ids")
    parser.add_argument("--root", default=".", help="project root holding implementation/")
    parser.add_argument("--since", type=int, default=0, help="baseline: only specs with this id or higher")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()
    pilot = {int(part) for part in args.ids.split(",") if part.strip()}
    archive = Path(args.root) / "implementation" / "archive"
    if not archive.is_dir():
        print(f"error: {archive} does not exist", file=sys.stderr)
        return 1
    groups: dict[str, list[dict[str, Any]]] = {"pilot": [], "baseline": []}
    for path in sorted(archive.glob("[0-9][0-9][0-9][0-9]-*.json")):
        number = int(path.name[:4])
        record = json.loads(path.read_text(encoding="utf-8"))
        if not record.get("assignments"):
            continue
        if number in pilot:
            groups["pilot"].append(measure(record))
        elif number >= args.since:
            groups["baseline"].append(measure(record))
    result: dict[str, Any] = {name: summary(rows) for name, rows in groups.items()}
    result["pilot_specs"] = [{**row, "wall_minutes": round(row["wall_minutes"])} for row in groups["pilot"]]
    missing = sorted(pilot - {int(row["feature"][:4]) for row in groups["pilot"]})
    if missing:
        result["not_archived"] = missing
    if args.json:
        print(json.dumps(result, indent=2))
        return 0
    keys = [key for key in result["baseline"] if key != "specs"] if result["baseline"]["specs"] else []
    print(f"{'':22} {'pilot':>8} {'baseline':>9}")
    print(f"{'specs':22} {result['pilot']['specs']:>8} {result['baseline']['specs']:>9}")
    for key in keys:
        print(f"{key:22} {result['pilot'].get(key, '-'):>8} {result['baseline'][key]:>9}")
    if missing:
        print(f"not archived yet: {', '.join(map(str, missing))}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
