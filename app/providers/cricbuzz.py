"""
RapidAPI "Cricbuzz Cricket" adapter.

Sign up at https://rapidapi.com/cricketapilive/api/cricbuzz-cricket (free tier
available) and put the key in .env as RAPIDAPI_KEY.

Coverage here is the broadest of the wired-up feeds: internationals, the major
franchise leagues and a good slice of domestic cricket. It is also the one that
carries ball-by-ball detail, so it usually wins the freshness comparison in
fusion.py.

Providers reshape their JSON from time to time. If a real key returns matches
but they come through empty, dump the raw payload and adjust the `_normalize`
functions -- nothing outside this file needs to change.
"""
import time

from .. import config, httpfast
from . import base

NAME = "rapidapi-cricbuzz"

# fetch_matches() hits live + upcoming + recent, so one "fetch" spends three
# requests against your plan. The budget in app/ratelimit.py needs to know that
# or it will overspend by 3x.
REQUESTS_PER_FETCH = 3


def available():
    return bool(config.RAPIDAPI_KEY)


def _headers():
    return {
        "X-RapidAPI-Key": config.RAPIDAPI_KEY,
        "X-RapidAPI-Host": config.RAPIDAPI_HOST,
        # A browser-shaped User-Agent is mandatory, not cosmetic. RapidAPI
        # forwards to Cricbuzz's origin, which returns 403 Access Denied for
        # unrecognised agents -- so the library default ("cricket-predictor/2.0")
        # fails every request while an identical call from curl succeeds. That
        # made the feed look like a bad key rather than a blocked agent.
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                      "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
        "Accept": "application/json",
    }


def _url(path):
    return f"https://{config.RAPIDAPI_HOST}/{path}"


def _ms_to_iso(ms):
    try:
        return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(int(ms) / 1000))
    except (TypeError, ValueError):
        return None


def _innings_list(score_block, team1, team2):
    """Flatten Cricbuzz's team1Score/team2Score inngs1/inngs2 into an ordered list."""
    out = []
    for side_key, team in (("team1Score", team1), ("team2Score", team2)):
        side = (score_block or {}).get(side_key) or {}
        for inn_key in ("inngs1", "inngs2"):
            inn = side.get(inn_key)
            if not inn:
                continue
            out.append({
                "team": team,
                "runs": inn.get("runs", 0),
                "wickets": inn.get("wickets", 0),
                "overs": inn.get("overs", 0),
                "innings": 1 if inn_key == "inngs1" else 2,
                "declared": bool(inn.get("isDeclared")),
            })
    # Order by how much of the match they represent so innings 1 comes first.
    out.sort(key=lambda i: (i["innings"], -base.balls_from_overs(i["overs"])))
    return out


def _build_state(scorecard, match_format, status_text):
    if not scorecard:
        return None
    current = max(scorecard, key=lambda i: (i["innings"], base.balls_from_overs(i["overs"])))
    innings_index = len(scorecard)
    batting = current["team"]
    others = [i["team"] for i in scorecard if i["team"] != batting]
    bowling = others[0] if others else None

    state = {
        "innings": min(2, innings_index) if innings_index else 1,
        "batting_team": batting,
        "bowling_team": bowling,
        "runs": current["runs"],
        "wickets": current["wickets"],
        "overs": float(current["overs"] or 0),
        "innings_overs": {"T20": 20.0, "T20I": 20.0, "ODI": 50.0,
                          "ODM": 50.0}.get((match_format or "").upper()),
    }
    if innings_index >= 2:
        first = min(scorecard, key=lambda i: i["innings"])
        state["first_innings_score"] = first["runs"]
        state["target"] = first["runs"] + 1
    return state


def _normalize(info, score, series_name):
    team1 = (info.get("team1") or {}).get("teamName") or "Team 1"
    team2 = (info.get("team2") or {}).get("teamName") or "Team 2"
    status_text = info.get("status") or info.get("stateTitle") or ""
    fmt = info.get("matchFormat") or ""

    toss = None
    toss_block = info.get("tossResults") or {}
    if toss_block.get("tossWinnerName"):
        toss = {
            "winner": toss_block["tossWinnerName"],
            "decision": (toss_block.get("decision") or "").lower() or "unknown",
        }

    scorecard = _innings_list(score, team1, team2)
    venue_block = info.get("venueInfo") or {}
    venue = ", ".join(p for p in (venue_block.get("ground"), venue_block.get("city")) if p)

    result_winner = None
    state_text = (info.get("state") or "").lower()
    if "won" in status_text.lower():
        for team in (team1, team2):
            if status_text.lower().startswith(team.lower()):
                result_winner = team
                break

    status = base.normalize_status(status_text or state_text, has_result=bool(result_winner))

    return base.blank_match(
        provider=NAME,
        provider_id=str(info.get("matchId")),
        status=status,
        status_text=status_text,
        team1=team1, team2=team2,
        team1_short=(info.get("team1") or {}).get("teamSName", ""),
        team2_short=(info.get("team2") or {}).get("teamSName", ""),
        competition=series_name or info.get("seriesName", ""),
        format=fmt,
        level=base.guess_level(series_name, fmt),
        venue=venue,
        start_time=_ms_to_iso(info.get("startDate")),
        toss=toss,
        scorecard=scorecard,
        state=_build_state(scorecard, fmt, status_text) if status in (base.STATUS_LIVE, base.STATUS_BREAK) else None,
        result_winner=result_winner,
        result_text=status_text if result_winner else None,
        ball_count=base.compute_ball_count(scorecard),
    )


def fetch_matches(live_only=False):
    """Live + upcoming + recent, in one pass. Raises on failure; the engine catches."""
    out = {}
    endpoints = ("matches/v1/live",) if live_only else (
        "matches/v1/live", "matches/v1/upcoming", "matches/v1/recent")
    for endpoint in endpoints:
        payload, _ = httpfast.get_json(_url(endpoint), headers=_headers(),
                                       timeout=config.PROVIDER_TIMEOUT_S)
        for type_match in (payload or {}).get("typeMatches", []) or []:
            for series in type_match.get("seriesMatches", []) or []:
                wrapper = series.get("seriesAdWrapper") or {}
                series_name = wrapper.get("seriesName", "")
                for raw in wrapper.get("matches", []) or []:
                    info = raw.get("matchInfo") or {}
                    if not info.get("matchId"):
                        continue
                    match = _normalize(info, raw.get("matchScore") or {}, series_name)
                    out[match["provider_id"]] = match
    return list(out.values())
