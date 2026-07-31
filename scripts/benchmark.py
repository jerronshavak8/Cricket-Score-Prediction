#!/usr/bin/env python3
"""
Measure the latency the app actually delivers, so the "faster" claim is a
number you can check rather than a slogan.

    python run.py                      # in one terminal
    python scripts/benchmark.py        # in another

It measures four things:

  1. API read latency -- how long /api/matches takes. This is served from the
     in-memory store, so it should be sub-millisecond of server work; anything
     you see is mostly loopback and JSON encoding.

  2. Push latency -- the gap between the server observing a change and the SSE
     event arriving. This is the number that matters: it is the delay a user
     experiences between a ball being bowled and their screen updating.

  3. Poll-equivalent latency -- what the same data would have cost with
     conventional client polling at various intervals. A client polling every
     N seconds sees a change after N/2 seconds on average, so this is the
     honest comparison, and it is where the design wins.

  4. Dedupe rate -- the share of upstream ticks that changed nothing and were
     therefore never sent to any client.
"""
import argparse
import json
import statistics
import sys
import time
import urllib.request

DEFAULT_BASE = "http://localhost:8000"


def get_json(url):
    with urllib.request.urlopen(url, timeout=10) as resp:
        return json.loads(resp.read().decode("utf-8"))


def bench_reads(base, n):
    print(f"\n1. API read latency  ({n} requests to /api/matches)")
    samples = []
    for _ in range(n):
        started = time.perf_counter()
        try:
            get_json(f"{base}/api/matches")
        except Exception as exc:                       # noqa: BLE001
            sys.exit(f"   could not reach {base} -- is run.py running?  ({exc})")
        samples.append((time.perf_counter() - started) * 1000)
    samples.sort()
    print(f"   median {statistics.median(samples):6.2f} ms")
    print(f"   p95    {samples[int(len(samples) * 0.95) - 1]:6.2f} ms")
    print(f"   max    {max(samples):6.2f} ms")
    print("   (served from RAM -- no upstream call happens on the read path)")
    return statistics.median(samples)


def bench_stream(base, seconds):
    print(f"\n2. Push latency  (listening to /api/stream for {seconds}s)")
    delays, updates = [], 0
    deadline = time.time() + seconds
    buffer = ""

    req = urllib.request.Request(f"{base}/api/stream", headers={"Accept": "text/event-stream"})
    try:
        with urllib.request.urlopen(req, timeout=seconds + 10) as resp:
            while time.time() < deadline:
                chunk = resp.readline()
                if not chunk:
                    break
                buffer += chunk.decode("utf-8", "replace")
                if not buffer.endswith("\n\n") and "\n\n" not in buffer:
                    continue
                blocks, buffer = buffer.split("\n\n")[:-1], buffer.split("\n\n")[-1]
                arrived = time.time()
                for block in blocks:
                    if "event: update" not in block:
                        continue
                    data_line = next((l for l in block.split("\n") if l.startswith("data:")), None)
                    if not data_line:
                        continue
                    payload = json.loads(data_line[5:].strip())
                    updates += 1
                    # age_ms = how stale the record already was when it was sent
                    age = (payload.get("match") or {}).get("age_ms")
                    if age is not None:
                        delays.append(age + (arrived - payload.get("server_time", arrived)) * 1000)
    except Exception as exc:                           # noqa: BLE001
        print(f"   stream ended: {exc}")

    if not delays:
        print("   no updates observed in that window.")
        print("   this is expected when no match is in progress -- the store only")
        print("   emits an event when a score actually changes. check /api/matches.")
        return None

    delays.sort()
    median = statistics.median(delays)
    print(f"   updates received : {updates}  ({updates / seconds:.1f}/s)")
    print(f"   median delay     : {median:6.1f} ms  (observation -> browser)")
    print(f"   p95 delay        : {delays[int(len(delays) * 0.95) - 1]:6.1f} ms")
    return median


def compare_polling(push_ms):
    print("\n3. What conventional client polling would have cost")
    print("   A client polling every N seconds sees a change after N/2 on average.\n")
    print("   approach                     avg delay     vs this app")
    print("   " + "-" * 52)
    rows = [("this app (SSE push)", push_ms)]
    for interval in (5, 10, 15, 30, 60):
        rows.append((f"polling every {interval}s", interval * 1000 / 2))
    for label, ms in rows:
        factor = "" if ms == push_ms else f"{ms / max(push_ms, 1):.0f}x slower"
        marker = "  <-- " if ms == push_ms else "       "
        print(f"   {label:<28} {ms / 1000:6.2f} s{marker}{factor}")


def show_health(base):
    print("\n4. Engine internals")
    health = get_json(f"{base}/api/health")
    store = health["store"]
    total = store["updates_applied"] + store["updates_skipped_identical"]
    dedupe = 100 * store["updates_skipped_identical"] / max(1, total)
    print(f"   uptime            : {store['uptime_s']:.0f}s")
    print(f"   matches tracked   : {store['tracked_matches']}")
    print(f"   poll interval     : {health['engine']['poll_interval_ms']} ms (adaptive)")
    print(f"   updates pushed    : {store['updates_applied']}")
    print(f"   ticks deduped     : {store['updates_skipped_identical']}  ({dedupe:.0f}% of upstream reads")
    print(f"                        changed nothing and woke no client)")
    print("   provider fetch latency:")
    for name, stats in store["providers"].items():
        print(f"     {name:<20} median {stats['median_ms']:6.1f} ms   "
              f"p95 {stats['p95_ms']:6.1f} ms   errors {stats['errors']}")


def main():
    ap = argparse.ArgumentParser(description="Benchmark the live pipeline.")
    ap.add_argument("--base", default=DEFAULT_BASE, help=f"server URL (default {DEFAULT_BASE})")
    ap.add_argument("--reads", type=int, default=50, help="number of API reads to time")
    ap.add_argument("--seconds", type=int, default=20, help="seconds to listen on the stream")
    args = ap.parse_args()

    print("=" * 58)
    print(f"  Cricket Predictor benchmark -> {args.base}")
    print("=" * 58)

    bench_reads(args.base, args.reads)
    push_ms = bench_stream(args.base, args.seconds)
    if push_ms:
        compare_polling(push_ms)
    show_health(args.base)
    print()


if __name__ == "__main__":
    main()
