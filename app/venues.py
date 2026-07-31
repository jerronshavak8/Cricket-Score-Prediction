"""
Venue lookup and fuzzy resolution.

Live feeds spell grounds inconsistently ("Wankhede Stadium" vs
"Wankhede Stadium, Mumbai" vs "Wankhede Stadium, Mumbai, India"). Everything
downstream -- weather, pitch priors, par scores -- is keyed on venue, so a
missed match silently degrades three models at once. This module normalizes
aggressively and falls back to token-overlap scoring before giving up.
"""
import json
import os
import re
import threading

from . import config

_lock = threading.Lock()
_state = {"venues": {}, "index": {}}

_STOPWORDS = {"stadium", "ground", "cricket", "the", "international", "oval",
              "park", "club", "association", "sports", "city", "national"}


def _normalize(name):
    name = (name or "").lower()
    name = re.sub(r"[^a-z0-9 ]+", " ", name)
    return re.sub(r"\s+", " ", name).strip()


def _tokens(name):
    return {t for t in _normalize(name).split() if t and t not in _STOPWORDS}


def _load():
    with _lock:
        if _state["venues"]:
            return
        try:
            with open(config.VENUES_JSON, encoding="utf-8") as f:
                raw = json.load(f)
        except (OSError, ValueError):
            _state["venues"] = {}
            return
        venues = raw.get("venues", {})
        index = {}
        for canonical, meta in venues.items():
            meta = dict(meta)
            meta["name"] = canonical
            venues[canonical] = meta
            for label in [canonical] + list(meta.get("aliases", [])):
                index[_normalize(label)] = canonical
                # also index the bare ground name before the first comma
                index.setdefault(_normalize(label.split(",")[0]), canonical)
        _state["venues"] = venues
        _state["index"] = index


def all_venues():
    _load()
    return _state["venues"]


def resolve(raw_name):
    """Venue string from any feed -> canonical venue name, or None."""
    _load()
    if not raw_name:
        return None
    key = _normalize(raw_name)
    index = _state["index"]
    if key in index:
        return index[key]
    if key.split(",")[0].strip() in index:
        return index[key.split(",")[0].strip()]

    # Token overlap: pick the venue sharing the most distinctive words.
    want = _tokens(raw_name)
    if not want:
        return None
    best, best_score = None, 0.0
    for canonical, meta in _state["venues"].items():
        for label in [canonical] + list(meta.get("aliases", [])):
            have = _tokens(label)
            if not have:
                continue
            overlap = len(want & have)
            if not overlap:
                continue
            score = overlap / len(want | have)
            if score > best_score:
                best, best_score = canonical, score
    return best if best_score >= 0.5 else None


def get(raw_name):
    """Full venue record for a feed's venue string, or a safe generic default."""
    canonical = resolve(raw_name)
    if canonical:
        record = dict(all_venues()[canonical])
        record["matched"] = True
        record["queried_as"] = raw_name
        return record
    return {
        "name": raw_name or "Unknown venue",
        "matched": False,
        "queried_as": raw_name,
        "lat": None, "lon": None, "city": "", "country": "", "tz": None,
        "pitch": "balanced", "dew_risk": 0.45, "floodlights": True,
        "boundary": "medium", "altitude_m": 0,
        "par": {"T20": 165, "ODI": 265, "Test": 310},
        "bat_first_win_pct": 50,
    }


def par_score(raw_name, match_format):
    venue = get(raw_name)
    par = venue.get("par", {})
    fmt = (match_format or "").upper()
    if fmt in ("T20", "T20I", "IT20", "T10"):
        return par.get("T20", 165)
    if fmt in ("ODI", "ODM", "LIST A", "ONE DAY"):
        return par.get("ODI", 265)
    return par.get("Test", 310)


def home_country_of(raw_name):
    return get(raw_name).get("country") or ""
