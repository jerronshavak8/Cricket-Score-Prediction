#!/usr/bin/env python3
"""
Validate a cricket API key and show exactly what it unlocks.

    python scripts/check_key.py                      # test whatever is in .env
    python scripts/check_key.py --cricapi YOUR_KEY   # test a key before saving it
    python scripts/check_key.py --rapidapi YOUR_KEY

Why this exists: the keyless ESPN feed returns only ONE match per competition,
so the board caps out at ~21 matches and carries no bilateral international
series. A free key lifts that to every match currently being played worldwide.
This script tells you, before you edit any config, whether a key works and how
many matches it actually returns -- so "is my key wrong or is there just no
cricket on?" is never a guess.

Free keys:
    CricAPI   https://cricketdata.org/          (no card, ~100 requests/day)
    RapidAPI  https://rapidapi.com/cricketapilive/api/cricbuzz-cricket
"""
import argparse
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import config  # noqa: E402


def _get(url, headers=None, timeout=15):
    req = urllib.request.Request(url, headers=headers or {})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", "replace"))


def check_cricapi(key):
    print("\nCricAPI (cricketdata.org)")
    if not key:
        print("   no key set — skipping")
        print("   get one free at https://cricketdata.org/")
        return 0
    url = f"https://api.cricapi.com/v1/currentMatches?apikey={urllib.parse.quote(key)}&offset=0"
    try:
        payload = _get(url)
    except Exception as exc:                                   # noqa: BLE001
        print(f"   request failed: {exc}")
        return 0

    if payload.get("status") == "failure":
        print(f"   REJECTED: {payload.get('reason')}")
        print("   double-check the key, or whether the daily quota is spent.")
        return 0

    matches = payload.get("data") or []
    info = payload.get("info") or {}
    print(f"   key accepted")
    if info:
        print(f"   quota: {info.get('hitsToday', '?')} used today "
              f"of {info.get('hitsLimit', '?')}")
    print(f"   matches returned: {len(matches)}")
    live = [m for m in matches if m.get("matchStarted") and not m.get("matchEnded")]
    print(f"   live right now  : {len(live)}")
    for m in matches[:10]:
        teams = " v ".join(m.get("teams") or ["?", "?"])
        state = "LIVE" if m in live else ("done" if m.get("matchEnded") else "upcoming")
        print(f"     [{state:8s}] {teams[:44]:44s} {(m.get('status') or '')[:36]}")
    if len(matches) > 10:
        print(f"     ... and {len(matches) - 10} more")
    return len(matches)


def check_rapidapi(key, host):
    print("\nRapidAPI Cricbuzz")
    if not key:
        print("   no key set — skipping")
        print("   get one free at "
              "https://rapidapi.com/cricketapilive/api/cricbuzz-cricket")
        return 0
    headers = {"X-RapidAPI-Key": key, "X-RapidAPI-Host": host,
               "Accept": "application/json"}
    total = 0
    for endpoint, label in (("matches/v1/live", "live"),
                            ("matches/v1/upcoming", "upcoming")):
        try:
            payload = _get(f"https://{host}/{endpoint}", headers=headers)
        except urllib.error.HTTPError as exc:
            body = exc.read()[:160].decode("utf-8", "replace")
            print(f"   {label}: HTTP {exc.code} — {body}")
            if exc.code in (401, 403):
                print("   key rejected, or you are not subscribed to this API on RapidAPI.")
            return total
        except Exception as exc:                               # noqa: BLE001
            print(f"   {label}: request failed: {exc}")
            return total

        count = 0
        names = []
        for type_match in payload.get("typeMatches", []) or []:
            for series in type_match.get("seriesMatches", []) or []:
                wrapper = series.get("seriesAdWrapper") or {}
                for raw in wrapper.get("matches", []) or []:
                    info = raw.get("matchInfo") or {}
                    count += 1
                    if len(names) < 6:
                        names.append(
                            f"{(info.get('team1') or {}).get('teamSName', '?')} v "
                            f"{(info.get('team2') or {}).get('teamSName', '?')} "
                            f"({wrapper.get('seriesName', '')[:28]})")
        total += count
        print(f"   {label}: {count} matches")
        for n in names:
            print(f"     {n}")
    return total


def check_espn():
    print("\nESPN (keyless, always on)")
    try:
        from app.providers import espn
        matches = espn.fetch_matches()
    except Exception as exc:                                   # noqa: BLE001
        print(f"   failed: {exc}")
        return 0
    live = [m for m in matches if m["status"] == "live"]
    print(f"   competitions polled: {len(espn.LEAGUES)}")
    print(f"   matches in window  : {len(matches)}")
    print(f"   live right now     : {len(live)}")
    for m in matches[:10]:
        print(f"     [{m['status']:9s}] {m['team1'][:20]} v {m['team2'][:20]}"
              f"  ({m['start_time'][:10]})")
    print("   NOTE: ESPN's public endpoint returns only ONE match per")
    print("         competition, and carries no bilateral international series.")
    return len(matches)


def main():
    ap = argparse.ArgumentParser(description="Validate cricket API keys.")
    ap.add_argument("--cricapi", help="CricAPI key to test (overrides .env)")
    ap.add_argument("--rapidapi", help="RapidAPI key to test (overrides .env)")
    args = ap.parse_args()

    cricapi_key = args.cricapi or config.CRICAPI_KEY
    rapidapi_key = args.rapidapi or config.RAPIDAPI_KEY

    print("=" * 60)
    print("  Cricket feed check")
    print("=" * 60)

    espn_n = check_espn()
    cricapi_n = check_cricapi(cricapi_key)
    rapid_n = check_rapidapi(rapidapi_key, config.RAPIDAPI_HOST)

    print("\n" + "=" * 60)
    best = max(espn_n, cricapi_n, rapid_n)
    if cricapi_n or rapid_n:
        print(f"  Best coverage: {best} matches.")
        print("  Save the working key in .env and restart `python run.py`.")
    elif espn_n:
        print(f"  Only the keyless ESPN feed is active ({espn_n} matches).")
        print("  For every match worldwide, add a free key:")
        print("     https://cricketdata.org/   ->  CRICAPI_KEY=... in .env")
        print("  Then re-run this script to confirm.")
    else:
        print("  No feed returned any matches.")
        print("  Either there is genuinely no cricket on, or you are offline.")
    print("=" * 60)


if __name__ == "__main__":
    main()
