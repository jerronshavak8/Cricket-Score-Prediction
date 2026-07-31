"""
Merging several feeds into one authoritative view per match.

This is the second half of the speed story. Polling faster only helps if you
also stop waiting on a slow feed: providers are queried concurrently and the
merge takes whichever has *seen more of the match*, so the effective latency is
the fastest provider's latency, not the average and certainly not the slowest.

"Seen more of the match" is measured by balls bowled, not by timestamp. Feeds
disagree about wall-clock time and some stamp their responses at generation
rather than observation, but ball count is a monotonic property of the match
itself: a feed reporting 14.3 overs has strictly more information than one
reporting 14.1, whatever their clocks say.

Disagreement is kept rather than discarded. When two feeds report different
scores, the merged record says so, which is a genuinely useful signal -- it
usually means one of them has stalled.
"""
from collections import defaultdict

from . import providers  # noqa: F401  (kept for provider name ordering)

# Preference order when two feeds are exactly level on ball count.
_TIEBREAK = {"rapidapi-cricbuzz": 3, "espn": 2, "cricapi": 1}

_STATUS_RANK = {
    "completed": 4, "abandoned": 3, "live": 2, "innings break": 2, "upcoming": 1,
}


def _freshness(match):
    """Higher is more advanced. Ball count first, then status, then provider."""
    return (
        match.get("ball_count", 0),
        _STATUS_RANK.get(match.get("status"), 0),
        1 if match.get("toss") else 0,
        _TIEBREAK.get(match.get("provider"), 0),
    )


def merge(provider_results):
    """
    provider_results: {provider_name: [match, ...]} -- failed providers omitted.
    Returns a list of fused match records.
    """
    by_key = defaultdict(list)
    for matches in provider_results.values():
        for match in matches or []:
            by_key[match["key"]].append(match)

    fused = []
    for key, candidates in by_key.items():
        candidates.sort(key=_freshness, reverse=True)
        best = dict(candidates[0])

        # Fill gaps from the other feeds without ever regressing the winner's data.
        for other in candidates[1:]:
            for field in ("toss", "venue", "competition", "format", "start_time",
                          "team1_short", "team2_short", "result_winner", "result_text"):
                if not best.get(field) and other.get(field):
                    best[field] = other[field]
            if not best.get("recent_balls") and other.get("recent_balls"):
                best["recent_balls"] = other["recent_balls"]

        scores_by_provider = {}
        for candidate in candidates:
            scores_by_provider[candidate["provider"]] = {
                "score": _score_line(candidate),
                "ball_count": candidate.get("ball_count", 0),
                "status": candidate.get("status"),
                "latency_ms": candidate.get("latency_ms"),
                "behind_by_balls": None,
            }
        leader_balls = candidates[0].get("ball_count", 0)
        for entry in scores_by_provider.values():
            entry["behind_by_balls"] = leader_balls - entry["ball_count"]

        distinct = {v["score"] for v in scores_by_provider.values()}
        best["id"] = key
        best["sources"] = scores_by_provider
        best["source_count"] = len(scores_by_provider)
        best["sources_agree"] = len(distinct) <= 1
        best["primary_source"] = candidates[0]["provider"]
        best["score_line"] = _score_line(best)
        if len(distinct) > 1:
            behind = [p for p, v in scores_by_provider.items() if v["behind_by_balls"] > 0]
            best["disagreement_note"] = (
                f"{best['primary_source']} is ahead; "
                f"{', '.join(behind)} {'is' if len(behind) == 1 else 'are'} lagging"
            ) if behind else "Feeds report different scores at the same ball count"
        fused.append(best)

    fused.sort(key=_display_order)
    return fused


def _score_line(match):
    parts = []
    for innings in match.get("scorecard") or []:
        overs = innings.get("overs")
        suffix = f" ({overs} ov)" if overs not in (None, "", 0) else ""
        parts.append(f"{innings.get('team')} {innings.get('runs', 0)}/{innings.get('wickets', 0)}{suffix}")
    if parts:
        return "  |  ".join(parts)
    return match.get("status_text") or "Yet to start"


def _display_order(match):
    """Live first (most advanced first), then upcoming by start time, then done."""
    status = match.get("status")
    if status in ("live", "innings break"):
        bucket = 0
    elif status == "upcoming":
        bucket = 1
    else:
        bucket = 2
    return (bucket, match.get("start_time") or "", match.get("team1", ""))
