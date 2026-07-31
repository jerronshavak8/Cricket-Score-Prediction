"""
The one match shape everything downstream speaks.

Every provider adapter converts its own JSON into this, and nothing outside
this package ever sees a provider's native format. That is what makes adding a
fourth feed a 60-line file rather than a refactor.

    {
      "key":        stable cross-provider identity (teams + date), used to fuse feeds
      "provider":   which feed produced this
      "provider_id": that feed's own id
      "status":     upcoming | live | innings break | completed | abandoned
      "team1", "team2", "team1_short", "team2_short"
      "competition", "format", "level", "venue", "start_time"
      "toss":       {"winner": str, "decision": "bat"|"bowl"} | None
      "state":      live match state (see below) | None
      "scorecard":  [{"team", "runs", "wickets", "overs", "innings"}]
      "result_winner", "result_text"
      "ball_count": monotonic ball counter, the freshness key for fusion
      "recent_balls": ["1", "4", "W", ...] most recent first
      "fetched_at", "latency_ms"
    }

`state` (limited overs):
    {"innings", "batting_team", "bowling_team", "runs", "wickets", "overs",
     "target", "innings_overs", "first_innings_score"}
"""
import re
import time
import unicodedata

STATUS_UPCOMING = "upcoming"
STATUS_LIVE = "live"
STATUS_BREAK = "innings break"
STATUS_COMPLETED = "completed"
STATUS_ABANDONED = "abandoned"

_DOMESTIC = ("ranji", "county", "sheffield", "plunket", "csa 4-day", "vijay hazare",
             "duleep", "irani", "syed mushtaq", "one-day cup", "royal london")
_LEAGUE = ("ipl", "indian premier", "big bash", "bbl", "psl", "super league",
           "cpl", "caribbean premier", "the hundred", "sa20", "t20 blast",
           "vitality blast", "bpl", "lpl", "ilt20", "mlc", "super smash")


def guess_level(competition, match_format=""):
    name = f"{competition or ''} {match_format or ''}".lower()
    if any(m in name for m in _LEAGUE):
        return "league"
    if any(m in name for m in _DOMESTIC):
        return "domestic"
    return "international"


def normalize_status(raw, has_result=False):
    text = (raw or "").lower()
    if has_result or any(w in text for w in ("won by", "won the match", "match tied",
                                             "complete", "result")):
        return STATUS_COMPLETED
    if any(w in text for w in ("abandon", "cancel", "no result", "washed out")):
        return STATUS_ABANDONED
    if "innings break" in text or "rain delay" in text or "tea" in text or "lunch" in text:
        return STATUS_BREAK
    if any(w in text for w in ("live", "in progress", "need", "require", "opt to",
                               "elected to", "stumps", "drinks")):
        return STATUS_LIVE
    if any(w in text for w in ("upcoming", "starts", "preview", "scheduled", "match yet")):
        return STATUS_UPCOMING
    return STATUS_UPCOMING


def _slug(text):
    text = unicodedata.normalize("NFKD", (text or "")).encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]+", "", text.lower())


def match_key(team1, team2, start_time):
    """
    Cross-provider identity. Provider ids never agree, so the fusion layer keys
    on the two teams plus the calendar date -- the same two sides essentially
    never play each other twice on one day in the same competition.
    """
    pair = "_vs_".join(sorted([_slug(team1), _slug(team2)]))
    day = str(start_time or "")[:10] or "nodate"
    return f"{pair}@{day}"


def blank_match(**overrides):
    base = {
        "key": None, "provider": None, "provider_id": None,
        "status": STATUS_UPCOMING,
        "team1": "", "team2": "", "team1_short": "", "team2_short": "",
        "competition": "", "format": "", "level": "international",
        "venue": "", "start_time": None,
        "toss": None, "state": None, "scorecard": [],
        "result_winner": None, "result_text": None,
        "ball_count": 0, "recent_balls": [],
        "status_text": "",
        # Provider-private routing data (league id, event id...) that the detail
        # fetch needs later. Nothing outside the owning provider reads it.
        "extra": {},
        "fetched_at": time.time(), "latency_ms": None,
    }
    base.update(overrides)
    if not base["key"]:
        base["key"] = match_key(base["team1"], base["team2"], base["start_time"])
    if not base["level"]:
        base["level"] = guess_level(base["competition"], base["format"])
    return base


def balls_from_overs(overs):
    """'12.4' -> 76 balls. Accepts float or string."""
    try:
        overs = float(overs)
    except (TypeError, ValueError):
        return 0
    whole = int(overs)
    balls = int(round((overs - whole) * 10))
    return whole * 6 + min(balls, 5)


def compute_ball_count(scorecard):
    """
    Total balls bowled in the match so far. This is the freshness key: whichever
    provider reports the higher ball count has seen more of the match, which is
    a far more reliable "who is ahead" test than comparing wall-clock timestamps
    across feeds whose clocks disagree.
    """
    total = 0
    for innings in scorecard or []:
        total += balls_from_overs(innings.get("overs", 0))
    return total
