"""
Match-winner probability, in two regimes.

PRE-MATCH -- a logistic model over:
    * Elo rating difference (built chronologically in history.py)
    * home advantage
    * venue bat-first bias combined with who is actually batting first
    * expected conditions (dew helps the chasing side)
Every term is reported with its contribution, so a lopsided number is always
traceable to the thing that caused it.

IN-PLAY -- a resource model rather than a rating model, because once the game
starts, match state overwhelms reputation. A side needing 40 off 12 with two
wickets left is losing regardless of who they are.

The resource curve is the published Duckworth-Lewis standard-edition form,

    Z(u, w) = Z0 * F(w) * (1 - exp(-b * u / F(w)))

with u = overs remaining and w = wickets lost. This is the same function used
to set revised targets in rain-affected matches, so "resources remaining" here
means the same thing it means in an official DLS calculation. Expressing the
chase as expected-remaining-runs versus runs-required, with a variance that
narrows as the innings closes, gives a win probability that behaves correctly
at the boundaries: it goes to 1 when the target is passed and to 0 when the
last wicket falls or the balls run out.
"""
import math

from .. import history, venues

# Duckworth-Lewis standard edition parameters.
_Z0 = 245.0
_B = 0.0344
# Proportion of Z0 still available with w wickets lost.
_F = [1.000, 0.946, 0.877, 0.784, 0.665, 0.532, 0.400, 0.271, 0.167, 0.077, 0.000]

# Pre-match logistic weights (log-odds).
W_ELO = 1.0            # applied to the standard Elo log-odds, so 1.0 = trust Elo as-is
W_HOME = 0.28          # home advantage, ~7 percentage points at even strength
W_BAT_FIRST = 0.9      # scaled by how lopsided the ground's bat-first record is
W_DEW_CHASE = 0.5      # dew helps whoever is chasing


def _fmt_group(match_format):
    fmt = (match_format or "").upper()
    if fmt in ("T20", "T20I", "IT20", "T10"):
        return "T20"
    if fmt in ("ODI", "ODM", "LIST A", "ONE DAY"):
        return "ODI"
    return "Test"


def _overs_per_innings(fmt):
    return {"T20": 20.0, "ODI": 50.0, "Test": 90.0}[fmt]


def resource_pct(overs_left, wickets_lost, innings_overs):
    """Fraction of a full innings' scoring resources still in hand (0-1)."""
    w = max(0, min(10, int(wickets_lost)))
    if w >= 10 or overs_left <= 0:
        return 0.0
    f = _F[w]
    if f <= 0:
        return 0.0
    z = _Z0 * f * (1.0 - math.exp(-_B * overs_left / f))
    z_full = _Z0 * 1.0 * (1.0 - math.exp(-_B * innings_overs / 1.0))
    return max(0.0, min(1.0, z / z_full)) if z_full > 0 else 0.0


# ---------------------------------------------------------------- pre-match
def pre_match(team1, team2, venue_name, match_format=None, weather=None,
              toss=None, competition=None):
    fmt = _fmt_group(match_format)
    venue = history.venue_profile(venue_name, match_format)
    elo_view = history.elo_win_probability(team1, team2, match_format)

    contributions = []
    log_odds = 0.0        # positive favours team1

    elo_term = W_ELO * math.log(max(1e-9, elo_view["prob_a"]) / max(1e-9, 1 - elo_view["prob_a"]))
    log_odds += elo_term
    contributions.append({
        "factor": "Team strength (Elo)",
        "detail": f"{team1} {elo_view['elo_a']} vs {team2} {elo_view['elo_b']}",
        "favours": team1 if elo_term > 0 else team2,
        "weight": round(elo_term, 3),
        "confidence": elo_view["confidence"],
        "sample": f"{elo_view['matches_a']} / {elo_view['matches_b']} matches on record",
    })

    # Home advantage
    venue_country = venues.home_country_of(venue_name)
    venue_city = (venues.get(venue_name).get("city") or "").lower()
    home_team = None
    if venue_country == team1 or (venue_city and venue_city in team1.lower()):
        home_team = team1
    elif venue_country == team2 or (venue_city and venue_city in team2.lower()):
        home_team = team2
    if home_team:
        home_term = W_HOME if home_team == team1 else -W_HOME
        log_odds += home_term
        contributions.append({
            "factor": "Home advantage",
            "detail": f"{home_team} is at home ({venue['venue']})",
            "favours": home_team,
            "weight": round(home_term, 3),
            "confidence": "medium",
        })

    # Batting order effect, only meaningful once we know who bats first.
    bats_first = None
    if toss and toss.get("winner"):
        decision = (toss.get("decision") or "").lower()
        if decision in ("bat", "bowl"):
            toss_winner = toss["winner"]
            other = team2 if toss_winner == team1 else team1
            bats_first = toss_winner if decision == "bat" else other

    if bats_first:
        bat_first_win = float(venue.get("bat_first_win_pct", 50))
        edge = (bat_first_win - 50.0) / 50.0                    # -1..+1
        trust = venue.get("sample_size", 0) / (venue.get("sample_size", 0) + 15.0)
        bat_term = W_BAT_FIRST * edge * trust
        signed = bat_term if bats_first == team1 else -bat_term
        log_odds += signed
        contributions.append({
            "factor": "Batting first at this ground",
            "detail": f"{bats_first} bats first; side batting first wins "
                      f"{bat_first_win}% here ({venue.get('sample_size', 0)} matches)",
            "favours": bats_first if bat_term > 0 else (team2 if bats_first == team1 else team1),
            "weight": round(signed, 3),
            "confidence": venue.get("confidence", "low"),
        })

        dew = ((weather or {}).get("signals") or {}).get("dew_index")
        if dew is not None and fmt != "Test":
            chasing = team2 if bats_first == team1 else team1
            dew_term = W_DEW_CHASE * (dew - 0.45)
            signed_dew = dew_term if chasing == team1 else -dew_term
            log_odds += signed_dew
            contributions.append({
                "factor": "Dew (helps the chase)",
                "detail": f"Dew index {dew:.2f}; {chasing} is chasing",
                "favours": chasing if dew_term > 0 else bats_first,
                "weight": round(signed_dew, 3),
                "confidence": "medium",
            })

    prob1 = 1.0 / (1.0 + math.exp(-log_odds))
    contributions.sort(key=lambda c: abs(c["weight"]), reverse=True)
    favourite = team1 if prob1 >= 0.5 else team2
    margin = abs(prob1 - 0.5) * 2

    return {
        "phase": "pre-match",
        "probability": {team1: round(prob1 * 100, 1), team2: round((1 - prob1) * 100, 1)},
        "favourite": favourite,
        "confidence": ("high" if margin > 0.35 and elo_view["confidence"] == "high"
                       else "medium" if margin > 0.15 else "low"),
        "bats_first": bats_first,
        "factors": contributions,
        "head_to_head": history.head_to_head(team1, team2),
        "form": {team1: history.recent_form(team1), team2: history.recent_form(team2)},
        "basis": "Logistic model over Elo, home advantage, venue batting-order record and "
                 "expected dew. Elo is learned from the loaded historical dataset; the "
                 "remaining weights are informed priors.",
    }


# ---------------------------------------------------------------- in-play
def in_play(state, team1, team2, venue_name, match_format=None, weather=None):
    """
    `state` is the normalized live match state produced by the providers:
        {innings: 1|2, batting_team, bowling_team, runs, wickets, overs,
         target (2nd innings only), innings_overs, first_innings_score}
    """
    fmt = _fmt_group(match_format)
    innings_overs = float(state.get("innings_overs") or _overs_per_innings(fmt))
    par = venues.par_score(venue_name, match_format)

    batting = state.get("batting_team")
    bowling = state.get("bowling_team")
    runs = float(state.get("runs") or 0)
    wickets = int(state.get("wickets") or 0)
    overs = float(state.get("overs") or 0)
    overs_left = max(0.0, innings_overs - overs)
    balls_left = int(round(overs_left * 6))

    if fmt == "Test":
        return _test_in_play(state, team1, team2, venue_name, match_format)

    resources_left = resource_pct(overs_left, wickets, innings_overs)
    current_rr = (runs / overs) if overs > 0 else 0.0

    detail = {
        "innings": state.get("innings", 1),
        "batting_team": batting,
        "bowling_team": bowling,
        "score": f"{int(runs)}/{wickets}",
        "overs": round(overs, 1),
        "overs_remaining": round(overs_left, 1),
        "balls_remaining": balls_left,
        "current_run_rate": round(current_rr, 2),
        "resources_remaining_pct": round(resources_left * 100, 1),
        "venue_par": par,
    }

    if int(state.get("innings", 1)) == 2 and state.get("target"):
        target = float(state["target"])
        needed = target - runs
        detail["target"] = int(target)
        detail["runs_needed"] = int(max(0, needed))
        detail["required_run_rate"] = round((needed / overs_left), 2) if overs_left > 0 else None
        detail["first_innings_score"] = state.get("first_innings_score")

        # Terminal states first -- no model should be asked to guess these.
        if needed <= 0:
            return _terminal(batting, bowling, detail, f"{batting} have passed the target")
        if wickets >= 10 or balls_left <= 0:
            return _terminal(bowling, batting, detail,
                             "all out" if wickets >= 10 else "overs exhausted")

        # Expected runs from the resources still in hand, at this ground's scoring level.
        expected_remaining = par * resources_left
        # Dew makes chasing easier than the raw resource curve suggests.
        dew = ((weather or {}).get("signals") or {}).get("dew_index")
        if dew is not None:
            expected_remaining *= (1.0 + 0.10 * (dew - 0.45))
            detail["dew_adjustment_pct"] = round(10 * (dew - 0.45), 1)

        # Spread of possible outcomes shrinks as the innings closes.
        sigma = max(4.0, 0.30 * par * math.sqrt(max(0.02, resources_left)))
        z = (expected_remaining - needed) / sigma
        prob_batting = 1.0 / (1.0 + math.exp(-z))

        detail["expected_runs_from_here"] = round(expected_remaining, 1)
        detail["margin_runs"] = round(expected_remaining - needed, 1)
        summary = (f"{batting} need {int(needed)} from {balls_left} balls "
                   f"with {10 - wickets} wickets in hand")
    else:
        # First innings: project a final total, compare it to par, and convert
        # the gap into a win probability for the side batting.
        resources_used = max(0.01, 1.0 - resources_left)
        projected_dls = runs / resources_used
        # Early on, the DLS projection is noisy -- anchor it to par until there
        # is enough of an innings to extrapolate from.
        anchor = min(1.0, resources_used * 2.5)
        projected = anchor * projected_dls + (1 - anchor) * par
        detail["projected_score"] = int(round(projected))
        detail["par_comparison"] = round(projected - par, 1)

        sigma = max(6.0, 0.26 * par)
        elo_view = history.elo_win_probability(batting or team1, bowling or team2, match_format)
        elo_log_odds = math.log(max(1e-9, elo_view["prob_a"]) / max(1e-9, 1 - elo_view["prob_a"]))
        z = (projected - par) / sigma + 0.6 * elo_log_odds
        prob_batting = 1.0 / (1.0 + math.exp(-z))
        summary = (f"{batting} {int(runs)}/{wickets} after {round(overs, 1)} overs, "
                   f"projecting {int(round(projected))} against a par of {par}")

    prob_batting = max(0.005, min(0.995, prob_batting))
    probabilities = {batting: round(prob_batting * 100, 1),
                     bowling: round((1 - prob_batting) * 100, 1)}
    # Make sure both named teams always appear, even if the feed labels differ.
    for team in (team1, team2):
        probabilities.setdefault(team, round((1 - prob_batting) * 100, 1))

    margin = abs(prob_batting - 0.5) * 2
    return {
        "phase": "in-play",
        "probability": probabilities,
        "favourite": batting if prob_batting >= 0.5 else bowling,
        "confidence": "high" if margin > 0.5 else ("medium" if margin > 0.2 else "low"),
        "summary": summary,
        "state": detail,
        "basis": "Duckworth-Lewis standard-edition resource curve versus the required "
                 "target, with venue par scoring and a variance that narrows as the "
                 "innings closes.",
    }


def _terminal(winner, loser, detail, reason):
    return {
        "phase": "in-play",
        "probability": {winner: 100.0, loser: 0.0},
        "favourite": winner,
        "confidence": "certain",
        "summary": f"{reason.capitalize()} -- {winner} win",
        "state": detail,
        "basis": "Match state is terminal; no estimation required.",
    }


def _test_in_play(state, team1, team2, venue_name, match_format):
    """
    Tests need a draw in the outcome space, which makes them a different problem.
    This is a deliberately coarse read of the match situation rather than a
    trained model, and it says so.
    """
    day = int(state.get("day") or 1)
    innings = int(state.get("innings") or 1)
    lead = state.get("lead")
    wickets = int(state.get("wickets") or 0)
    batting = state.get("batting_team")
    bowling = state.get("bowling_team")

    # Draw probability falls as the match progresses.
    draw = max(0.05, 0.62 - 0.11 * (day - 1) - 0.05 * (innings - 1))
    elo_view = history.elo_win_probability(team1, team2, match_format)
    split = elo_view["prob_a"]

    if lead is not None and innings >= 3:
        # A big fourth-innings lead with wickets in hand is decisive.
        pressure = max(-1.0, min(1.0, float(lead) / 250.0))
        boost = 0.35 * pressure * (1.0 - wickets / 10.0)
        if batting == team1:
            split = min(0.95, max(0.05, split + boost))
        else:
            split = min(0.95, max(0.05, split - boost))
        draw = max(0.05, draw - 0.25 * abs(pressure))

    remaining = 1.0 - draw
    p1, p2 = remaining * split, remaining * (1 - split)
    return {
        "phase": "in-play",
        "probability": {team1: round(p1 * 100, 1), team2: round(p2 * 100, 1)},
        "draw_probability": round(draw * 100, 1),
        "favourite": team1 if p1 >= p2 else team2,
        "confidence": "low",
        "summary": f"Day {day}, innings {innings}: {batting} batting"
                   + (f", lead {lead}" if lead is not None else ""),
        "state": {"day": day, "innings": innings, "lead": lead,
                  "batting_team": batting, "bowling_team": bowling},
        "basis": "Coarse Test heuristic: a draw-weighted split of the Elo prior, adjusted "
                 "for lead and wickets in hand. Multi-day matches need a purpose-built "
                 "model -- treat this as indicative only.",
    }


def predict(match, weather=None):
    """Dispatch on match status. `match` is a normalized match snapshot."""
    team1, team2 = match["team1"], match["team2"]
    venue_name = match.get("venue")
    fmt = match.get("format")
    status = (match.get("status") or "").lower()

    if status in ("live", "in progress", "innings break") and match.get("state"):
        result = in_play(match["state"], team1, team2, venue_name, fmt, weather)
    else:
        result = pre_match(team1, team2, venue_name, fmt, weather,
                           toss=match.get("toss"), competition=match.get("competition"))

    if status in ("completed", "finished", "result") and match.get("result_winner"):
        won = match["result_winner"]
        lost = team2 if won == team1 else team1
        result = {
            "phase": "completed",
            "probability": {won: 100.0, lost: 0.0},
            "favourite": won,
            "confidence": "resolved",
            "summary": match.get("result_text") or f"{won} won",
            "basis": "Match is over; this is the result, not a prediction.",
        }
    return result
