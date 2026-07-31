#!/usr/bin/env python3
"""
Download REAL historical cricket data from Cricsheet and rebuild
data/historical_matches.csv.

    python scripts/fetch_cricsheet.py                 # a sensible default set
    python scripts/fetch_cricsheet.py --list          # show every known bundle
    python scripts/fetch_cricsheet.py ipl bbl tests   # pick your own

This matters more than anything else you can do to the project. The shipped CSV
is synthetic sample data: it exercises every code path, but the Elo ratings and
venue records built from it are meaningless as cricket. Run this once and every
model starts learning from real matches -- Elo, venue bat-first records,
toss-decision splits and head-to-head all become real numbers.

Cricsheet (https://cricsheet.org) publishes ball-by-ball data for free. Please
credit them if you republish anything derived from it.
"""
import argparse
import csv
import io
import json
import os
import sys
import urllib.request
import zipfile
from collections import Counter

OUT_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                        "data", "historical_matches.csv")

BASE = "https://cricsheet.org/downloads"

# name -> (url slug, level)
BUNDLES = {
    "recent":      ("recently_played_male_json", "international"),
    "tests":       ("tests_male_json",           "international"),
    "odis":        ("odis_male_json",            "international"),
    "t20is":       ("t20is_male_json",           "international"),
    "odis_women":  ("odis_female_json",          "international"),
    "t20is_women": ("t20is_female_json",         "international"),
    "ipl":         ("ipl_male_json",             "league"),
    "bbl":         ("bbl_male_json",             "league"),
    "psl":         ("psl_male_json",             "league"),
    "cpl":         ("cpl_male_json",             "league"),
    "sa20":        ("sat_male_json",             "league"),
    "hundred":     ("hnd_male_json",             "league"),
    "blast":       ("ntb_male_json",             "league"),
    "county":      ("cch_male_json",             "domestic"),
    "sheffield":   ("ssh_male_json",             "domestic"),
}

DEFAULT_SET = ["t20is", "odis", "tests", "ipl", "bbl", "county"]

FIELDS = ["match_id", "date", "level", "competition", "match_format", "venue",
          "team1", "team2", "toss_winner", "toss_decision", "winner"]


def download(slug):
    url = f"{BASE}/{slug}.zip"
    print(f"  fetching {url}")
    req = urllib.request.Request(url, headers={"User-Agent": "cricket-predictor/2.0"})
    with urllib.request.urlopen(req, timeout=180) as resp:
        return zipfile.ZipFile(io.BytesIO(resp.read()))


def parse_match(raw, level):
    info = raw.get("info") or {}
    teams = info.get("teams") or []
    if len(teams) < 2:
        return None
    toss = info.get("toss") or {}
    outcome = info.get("outcome") or {}
    event = info.get("event") or {}

    if outcome.get("winner"):
        winner = outcome["winner"]
    elif outcome.get("result"):
        winner = outcome["result"]          # "draw", "tie", "no result"
    else:
        winner = "no result"

    return {
        "date": (info.get("dates") or ["unknown"])[0],
        "level": level,
        "competition": event.get("name") or info.get("team_type") or "",
        "match_format": info.get("match_type") or "?",
        "venue": info.get("venue") or "Unknown",
        "team1": teams[0],
        "team2": teams[1],
        "toss_winner": toss.get("winner", ""),
        "toss_decision": (toss.get("decision") or "").lower(),
        "winner": winner,
    }


def main():
    ap = argparse.ArgumentParser(
        description="Rebuild data/historical_matches.csv from Cricsheet.",
        formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("bundles", nargs="*",
                    help=f"bundles to fetch (default: {' '.join(DEFAULT_SET)})")
    ap.add_argument("--list", action="store_true", help="list known bundles and exit")
    ap.add_argument("--append", action="store_true",
                    help="add to the existing CSV instead of replacing it")
    args = ap.parse_args()

    if args.list:
        print("Known bundles (full catalogue: https://cricsheet.org/downloads/):")
        for name, (slug, level) in BUNDLES.items():
            print(f"  {name:12s} {level:14s} {BASE}/{slug}.zip")
        return

    wanted = args.bundles or DEFAULT_SET
    unknown = [b for b in wanted if b not in BUNDLES]
    if unknown:
        sys.exit(f"Unknown bundle(s): {', '.join(unknown)}. Try --list.")

    rows = []
    if args.append and os.path.exists(OUT_PATH):
        with open(OUT_PATH, newline="", encoding="utf-8") as f:
            rows = list(csv.DictReader(f))
        print(f"Starting from {len(rows)} existing rows.")

    for name in wanted:
        slug, level = BUNDLES[name]
        print(f"\n{name} ({level})")
        try:
            zf = download(slug)
        except Exception as exc:                      # noqa: BLE001
            print(f"  skipped: {exc}")
            print(f"  (check {BASE}/ -- Cricsheet occasionally renames a file)")
            continue

        added = 0
        for entry in zf.namelist():
            if not entry.endswith(".json"):
                continue
            try:
                with zf.open(entry) as f:
                    raw = json.load(f)
            except (json.JSONDecodeError, KeyError, zipfile.BadZipFile):
                continue
            row = parse_match(raw, level)
            if row:
                rows.append(row)
                added += 1
        print(f"  parsed {added} matches")

    if not rows:
        print("\nNothing downloaded -- data/historical_matches.csv left untouched.")
        return

    rows.sort(key=lambda r: r.get("date") or "")
    for i, row in enumerate(rows, start=1):
        row["match_id"] = i

    with open(OUT_PATH, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=FIELDS, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)

    formats = Counter(r["match_format"] for r in rows)
    venues = len({r["venue"] for r in rows})
    print(f"\nWrote {len(rows)} matches to {OUT_PATH}")
    print(f"  {rows[0]['date']} -> {rows[-1]['date']} | {venues} distinct venues")
    print(f"  formats: {dict(formats)}")
    print("\nRestart the server to pick up the new dataset.")
    print("Then run  python scripts/check_venues.py  to see which venue names")
    print("need aliases adding to data/venues.json.")


if __name__ == "__main__":
    main()
