"""
ESPN cricket adapter -- the default feed, and the reason this app shows real
live cricket the moment you clone it.

This is the public JSON API that espncricinfo.com/espn.com serve their own
scoreboards from. It needs no key, no signup and no quota, and it carries a
genuinely complete match record: innings-by-innings linescores, a fully
assembled batting and bowling scorecard, fall of wickets, squads, officials,
venue and the toss.

Two endpoints do all the work:

    /apis/site/v2/sports/cricket/{league}/scoreboard      -> the match list
    /apis/site/v2/sports/cricket/{league}/summary?event=  -> everything else

Two hard-won details make the difference between "a few old matches" and a
real live board:

  1. WITHOUT a `dates` parameter the scoreboard returns exactly ONE match per
     competition. Passing a month stamp (`?dates=202607`) returns every match
     that month -- 48 in one request where the default gave 1. Ranges 404, and
     per-day queries cost 30 requests for the same span.

  2. ESPN mints a NEW league id for every series. "India in Sri Lanka Test
     Series 2026" is its own id, distinct from last year's tour. A hardcoded
     league list therefore misses most of world cricket -- which is exactly how
     this app once reported "no cricket today" while matches were in progress.
     So the id space is swept (see `discover`), cached to disk, and refreshed
     about twice a day.

Honest caveats:

  * It is undocumented. ESPN can change or withdraw it without notice. Every
    parser here is defensive and a failure degrades to "no detail" rather than
    taking a live score off the board.
  * Dormant competitions return their last ever match, which is why
    STALE_AFTER_DAYS exists: without it the board would show a 2006 final as
    though it were today's cricket.

Polling is tiered (see engine.py): competitions are swept slowly by month for
discovery, and only those with a match actually in progress are polled at
1.5s using cheap single-day queries.
"""
import json
import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from .. import config, httpfast
from . import base


def _int_env(name, default):
    try:
        return int(os.environ.get(name, "").strip() or default)
    except ValueError:
        return default

NAME = "espn"

SITE = "https://site.api.espn.com/apis/site/v2/sports/cricket"

# Discovered by probing ESPN's cricket endpoints. Add any new id here and the
# rest of the app picks it up with no other change.
LEAGUES = {
    8037: ("ICC Champions Trophy", "international"),
    8038: ("ICC Cricket World Cup Qualifier", "international"),
    8039: ("Cricket World Cup", "international"),
    8040: ("ICC Men's T20 World Cup Qualifier", "international"),
    8074: ("ICC Intercontinental Cup", "international"),
    8048: ("Indian Premier League", "league"),
    8044: ("Big Bash League", "league"),
    8053: ("Vitality Blast", "league"),
    8205: ("Sri Lanka Premier League", "league"),
    8082: ("Champions League Twenty20", "league"),
    8049: ("Indian Cricket League", "league"),
    8046: ("State League Twenty20", "league"),
    8045: ("Sri Lanka Inter-Provincial Women's T20", "league"),
    8050: ("Ranji Trophy", "domestic"),
    8052: ("County Championship Division One", "domestic"),
    8204: ("County Championship Division Two", "domestic"),
    8043: ("Sheffield Shield", "domestic"),
    8041: ("SuperSport Series", "domestic"),
    8042: ("Standard Bank Cup", "domestic"),
    8080: ("Compaq Cup", "international"),
    8054: ("The Wisden Trophy", "international"),
}

# A dormant competition's scoreboard falls back to its final ever match. Anything
# older than this is history, not news, and must not appear on a live board.
STALE_AFTER_DAYS = 21
FUTURE_HORIZON_DAYS = 30

_HEADERS = {
    # ESPN serves the browser payload only to a browser-shaped request.
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    "Accept": "application/json, text/plain, */*",
    "Referer": "https://www.espncricinfo.com/",
}

_STATE_MAP = {"pre": base.STATUS_UPCOMING, "in": base.STATUS_LIVE, "post": base.STATUS_COMPLETED}


def available():
    return config.ESPN_ENABLED


# ------------------------------------------------------------------ helpers
def _iso_to_epoch(value):
    if not value:
        return None
    text = str(value).replace("Z", "+0000")
    for fmt in ("%Y-%m-%dT%H:%M%z", "%Y-%m-%dT%H:%M:%S%z"):
        try:
            return time.mktime(time.strptime(text, fmt)) - time.timezone
        except ValueError:
            continue
    return None


def _within_window(start_iso):
    """Reject a dormant league's ancient final and fixtures far in the future."""
    epoch = _iso_to_epoch(start_iso)
    if epoch is None:
        return True
    age_days = (time.time() - epoch) / 86400.0
    return -FUTURE_HORIZON_DAYS <= age_days <= STALE_AFTER_DAYS


def _num(value, default=0):
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


_SCORE_RE = re.compile(r"(\d+)\s*/?\s*(\d+)?")
_TARGET_RE = re.compile(r"target\s+(\d+)", re.I)
# "71/4 (22.3/50 ov)" -- the number after the slash is the innings length, and
# it is the only place ESPN states it. Inferring the format from the series
# name instead got a 50-over match classified as a T20, which fed the win model
# a 20-over resource curve and produced badly wrong probabilities.
_INNINGS_OVERS_RE = re.compile(r"\(\s*[\d.]+\s*/\s*(\d+)\s*ov", re.I)


def _parse_target(score_text):
    match = _TARGET_RE.search(score_text or "")
    return int(match.group(1)) if match else None


def _parse_innings_overs(score_text):
    match = _INNINGS_OVERS_RE.search(score_text or "")
    return float(match.group(1)) if match else None


def _format_from_overs(innings_overs):
    if not innings_overs:
        return None
    if innings_overs <= 10:
        return "T10"
    if innings_overs <= 20:
        return "T20"
    if innings_overs <= 60:
        return "ODI"
    return "Test"


def _innings_from_linescores(competitor, team_name):
    """
    ESPN gives every competitor an entry for every innings period, including the
    ones they did not bat in -- those come back as 0/0 but still carry the
    *other* side's over count. Keeping them would put phantom innings on the
    scorecard, so only entries where this team actually batted survive.
    """
    out = []
    for entry in competitor.get("linescores") or []:
        runs = int(_num(entry.get("runs")))
        wickets = int(_num(entry.get("wickets")))
        batted = bool(entry.get("isBatting")) or runs > 0 or wickets > 0
        if not batted:
            continue
        out.append({
            "team": team_name,
            "runs": runs,
            "wickets": wickets,
            "overs": round(_num(entry.get("overs")), 1),
            "innings": int(_num(entry.get("period"), 1)),
            "is_batting": bool(entry.get("isBatting")),
            "description": entry.get("description") or "",
        })
    return out


def _build_state(scorecard, competitors, match_format, target, innings_overs=None):
    """Live match state in the shape models/winner.py expects."""
    if not scorecard:
        return None
    # The live innings is simply the furthest-advanced one. `isBatting` marks
    # "batted in this innings", which is true of both sides once a match is
    # over, so it cannot be used to identify who is at the crease now.
    batting_entry = max(scorecard, key=lambda i: (i["innings"], i["overs"]))

    batting = batting_entry["team"]
    bowling = next((c for c in competitors if c != batting), None)

    innings_overs = innings_overs or {"T20": 20.0, "T20I": 20.0, "T10": 10.0,
                                      "ODI": 50.0, "LIST A": 50.0}.get(
                                          (match_format or "").upper())

    state = {
        "innings": batting_entry["innings"],
        "batting_team": batting,
        "bowling_team": bowling,
        "runs": batting_entry["runs"],
        "wickets": batting_entry["wickets"],
        "overs": batting_entry["overs"],
        "innings_overs": innings_overs,
    }
    earlier = [i for i in scorecard if i["team"] != batting]
    if earlier:
        first = max(earlier, key=lambda i: i["runs"])
        state["first_innings_score"] = first["runs"]
        state["target"] = target or (first["runs"] + 1)
    elif target:
        state["target"] = target
    return state


def _format_from(league_name, competition_note, event):
    """ESPN does not label the format directly; infer it from the match notes."""
    haystack = f"{competition_note or ''} {league_name or ''}".lower()
    if "20-over" in haystack or "t20" in haystack or "twenty20" in haystack or "blast" in haystack:
        return "T20"
    if "50-over" in haystack or "one-day" in haystack or "odi" in haystack:
        return "ODI"
    if "day match" in haystack and "20-over" not in haystack:
        return "ODI"
    if any(w in haystack for w in ("championship", "shield", "ranji", "trophy", "series",
                                   "first-class", "4-day", "five-day", "test")):
        return "Test"
    return "T20"


def _snap_to_team(name, competitors):
    """Match a loose name fragment back to one of the two actual team names."""
    candidate = (name or "").strip(" ,.")
    if not candidate:
        return None
    low = candidate.lower()
    for team in competitors:
        if not team:
            continue
        tl = team.lower()
        if tl == low or tl.startswith(low[:10]) or low.startswith(tl[:10]) or tl in low:
            return team
    return candidate


# ESPN states the toss in at least two different shapes, in two different
# places: the summary notes say "Somerset , elected to field first", while the
# live scoreboard status says "Nepal won toss & fielded". Parsing only the
# first form left live matches showing no toss at all -- which also starved the
# bat/bowl and win models of the input that matters most.
_TOSS_PATTERNS = (
    re.compile(r"^(?P<team>.+?)\s*,?\s*(?:won|win)(?:\s+the)?\s+toss\s*(?:&|and)?\s*"
               r"(?:elected|chose|opt(?:ed)?)?\s*(?:to\s+)?(?P<choice>bat|bowl|field)", re.I),
    re.compile(r"^(?P<team>.+?)\s*,?\s*(?:elected|chose|opt(?:ed)?)\s+to\s+"
               r"(?P<choice>bat|bowl|field)", re.I),
)


def _parse_toss_text(text, competitors):
    text = (text or "").strip()
    if not text:
        return None
    for pattern in _TOSS_PATTERNS:
        match = pattern.search(text)
        if not match:
            continue
        choice = match.group("choice").lower()
        winner = _snap_to_team(match.group("team"), competitors)
        if not winner:
            continue
        return {"winner": winner, "decision": "bowl" if choice in ("bowl", "field") else "bat"}
    return None


def _toss_from_notes(notes, competitors):
    for note in notes or []:
        parsed = _parse_toss_text(note.get("text"), competitors)
        if parsed:
            return parsed
    return None


# ------------------------------------------------------------------ list
def _normalize_event(event, league_id, league_name, level):
    competitions = event.get("competitions") or []
    if not competitions:
        return None
    comp = competitions[0]
    competitors = comp.get("competitors") or []
    if len(competitors) < 2:
        return None

    names = []
    shorts = []
    for c in competitors:
        team = c.get("team") or {}
        names.append(team.get("displayName") or team.get("name") or "Unknown")
        shorts.append(team.get("abbreviation") or team.get("shortDisplayName") or "")

    status = event.get("status") or {}
    status_type = status.get("type") or {}
    state = _STATE_MAP.get(status_type.get("state"), base.STATUS_UPCOMING)
    status_text = status.get("summary") or status_type.get("detail") or ""

    if state == base.STATUS_COMPLETED and any(
            w in status_text.lower() for w in ("abandon", "no result", "cancel")):
        state = base.STATUS_ABANDONED

    venue_block = comp.get("venue") or {}
    address = venue_block.get("address") or {}
    venue = venue_block.get("fullName") or ""
    if venue and address.get("city") and address["city"].lower() not in venue.lower():
        venue = f"{venue}, {address['city']}"

    notes = comp.get("notes") or []
    note_text = " ".join(n.get("text", "") for n in notes if isinstance(n, dict))
    match_format = _format_from(league_name, note_text or event.get("description"), event)

    scorecard, target, innings_overs = [], None, None
    for competitor, team_name in zip(competitors, names):
        scorecard.extend(_innings_from_linescores(competitor, team_name))
        score_text = competitor.get("score") or ""
        target = target or _parse_target(score_text)
        innings_overs = innings_overs or _parse_innings_overs(score_text)
    scorecard.sort(key=lambda i: i["innings"])

    # The score string is authoritative about innings length; the series name is
    # only a guess. Prefer the former whenever it is present.
    match_format = _format_from_overs(innings_overs) or match_format

    result_winner = None
    if state == base.STATUS_COMPLETED:
        for competitor, team_name in zip(competitors, names):
            if competitor.get("winner"):
                result_winner = team_name
                break
        if not result_winner:
            for team_name, short in zip(names, shorts):
                if status_text.lower().startswith(team_name.lower()[:8]) or \
                        (short and status_text.upper().startswith(short.upper())):
                    result_winner = team_name
                    break

    # The live scoreboard states the toss in its status line; the summary notes
    # use a different wording. Try both -- whichever arrives first.
    toss = _toss_from_notes(notes, names) or _parse_toss_text(status_text, names)

    return base.blank_match(
        provider=NAME,
        provider_id=str(event.get("id")),
        status=state,
        status_text=status_text,
        team1=names[0], team2=names[1],
        team1_short=shorts[0], team2_short=shorts[1],
        competition=league_name,
        format=match_format,
        level=level,
        venue=venue,
        start_time=event.get("date"),
        toss=toss,
        scorecard=scorecard,
        state=_build_state(scorecard, names, match_format, target, innings_overs)
        if state in (base.STATUS_LIVE, base.STATUS_BREAK) else None,
        result_winner=result_winner,
        result_text=status_text if result_winner else None,
        ball_count=base.compute_ball_count(scorecard),
        extra={"league_id": league_id, "event_id": str(event.get("id"))},
    )


def months_in_window():
    """
    The YYYYMM stamps covering our freshness window.

    This is the single most important detail in this file. Calling the
    scoreboard with no `dates` parameter returns exactly ONE match per
    competition -- whatever ESPN considers current -- which caps the whole board
    at ~21 matches and hides everything else being played. Passing `dates` as a
    month (`202607`) returns every match in that month instead: 48 in a single
    request for one league, against 1 without it.

    Ranges (`20260701-20260731`) are rejected with a 404, and per-day queries
    would need thirty requests to cover the same span, so month stamps are the
    efficient unit.
    """
    now = time.time()
    stamps = []
    for offset_days in (-STALE_AFTER_DAYS, 0, FUTURE_HORIZON_DAYS):
        stamp = time.strftime("%Y%m", time.gmtime(now + offset_days * 86400))
        if stamp not in stamps:
            stamps.append(stamp)
    return stamps


def today_stamp():
    return time.strftime("%Y%m%d", time.gmtime())


def fetch_league(league_id, date=None):
    """
    One league's scoreboard for one `dates` value.

    `date` may be YYYYMMDD (one day), YYYYMM (one month) or YYYY (one year).
    Returns [] rather than raising, so one dead league cannot empty the board.
    """
    league_name, level = league_label(league_id)
    url = f"{SITE}/{league_id}/scoreboard"
    params = {"dates": date} if date else None
    try:
        payload, _ = httpfast.get_json(url, headers=_HEADERS, params=params,
                                       timeout=config.PROVIDER_TIMEOUT_S)
    except Exception:                                  # noqa: BLE001
        return []

    # Prefer ESPN's own label for the competition over our static one.
    leagues_block = (payload or {}).get("leagues") or []
    if leagues_block and leagues_block[0].get("name"):
        league_name = leagues_block[0]["name"]

    out = []
    for event in (payload or {}).get("events", []) or []:
        try:
            match = _normalize_event(event, league_id, league_name, level)
        except Exception:                              # noqa: BLE001
            continue
        if match and _within_window(match.get("start_time")):
            out.append(match)
    return out


# --------------------------------------------------------------- discovery
#
# The hardcoded LEAGUES map above is a floor, not the whole picture. ESPN mints
# a NEW league id for every bilateral series and tournament -- "Sri Lanka in
# England ODI Series 2026" is its own id, separate from last year's -- so a
# fixed list silently misses most of world cricket. Relying on one is exactly
# why this app once reported "no cricket today" while two matches were in
# progress.
#
# So the id space is swept for competitions with matches in our window, and the
# result is cached to disk. The sweep is a few thousand cheap requests, runs in
# the background, and repeats about twice a day; ordinary polling then touches
# only the handful of competitions actually in season.
CACHE_PATH = os.path.join(config.DATA_DIR, "espn_leagues.json")

# Where current-season series ids live. New series get progressively higher
# ids, so the ceiling drifts upward over time; SCAN_HEADROOM keeps looking
# above the highest id we have ever seen so new series are still found.
SCAN_FLOOR = _int_env("ESPN_SCAN_FLOOR", 22000)
SCAN_CEILING = _int_env("ESPN_SCAN_CEILING", 26000)
SCAN_HEADROOM = 400
SCAN_WORKERS = _int_env("ESPN_SCAN_WORKERS", 40)
REDISCOVER_S = _int_env("ESPN_REDISCOVER_S", 43_200)     # twice a day

_lock = threading.Lock()
_discovered = {}              # league_id (int) -> {"name", "level", "seen"}
_last_discovery = 0.0
_discovery_running = False


def _load_cache():
    global _last_discovery
    try:
        with open(CACHE_PATH, encoding="utf-8") as f:
            raw = json.load(f)
    except (OSError, ValueError):
        return
    with _lock:
        _last_discovery = raw.get("generated_at", 0)
        for key, meta in (raw.get("leagues") or {}).items():
            try:
                _discovered[int(key)] = meta
            except (TypeError, ValueError):
                continue


def _save_cache():
    payload = {
        "_note": "Auto-generated by app/providers/espn.py. ESPN mints a league id "
                 "per series, so this is the set found to have matches in the "
                 "current window. Delete this file to force a fresh sweep.",
        "generated_at": _last_discovery,
        "leagues": {str(k): v for k, v in _discovered.items()},
    }
    try:
        os.makedirs(os.path.dirname(CACHE_PATH), exist_ok=True)
        with open(CACHE_PATH, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=1)
    except OSError:
        pass


def _probe_league(league_id, stamp):
    """Cheap existence check: does this id have matches in `stamp`?"""
    try:
        payload, _ = httpfast.get_json(
            f"{SITE}/{league_id}/scoreboard", headers=_HEADERS,
            params={"dates": stamp}, timeout=6, retries=0)
    except Exception:                                  # noqa: BLE001
        return None
    events = (payload or {}).get("events") or []
    if not events:
        return None
    leagues_block = (payload or {}).get("leagues") or []
    name = (leagues_block[0].get("name") if leagues_block else None) or f"League {league_id}"
    return {"name": name, "level": _level_from_name(name), "seen": time.time()}


def _level_from_name(name):
    low = (name or "").lower()
    if any(w in low for w in ("premier league", "big bash", "blast", "super league",
                              "hundred", "sa20", "ilt20", "cpl", "psl", "bbl", "t20 cup")):
        return "league"
    if any(w in low for w in ("county", "ranji", "sheffield", "plunket", "shield",
                              "one-day cup", "domestic", "provincial")):
        return "domestic"
    return "international"


def discover(force=False, stamps=None):
    """
    Sweep the id space for competitions with matches in our window.

    Safe to call from a background thread; only one sweep runs at a time and
    the result is cached to disk so a restart does not re-pay for it.
    """
    global _last_discovery, _discovery_running
    with _lock:
        if _discovery_running:
            return 0
        fresh = (time.time() - _last_discovery) < REDISCOVER_S
        if fresh and not force and _discovered:
            return 0
        _discovery_running = True

    try:
        stamps = stamps or months_in_window()
        ceiling = max(SCAN_CEILING, (max(_discovered) if _discovered else 0) + SCAN_HEADROOM)
        ids = list(range(SCAN_FLOOR, ceiling))
        found = {}

        # Two passes, because probing one month stamp is not good enough: a
        # series played entirely inside the *other* month in our window is
        # invisible to it. That exact mistake hid a live Netherlands v Nepal
        # match, so the wide pass now uses the YEAR stamp, which matches a
        # series whenever it happens.
        year_stamp = time.strftime("%Y", time.gmtime())
        with ThreadPoolExecutor(max_workers=SCAN_WORKERS, thread_name_prefix="espn-scan") as pool:
            candidates = [league_id for league_id, meta in
                          zip(ids, pool.map(lambda i: _probe_league(i, year_stamp), ids))
                          if meta]

            # Narrow pass: keep only competitions with a match inside the window
            # we actually display, so the cache does not fill with finished
            # series that would cost a request on every sweep forever.
            def _in_window(league_id):
                for stamp in stamps:
                    meta = _probe_league(league_id, stamp)
                    if meta:
                        return league_id, meta
                return league_id, None

            for league_id, meta in pool.map(_in_window, candidates):
                if meta:
                    found[league_id] = meta

        with _lock:
            _discovered.update(found)
            # Retire series that have not produced a match for a long while.
            cutoff = time.time() - REDISCOVER_S * 14
            for league_id in [k for k, v in _discovered.items()
                              if v.get("seen", 0) < cutoff and k not in LEAGUES]:
                _discovered.pop(league_id, None)
            _last_discovery = time.time()
        _save_cache()
        return len(found)
    finally:
        with _lock:
            _discovery_running = False


def start_background_discovery():
    """Kick off discovery without blocking startup."""
    _load_cache()
    threading.Thread(target=discover, name="espn-discover", daemon=True).start()


def known_league_ids():
    """Everything worth polling: the static floor plus whatever we discovered."""
    with _lock:
        return sorted(set(LEAGUES) | set(_discovered))


def _leagues_to_scan():
    return known_league_ids()


def league_label(league_id):
    with _lock:
        meta = _discovered.get(league_id)
    if meta:
        return meta["name"], meta.get("level", "international")
    return LEAGUES.get(league_id, (f"League {league_id}", "league"))


def fetch_matches(league_ids=None, live_only=False):
    """
    Matches across the requested leagues (all of them by default).

    Two modes, because they have opposite priorities:

      * Discovery (live_only=False): sweep every league across the months in
        our window. Costs ~2-3 requests per league but finds every fixture,
        which is what makes this a real board rather than a sample.

      * Live refresh (live_only=True): the engine passes only the leagues that
        actually have something in progress, and we ask for today alone. That
        is a handful of cheap requests, so an in-progress match can be polled
        every 1.5s without re-scanning the fixture list each time.
    """
    from concurrent.futures import ThreadPoolExecutor

    ids = list(league_ids) if league_ids is not None else _leagues_to_scan()
    if not ids:
        return []

    stamps = [today_stamp()] if live_only else months_in_window()
    jobs = [(league_id, stamp) for league_id in ids for stamp in stamps]
    workers = min(len(jobs), config.MAX_FETCH_WORKERS)
    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="espn") as pool:
        results = list(pool.map(lambda job: fetch_league(*job), jobs))

    # Refresh the "last produced a match" stamp so a competition that is still
    # running never gets retired by the discovery sweep's cleanup.
    now = time.time()
    with _lock:
        for (league_id, _), group in zip(jobs, results):
            if not group:
                continue
            meta = _discovered.get(league_id)
            if meta is not None:
                meta["seen"] = now

    # Month windows overlap at the edges, so the same fixture can arrive twice.
    # Keep the most advanced copy of each.
    best = {}
    for match in (m for group in results for m in group):
        key = match["provider_id"]
        existing = best.get(key)
        if existing is None or match.get("ball_count", 0) >= existing.get("ball_count", 0):
            best[key] = match
    return list(best.values())


def active_leagues():
    """Competitions currently known to have matches in our window."""
    with _lock:
        return {str(lid): meta["name"] for lid, meta in sorted(_discovered.items())}


def discovery_status():
    with _lock:
        return {
            "discovered_competitions": len(_discovered),
            "static_competitions": len(LEAGUES),
            "last_sweep_epoch": _last_discovery,
            "sweep_running": _discovery_running,
            "scan_range": [SCAN_FLOOR, max(SCAN_CEILING,
                           (max(_discovered) if _discovered else 0) + SCAN_HEADROOM)],
        }


# ------------------------------------------------------------------ detail
def _stat_map(categories):
    out = {}
    for category in categories or []:
        for stat in category.get("stats") or []:
            out[stat.get("name")] = stat.get("displayValue")
    return out


# ESPN reports the mode of dismissal as a numeric code, and the companion
# `dismissalCard` text is blank for some of them -- notably bowled. Trusting the
# text alone marks bowled batters "not out", which is how an all-out innings ends
# up showing five not-outs. The code plus the `notouts` flag is authoritative.
_DISMISSAL_CODES = {
    1: "c", 2: "b", 3: "lbw", 4: "run out", 5: "st", 6: "hit wicket",
    7: "handled ball", 8: "obstructing the field", 9: "hit ball twice",
    10: "timed out", 11: "retired hurt", 12: "not out", 13: "retired out",
}


def _dismissal_text(stats):
    if _num(stats.get("notouts")) >= 1:
        return "not out"
    card = (stats.get("dismissalCard") or "").strip()
    if card:
        return card
    code = int(_num(stats.get("dismissal"), 0))
    if code in _DISMISSAL_CODES:
        return _DISMISSAL_CODES[code]
    return "out" if _num(stats.get("outs")) >= 1 else "did not bat"


def _flatten_stats(linescore):
    out = {}
    for category in (linescore.get("statistics") or {}).get("categories") or []:
        for stat in category.get("stats") or []:
            out[stat.get("name")] = stat.get("displayValue")
    return out


def _blank_innings(number):
    return {
        "innings": number, "batting_team": None, "bowling_team": None,
        "batters": [], "bowlers": [], "partnerships": [],
        "extras": None, "total": None, "runs": None,
    }


def _build_scorecard(rosters, matchcards):
    """
    The full multi-innings scorecard.

    `matchcards` looks like the obvious source -- ESPN pre-assembles a card with
    extras and totals -- but it only ever contains the *latest* innings, so a
    finished match would show the chase and silently lose the first innings.
    The per-player stat blocks under `rosters` carry every innings, so the
    scorecard is rebuilt from those and matchcards is used only for the extras,
    totals and partnerships it adds on top.
    """
    innings = {}

    for roster in rosters or []:
        team = (roster.get("team") or {}).get("displayName") or "Unknown"
        for entry in roster.get("roster") or []:
            athlete = entry.get("athlete") or {}
            name = athlete.get("displayName") or athlete.get("battingName") or "Unknown"
            short = athlete.get("battingName") or athlete.get("shortName") or name
            is_captain = bool(entry.get("captain"))

            for period_block in entry.get("linescores") or []:
                number = int(_num(period_block.get("period"), 1))
                for linescore in period_block.get("linescores") or []:
                    stats = _flatten_stats(linescore)
                    if not stats:
                        continue
                    card = innings.setdefault(number, _blank_innings(number))

                    batted = _num(stats.get("batted")) or _num(stats.get("battingPosition"))
                    if batted:
                        card["batting_team"] = team
                        card["batters"].append({
                            "name": name,
                            "short_name": short,
                            "captain": is_captain,
                            "position": int(_num(stats.get("battingPosition"))),
                            "runs": int(_num(stats.get("runs"))),
                            "balls": int(_num(stats.get("ballsFaced"))),
                            "fours": int(_num(stats.get("fours"))),
                            "sixes": int(_num(stats.get("sixes"))),
                            "strike_rate": stats.get("strikeRate"),
                            "minutes": stats.get("minutes"),
                            "dismissal": _dismissal_text(stats),
                            "out": _num(stats.get("outs")) >= 1,
                        })

                    bowled = _num(stats.get("inningsBowled")) or _num(stats.get("bowlingPosition"))
                    if bowled:
                        card["bowling_team"] = team
                        card["bowlers"].append({
                            "name": name,
                            "short_name": short,
                            "position": int(_num(stats.get("bowlingPosition"))),
                            "overs": stats.get("overs") or "0",
                            "maidens": int(_num(stats.get("maidens"))),
                            "runs": int(_num(stats.get("conceded"))),
                            "wickets": int(_num(stats.get("wickets"))),
                            "economy": stats.get("economyRate"),
                            "dots": int(_num(stats.get("dots"))),
                            "wides": int(_num(stats.get("wides"))),
                            "noballs": int(_num(stats.get("noballs"))),
                        })

    # Extras, totals and partnerships come from the assembled cards.
    for card in matchcards or []:
        number = int(_num(card.get("inningsNumber"), 1))
        target = innings.setdefault(number, _blank_innings(number))
        headline = (card.get("headline") or "").lower()
        if "bat" in headline:
            target["extras"] = card.get("extras")
            target["total"] = card.get("total")
            target["runs"] = card.get("runs")
        elif "partnership" in headline:
            target["partnerships"] = [{
                "wicket": p.get("partnershipWicketName"),
                "runs": p.get("partnershipRuns"),
                "overs": p.get("partnershipOvers"),
                "player1": p.get("player1Name"),
                "player2": p.get("player2Name"),
            } for p in card.get("playerDetails") or []]

    ordered = []
    for number in sorted(innings):
        card = innings[number]
        card["batters"].sort(key=lambda b: b["position"] or 99)
        card["bowlers"].sort(key=lambda b: b["position"] or 99)
        if card["batters"] or card["bowlers"]:
            ordered.append(card)
    return ordered


def _parse_leaders(blocks):
    """leaders -> team -> linescores[period] -> leaders[category] -> leaders[]"""
    out = []
    for block in blocks or []:
        team = (block.get("team") or {}).get("displayName")
        for period in block.get("linescores") or []:
            for category in period.get("leaders") or []:
                for leader in category.get("leaders") or []:
                    athlete = leader.get("athlete") or {}
                    out.append({
                        "innings": int(_num(period.get("period"), 1)),
                        "category": category.get("displayName") or category.get("name"),
                        "team": team,
                        "player": athlete.get("displayName"),
                        "value": leader.get("displayValue"),
                    })
    return out


def _squads_from_rosters(rosters):
    squads = []
    for roster in rosters or []:
        team = (roster.get("team") or {}).get("displayName") or "Unknown"
        players = []
        for entry in roster.get("roster") or []:
            athlete = entry.get("athlete") or {}
            styles = {s.get("type"): s.get("description") for s in athlete.get("style") or []}
            players.append({
                "name": athlete.get("displayName"),
                "short_name": athlete.get("battingName") or athlete.get("shortName"),
                "role": (entry.get("position") or {}).get("name"),
                "captain": bool(entry.get("captain")),
                "playing": bool(entry.get("starter")),
                "batting_style": styles.get("batting"),
                "bowling_style": styles.get("bowling"),
                "image": (athlete.get("headshot") or {}).get("href"),
            })
        squads.append({"team": team, "home_away": roster.get("homeAway"), "players": players})
    return squads


PLAYBYPLAY_WANT = 14


def fetch_recent_balls(match, want=PLAYBYPLAY_WANT):
    """
    The most recent deliveries, with ESPN's own per-ball timestamps.

    This is the single most useful endpoint for a live app, for two reasons.

    First, it carries `bbbTimestamp` -- the moment ESPN recorded the ball. That
    turns "are we behind?" from a guess into arithmetic: `now - bbbTimestamp` is
    the real end-to-end lag from the ground to us. No amount of polling faster
    can beat that number, so it is the honest ceiling to measure against, and it
    is worth showing rather than hiding.

    Second, commentary is written per ball, so it can surface a wicket before
    the aggregated scoreboard reflects it. Where it is ahead, fusion picks it up
    via the higher ball count.

    Paging is oldest-first with no descending sort, so the newest deliveries live
    on the LAST page. A `limit=1` probe returns the total in under 3KB, and the
    real request then asks for exactly one page at the end.
    """
    extra = match.get("extra") or {}
    league_id = extra.get("league_id")
    event_id = extra.get("event_id") or match.get("provider_id")
    if not league_id or not event_id:
        return None

    url = f"{SITE}/{league_id}/playbyplay"
    base = {"event": event_id}
    try:
        probe, probe_ms = httpfast.get_json(
            url, headers=_HEADERS, params=dict(base, limit=1),
            timeout=config.PROVIDER_TIMEOUT_S)
        total = int(((probe or {}).get("commentary") or {}).get("count") or 0)
        if total <= 0:
            return None
        last_page = max(1, -(-total // want))          # ceil division
        payload, page_ms = httpfast.get_json(
            url, headers=_HEADERS, params=dict(base, limit=want, page=last_page),
            timeout=config.PROVIDER_TIMEOUT_S)
    except Exception:                                  # noqa: BLE001
        return None

    items = ((payload or {}).get("commentary") or {}).get("items") or []
    if not items:
        return None

    balls = []
    for item in items:
        over = item.get("over") or {}
        ts = item.get("bbbTimestamp")
        balls.append({
            "sequence": item.get("sequence"),
            "innings": item.get("period"),
            "innings_text": item.get("periodText"),
            "over": over.get("actual"),
            "outcome": _ball_outcome(item, over),
            "runs": int(_num(item.get("scoreValue"))),
            "wicket": (item.get("playType") or {}).get("description") == "out",
            "text": item.get("shortText") or item.get("text") or "",
            "batter": ((item.get("batsman") or {}).get("athlete") or {}).get("displayName"),
            "bowler": ((item.get("bowler") or {}).get("athlete") or {}).get("displayName"),
            "recorded_at": (int(ts) / 1000.0) if ts else None,
        })
    balls.sort(key=lambda b: b.get("sequence") or 0, reverse=True)

    newest_ts = next((b["recorded_at"] for b in balls if b["recorded_at"]), None)
    newest_raw = max(items, key=lambda i: i.get("sequence") or 0)
    return {
        "balls": balls,
        "state": _state_from_ball(newest_raw, match),
        "total_balls_recorded": total,
        # How stale the newest delivery already was when we read it. This is the
        # feed's lag, not ours -- our own contribution is a few milliseconds.
        "source_lag_s": round(time.time() - newest_ts, 1) if newest_ts else None,
        "newest_ball_at": newest_ts,
        "fetch_ms": round(probe_ms + page_ms, 1),
    }


def _state_from_ball(item, match):
    """
    Full live match state from a single delivery.

    Every ball in the play-by-play carries an `innings` object with runs,
    wickets, balls bowled, the innings ball limit, the target and the required
    rate. That is strictly more than the aggregated scoreboard exposes, and it
    is stamped per ball rather than per refresh -- so where commentary runs
    ahead of the scoreboard, this is the fresher view of the same match.

    Returns None unless the ball actually carries an innings block, so a
    malformed entry can never replace a good state with a half-built one.
    """
    innings = item.get("innings")
    if not isinstance(innings, dict) or innings.get("runs") is None:
        return None

    balls = int(_num(innings.get("balls")))
    ball_limit = int(_num(innings.get("ballLimit")))
    batting = (item.get("team") or {}).get("displayName")
    # The commentary team is whoever is batting; the other side is bowling.
    other = next((t for t in (match.get("team1"), match.get("team2"))
                  if t and t != batting), None)

    state = {
        "innings": int(_num(innings.get("number"), 1)),
        "batting_team": batting or match.get("team1"),
        "bowling_team": other or match.get("team2"),
        "runs": int(_num(innings.get("runs"))),
        "wickets": int(_num(innings.get("wickets"))),
        "overs": round(balls // 6 + (balls % 6) / 10.0, 1),
        "innings_overs": (ball_limit / 6.0) if ball_limit else None,
        "run_rate": innings.get("runRate"),
    }
    if _num(innings.get("target")) > 0:
        state["target"] = int(_num(innings.get("target")))
        state["required_run_rate"] = innings.get("requiredRunRate")
        state["balls_remaining"] = int(_num(innings.get("remainingBalls")))
        state["runs_needed"] = int(_num(innings.get("remainingRuns")))
    return state


def _ball_outcome(item, over):
    """Short label for the ball, in the notation a scorecard would use."""
    if (item.get("playType") or {}).get("description") == "out":
        return "W"
    if _num(over.get("wide")):
        return "wd"
    if _num(over.get("noBall")):
        return "nb"
    return str(int(_num(item.get("scoreValue"))))


def fetch_detail(match):
    """
    Deep detail for one match: full scorecard, squads, officials, match notes.

    Only ever called for a match somebody actually has open (see engine.py) --
    fetching 250KB per match per tick for a whole board would be absurd.
    """
    extra = match.get("extra") or {}
    league_id = extra.get("league_id")
    event_id = extra.get("event_id") or match.get("provider_id")
    if not league_id or not event_id:
        return None

    payload, latency = httpfast.get_json(
        f"{SITE}/{league_id}/summary", headers=_HEADERS,
        params={"event": event_id}, timeout=config.PROVIDER_TIMEOUT_S + 4)
    if not payload:
        return None

    game_info = payload.get("gameInfo") or {}
    venue_block = game_info.get("venue") or {}
    officials = [{"name": o.get("displayName"),
                  "role": (o.get("position") or {}).get("displayName") or o.get("order")}
                 for o in game_info.get("officials") or []]

    notes = [n.get("text") for n in payload.get("notes") or [] if n.get("text")]
    note_dicts = [{"text": t} for t in notes]

    attendance = game_info.get("attendance")

    scorecard = _build_scorecard(payload.get("rosters"), payload.get("matchcards"))
    # matchcards only carries totals for the latest innings, so earlier innings
    # come back with no team total. The scoreboard linescores already have them.
    by_innings = {i["innings"]: i for i in match.get("scorecard") or []}
    for card in scorecard:
        source = by_innings.get(card["innings"])
        if source and card.get("runs") in (None, ""):
            card["runs"] = str(source["runs"])
            card["total"] = f"({source['wickets']} wkts; {source['overs']} ovs)" \
                if source["wickets"] < 10 else f"(all out; {source['overs']} ovs)"
            card["wickets"] = source["wickets"]
            card["overs"] = source["overs"]

    # Ball-by-ball rides along with the detail fetch: same focused-match budget,
    # and it is what makes a live view feel live rather than merely current.
    commentary = fetch_recent_balls(match)

    return {
        "source": NAME,
        "fetched_at": time.time(),
        "latency_ms": round(latency, 1),
        "commentary": commentary,
        "source_lag_s": (commentary or {}).get("source_lag_s"),
        "scorecard": scorecard,
        "squads": _squads_from_rosters(payload.get("rosters")),
        "officials": [o for o in officials if o.get("name")],
        "venue": {
            "name": venue_block.get("fullName"),
            "city": (venue_block.get("address") or {}).get("city"),
            "country": (venue_block.get("address") or {}).get("country"),
            "capacity": venue_block.get("capacity"),
        },
        "attendance": attendance if _num(attendance) > 0 else None,
        "notes": notes,
        "leaders": _parse_leaders(payload.get("leaders"))[:16],
        # The toss only appears in the summary notes, never on the scoreboard,
        # so the engine backfills it onto the match from here.
        "toss": _toss_from_notes(note_dicts, [match.get("team1"), match.get("team2")]),
    }
