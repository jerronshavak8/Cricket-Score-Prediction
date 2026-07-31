"""
Per-provider request budgeting.

This module exists because of a real and expensive mistake: the engine polled a
metered feed on the same 1.5s cadence it uses for an unmetered one, at three
requests per tick, and exhausted a month's free quota in under an hour.

The lesson is that "poll faster" is not a free lever. Every provider has a
different price per request -- ESPN's public endpoint is effectively unlimited,
a free RapidAPI tier might allow a hundred requests a MONTH -- and a poller that
ignores that difference will either waste money or die at the worst moment,
which is mid-match when you actually need it.

So each provider declares a budget, and this enforces it:

  * a minimum interval between calls, derived from the budget
  * a hard ceiling per rolling day and month
  * exponential backoff when the provider answers 429, because continuing to
    hammer a rate-limited API is both rude and pointless

Nothing here blocks. `allow()` returns False and the engine simply skips that
provider this tick, so a throttled feed degrades to a slower feed rather than
taking the app down.
"""
import threading
import time
from collections import deque


class Budget:
    """
    Request allowance for one provider.

    `per_month` of None means unmetered (ESPN). Otherwise the minimum interval
    is computed so the allowance lasts the whole month, and daily/monthly
    ceilings are enforced independently as a backstop.
    """

    def __init__(self, name, per_month=None, per_day=None, min_interval_s=0.0,
                 burst_ok=True):
        self.name = name
        self.per_month = per_month
        self.per_day = per_day
        self.burst_ok = burst_ok
        self._lock = threading.Lock()
        self._calls = deque()              # timestamps, trimmed to 31 days
        self._blocked_until = 0.0
        self._backoff_s = 0.0
        self._rejected = 0

        if per_month and not min_interval_s:
            # Spread the monthly allowance evenly, with a little headroom so a
            # busy day cannot eat the whole month.
            min_interval_s = (31 * 24 * 3600) / max(1, per_month) * 1.1
        self.min_interval_s = min_interval_s

    # ------------------------------------------------------------------
    def _trim(self, now):
        cutoff = now - 31 * 24 * 3600
        while self._calls and self._calls[0] < cutoff:
            self._calls.popleft()

    def _count_since(self, now, seconds):
        cutoff = now - seconds
        return sum(1 for t in self._calls if t >= cutoff)

    def allow(self):
        """True if a request may be made right now."""
        now = time.time()
        with self._lock:
            if now < self._blocked_until:
                self._rejected += 1
                return False
            self._trim(now)
            if self.per_month and len(self._calls) >= self.per_month:
                self._rejected += 1
                return False
            if self.per_day and self._count_since(now, 86400) >= self.per_day:
                self._rejected += 1
                return False
            if self.min_interval_s and self._calls and \
                    (now - self._calls[-1]) < self.min_interval_s:
                self._rejected += 1
                return False
            return True

    def record(self, count=1):
        now = time.time()
        with self._lock:
            for _ in range(count):
                self._calls.append(now)
            self._backoff_s = 0.0

    def penalise(self, seconds=None):
        """
        Called on a 429 or hard failure. Backs off exponentially, because a
        provider that just said "too many requests" will not be persuaded by
        more requests.
        """
        with self._lock:
            if seconds is not None:
                self._backoff_s = seconds
            else:
                self._backoff_s = min(3600.0, max(60.0, self._backoff_s * 2 or 60.0))
            self._blocked_until = time.time() + self._backoff_s

    def metered_and_idle(self, someone_watching):
        """
        True when this is a paid feed and nobody is looking at a match.

        Browsing the fixture list must never cost metered requests -- ESPN
        covers the board for free. The allowance is reserved for the match a
        client actually has open, which is the only one whose freshness anyone
        can perceive.
        """
        if someone_watching:
            return False
        return self.per_month is not None or self.per_day is not None

    def status(self):
        now = time.time()
        with self._lock:
            self._trim(now)
            return {
                "provider": self.name,
                "metered": self.per_month is not None,
                "used_today": self._count_since(now, 86400),
                "used_month": len(self._calls),
                "per_day": self.per_day,
                "per_month": self.per_month,
                "min_interval_s": round(self.min_interval_s, 1) or None,
                "throttled": now < self._blocked_until,
                "throttled_for_s": max(0, round(self._blocked_until - now)),
                "skipped_calls": self._rejected,
            }


# Defaults per provider. Override the metered ones from .env once you know your
# real plan limits -- these are deliberately conservative, because running out
# mid-match is worse than polling a little slower all month.
BUDGETS = {}


def register(name, **kwargs):
    BUDGETS[name] = Budget(name, **kwargs)
    return BUDGETS[name]


def get(name):
    return BUDGETS.get(name)


def status_all():
    return [b.status() for b in BUDGETS.values()]
