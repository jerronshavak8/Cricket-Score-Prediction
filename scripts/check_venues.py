#!/usr/bin/env python3
"""
Report which venues in the historical dataset do NOT resolve to an entry in
data/venues.json.

    python scripts/check_venues.py
    python scripts/check_venues.py --min 5      # only grounds with 5+ matches

Why bother: an unresolved venue silently degrades three things at once. There
is no latitude/longitude, so the weather lookup returns nothing and the
bat/bowl model loses its dew and swing inputs; there is no pitch profile, so it
falls back to "balanced"; and the ground's observed bat-first record never gets
attached to the right key. The app keeps working, but it quietly gets less
accurate at that ground.

Fixing it is cheap: copy the printed name into the `aliases` list of the right
venue in data/venues.json, or add a new venue entry with coordinates.
"""
import argparse
import csv
import os
import sys
from collections import Counter

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import config, venues  # noqa: E402


def main():
    ap = argparse.ArgumentParser(description="Find venues missing from data/venues.json")
    ap.add_argument("--min", type=int, default=1,
                    help="only report grounds with at least this many matches")
    args = ap.parse_args()

    if not os.path.exists(config.HISTORY_CSV):
        sys.exit(f"No dataset at {config.HISTORY_CSV}")

    with open(config.HISTORY_CSV, newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))

    counts = Counter(r.get("venue", "").strip() for r in rows if r.get("venue"))
    resolved, unresolved = [], []
    for name, n in counts.items():
        (resolved if venues.resolve(name) else unresolved).append((name, n))

    resolved.sort(key=lambda x: -x[1])
    unresolved.sort(key=lambda x: -x[1])

    total = sum(counts.values())
    matched_matches = sum(n for _, n in resolved)
    print(f"Dataset : {len(rows)} matches across {len(counts)} distinct venue strings")
    print(f"Resolved: {len(resolved)} venues covering {matched_matches}/{total} matches "
          f"({100 * matched_matches / max(1, total):.1f}%)\n")

    shown = [(name, n) for name, n in unresolved if n >= args.min]
    if not shown:
        print("Every venue meeting the threshold resolves. Nothing to do.")
        return

    print(f"UNRESOLVED ({len(shown)} venues, {sum(n for _, n in shown)} matches) —")
    print("add each as an alias under the right ground in data/venues.json:\n")
    width = max(len(name) for name, _ in shown)
    for name, n in shown:
        print(f"  {n:5d}  {name.ljust(width)}")

    print("\nExample edit in data/venues.json:")
    print('  "Wankhede Stadium, Mumbai": {')
    print('     ... ,')
    print(f'     "aliases": ["Wankhede Stadium", "{shown[0][0]}"]')
    print("  }")


if __name__ == "__main__":
    main()
