"""
Everything the models learn from data/historical_matches.csv.

Three products, all computed once at import and refreshable at runtime:

  * Elo ratings, per format. Cricket teams are not equally strong and Elo is the
    cheapest honest way to say by how much. Ratings are built chronologically so
    a match is always rated using only what was known before it was played.
  * Venue profiles: observed bat-first win rate, toss-decision split, and how
    often the toss winner went on to win. These override the curated priors in
    data/venues.json wherever the sample is big enough to trust.
  * Head-to-head records between any two teams.

Sample sizes are carried through everywhere. A number computed from four
matches is reported with its n so the UI can label it as thin, rather than
presenting it with the same confidence as one built from four hundred.
"""
import csv
import math
import os
import threading
from collections import defaultdict

from . import config, venues

MIN_VENUE_SAMPLE = 10          # below this we lean on the curated prior
MIN_H2H_SAMPLE = 5

BASE_ELO = 1500.0
K_FACTOR = {"Test": 24, "First-Class": 20, "ODI": 28, "List A": 24,
            "T20": 32, "T20I": 32}

_lock = threading.RLock()
_data = {"loaded": False}


# ------------------------------------------------------------------ loading
def _canonical_format(raw):
    fmt = (raw or "").strip().upper()
    if fmt in ("T20", "T20I", "IT20", "T10"):
        return "T20"
    if fmt in ("ODI", "ODM", "LIST A", "ONE DAY"):
        return "ODI"
    if fmt in ("TEST", "FIRST-CLASS", "FC", "MDM"):
        return "Test"
    return "T20"


def _read_rows():
    if not os.path.exists(config.HISTORY_CSV):
        return []
    with open(config.HISTORY_CSV, newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    cleaned = []
    for r in rows:
        if not r.get("team1") or not r.get("team2"):
            continue
        r["_fmt"] = _canonical_format(r.get("match_format"))
        r["_venue"] = venues.resolve(r.get("venue")) or (r.get("venue") or "").strip()
        cleaned.append(r)
    cleaned.sort(key=lambda r: r.get("date") or "")
    return cleaned


# ------------------------------------------------------------------ elo
def _build_elo(rows):
    """
    Chronological Elo per format. Also records each team's last-20 form so the
    UI can show a recent-results strip like Crex does.
    """
    ratings = defaultdict(lambda: defaultdict(lambda: BASE_ELO))   # fmt -> team -> elo
    played = defaultdict(lambda: defaultdict(int))
    form = defaultdict(list)                                        # team -> ["W","L",...]

    for row in rows:
        fmt = row["_fmt"]
        t1, t2, winner = row["team1"], row["team2"], (row.get("winner") or "").strip()
        r1, r2 = ratings[fmt][t1], ratings[fmt][t2]
        expected1 = 1.0 / (1.0 + 10 ** ((r2 - r1) / 400.0))

        if winner == t1:
            score1 = 1.0
        elif winner == t2:
            score1 = 0.0
        else:
            score1 = 0.5                       # draw / tie / no result

        k = K_FACTOR.get(row.get("match_format"), 28)
        ratings[fmt][t1] = r1 + k * (score1 - expected1)
        ratings[fmt][t2] = r2 + k * ((1.0 - score1) - (1.0 - expected1))
        played[fmt][t1] += 1
        played[fmt][t2] += 1

        for team, sc in ((t1, score1), (t2, 1.0 - score1)):
            form[team].append("W" if sc == 1.0 else ("L" if sc == 0.0 else "D"))
            if len(form[team]) > 20:
                form[team].pop(0)

    return ratings, played, form


# ------------------------------------------------------------------ venues
def _build_venue_stats(rows):
    stats = defaultdict(lambda: {
        "matches": 0, "bat_first_wins": 0, "chase_wins": 0, "no_result": 0,
        "toss_bat": 0, "toss_bowl": 0, "toss_winner_won": 0, "by_format": defaultdict(int),
    })
    for row in rows:
        venue = row["_venue"]
        if not venue:
            continue
        s = stats[venue]
        s["matches"] += 1
        s["by_format"][row["_fmt"]] += 1

        decision = (row.get("toss_decision") or "").strip().lower()
        toss_winner = (row.get("toss_winner") or "").strip()
        winner = (row.get("winner") or "").strip()

        if decision == "bat":
            s["toss_bat"] += 1
        elif decision == "bowl":
            s["toss_bowl"] += 1

        if winner not in (row["team1"], row["team2"]):
            s["no_result"] += 1
            continue

        if toss_winner and decision in ("bat", "bowl"):
            batted_first = toss_winner if decision == "bat" else (
                row["team2"] if toss_winner == row["team1"] else row["team1"])
            if winner == batted_first:
                s["bat_first_wins"] += 1
            else:
                s["chase_wins"] += 1
        if toss_winner and winner == toss_winner:
            s["toss_winner_won"] += 1
    return stats


# ------------------------------------------------------------------ h2h
def _build_h2h(rows):
    h2h = defaultdict(lambda: defaultdict(int))
    for row in rows:
        key = tuple(sorted([row["team1"], row["team2"]]))
        winner = (row.get("winner") or "").strip()
        h2h[key]["played"] += 1
        if winner in key:
            h2h[key][winner] += 1
        else:
            h2h[key]["drawn"] += 1
        toss_winner = (row.get("toss_winner") or "").strip()
        if toss_winner in key:
            h2h[key][f"toss::{toss_winner}"] += 1
    return h2h


def _build_team_toss(rows):
    """How often each team has won the toss. Reported as trivia, not as edge."""
    toss = defaultdict(lambda: {"tosses": 0, "won": 0, "bat": 0, "bowl": 0, "recent": []})
    for row in rows:
        winner = (row.get("toss_winner") or "").strip()
        decision = (row.get("toss_decision") or "").strip().lower()
        for team in (row["team1"], row["team2"]):
            toss[team]["tosses"] += 1
            hit = team == winner
            toss[team]["recent"].append(1 if hit else 0)
            if len(toss[team]["recent"]) > 20:
                toss[team]["recent"].pop(0)
            if hit:
                toss[team]["won"] += 1
                if decision == "bat":
                    toss[team]["bat"] += 1
                elif decision == "bowl":
                    toss[team]["bowl"] += 1
    return toss


# ------------------------------------------------------------------ api
def load(force=False):
    with _lock:
        if _data.get("loaded") and not force:
            return _data
        rows = _read_rows()
        elo, played, form = _build_elo(rows)
        _data.update({
            "loaded": True,
            "rows": rows,
            "elo": elo,
            "played": played,
            "form": form,
            "venue_stats": _build_venue_stats(rows),
            "h2h": _build_h2h(rows),
            "team_toss": _build_team_toss(rows),
            "source": os.path.basename(config.HISTORY_CSV),
            "match_count": len(rows),
        })
        return _data


def dataset_info():
    d = load()
    rows = d["rows"]
    return {
        "matches": len(rows),
        "date_from": rows[0].get("date") if rows else None,
        "date_to": rows[-1].get("date") if rows else None,
        "venues": len(d["venue_stats"]),
        "teams": len({t for r in rows for t in (r["team1"], r["team2"])}),
        "file": d["source"],
    }


def elo(team, match_format):
    d = load()
    fmt = _canonical_format(match_format)
    ratings = d["elo"].get(fmt, {})
    if team in ratings:
        return round(ratings[team], 1), d["played"][fmt].get(team, 0)
    # Unseen in this format: borrow the team's rating from any format we do have.
    for other_fmt, table in d["elo"].items():
        if team in table:
            return round(table[team], 1), 0
    return BASE_ELO, 0


def elo_win_probability(team_a, team_b, match_format):
    ra, na = elo(team_a, match_format)
    rb, nb = elo(team_b, match_format)
    prob = 1.0 / (1.0 + 10 ** ((rb - ra) / 400.0))
    confidence = "high" if min(na, nb) >= 15 else ("medium" if min(na, nb) >= 5 else "low")
    return {
        "prob_a": round(prob, 4),
        "elo_a": ra, "elo_b": rb,
        "matches_a": na, "matches_b": nb,
        "confidence": confidence,
    }


def recent_form(team, n=6):
    d = load()
    return "".join(d["form"].get(team, [])[-n:])


def venue_profile(raw_venue, match_format=None):
    """
    Observed venue behaviour, blended with the curated prior in venues.json.
    Blend weight scales with sample size, so a ground with 3 recorded matches
    stays close to its prior instead of swinging on noise.
    """
    d = load()
    canonical = venues.resolve(raw_venue) or (raw_venue or "")
    prior = venues.get(raw_venue)
    observed = d["venue_stats"].get(canonical)

    profile = {
        "venue": prior["name"],
        "matched_in_venue_db": prior.get("matched", False),
        "pitch": prior.get("pitch"),
        "dew_risk": prior.get("dew_risk"),
        "floodlights": prior.get("floodlights"),
        "boundary": prior.get("boundary"),
        "altitude_m": prior.get("altitude_m"),
        "country": prior.get("country"),
        "par_score": venues.par_score(raw_venue, match_format),
        "sample_size": 0,
        "source": "curated prior only",
        "bat_first_win_pct": float(prior.get("bat_first_win_pct", 50)),
        "toss_bowl_pct": None,
        "toss_winner_win_pct": None,
    }
    if not observed:
        return profile

    n = observed["matches"]
    decided = observed["bat_first_wins"] + observed["chase_wins"]
    profile["sample_size"] = n

    if decided >= 3:
        observed_bat_first = 100.0 * observed["bat_first_wins"] / decided
        # weight -> 0 at n=0, 0.5 at n=MIN_VENUE_SAMPLE, approaching 1 for big n
        weight = decided / (decided + MIN_VENUE_SAMPLE)
        blended = weight * observed_bat_first + (1 - weight) * float(prior.get("bat_first_win_pct", 50))
        profile["bat_first_win_pct"] = round(blended, 1)
        profile["observed_bat_first_win_pct"] = round(observed_bat_first, 1)
        profile["blend_weight_on_observed"] = round(weight, 2)
        profile["source"] = f"{decided} decided matches at this ground, blended with curated prior"

    toss_calls = observed["toss_bat"] + observed["toss_bowl"]
    if toss_calls >= 3:
        profile["toss_bowl_pct"] = round(100.0 * observed["toss_bowl"] / toss_calls, 1)
        profile["toss_bat_pct"] = round(100.0 * observed["toss_bat"] / toss_calls, 1)
        profile["toss_decision_sample"] = toss_calls
    if n >= 3:
        profile["toss_winner_win_pct"] = round(100.0 * observed["toss_winner_won"] / n, 1)

    profile["confidence"] = "high" if n >= 25 else ("medium" if n >= MIN_VENUE_SAMPLE else "low")
    return profile


def head_to_head(team_a, team_b):
    d = load()
    key = tuple(sorted([team_a, team_b]))
    record = d["h2h"].get(key)
    if not record or record["played"] == 0:
        return {"played": 0, "note": "No recorded meetings in the loaded dataset."}
    played = record["played"]
    wins_a, wins_b = record.get(team_a, 0), record.get(team_b, 0)
    return {
        "played": played,
        "wins": {team_a: wins_a, team_b: wins_b},
        "drawn_or_no_result": record.get("drawn", 0),
        "win_pct": {
            team_a: round(100.0 * wins_a / played, 1),
            team_b: round(100.0 * wins_b / played, 1),
        },
        "toss_wins": {
            team_a: record.get(f"toss::{team_a}", 0),
            team_b: record.get(f"toss::{team_b}", 0),
        },
        "confidence": "high" if played >= 15 else ("medium" if played >= MIN_H2H_SAMPLE else "low"),
    }


def team_toss_record(team):
    d = load()
    rec = d["team_toss"].get(team)
    if not rec or rec["tosses"] == 0:
        return {"tosses": 0, "won": 0, "win_pct": 50.0, "recent_streak": "",
                "prefers": None, "note": "No toss history for this team in the dataset."}
    recent = rec["recent"][-10:]
    calls = rec["bat"] + rec["bowl"]
    return {
        "tosses": rec["tosses"],
        "won": rec["won"],
        "win_pct": round(100.0 * rec["won"] / rec["tosses"], 1),
        "recent_streak": "".join("W" if x else "L" for x in recent),
        "recent_win_pct": round(100.0 * sum(recent) / len(recent), 1) if recent else None,
        "prefers": ("bowl" if rec["bowl"] > rec["bat"] else "bat") if calls else None,
        "prefers_split": ({"bat": rec["bat"], "bowl": rec["bowl"]} if calls else None),
    }


def top_ratings(match_format="T20", limit=10):
    d = load()
    fmt = _canonical_format(match_format)
    table = d["elo"].get(fmt, {})
    ranked = sorted(table.items(), key=lambda kv: kv[1], reverse=True)[:limit]
    return [{"team": t, "elo": round(r, 1), "matches": d["played"][fmt].get(t, 0),
             "form": recent_form(t)} for t, r in ranked]


def logistic(x):
    if x < -60:
        return 0.0
    if x > 60:
        return 1.0
    return 1.0 / (1.0 + math.exp(-x))
