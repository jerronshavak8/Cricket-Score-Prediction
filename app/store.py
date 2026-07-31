"""
The in-memory hot store. This is why reads are fast.

Every API request is served out of RAM. No request thread ever waits on an
upstream cricket feed -- the background engine owns all network I/O and writes
finished snapshots here. A client asking for the score gets whatever the engine
last saw, in microseconds, instead of paying for an upstream round trip.

It also acts as the fan-out point for the SSE stream: `publish()` bumps a
monotonic version and wakes every subscriber, so a new ball reaches connected
browsers on the same tick the poller observed it, rather than on the browser's
next refresh timer.
"""
import copy
import itertools
import threading
import time
from collections import deque


class MatchStore:
    def __init__(self, max_events=500):
        self._lock = threading.RLock()
        self._cv = threading.Condition(self._lock)
        self._matches = {}          # match_id -> snapshot dict
        self._version = 0
        self._counter = itertools.count(1)
        self._events = deque(maxlen=max_events)   # (version, event dict)
        self._focus = {}            # match_id -> expiry epoch (see focus())
        self._started_at = time.time()
        self._stats = {
            "updates_applied": 0,
            "updates_skipped_identical": 0,
            "updates_rejected_stale": 0,
            "provider_latency_ms": {},   # provider -> rolling list
            "provider_errors": {},
            "last_update_ts": None,
        }

    # ------------------------------------------------------------ writes
    def upsert(self, match_id, snapshot, event_kind="update"):
        """
        Store a snapshot. Returns True if anything actually changed.

        Identical payloads are dropped without bumping the version, so a feed
        that re-sends the same score 40 times a minute never wakes a browser.
        """
        with self._cv:
            previous = self._matches.get(match_id)
            if previous is not None and _same_payload(previous, snapshot):
                self._stats["updates_skipped_identical"] += 1
                return False

            # Never let an older view of a live match overwrite a newer one.
            #
            # Two loops write here at different speeds: a 1.5s live refresh and
            # a slow full sweep that can take a minute. The sweep starts with
            # fresh data and finishes with stale data, so without this guard it
            # regularly stamped an out-of-date score over a newer one -- the
            # board would show 55/3 while the feed already said 71/4, and get
            # *less* accurate the more often we polled.
            if previous is not None and _regresses(previous, snapshot):
                self._stats["updates_rejected_stale"] += 1
                return False

            self._version = next(self._counter)
            snapshot = dict(snapshot)
            # Carry deep detail across a list refresh -- the list poll knows
            # nothing about scorecards and would otherwise drop it every tick.
            if previous is not None and previous.get("detail") and not snapshot.get("detail"):
                snapshot["detail"] = previous["detail"]
            snapshot["_version"] = self._version
            snapshot["_updated_at"] = time.time()
            self._matches[match_id] = snapshot
            self._stats["updates_applied"] += 1
            self._stats["last_update_ts"] = snapshot["_updated_at"]
            self._events.append((self._version, {
                "kind": event_kind,
                "match_id": match_id,
                "version": self._version,
                "match": snapshot,
            }))
            self._cv.notify_all()
            return True

    def remove(self, match_id):
        with self._cv:
            if match_id not in self._matches:
                return False
            self._matches.pop(match_id)
            self._version = next(self._counter)
            self._events.append((self._version, {
                "kind": "removed", "match_id": match_id, "version": self._version,
            }))
            self._cv.notify_all()
            return True

    # ------------------------------------------------------------ focus
    def focus(self, match_id, ttl):
        """
        Mark a match as being watched right now.

        A full scorecard is ~250KB per match per fetch. Pulling that for every
        match on the board, every tick, would be slower and ruder than useless.
        Instead the server registers interest whenever a client opens a match,
        and the engine deep-polls only those, for `ttl` seconds after the last
        request. Close the match and it quietly falls back to list-only.
        """
        with self._lock:
            self._focus[match_id] = time.time() + ttl

    def focused(self):
        now = time.time()
        with self._lock:
            self._focus = {k: v for k, v in self._focus.items() if v > now}
            return list(self._focus)

    def is_focused(self, match_id):
        with self._lock:
            return self._focus.get(match_id, 0) > time.time()

    def set_detail(self, match_id, detail):
        """Attach deep detail to a stored match and wake subscribers."""
        with self._cv:
            match = self._matches.get(match_id)
            if match is None:
                return False
            existing = match.get("detail")
            if existing is not None and _comparable(existing) == _comparable(detail):
                return False
            self._version = next(self._counter)
            match["detail"] = detail
            match["_version"] = self._version
            match["_updated_at"] = time.time()
            self._events.append((self._version, {
                "kind": "detail",
                "match_id": match_id,
                "version": self._version,
                "detail": detail,
            }))
            self._cv.notify_all()
            return True

    def record_latency(self, provider, ms, error=None):
        with self._lock:
            samples = self._stats["provider_latency_ms"].setdefault(provider, deque(maxlen=50))
            samples.append(round(ms, 1))
            if error:
                errs = self._stats["provider_errors"]
                errs[provider] = errs.get(provider, 0) + 1

    # ------------------------------------------------------------ reads
    def version(self):
        with self._lock:
            return self._version

    def get(self, match_id):
        with self._lock:
            found = self._matches.get(match_id)
            return copy.deepcopy(found) if found else None

    def all_matches(self):
        """
        Deep copy of every match. Use when the caller will mutate the result.
        Prefer snapshot() on read-only paths -- the copy is the single most
        expensive thing on an API read.
        """
        with self._lock:
            return [copy.deepcopy(m) for m in self._matches.values()]

    def snapshot(self):
        """
        References to the stored match dicts, without copying.

        Callers MUST NOT mutate what they get back. This is safe because the
        engine never edits a stored snapshot in place -- it always builds a
        fresh dict and calls upsert() to replace the old one wholesale, so a
        reader holding an old reference keeps a consistent, if stale, view
        rather than seeing a half-updated match.
        """
        with self._lock:
            return list(self._matches.values())

    def ids(self):
        with self._lock:
            return list(self._matches.keys())

    def events_since(self, version):
        """Replay buffered events so a reconnecting client doesn't miss a ball."""
        with self._lock:
            return [copy.deepcopy(ev) for v, ev in self._events if v > version]

    def wait_for_change(self, since_version, timeout):
        """
        Block until the store advances past `since_version`. Returns the new
        version, or None on timeout. This is what lets SSE push instantly
        without any polling loop on either side.
        """
        deadline = time.time() + timeout
        with self._cv:
            while self._version <= since_version:
                remaining = deadline - time.time()
                if remaining <= 0:
                    return None
                self._cv.wait(remaining)
            return self._version

    def stats(self):
        with self._lock:
            focused_now = len([1 for v in self._focus.values() if v > time.time()])
            latency = {}
            for provider, samples in self._stats["provider_latency_ms"].items():
                if not samples:
                    continue
                ordered = sorted(samples)
                latency[provider] = {
                    "samples": len(ordered),
                    "last_ms": samples[-1],
                    "median_ms": ordered[len(ordered) // 2],
                    "p95_ms": ordered[max(0, int(len(ordered) * 0.95) - 1)],
                    "errors": self._stats["provider_errors"].get(provider, 0),
                }
            last = self._stats["last_update_ts"]
            return {
                "uptime_s": round(time.time() - self._started_at, 1),
                "version": self._version,
                "tracked_matches": len(self._matches),
                "focused_matches": focused_now,
                "updates_applied": self._stats["updates_applied"],
                "updates_skipped_identical": self._stats["updates_skipped_identical"],
                "updates_rejected_stale": self._stats["updates_rejected_stale"],
                "age_of_freshest_update_ms": round((time.time() - last) * 1000) if last else None,
                "providers": latency,
            }


# Fields that change on every fetch without the match itself having changed.
# They must be excluded from the comparison or nothing is ever deduped and
# every client gets woken on every tick -- which defeats the entire design.
_VOLATILE = frozenset({"_version", "_updated_at", "fetched_at", "latency_ms", "age_ms"})


def _comparable(payload):
    """Strip volatile bookkeeping at any depth so equality means 'same match state'."""
    if isinstance(payload, dict):
        return {k: _comparable(v) for k, v in payload.items() if k not in _VOLATILE}
    if isinstance(payload, list):
        return [_comparable(v) for v in payload]
    return payload


def _same_payload(a, b):
    return _comparable(a) == _comparable(b)


_ACTIVE = ("live", "innings break")


def _regresses(previous, incoming):
    """
    True when `incoming` is a strictly older view of the same live match.

    Balls bowled only ever increases within a match, so a lower ball count from
    the same provider means we are looking at a cached or slower response. A
    status moving backwards out of "completed" is the same problem.
    """
    if previous.get("status") == "completed" and incoming.get("status") in _ACTIVE:
        return True
    if previous.get("status") not in _ACTIVE and incoming.get("status") not in _ACTIVE:
        return False
    return int(incoming.get("ball_count") or 0) < int(previous.get("ball_count") or 0)


STORE = MatchStore()
