"""
Weather for a venue, via Open-Meteo (https://open-meteo.com/).

Open-Meteo is free and needs no API key or signup, which is why the whole app
still works on a fresh clone. Results are cached per venue for WEATHER_TTL_S --
match conditions do not meaningfully change every 1.5 seconds, so the hot poll
loop must never be gated on a weather call.

The interesting output is not the temperature, it's the derived cricket
signals: swing_index, dew_index, rain_risk and spin_assist. Those are what the
bat/bowl model actually consumes.
"""
import threading
import time

from . import config, httpfast, venues
from .store import STORE

API = "https://api.open-meteo.com/v1/forecast"

_lock = threading.Lock()
_cache = {}   # canonical venue -> (expires_at, payload)

# WMO weather codes that mean precipitation is falling.
_RAIN_CODES = set(range(51, 68)) | set(range(80, 83)) | set(range(95, 100))
_WMO_TEXT = {
    0: "Clear", 1: "Mainly clear", 2: "Partly cloudy", 3: "Overcast",
    45: "Fog", 48: "Rime fog", 51: "Light drizzle", 53: "Drizzle",
    55: "Heavy drizzle", 61: "Light rain", 63: "Rain", 65: "Heavy rain",
    71: "Light snow", 73: "Snow", 75: "Heavy snow", 80: "Light showers",
    81: "Showers", 82: "Violent showers", 95: "Thunderstorm",
    96: "Thunderstorm with hail", 99: "Severe thunderstorm",
}


def _blank(reason):
    return {
        "available": False, "reason": reason,
        "temp_c": None, "humidity_pct": None, "cloud_cover_pct": None,
        "wind_kph": None, "dew_point_c": None, "precip_probability_pct": None,
        "condition": "Unknown",
        "signals": {"swing_index": 0.5, "dew_index": 0.5, "rain_risk": 0.0, "spin_assist": 0.5},
    }


def _derive_signals(current, venue_meta, is_evening):
    """
    Turn raw meteorology into the four numbers the cricket models care about.
    Each is 0-1. These weightings encode well-established, widely-observed
    relationships (overcast + humid assists swing; dew makes the ball slippery
    and helps the chasing side) -- they are deliberate priors, not fitted
    coefficients, and the UI labels them as such.
    """
    humidity = current.get("relative_humidity_2m") or 50
    cloud = current.get("cloud_cover") or 0
    temp = current.get("temperature_2m")
    dew_point = current.get("dew_point_2m")
    wind = current.get("wind_speed_10m") or 0
    precip_prob = current.get("precipitation_probability") or 0

    # Swing: heavy cloud cover and high humidity keep the ball swinging;
    # a stiff breeze helps it too. Hot, dry, clear air kills it.
    swing = 0.45 * (cloud / 100.0) + 0.35 * (max(0, humidity - 40) / 60.0) + 0.20 * min(1.0, wind / 30.0)

    # Dew: needs the temperature to fall close to the dew point, in the evening,
    # at a ground with a known dew problem. Dew is the single biggest reason
    # captains bowl first in day/night games.
    spread = (temp - dew_point) if (temp is not None and dew_point is not None) else 8
    closeness = max(0.0, 1.0 - (spread / 8.0))          # 0 when 8C+ apart, 1 when equal
    dew = closeness * (0.5 + 0.5 * (humidity / 100.0))
    if not is_evening:
        dew *= 0.25
    dew = 0.6 * dew + 0.4 * float(venue_meta.get("dew_risk", 0.45))

    # Rain: matters because interruptions invoke DLS, which historically
    # favours the chasing side (they bat with a revised, known target).
    rain = min(1.0, precip_prob / 100.0)

    # Spin: dry, hot, low-humidity conditions plus a spin-friendly surface.
    dryness = 1.0 - (humidity / 100.0)
    heat = min(1.0, max(0.0, ((temp or 25) - 15) / 25.0))
    pitch_bonus = {"spin": 0.85, "slow": 0.7, "balanced": 0.5, "flat": 0.45,
                   "batting": 0.4, "pace": 0.25, "green": 0.2}
    spin = 0.5 * pitch_bonus.get(venue_meta.get("pitch", "balanced"), 0.5) + \
           0.3 * dryness + 0.2 * heat

    clamp = lambda x: round(max(0.0, min(1.0, x)), 3)
    return {"swing_index": clamp(swing), "dew_index": clamp(dew),
            "rain_risk": clamp(rain), "spin_assist": clamp(spin)}


def _is_evening(hour_local):
    return hour_local is None or hour_local >= 16 or hour_local < 2


GEOCODE_API = "https://geocoding-api.open-meteo.com/v1/search"
_geo_cache = {}


def _geocode(venue_name):
    """
    Resolve an unknown ground to coordinates via Open-Meteo's geocoding API
    (also keyless).

    The curated venue list will never cover world cricket -- associate-nation
    fixtures turn up at grounds like "Sportpark Maarschalkerweerd, Utrecht"
    that no hand-written file would contain. Without this, every such match
    silently loses its weather, and with it the dew and swing inputs the
    bat/bowl model leans on hardest.

    We search on the most place-like part of the venue string (usually the text
    after the last comma) and cache the result, including misses.
    """
    if not venue_name:
        return None
    if venue_name in _geo_cache:
        return _geo_cache[venue_name]

    parts = [p.strip() for p in str(venue_name).split(",") if p.strip()]
    queries = []
    if len(parts) > 1:
        queries.append(parts[-1])          # "Utrecht"
    queries.append(parts[0])               # "Sportpark Maarschalkerweerd"
    if len(parts) > 1:
        queries.append(" ".join(parts[-2:]))

    for query in queries:
        try:
            payload, latency = httpfast.get_json(
                GEOCODE_API, params={"name": query, "count": 1, "language": "en",
                                     "format": "json"},
                timeout=config.PROVIDER_TIMEOUT_S)
            STORE.record_latency("open-meteo-geocode", latency)
        except Exception:                                  # noqa: BLE001
            continue
        results = (payload or {}).get("results") or []
        if results:
            hit = results[0]
            found = {
                "lat": hit.get("latitude"), "lon": hit.get("longitude"),
                "city": hit.get("name"), "country": hit.get("country"),
                "tz": hit.get("timezone"), "resolved_from": query,
            }
            _geo_cache[venue_name] = found
            return found

    _geo_cache[venue_name] = None
    return None


def fetch(raw_venue_name, force=False):
    """Weather + derived cricket signals for a venue. Cached, never raises."""
    venue_meta = venues.get(raw_venue_name)
    key = venue_meta["name"]

    if not config.WEATHER_ENABLED:
        return _blank("weather lookups disabled (WEATHER_ENABLED=0)")

    if venue_meta.get("lat") is None:
        # Unknown ground: fall back to geocoding rather than giving up. Pitch
        # and par stay at their generic defaults, but conditions become real.
        located = _geocode(raw_venue_name)
        if located:
            venue_meta = dict(venue_meta)
            venue_meta.update({k: v for k, v in located.items() if v is not None})
            venue_meta["geocoded"] = True
            key = venue_meta["name"]
        else:
            return _blank(f"could not locate '{raw_venue_name}' -- add it to data/venues.json")

    now = time.time()
    with _lock:
        cached = _cache.get(key)
        if cached and not force and cached[0] > now:
            return cached[1]

    params = {
        "latitude": venue_meta["lat"],
        "longitude": venue_meta["lon"],
        "current": "temperature_2m,relative_humidity_2m,dew_point_2m,apparent_temperature,"
                   "precipitation,rain,weather_code,cloud_cover,wind_speed_10m,wind_direction_10m",
        "hourly": "temperature_2m,relative_humidity_2m,dew_point_2m,precipitation_probability,"
                  "cloud_cover,weather_code",
        "forecast_days": 2,
        "timezone": venue_meta.get("tz") or "auto",
        "wind_speed_unit": "kmh",
    }

    try:
        payload, latency_ms = httpfast.get_json(API, params=params, timeout=config.PROVIDER_TIMEOUT_S)
        STORE.record_latency("open-meteo", latency_ms)
    except Exception as exc:                       # noqa: BLE001 - never break a score update
        STORE.record_latency("open-meteo", config.PROVIDER_TIMEOUT_S * 1000, error=str(exc))
        result = _blank(f"weather fetch failed: {exc}")
        with _lock:
            _cache[key] = (now + 60, result)       # short negative cache
        return result

    current = (payload or {}).get("current", {}) or {}
    hourly = (payload or {}).get("hourly", {}) or {}

    # Precipitation probability only exists in the hourly block; align it to now.
    hour_index = 0
    times = hourly.get("time", []) or []
    current_time = current.get("time")
    if current_time and current_time[:13] in [t[:13] for t in times]:
        hour_index = [t[:13] for t in times].index(current_time[:13])
    precip_prob = (hourly.get("precipitation_probability") or [None])[hour_index] \
        if times else None
    current = dict(current)
    current["precipitation_probability"] = precip_prob

    local_hour = None
    if current_time and "T" in current_time:
        try:
            local_hour = int(current_time.split("T")[1][:2])
        except (ValueError, IndexError):
            local_hour = None

    code = current.get("weather_code")
    signals = _derive_signals(current, venue_meta, _is_evening(local_hour))

    # Next 6 hours of rain probability -- the window that can actually stop play.
    upcoming = []
    for i in range(hour_index, min(hour_index + 6, len(times))):
        upcoming.append({
            "time": times[i],
            "temp_c": (hourly.get("temperature_2m") or [None] * len(times))[i],
            "rain_pct": (hourly.get("precipitation_probability") or [None] * len(times))[i],
            "cloud_pct": (hourly.get("cloud_cover") or [None] * len(times))[i],
        })
    window_rain = [h["rain_pct"] for h in upcoming if h["rain_pct"] is not None]
    if window_rain:
        signals["rain_risk"] = round(max(signals["rain_risk"], max(window_rain) / 100.0), 3)

    result = {
        "available": True,
        "venue": key,
        "local_time": current_time,
        "temp_c": current.get("temperature_2m"),
        "feels_like_c": current.get("apparent_temperature"),
        "humidity_pct": current.get("relative_humidity_2m"),
        "dew_point_c": current.get("dew_point_2m"),
        "cloud_cover_pct": current.get("cloud_cover"),
        "wind_kph": current.get("wind_speed_10m"),
        "wind_dir_deg": current.get("wind_direction_10m"),
        "precip_probability_pct": precip_prob,
        "is_raining": code in _RAIN_CODES if code is not None else False,
        "condition": _WMO_TEXT.get(code, "Unknown"),
        "hourly_outlook": upcoming,
        "signals": signals,
        "source": "open-meteo (no API key required)",
        "fetched_at": now,
    }
    with _lock:
        _cache[key] = (now + config.WEATHER_TTL_S, result)
    return result


def prefetch(venue_names):
    """Warm the cache for grounds we're about to need, off the hot path."""
    for name in set(venue_names):
        try:
            fetch(name)
        except Exception:                          # noqa: BLE001
            pass
