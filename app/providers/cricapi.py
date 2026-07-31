"""
CricAPI (cricketdata.org) adapter.

Free-tier key from https://cricketdata.org/ -- put it in .env as CRICAPI_KEY.

This runs as a second opinion rather than a primary. Its free tier is rate
limited and it usually lags the Cricbuzz feed by a few seconds on ball-by-ball
updates, but having two independent feeds is the whole point: fusion.py takes
whichever has seen more of the match, and disagreement between them is itself a
signal that one is stale.
"""
from .. import config, httpfast
from . import base

NAME = "cricapi"
BASE_URL = "https://api.cricapi.com/v1"


def available():
    return bool(config.CRICAPI_KEY)


def _parse_score(entries, team1, team2):
    scorecard = []
    for idx, s in enumerate(entries or []):
        inning_label = (s.get("inning") or "").lower()
        team = team1 if team1.lower()[:6] in inning_label else (
            team2 if team2.lower()[:6] in inning_label else (team1 if idx % 2 == 0 else team2))
        scorecard.append({
            "team": team,
            "runs": s.get("r", 0),
            "wickets": s.get("w", 0),
            "overs": s.get("o", 0),
            "innings": 2 if "2nd" in inning_label else 1,
            "label": s.get("inning", ""),
        })
    return scorecard


def _build_state(scorecard, match_type):
    if not scorecard:
        return None
    current = scorecard[-1]
    batting = current["team"]
    others = [i["team"] for i in scorecard if i["team"] != batting]
    state = {
        "innings": len(scorecard),
        "batting_team": batting,
        "bowling_team": others[0] if others else None,
        "runs": current["runs"],
        "wickets": current["wickets"],
        "overs": float(current["overs"] or 0),
        "innings_overs": {"t20": 20.0, "odi": 50.0}.get((match_type or "").lower()),
    }
    if len(scorecard) >= 2:
        state["first_innings_score"] = scorecard[0]["runs"]
        state["target"] = scorecard[0]["runs"] + 1
    return state


def _normalize(m):
    teams = m.get("teams") or []
    team1 = teams[0] if len(teams) > 0 else "Team 1"
    team2 = teams[1] if len(teams) > 1 else "Team 2"
    status_text = m.get("status") or ""
    match_type = m.get("matchType") or ""

    toss = None
    if m.get("tossWinner"):
        toss = {"winner": m["tossWinner"],
                "decision": (m.get("tossChoice") or "").lower() or "unknown"}

    scorecard = _parse_score(m.get("score"), team1, team2)

    result_winner = None
    if m.get("matchWinner"):
        result_winner = m["matchWinner"]
    elif "won by" in status_text.lower():
        for team in (team1, team2):
            if status_text.lower().startswith(team.lower()):
                result_winner = team

    has_result = bool(result_winner) or bool(m.get("matchEnded"))
    status = base.normalize_status(status_text, has_result=has_result)
    if m.get("matchStarted") and not has_result and status == base.STATUS_UPCOMING:
        status = base.STATUS_LIVE

    competition = m.get("series") or m.get("name") or ""

    return base.blank_match(
        provider=NAME,
        provider_id=str(m.get("id")),
        status=status,
        status_text=status_text,
        team1=team1, team2=team2,
        team1_short=(m.get("teamInfo") or [{}])[0].get("shortname", "") if m.get("teamInfo") else "",
        team2_short=(m.get("teamInfo") or [{}, {}])[1].get("shortname", "") if len(m.get("teamInfo") or []) > 1 else "",
        competition=competition,
        format=match_type.upper(),
        level=base.guess_level(competition, match_type),
        venue=m.get("venue", ""),
        start_time=m.get("dateTimeGMT"),
        toss=toss,
        scorecard=scorecard,
        state=_build_state(scorecard, match_type) if status in (base.STATUS_LIVE, base.STATUS_BREAK) else None,
        result_winner=result_winner,
        result_text=status_text if result_winner else None,
        ball_count=base.compute_ball_count(scorecard),
    )


def fetch_matches():
    payload, _ = httpfast.get_json(f"{BASE_URL}/currentMatches",
                                   params={"apikey": config.CRICAPI_KEY, "offset": 0},
                                   timeout=config.PROVIDER_TIMEOUT_S)
    if not payload:
        return []
    if payload.get("status") == "failure":
        raise httpfast.HttpError(429, payload.get("reason", "CricAPI rejected the request"))
    return [_normalize(m) for m in payload.get("data", []) or []]
