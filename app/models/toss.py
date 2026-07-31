"""
Toss prediction: who wins the flip, and who does the flipping.

An important honesty note that the API surfaces on every response rather than
burying: the coin itself is fair and memoryless. No amount of recent-trend data
changes the physical odds of the next flip, so the headline probability here
stays pinned at 50/50 and is labelled as such. A model that claimed 63% for the
home side would be inventing an edge that does not exist, and it would be wrong
just as often as it was right while looking authoritative.

What this module *can* tell you truthfully, and what it does tell you:

  * Protocol: who tosses the coin and who calls it. By the Laws of Cricket the
    home captain (the designated home side at a neutral venue) tosses, and the
    visiting captain calls. That is a real, checkable fact about the next toss.
  * Trend context: each side's recent toss record and streak, presented as the
    trivia it is, so you can see the run without mistaking it for a forecast.
  * The part that genuinely matters: the toss winner's *decision* is highly
    predictable, and the historical value of winning the toss at this ground.
    See models/decision.py -- that is where the real signal lives.
"""
import hashlib

from .. import history, venues

# Leagues where the "home" side is the one listed at their own ground.
_NEUTRAL_MARKERS = ("world cup", "champions trophy", "asia cup", "icc", "tri-series", "world t20")


def _is_neutral(competition, venue_country, team1, team2):
    comp = (competition or "").lower()
    if any(m in comp for m in _NEUTRAL_MARKERS):
        return True
    if not venue_country:
        return False
    return venue_country not in (team1, team2)


def _home_away(team1, team2, venue_name, competition):
    """
    Work out which side is at home. Falls back to the fixture convention that
    the second-listed team is home for club cricket, which is what most feeds
    (and Cricsheet) use when the venue country cannot disambiguate.
    """
    venue_country = venues.home_country_of(venue_name)
    neutral = _is_neutral(competition, venue_country, team1, team2)

    if not neutral and venue_country:
        if venue_country == team1:
            return team1, team2, "venue country matches team 1", False
        if venue_country == team2:
            return team2, team1, "venue country matches team 2", False

    venue_city = (venues.get(venue_name).get("city") or "").lower()
    if venue_city:
        if venue_city in team1.lower():
            return team1, team2, "team 1 is named for the host city", False
        if venue_city in team2.lower():
            return team2, team1, "team 2 is named for the host city", False

    if neutral:
        return team1, team2, "neutral venue -- team 1 treated as designated home side", True
    return team2, team1, "fixture convention: second-listed side is home", False


def predict(team1, team2, venue_name, competition=None, match_format=None,
            actual_toss=None, start_time=None):
    home, away, basis, neutral = _home_away(team1, team2, venue_name, competition)

    rec1 = history.team_toss_record(team1)
    rec2 = history.team_toss_record(team2)
    h2h = history.head_to_head(team1, team2)
    venue = history.venue_profile(venue_name, match_format)

    result = {
        "resolved": actual_toss is not None,
        "protocol": {
            "tosses_the_coin": home,
            "calls_the_coin": away,
            "home_side": home,
            "away_side": away,
            "neutral_venue": neutral,
            "how_we_decided": basis,
            "note": "By the Laws of Cricket the home captain tosses and the visiting "
                    "captain calls. At a neutral venue the designated home side tosses.",
        },
        "probability": {
            team1: 50.0,
            team2: 50.0,
        },
        # A named side, as asked for -- but the probability above stays 50/50,
        # because that is what it actually is. Labelled a pick, not a forecast.
        "predicted_winner": coin_flip_pick(team1, team2, venue_name, start_time),
        "prediction_kind": "coin-flip pick (no predictive edge exists)",
        "confidence": "none",
        "why_5050": "A fair coin has no memory. Past results do not shift the odds of "
                    "the next flip, so anything other than 50/50 here would be fabricated.",
        "trend_context": {
            "disclaimer": "Historical toss records are shown as context only. They carry "
                          "no predictive weight for the next toss.",
            team1: {
                "toss_win_pct_all_time": rec1["win_pct"],
                "tosses_in_dataset": rec1["tosses"],
                "recent_10": rec1.get("recent_streak", ""),
                "usually_chooses": rec1.get("prefers"),
                "choice_split": rec1.get("prefers_split"),
            },
            team2: {
                "toss_win_pct_all_time": rec2["win_pct"],
                "tosses_in_dataset": rec2["tosses"],
                "recent_10": rec2.get("recent_streak", ""),
                "usually_chooses": rec2.get("prefers"),
                "choice_split": rec2.get("prefers_split"),
            },
            "head_to_head_toss_wins": h2h.get("toss_wins") if h2h.get("played") else None,
        },
        "does_the_toss_even_matter_here": _toss_value(venue),
    }

    if actual_toss and actual_toss.get("winner"):
        winner = actual_toss["winner"]
        result["actual"] = {
            "winner": winner,
            "decision": (actual_toss.get("decision") or "").lower() or "unknown",
        }
        result["predicted_winner"] = winner
        result["probability"] = {team1: 100.0 if winner == team1 else 0.0,
                                 team2: 100.0 if winner == team2 else 0.0}
        result["confidence"] = "resolved"
    return result


def coin_flip_pick(team1, team2, venue_name, start_time=None):
    """
    A named pick for who wins the toss.

    This is a PICK, not a forecast, and the difference matters. The probability
    stays 50/50 because a fair coin is memoryless -- but "give me a side" is a
    reasonable thing to want, so here is one.

    It is derived by hashing the fixture, which buys one property that a random
    choice would not: stability. The pick is identical every time it is computed
    for the same match, so it does not flip on every poll and make the app look
    like it is guessing. It is not derived from form, venue or history, because
    none of those influence a coin.
    """
    seed = f"{sorted([team1, team2])}|{venue_name}|{str(start_time or '')[:10]}"
    digest = hashlib.sha256(seed.encode()).digest()
    return team1 if digest[0] % 2 == 0 else team2


def batting_first_outlook(team1, team2, prob_bowl_if_team1_wins,
                          prob_bowl_if_team2_wins):
    """
    Who will bat first -- and this one IS genuinely predictable.

    The toss is 50/50, but the *decision* is not: conditions push captains the
    same way, so if both sides would choose to bowl, then whoever wins the toss
    bowls, and the batting order is close to determined regardless of the coin.

    Marginalising the coin out honestly:

        P(team1 bats first) = P(t1 wins) * P(t1 chooses bat)
                           + P(t2 wins) * P(t2 chooses bowl)
                           = 0.5 * (1 - bowl_if_t1) + 0.5 * bowl_if_t2

    So the confidence comes from the decision model, not from the toss. When
    both captains clearly favour the same choice, this lands near 50/50 for the
    *teams* but near-certain for the *choice* -- which is the useful half.
    """
    bowl1 = max(0.0, min(1.0, prob_bowl_if_team1_wins))
    bowl2 = max(0.0, min(1.0, prob_bowl_if_team2_wins))

    p_team1_bats_first = 0.5 * (1.0 - bowl1) + 0.5 * bowl2
    # How aligned the two captains are. Both bowling (or both batting) means the
    # choice is predictable even though the winner is not.
    agreement = 1.0 - abs(bowl1 - bowl2)
    mean_bowl = (bowl1 + bowl2) / 2.0
    choice_conviction = abs(mean_bowl - 0.5) * 2

    likely_choice = "bowl" if mean_bowl >= 0.5 else "bat"
    return {
        "probability_bats_first": {
            team1: round(p_team1_bats_first * 100, 1),
            team2: round((1 - p_team1_bats_first) * 100, 1),
        },
        "toss_winner_will_choose": likely_choice,
        "toss_winner_choice_probability": round(
            (mean_bowl if likely_choice == "bowl" else 1 - mean_bowl) * 100, 1),
        "confidence": ("high" if choice_conviction > 0.5 else
                       "medium" if choice_conviction > 0.2 else "low"),
        "captains_agree": round(agreement * 100, 1),
        "per_team_if_they_win": {
            team1: {"bowl": round(bowl1 * 100, 1), "bat": round((1 - bowl1) * 100, 1)},
            team2: {"bowl": round(bowl2 * 100, 1), "bat": round((1 - bowl2) * 100, 1)},
        },
        "why_this_is_predictable_when_the_toss_is_not":
            "The coin decides who chooses, not what they choose. Conditions push "
            "both captains the same way, so the decision carries real signal even "
            "though the winner carries none. Confidence here comes entirely from "
            "the bat/bowl model.",
    }


def _toss_value(venue_profile):
    """
    The genuinely useful question: at this ground, does winning the toss
    historically translate into winning the match?
    """
    pct = venue_profile.get("toss_winner_win_pct")
    n = venue_profile.get("sample_size", 0)
    if pct is None or n < 5:
        return {
            "toss_winner_match_win_pct": None,
            "sample_size": n,
            "verdict": "Not enough matches at this ground in the loaded dataset to say.",
        }
    if pct >= 58:
        verdict = "Winning the toss has been a real advantage at this ground."
    elif pct <= 42:
        verdict = "Toss winners have actually underperformed here -- treat the toss as low value."
    else:
        verdict = "The toss has made little difference to results at this ground."
    return {
        "toss_winner_match_win_pct": pct,
        "sample_size": n,
        "confidence": venue_profile.get("confidence", "low"),
        "verdict": verdict,
    }
