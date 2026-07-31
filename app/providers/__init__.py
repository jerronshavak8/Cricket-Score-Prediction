"""
Provider registry. Adding a feed means adding a module and one line here.

Order matters only for tie-breaks in fusion.py; all providers are queried
concurrently and merged by which one has seen more of the match.
"""
from .. import config, ratelimit
from . import cricapi, cricbuzz, espn

# ESPN's public endpoint is unmetered, so it carries the live cadence. The keyed
# feeds are metered and must be spent deliberately -- see app/ratelimit.py.
ratelimit.register("espn", per_month=None, min_interval_s=0.0)
ratelimit.register("rapidapi-cricbuzz",
                   per_month=config.RAPIDAPI_PER_MONTH,
                   per_day=config.RAPIDAPI_PER_DAY)
ratelimit.register("cricapi",
                   per_day=config.CRICAPI_PER_DAY,
                   per_month=config.CRICAPI_PER_MONTH)

ALL = (espn, cricbuzz, cricapi)


def enabled():
    """Providers that are configured and should be polled this run."""
    return [p for p in ALL if p.available()]


def names():
    return [p.NAME for p in enabled()]


def supports_detail(provider_name):
    provider = next((p for p in ALL if p.NAME == provider_name), None)
    return provider is not None and hasattr(provider, "fetch_detail")


def detail_provider(provider_name):
    return next((p for p in ALL if p.NAME == provider_name and hasattr(p, "fetch_detail")), None)
