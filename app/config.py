"""
Configuration. Reads a .env file (tiny parser, no dependency on python-dotenv)
and falls back to the real process environment.

Everything here has a working default, so `python run.py` works with zero setup:
the ESPN feed and Open-Meteo both need no key, so a fresh clone shows real live
cricket immediately. There is no mock or simulated data in this project.
"""
import os

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_ENV_PATH = os.path.join(ROOT, ".env")


def _load_dotenv():
    if not os.path.exists(_ENV_PATH):
        return
    with open(_ENV_PATH, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


_load_dotenv()


def _int(name, default):
    try:
        return int(os.environ.get(name, "").strip() or default)
    except ValueError:
        return default


def _flag(name, default=False):
    raw = os.environ.get(name, "").strip().lower()
    if not raw:
        return default
    return raw in ("1", "true", "yes", "on")


# ---------------------------------------------------------------- providers
RAPIDAPI_KEY = os.environ.get("RAPIDAPI_KEY", "").strip()
RAPIDAPI_HOST = os.environ.get("RAPIDAPI_HOST", "cricbuzz-cricket.p.rapidapi.com").strip()
CRICAPI_KEY = os.environ.get("CRICAPI_KEY", "").strip()

# ESPN's public cricket API. No key, no signup, no quota -- this is what makes
# the app show real cricket on a fresh clone. Covers franchise leagues,
# first-class competitions and ICC tournaments; bilateral international series
# need one of the keyed providers below.
ESPN_ENABLED = _flag("ESPN_ENABLED", True)

HAS_KEYED_PROVIDER = bool(RAPIDAPI_KEY or CRICAPI_KEY)

# ---------------------------------------------------------------- cadence
# The whole point of the project: poll hot matches aggressively, cold ones lazily,
# and push to the browser instead of letting it poll. Milliseconds.
POLL_LIVE_MS = _int("POLL_LIVE_MS", 1500)        # a match in progress
POLL_SOON_MS = _int("POLL_SOON_MS", 10_000)      # starts within the hour
POLL_UPCOMING_MS = _int("POLL_UPCOMING_MS", 60_000)
POLL_DONE_MS = _int("POLL_DONE_MS", 300_000)
# A full sweep now spans well over a hundred competitions, so it is both slower
# and less urgent than a live refresh. Fixture lists barely change minute to
# minute; matches in progress are kept current by the fast path instead.
DISCOVERY_MS = _int("DISCOVERY_MS", 180_000)
DISCOVERY_BUDGET_S = _int("DISCOVERY_BUDGET_S", 90)      # re-scan the fixture list

PROVIDER_TIMEOUT_S = float(os.environ.get("PROVIDER_TIMEOUT_S", "4") or 4)

# Metered-provider allowances. A free RapidAPI tier can be as low as 100 requests
# a MONTH, and polling it like an unmetered feed exhausts that in under an hour --
# which is exactly what happened here once. Set these to your real plan limits.
RAPIDAPI_PER_MONTH = _int("RAPIDAPI_PER_MONTH", 100)
RAPIDAPI_PER_DAY = _int("RAPIDAPI_PER_DAY", 0) or None
CRICAPI_PER_DAY = _int("CRICAPI_PER_DAY", 100)
CRICAPI_PER_MONTH = _int("CRICAPI_PER_MONTH", 0) or None
MAX_FETCH_WORKERS = _int("MAX_FETCH_WORKERS", 12)

# ---------------------------------------------------------------- weather
# Open-Meteo needs no API key and no signup. https://open-meteo.com/
WEATHER_ENABLED = _flag("WEATHER_ENABLED", True)
WEATHER_TTL_S = _int("WEATHER_TTL_S", 600)

# ---------------------------------------------------------------- server
HOST = os.environ.get("HOST", "0.0.0.0").strip()
PORT = _int("PORT", 8000)
SSE_KEEPALIVE_S = _int("SSE_KEEPALIVE_S", 15)

DATA_DIR = os.path.join(ROOT, "data")
WEB_DIR = os.path.join(ROOT, "web")
HISTORY_CSV = os.path.join(DATA_DIR, "historical_matches.csv")
VENUES_JSON = os.path.join(DATA_DIR, "venues.json")


# How often to re-sweep every league looking for new fixtures. The fast poll
# only refreshes leagues that already have something happening.
# A full sweep now spans well over a hundred competitions, so it is both slower
# and less urgent than a live refresh. Fixture lists barely change minute to
# minute; matches in progress are kept current by the fast path instead.
DISCOVERY_MS = _int("DISCOVERY_MS", 180_000)
DISCOVERY_BUDGET_S = _int("DISCOVERY_BUDGET_S", 90)

# Detail (full scorecard) is fetched only for matches a client currently has
# open, and only for this long after the last time one asked.
FOCUS_TTL_S = _int("FOCUS_TTL_S", 90)


def summary():
    live = []
    if ESPN_ENABLED:
        live.append("espn")
    if RAPIDAPI_KEY:
        live.append("rapidapi-cricbuzz")
    if CRICAPI_KEY:
        live.append("cricapi")
    return {
        "providers": live,
        "keyed_provider_configured": HAS_KEYED_PROVIDER,
        "keyless_default": ESPN_ENABLED,
        "poll_live_ms": POLL_LIVE_MS,
        "weather": "open-meteo" if WEATHER_ENABLED else "off",
    }
