"""
The background engine. It owns every outbound network call in the process.

Loop, once per tick:
  1. Query every enabled provider CONCURRENTLY (thread pool). One slow feed
     cannot hold up a fast one -- results are collected as they land and any
     provider that times out is simply left out of this tick.
  2. Fuse the responses into one record per match (fusion.py).
  3. Attach predictions -- toss, bat/bowl, win probability -- so they are
     already computed by the time a client asks. An API request never runs a
     model; it reads a finished object out of RAM.
  4. Write to the store, which drops no-op updates and wakes SSE subscribers
     for real ones.
  5. Choose the next interval from what is actually happening: 1.5s while a
     match is live, a minute when the day's play is over. Polling a finished
     match every 1.5 seconds burns quota that a live match needs.

Weather runs on its own slow loop, because conditions do not change ball to
ball and a weather call must never sit in the path of a score update.
"""
import threading
import time
import traceback
from concurrent.futures import ThreadPoolExecutor, as_completed

from . import config, fusion, providers, ratelimit, weather
from .models import decision as decision_model
from .models import toss as toss_model
from .models import winner as winner_model
from .store import STORE

_LIVE_STATUSES = ("live", "innings break")


class Engine:
    def __init__(self):
        self._stop = threading.Event()
        self._threads = []
        self._pool = ThreadPoolExecutor(max_workers=config.MAX_FETCH_WORKERS,
                                        thread_name_prefix="fetch")
        self._tick_count = 0
        self._last_error = None
        self._last_discovery = 0.0

    # ------------------------------------------------------------- lifecycle
    def start(self):
        # ESPN mints a league id per series, so the set of competitions worth
        # polling has to be discovered rather than hardcoded. Kick that off in
        # the background -- it must not delay the first score.
        try:
            from .providers import espn
            if espn.available():
                espn.start_background_discovery()
        except Exception:                                  # noqa: BLE001
            pass
        self._threads = [
            threading.Thread(target=self._poll_loop, name="poll", daemon=True),
            threading.Thread(target=self._weather_loop, name="weather", daemon=True),
            threading.Thread(target=self._detail_loop, name="detail", daemon=True),
            threading.Thread(target=self._discovery_loop, name="discovery", daemon=True),
        ]
        for t in self._threads:
            t.start()
        return self

    def stop(self):
        self._stop.set()
        self._pool.shutdown(wait=False)

    # ------------------------------------------------------------- polling
    def _fetch_all(self, league_ids=None, budget_s=None):
        """
        Every provider at once. Returns {provider_name: matches}.

        `budget_s` matters: a live refresh touches a handful of competitions and
        must come back inside a couple of seconds, but a discovery sweep fans
        out over a hundred-plus competitions and legitimately takes far longer.
        Sharing one deadline between them meant every sweep timed out and the
        board stayed permanently empty.
        """
        results = {}
        futures = {}
        watching = bool(STORE.focused()) if league_ids else False
        for provider in providers.enabled():
            budget = ratelimit.get(provider.NAME)
            if budget is None:
                futures[self._pool.submit(self._fetch_one, provider, league_ids)] = provider
                continue

            # Metered requests are spent ONLY on a match someone is watching.
            #
            # This is what makes a modest paid plan competitive. Fast-polling
            # every live match in the world costs the same as fast-polling the
            # one on screen, but only one of them can be seen. Restricting the
            # metered feed to the focused match cuts request volume by roughly
            # the number of concurrent matches -- often 20-50x -- which is the
            # difference between needing an enterprise contract and a cheap tier.
            if budget.metered_and_idle(watching):
                continue
            if not budget.allow():
                continue
            futures[self._pool.submit(self._fetch_one, provider, league_ids)] = provider

        deadline = time.time() + (budget_s or (config.PROVIDER_TIMEOUT_S + 1.0))
        for future in as_completed(futures, timeout=max(0.1, deadline - time.time())):
            provider = futures[future]
            try:
                matches, latency_ms = future.result()
            except Exception as exc:                      # noqa: BLE001
                STORE.record_latency(provider.NAME, config.PROVIDER_TIMEOUT_S * 1000,
                                     error=str(exc))
                self._last_error = f"{provider.NAME}: {exc}"
                budget = ratelimit.get(provider.NAME)
                if budget is not None:
                    # 429 means back off hard; anything else gets a short rest.
                    budget.penalise(None if "429" in str(exc) else 30.0)
                continue
            budget = ratelimit.get(provider.NAME)
            if budget is not None:
                budget.record(getattr(provider, "REQUESTS_PER_FETCH", 1))
            STORE.record_latency(provider.NAME, latency_ms)
            results[provider.NAME] = matches
        return results

    @staticmethod
    def _fetch_one(provider, league_ids=None):
        started = time.perf_counter()
        # Only ESPN is league-partitioned. When the engine narrows to the hot
        # leagues it also wants today-only queries, which is the cheap path.
        if league_ids and provider.NAME == "espn":
            matches = provider.fetch_matches(league_ids=league_ids, live_only=True)
        elif league_ids and provider.NAME != "espn":
            # Fast path on a metered feed: ask only for live, which is one
            # request instead of three.
            try:
                matches = provider.fetch_matches(live_only=True)
            except TypeError:
                matches = provider.fetch_matches()
        else:
            matches = provider.fetch_matches()
        for match in matches:
            match["latency_ms"] = round((time.perf_counter() - started) * 1000, 1)
        return matches, (time.perf_counter() - started) * 1000

    def _poll_loop(self):
        while not self._stop.is_set():
            started = time.perf_counter()
            try:
                self._tick()
            except Exception:                              # noqa: BLE001
                self._last_error = traceback.format_exc(limit=3)
                print(f"[engine] tick failed:\n{self._last_error}")
            elapsed_ms = (time.perf_counter() - started) * 1000
            wait_ms = max(200.0, self._next_interval_ms() - elapsed_ms)
            self._stop.wait(wait_ms / 1000.0)

    def _hot_league_ids(self):
        """
        ESPN leagues worth polling fast: those with a live match, or one due to
        start shortly. Everything else is picked up by the slow discovery sweep.
        Sweeping all 21 leagues every 1.5s would be both rude and pointless --
        a County fixture three weeks out does not change between ticks.
        """
        hot = set()
        for match in STORE.snapshot():
            league_id = (match.get("extra") or {}).get("league_id")
            if league_id is None:
                continue
            if match.get("status") in _LIVE_STATUSES or _starts_within(match, minutes=90):
                hot.add(league_id)
        return hot

    def _tick(self):
        """
        The FAST path: refresh only competitions with a match in progress.

        This must never do a full sweep. A sweep spans a hundred-plus
        competitions and takes tens of seconds; running it on this loop stalled
        live scores for ~28s at a time, which defeats the entire point of the
        project. Discovery has its own thread (`_discovery_loop`) precisely so
        that a slow, wide, unimportant job can never delay a fast, narrow,
        important one.
        """
        self._tick_count += 1
        hot = self._hot_league_ids()
        if not hot:
            return                      # nothing in progress; discovery covers it

        raw = self._fetch_all(league_ids=hot)
        if not raw:
            return
        self._apply(fusion.merge(raw), authoritative=False)

    def _discovery_loop(self):
        """The SLOW path: sweep every known competition for fixture changes."""
        while not self._stop.is_set():
            started = time.perf_counter()
            try:
                self._discovery_tick()
            except Exception:                              # noqa: BLE001
                self._last_error = traceback.format_exc(limit=3)
                print(f"[engine] discovery failed:\n{self._last_error}")
            elapsed_ms = (time.perf_counter() - started) * 1000
            self._stop.wait(max(5.0, (config.DISCOVERY_MS - elapsed_ms) / 1000.0))

    def _discovery_tick(self):
        self._last_discovery = time.time()
        raw = self._fetch_all(league_ids=None, budget_s=config.DISCOVERY_BUDGET_S)
        if not raw:
            return
        self._apply(fusion.merge(raw), authoritative=True)

    @staticmethod
    def _promote_commentary_state(match_id, detail):
        """
        Let ball-by-ball overtake the scoreboard when it is further ahead.

        Commentary is written per delivery; the scoreboard is an aggregate that
        refreshes on its own schedule. So for a match somebody is watching, the
        newest ball is often ahead of the summary score. Where it is, we adopt
        it -- which is free latency: the same feed, read from the endpoint that
        publishes first.

        Guarded by ball count, so this can only ever move a match forward.
        """
        commentary = (detail or {}).get("commentary") or {}
        state = commentary.get("state")
        if not state or state.get("runs") is None:
            return

        match = STORE.get(match_id)
        if not match or match.get("status") not in _LIVE_STATUSES:
            return

        balls_from_commentary = int(round(float(state.get("overs") or 0) // 1 * 6 +
                                         round((float(state.get("overs") or 0) % 1) * 10)))
        # Compare against this innings' entry on the scoreboard-derived card.
        card = next((i for i in match.get("scorecard") or []
                     if i.get("innings") == state.get("innings")), None)
        if card:
            card_balls = int(card.get("overs", 0)) * 6 + \
                round((float(card.get("overs", 0)) % 1) * 10)
            if balls_from_commentary <= card_balls:
                return                          # scoreboard already level or ahead

        merged = dict(match)
        merged["state"] = dict(match.get("state") or {}, **state)
        overs = state.get("overs")
        merged["score_line"] = (f"{state.get('batting_team')} "
                                f"{state.get('runs')}/{state.get('wickets')}"
                                f"{f' ({overs} ov)' if overs is not None else ''}")
        merged["ball_count"] = max(int(match.get("ball_count") or 0), balls_from_commentary)
        merged["recent_balls"] = [b["outcome"] for b in commentary.get("balls", [])[:6]]
        merged["score_from"] = "play-by-play (ahead of scoreboard)"
        Engine._attach_predictions(merged)
        STORE.upsert(match_id, merged)

    def _apply(self, fused, authoritative):
        seen = set()
        for match in fused:
            self._attach_predictions(match)
            seen.add(match["id"])
            STORE.upsert(match["id"], match)

        # Only a full sweep may declare a match gone. A narrow refresh of two
        # hot competitions obviously will not mention the other hundred.
        if authoritative:
            for stale_id in set(STORE.ids()) - seen:
                STORE.remove(stale_id)

    # ------------------------------------------------------------- detail
    def _detail_loop(self):
        """
        Deep detail runs on its own clock, deliberately.

        Tying it to the list poll would mean that when nothing is live the list
        drops to a 60s cadence and a user clicking a match waits a minute for
        the scorecard. Detail is driven by what somebody is looking at, not by
        how busy the fixture list is, so it gets its own loop: responsive while
        a match is open, completely idle when none is.
        """
        while not self._stop.is_set():
            try:
                had_work = self._fetch_details()
            except Exception:                              # noqa: BLE001
                self._last_error = traceback.format_exc(limit=3)
                had_work = False
            # Poll hard while someone is watching; sleep properly when not.
            self._stop.wait(config.POLL_LIVE_MS / 1000.0 if had_work else 1.0)

    def _fetch_details(self):
        """Deep detail for matches a client currently has open."""
        focused = [mid for mid in STORE.focused() if STORE.get(mid) is not None]
        if not focused:
            return False

        jobs = {}
        for match_id in focused:
            match = STORE.get(match_id)
            provider = providers.detail_provider(match.get("primary_source"))
            if provider is None:
                continue
            jobs[self._pool.submit(provider.fetch_detail, match)] = match_id

        if not jobs:
            return False
        for future in as_completed(jobs, timeout=config.PROVIDER_TIMEOUT_S + 6):
            match_id = jobs[future]
            try:
                detail = future.result()
            except Exception as exc:                      # noqa: BLE001
                self._last_error = f"detail {match_id}: {exc}"
                continue
            if not detail:
                continue
            STORE.set_detail(match_id, detail)
            self._promote_commentary_state(match_id, detail)
            # The toss only shows up in the detail payload on some feeds, and
            # it changes both the decision model and the win model, so fold it
            # back into the match rather than leaving it buried in detail.
            toss = detail.get("toss")
            match = STORE.get(match_id)
            if toss and match and not match.get("toss"):
                match["toss"] = toss
                self._attach_predictions(match)
                STORE.upsert(match_id, match)
        return True

    def _next_interval_ms(self):
        """Cadence follows the hottest match we are tracking."""
        matches = STORE.snapshot()
        if not matches:
            return config.POLL_SOON_MS
        if any(m.get("status") in _LIVE_STATUSES for m in matches):
            return config.POLL_LIVE_MS
        if any(m.get("status") == "upcoming" and _starts_within(m, minutes=60) for m in matches):
            return config.POLL_SOON_MS
        if any(m.get("status") == "upcoming" for m in matches):
            return config.POLL_UPCOMING_MS
        return config.POLL_DONE_MS

    # ------------------------------------------------------------- predictions
    @staticmethod
    def _attach_predictions(match):
        """
        Precompute everything a client could ask for. Cheap enough to redo on
        every ball (dict lookups plus a few logistics), and it keeps the read
        path free of model code entirely.
        """
        venue_name = match.get("venue")
        conditions = weather.fetch(venue_name) if venue_name else None

        try:
            match["weather"] = conditions
            match["toss_prediction"] = toss_model.predict(
                match["team1"], match["team2"], venue_name,
                competition=match.get("competition"),
                match_format=match.get("format"),
                actual_toss=match.get("toss"),
                start_time=match.get("start_time"),
            )
            toss_winner = (match.get("toss") or {}).get("winner")
            common = dict(match_format=match.get("format"),
                          start_time=match.get("start_time"), weather=conditions)
            match["decision_prediction"] = decision_model.predict(
                match["team1"], match["team2"], venue_name,
                toss_winner=toss_winner, **common)

            # Run the decision model for BOTH hypothetical toss winners, then
            # marginalise the coin out. Who wins the toss is unknowable; who
            # bats first is not, and this is where that distinction pays off.
            if_t1 = decision_model.predict(match["team1"], match["team2"], venue_name,
                                           toss_winner=match["team1"], **common)
            if_t2 = decision_model.predict(match["team1"], match["team2"], venue_name,
                                           toss_winner=match["team2"], **common)
            match["toss_prediction"]["batting_first"] = toss_model.batting_first_outlook(
                match["team1"], match["team2"],
                if_t1["probability"]["bowl_first"] / 100.0,
                if_t2["probability"]["bowl_first"] / 100.0,
            )
            if match.get("toss") and (match["toss"].get("decision") or "").lower() in ("bat", "bowl"):
                actual = match["toss"]["decision"].lower()
                pred = match["decision_prediction"]
                pred["actual_choice"] = actual
                pred["was_correct"] = (pred["predicted_choice"] == actual)
            match["win_prediction"] = winner_model.predict(match, conditions)
        except Exception as exc:                            # noqa: BLE001
            # A model failure must never take a live score off the board.
            match["prediction_error"] = f"{type(exc).__name__}: {exc}"

    # ------------------------------------------------------------- weather
    def _weather_loop(self):
        while not self._stop.is_set():
            try:
                venue_names = {m.get("venue") for m in STORE.snapshot() if m.get("venue")}
                if venue_names:
                    weather.prefetch(venue_names)
            except Exception:                               # noqa: BLE001
                pass
            self._stop.wait(max(60, config.WEATHER_TTL_S // 2))

    # ------------------------------------------------------------- introspection
    def status(self):
        return {
            "ticks": self._tick_count,
            "providers": providers.names(),
            "poll_interval_ms": self._next_interval_ms(),
            "hot_leagues": sorted(self._hot_league_ids()),
            "focused_matches": len(STORE.focused()),
            "seconds_since_discovery": round(time.time() - self._last_discovery, 1),
            "last_error": self._last_error,
        }


def _starts_within(match, minutes):
    start = match.get("start_time")
    if not start:
        return False
    try:
        parsed = time.strptime(str(start)[:19], "%Y-%m-%dT%H:%M:%S")
    except ValueError:
        return False
    return 0 <= (time.mktime(parsed) - time.mktime(time.gmtime())) <= minutes * 60


ENGINE = Engine()
