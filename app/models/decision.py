"""
Bat-or-bowl: what will the toss winner choose?

Unlike the toss itself, this is genuinely predictable. Captains are not
choosing at random -- they respond to a fairly small set of conditions, and at
most grounds they respond the same way over and over. In day/night limited-overs
cricket in particular, the decision to bowl first is close to automatic wherever
dew is expected.

The model is an additive log-odds score. Each factor contributes a signed
weight toward "bowl first", and the total is squashed through a logistic. It is
deliberately transparent rather than a black box: every response carries the
per-factor contributions, so the UI can show *why* it expects a captain to bowl
instead of just asserting it. That matters, because when the model is wrong you
want to be able to see which assumption broke.

Weights are informed priors reflecting well-documented drivers of the decision
(dew, overcast conditions, DLS-under-rain, venue history), with venue history
weighted by its own sample size. They are not fitted coefficients -- fitting
them would need a labelled toss-decision dataset with matched weather, which is
not shipped here. The `basis` field on every response says so.
"""
import math

from .. import history

# Each entry: (max absolute log-odds contribution toward BOWLING first)
W_VENUE_HISTORY = 1.6      # what captains have actually done at this ground
W_DEW = 1.5                # the single biggest driver in day/night games
W_SWING = 0.7              # overcast + humid -> bowl first and use it
W_RAIN = 0.6               # DLS favours the chasing side
W_PITCH = 0.5              # surfaces that deteriorate -> bat first
W_CHASE_RECORD = 0.9       # does chasing actually win at this ground
W_FORMAT = 0.5             # Tests reward batting first; T20 rewards chasing
W_TEAM_HABIT = 0.4         # captains have persistent preferences

_PITCH_BOWL_BIAS = {
    # positive -> conditions favour bowling first
    "green": 0.9, "pace": 0.6, "balanced": 0.1, "flat": -0.2,
    "batting": -0.3, "slow": -0.5, "spin": -0.9,
}


def _fmt_group(match_format):
    fmt = (match_format or "").upper()
    if fmt in ("T20", "T20I", "IT20", "T10"):
        return "T20"
    if fmt in ("ODI", "ODM", "LIST A", "ONE DAY"):
        return "ODI"
    return "Test"


def _is_day_night(start_time_iso, venue_profile):
    """Rough call: an evening start under lights."""
    if not venue_profile.get("floodlights"):
        return False
    if not start_time_iso:
        return True                     # most limited-overs cricket now is
    try:
        hour = int(str(start_time_iso).split("T")[1][:2])
    except (IndexError, ValueError):
        return True
    return hour >= 11                   # UTC-ish evening start in most cricket zones


def predict(team1, team2, venue_name, match_format=None, start_time=None,
            weather=None, toss_winner=None):
    """
    Returns the predicted choice of whoever wins the toss, with the full factor
    breakdown. If `toss_winner` is known, team-specific habit is folded in.
    """
    venue = history.venue_profile(venue_name, match_format)
    fmt = _fmt_group(match_format)
    signals = (weather or {}).get("signals", {}) if weather else {}
    day_night = _is_day_night(start_time, venue)

    factors = []
    score = 0.0                       # positive => bowl first

    # ---- 1. What captains have actually done at this ground -----------------
    bowl_pct = venue.get("toss_bowl_pct")
    n_decisions = venue.get("toss_decision_sample", 0)
    if bowl_pct is not None and n_decisions >= 3:
        trust = n_decisions / (n_decisions + 12.0)
        contribution = W_VENUE_HISTORY * trust * ((bowl_pct - 50.0) / 50.0)
        score += contribution
        factors.append({
            "factor": "Venue toss history",
            "detail": f"Captains have bowled first in {bowl_pct}% of {n_decisions} recorded tosses here",
            "pushes": "bowl" if contribution > 0 else "bat",
            "weight": round(contribution, 3),
            "confidence": "high" if n_decisions >= 20 else ("medium" if n_decisions >= 8 else "low"),
        })
    else:
        factors.append({
            "factor": "Venue toss history",
            "detail": "Not enough recorded tosses at this ground to use",
            "pushes": "neutral", "weight": 0.0, "confidence": "none",
        })

    # ---- 2. Dew --------------------------------------------------------------
    dew = signals.get("dew_index")
    if dew is None:
        dew = float(venue.get("dew_risk") or 0.45)
        dew_detail = f"No live weather; using this ground's dew prior ({dew:.2f})"
        dew_conf = "low"
    else:
        dew_detail = (f"Dew index {dew:.2f} "
                      f"(temp/dew-point spread and humidity at the ground)")
        dew_conf = "high"
    if fmt == "Test":
        dew_effect = 0.0
        dew_detail += " -- negligible in a multi-day match"
    else:
        dew_effect = W_DEW * (dew - 0.45) * (1.3 if day_night else 0.5)
    score += dew_effect
    factors.append({
        "factor": "Dew",
        "detail": dew_detail + (" | day-night fixture" if day_night and fmt != "Test" else ""),
        "pushes": "bowl" if dew_effect > 0.05 else ("bat" if dew_effect < -0.05 else "neutral"),
        "weight": round(dew_effect, 3),
        "confidence": dew_conf,
        "explanation": "Dew makes the ball wet and hard to grip, so bowling and fielding "
                       "get materially harder in the second innings. Captains bowl first "
                       "to avoid it.",
    })

    # ---- 3. Cloud cover / swing ---------------------------------------------
    swing = signals.get("swing_index")
    if swing is not None:
        swing_effect = W_SWING * (swing - 0.45)
        score += swing_effect
        factors.append({
            "factor": "Cloud cover & swing",
            "detail": f"Swing index {swing:.2f} from "
                      f"{(weather or {}).get('cloud_cover_pct', '?')}% cloud, "
                      f"{(weather or {}).get('humidity_pct', '?')}% humidity",
            "pushes": "bowl" if swing_effect > 0.03 else "bat",
            "weight": round(swing_effect, 3),
            "confidence": "medium",
            "explanation": "Heavy cloud and humid air keep the ball swinging. Captains "
                           "bowl first to exploit it before the sky clears.",
        })

    # ---- 4. Rain risk / DLS --------------------------------------------------
    rain = signals.get("rain_risk")
    if rain is not None and fmt != "Test":
        rain_effect = W_RAIN * rain
        score += rain_effect
        factors.append({
            "factor": "Rain & DLS",
            "detail": f"{round(rain * 100)}% chance of rain in the next few hours",
            "pushes": "bowl" if rain_effect > 0.05 else "neutral",
            "weight": round(rain_effect, 3),
            "confidence": "medium",
            "explanation": "If rain shortens the game, DLS gives the chasing side a "
                           "known revised target -- an advantage. Captains hedge by bowling first.",
        })

    # ---- 5. Pitch type -------------------------------------------------------
    pitch = venue.get("pitch", "balanced")
    pitch_effect = W_PITCH * _PITCH_BOWL_BIAS.get(pitch, 0.0)
    if fmt == "Test":
        pitch_effect *= 1.6          # surface behaviour dominates over five days
    score += pitch_effect
    factors.append({
        "factor": "Pitch type",
        "detail": f"'{pitch}' surface" + (f", {venue.get('boundary')} boundaries" if venue.get("boundary") else ""),
        "pushes": "bowl" if pitch_effect > 0.02 else ("bat" if pitch_effect < -0.02 else "neutral"),
        "weight": round(pitch_effect, 3),
        "confidence": "medium" if venue.get("matched_in_venue_db") else "low",
        "explanation": "Green and seaming tracks reward bowling first; dry, turning "
                       "surfaces get worse to bat on later, so captains bat first.",
    })

    # ---- 6. Does chasing actually work here ---------------------------------
    bat_first_win = venue.get("bat_first_win_pct")
    if bat_first_win is not None and venue.get("sample_size", 0) >= 5:
        trust = venue["sample_size"] / (venue["sample_size"] + 15.0)
        chase_effect = W_CHASE_RECORD * trust * ((50.0 - bat_first_win) / 50.0)
        score += chase_effect
        factors.append({
            "factor": "Chase record at this ground",
            "detail": f"Side batting first has won {bat_first_win}% "
                      f"({venue['sample_size']} matches on record)",
            "pushes": "bowl" if chase_effect > 0.02 else "bat",
            "weight": round(chase_effect, 3),
            "confidence": venue.get("confidence", "low"),
        })

    # ---- 7. Format -----------------------------------------------------------
    format_effect = {"T20": 0.35, "ODI": 0.1, "Test": -0.9}[fmt] * W_FORMAT / 0.5
    score += format_effect
    factors.append({
        "factor": "Format",
        "detail": f"{match_format or fmt}",
        "pushes": "bowl" if format_effect > 0 else "bat",
        "weight": round(format_effect, 3),
        "confidence": "high",
        "explanation": {
            "T20": "T20 chases are easier to calibrate -- you know exactly what you need.",
            "ODI": "Slight modern preference for chasing in ODIs.",
            "Test": "Batting first on a fresh pitch and setting up a fourth-innings "
                    "chase is the standard Test approach.",
        }[fmt],
    })

    # ---- 8. Team habit (only if we know who won the toss) -------------------
    if toss_winner:
        rec = history.team_toss_record(toss_winner)
        split = rec.get("prefers_split")
        if split and (split["bat"] + split["bowl"]) >= 4:
            total = split["bat"] + split["bowl"]
            habit_pct = 100.0 * split["bowl"] / total
            trust = total / (total + 10.0)
            habit_effect = W_TEAM_HABIT * trust * ((habit_pct - 50.0) / 50.0)
            score += habit_effect
            factors.append({
                "factor": "Captain's habit",
                "detail": f"{toss_winner} has chosen to bowl in {round(habit_pct)}% "
                          f"of {total} tosses won",
                "pushes": "bowl" if habit_effect > 0 else "bat",
                "weight": round(habit_effect, 3),
                "confidence": "medium" if total >= 10 else "low",
            })

    prob_bowl = 1.0 / (1.0 + math.exp(-score))
    choice = "bowl" if prob_bowl >= 0.5 else "bat"
    margin = abs(prob_bowl - 0.5) * 2

    factors.sort(key=lambda f: abs(f.get("weight", 0)), reverse=True)

    return {
        "predicted_choice": choice,
        "phrase": f"{'Bowl' if choice == 'bowl' else 'Bat'} first",
        "probability": {
            "bowl_first": round(prob_bowl * 100, 1),
            "bat_first": round((1 - prob_bowl) * 100, 1),
        },
        "confidence": "high" if margin > 0.5 else ("medium" if margin > 0.2 else "low"),
        "raw_log_odds": round(score, 3),
        "for_team": toss_winner or "whoever wins the toss",
        "factors": factors,
        "top_reason": factors[0]["detail"] if factors else None,
        "conditions_used": {
            "day_night": day_night,
            "format": fmt,
            "weather_available": bool(signals),
            "venue_matched": venue.get("matched_in_venue_db", False),
        },
        "basis": "Transparent additive log-odds model over venue history, live weather "
                 "(dew point, cloud, rain), pitch profile, chase record, format and team "
                 "habit. Weights are informed priors, not coefficients fitted on a "
                 "labelled dataset -- each factor's contribution is listed so you can "
                 "audit the call.",
    }
