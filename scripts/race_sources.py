#!/usr/bin/env python3
"""
Race every configured source against every other, on the same live match.

    python scripts/race_sources.py                 # watch all live matches
    python scripts/race_sources.py --minutes 10

This is how you decide which API to pay for, and how you find out whether you
are actually beating a rival app. Vendor marketing will not tell you; only
measurement will.

The method is simple and hard to fool: for one real match, ask every source at
the same instant how many balls it has seen. Balls bowled only ever increases,
so the source reporting more balls is genuinely further ahead -- no clock
comparison needed, which matters because feeds disagree about the clock and some
stamp responses at generation rather than observation.

What you get per source:
  * how often it was the FIRST to have a given ball
  * its median lag behind whichever source was fastest, in balls and seconds
  * its fetch time

How to use the result:
  * If one source wins nearly every ball, route everything through it.
  * If sources trade wins, keep them ALL -- app/fusion.py already takes
    whichever is ahead per match, so racing several mediocre feeds beats one
    good feed. That is the only way to out-run a better-funded competitor
    without out-spending it.
  * Benchmark any paid feed against these numbers before committing.
"""
import argparse
import os
import statistics
import sys
import time
from collections import defaultdict

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import config  # noqa: E402
from app.providers import espn  # noqa: E402


def _balls(overs):
    try:
        overs = float(overs)
    except (TypeError, ValueError):
        return 0
    return int(overs) * 6 + round((overs - int(overs)) * 10)


def sample_espn_scoreboard(match):
    """Balls seen by the aggregated scoreboard."""
    league_id = (match.get("extra") or {}).get("league_id")
    started = time.perf_counter()
    rows = espn.fetch_league(league_id, espn.today_stamp())
    ms = (time.perf_counter() - started) * 1000
    for row in rows:
        if row.get("provider_id") == match.get("provider_id"):
            return sum(_balls(i.get("overs")) for i in row.get("scorecard") or []), ms
    return None, ms


def sample_espn_playbyplay(match):
    """Balls seen by the per-delivery commentary feed."""
    started = time.perf_counter()
    data = espn.fetch_recent_balls(match, want=4)
    ms = (time.perf_counter() - started) * 1000
    if not data or not data.get("state"):
        return None, ms
    return _balls(data["state"].get("overs")), ms


SOURCES = {
    "espn:scoreboard": sample_espn_scoreboard,
    "espn:playbyplay": sample_espn_playbyplay,
}

# Keyed providers join the race automatically once a key is present. Each needs
# a sampler returning (balls_seen, fetch_ms) -- add one here when you wire a feed.
if config.CRICAPI_KEY:
    def sample_cricapi(match):
        from app.providers import cricapi
        started = time.perf_counter()
        try:
            rows = cricapi.fetch_matches()
        except Exception:                                  # noqa: BLE001
            return None, (time.perf_counter() - started) * 1000
        ms = (time.perf_counter() - started) * 1000
        key = match.get("key")
        for row in rows:
            if row.get("key") == key:
                return sum(_balls(i.get("overs")) for i in row.get("scorecard") or []), ms
        return None, ms
    SOURCES["cricapi"] = sample_cricapi


def main():
    ap = argparse.ArgumentParser(description="Race data sources on a live match.")
    ap.add_argument("--minutes", type=float, default=5.0)
    ap.add_argument("--interval", type=float, default=4.0)
    args = ap.parse_args()

    print("=" * 70)
    print("  Source race")
    print("=" * 70)
    print(f"  sources in the race: {', '.join(SOURCES)}")
    if len(SOURCES) < 2:
        print("  (only one source configured -- add a key to compare vendors)")

    espn._load_cache()
    live = [m for m in espn.fetch_matches() if m["status"] in ("live", "innings break")]
    if not live:
        print("\n  No live match right now. A race needs balls actually being bowled.")
        print("  Re-run while a match is in progress.")
        return
    match = live[0]
    print(f"\n  match: {match['team1']} v {match['team2']}")
    print(f"         {match['competition'][:56]}\n")

    wins = defaultdict(int)
    deficit = defaultdict(list)
    fetch_ms = defaultdict(list)
    rounds = 0

    deadline = time.time() + args.minutes * 60
    print(f"  {'time':8s}  " + "  ".join(f"{n[:16]:>16s}" for n in SOURCES))
    print("  " + "-" * (10 + 18 * len(SOURCES)))
    try:
        while time.time() < deadline:
            seen = {}
            for name, sampler in SOURCES.items():
                try:
                    balls, ms = sampler(match)
                except Exception:                          # noqa: BLE001
                    balls, ms = None, 0
                seen[name] = balls
                if ms:
                    fetch_ms[name].append(ms)

            values = [b for b in seen.values() if b is not None]
            if values:
                rounds += 1
                best = max(values)
                for name, balls in seen.items():
                    if balls is None:
                        continue
                    if balls == best:
                        wins[name] += 1
                    deficit[name].append(best - balls)
            row = "  ".join(
                f"{(str(seen[n]) + ' balls') if seen[n] is not None else '-':>16s}"
                for n in SOURCES)
            print(f"  {time.strftime('%H:%M:%S'):8s}  {row}")
            time.sleep(args.interval)
    except KeyboardInterrupt:
        print("\n  (stopped)")

    print("\n" + "=" * 70)
    if not rounds:
        print("  No source returned a ball count. Nothing to compare.")
        print("=" * 70)
        return

    print(f"  rounds sampled: {rounds}\n")
    print(f"  {'source':20s} {'led':>6s} {'lead rate':>10s} {'median behind':>14s} {'fetch':>9s}")
    print("  " + "-" * 64)
    for name in SOURCES:
        if name not in deficit or not deficit[name]:
            print(f"  {name:20s} {'-':>6s} {'no data':>10s}")
            continue
        led = wins[name]
        behind = statistics.median(deficit[name])
        ms = statistics.median(fetch_ms[name]) if fetch_ms[name] else 0
        print(f"  {name:20s} {led:>6d} {100 * led / rounds:>9.0f}% "
              f"{behind:>10.1f} balls {ms:>7.0f}ms")

    ranked = sorted(((n, wins[n]) for n in SOURCES if deficit.get(n)),
                    key=lambda kv: -kv[1])
    if ranked:
        top, top_wins = ranked[0]
        print(f"\n  Fastest source: {top}  (led {100 * top_wins / rounds:.0f}% of rounds)")
        if len(ranked) > 1 and ranked[1][1] > rounds * 0.15:
            print("  The sources trade wins, so keep them all -- fusion.py takes whichever")
            print("  is ahead per match, which beats relying on any single one.")
    print("=" * 70)


if __name__ == "__main__":
    main()
