#!/usr/bin/env python3
"""
Measure how far behind the ground your feed actually is.

    python scripts/measure_lag.py                 # watch every live match
    python scripts/measure_lag.py --minutes 10

This is the script that answers "can we be faster than Crex/Cricbuzz/Predik?"
with a number instead of an opinion.

It works because ESPN's play-by-play carries `bbbTimestamp` -- the moment the
scorer's ball was recorded. Comparing that to the wall clock splits the total
delay into the two parts that matter, and they are wildly different sizes:

    ball bowled ──▶ recorded in feed ──▶ we read it ──▶ your screen
                 │                    │              │
                 └── FEED LAG ────────┘              │
                     (seconds; the vendor's problem)  │
                                       └─ OUR LAG ───┘
                                          (milliseconds; ours)

If feed lag is 20s and our lag is 0.006s, then optimising our side further is
pointless -- 99.97% of the delay is upstream, and the only way to beat a rival
is to read a faster feed than they do. If feed lag turns out to be under a
second, the opposite is true and polling cadence is worth tuning.

Also reported: the interval between consecutive balls. Polling much faster than
that interval cannot help, because there is nothing new to read.
"""
import argparse
import os
import statistics
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.providers import espn  # noqa: E402


def find_live():
    espn._load_cache()
    return [m for m in espn.fetch_matches() if m["status"] in ("live", "innings break")]


def main():
    ap = argparse.ArgumentParser(description="Measure feed lag vs our own lag.")
    ap.add_argument("--minutes", type=float, default=5.0, help="how long to watch")
    ap.add_argument("--interval", type=float, default=3.0, help="seconds between samples")
    args = ap.parse_args()

    print("=" * 66)
    print("  Feed lag measurement")
    print("=" * 66)

    live = find_live()
    if not live:
        print("\nNo live match right now, so there is nothing to measure.")
        print("Feed lag can only be measured against balls actually being bowled.")
        print("Re-run while a match is in progress (check /api/matches).")
        return

    print(f"\nwatching {len(live)} live match(es):")
    for m in live:
        print(f"  - {m['team1']} v {m['team2']}  ({m['competition'][:44]})")

    seen = {}                 # match id -> set of ball sequences
    lags = []                 # observed feed lag per new ball, seconds
    gaps = []                 # interval between consecutive balls, seconds
    last_ts = {}
    fetches = []

    deadline = time.time() + args.minutes * 60
    print(f"\nsampling every {args.interval:.0f}s for {args.minutes:.0f} min "
          f"(Ctrl-C to stop early)\n")
    print(f"  {'time':8s} {'match':22s} {'over':>6s} {'ball':>4s}  {'feed lag':>9s}  text")
    print("  " + "-" * 76)

    try:
        while time.time() < deadline:
            for match in live:
                data = espn.fetch_recent_balls(match)
                if not data:
                    continue
                fetches.append(data["fetch_ms"])
                key = match["id"] if "id" in match else match["provider_id"]
                known = seen.setdefault(key, set())
                # oldest first so gaps come out in order
                for ball in sorted(data["balls"], key=lambda b: b.get("sequence") or 0):
                    seq = ball.get("sequence")
                    if seq in known or ball.get("recorded_at") is None:
                        continue
                    known.add(seq)
                    lag = time.time() - ball["recorded_at"]
                    if lag > 600:
                        continue           # backfill from before we started
                    lags.append(lag)
                    prev = last_ts.get(key)
                    if prev and ball["recorded_at"] > prev:
                        gaps.append(ball["recorded_at"] - prev)
                    last_ts[key] = ball["recorded_at"]
                    label = f"{match['team1'][:9]} v {match['team2'][:9]}"
                    print(f"  {time.strftime('%H:%M:%S'):8s} {label:22s} "
                          f"{str(ball.get('over')):>6s} {ball.get('outcome',''):>4s}  "
                          f"{lag:8.1f}s  {ball.get('text','')[:34]}")
            time.sleep(args.interval)
    except KeyboardInterrupt:
        print("\n  (stopped)")

    print("\n" + "=" * 66)
    if not lags:
        print("  No new balls were recorded during the window.")
        print("  Either play is paused, or the feed did not publish anything.")
        print("=" * 66)
        return

    lags.sort()
    print(f"  balls observed        : {len(lags)}")
    print(f"  FEED LAG  median      : {statistics.median(lags):6.1f} s   "
          f"(ground -> feed; the vendor's latency)")
    print(f"            best / worst: {lags[0]:6.1f} s / {lags[-1]:6.1f} s")
    if gaps:
        print(f"  ball-to-ball interval : {statistics.median(gaps):6.1f} s   "
              f"(polling faster than this reads nothing new)")
    if fetches:
        print(f"  our fetch time        : {statistics.median(fetches):6.0f} ms")
    print(f"  our push to browser   : ~6 ms  (measured by scripts/benchmark.py)")

    feed_ms = statistics.median(lags) * 1000
    ours_ms = statistics.median(fetches) if fetches else 0
    share = 100 * feed_ms / max(1.0, feed_ms + ours_ms)
    print(f"\n  {share:.1f}% of the total delay is the FEED, not this app.")
    if feed_ms > 5000:
        print("  -> Tuning poll cadence is nearly pointless here. The only way to")
        print("     beat a rival app is to read a faster feed than it does, or to")
        print("     race several feeds and take whichever publishes first.")
    else:
        print("  -> The feed is fast. Poll cadence and network placement now matter;")
        print("     consider lowering POLL_LIVE_MS and hosting nearer the source.")
    print("=" * 66)


if __name__ == "__main__":
    main()
