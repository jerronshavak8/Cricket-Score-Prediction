# 🏏 CricPulse

A Crex-style live cricket app. Every match on one board, scores pushed the
instant they change, a full scorecard when you click one, and three prediction
models — toss, bat-or-bowl, and match winner.

**Real data only.** There is no mock, demo or simulated data anywhere in this
project. If the board is empty, no cricket is on.

Standard library only. No `pip install`, no build step, and no API key needed
to start.

```bash
python run.py          # then open http://localhost:8000
```

---

## Where the data comes from

| Source | Key needed | What it gives you |
|---|---|---|
| **ESPN public cricket API** | none | the default feed — internationals, leagues, first-class; scores, scorecards, squads, officials, toss |
| **Open-Meteo** | none | live conditions at the ground |
| RapidAPI Cricbuzz | optional | second opinion / cross-check |
| CricAPI | optional | second opinion / cross-check |

The keyless ESPN feed is the same JSON espncricinfo.com serves its own
scoreboards from. It carries **every match in every competition it knows
about** — internationals, franchise leagues and first-class alike.

Two details make the difference between "a few old matches" and a real live
board. Both were bugs here first:

> **1. Always pass `dates`.** Without it the scoreboard returns exactly ONE
> match per competition. A month stamp (`?dates=202607`) returns every match
> that month — 48 in one request where the default gave 1. Ranges
> (`20260701-20260731`) 404, and per-day queries cost 30 requests for the same
> span, so months are the right unit.

> **2. Never hardcode league ids.** ESPN mints a *new* id for every series —
> "India in Sri Lanka Test Series 2026" is its own id, separate from last
> year's tour. A fixed list misses most of world cricket. This app once
> reported "no cricket today" while two matches were in progress, purely
> because of that. So `app/providers/espn.py` **sweeps the id space**, caches
> what it finds to `data/espn_leagues.json`, and refreshes twice a day. That
> took the board from 3 matches to 155, and from zero internationals to Test
> series, ODI series and the Global Super League.

**It's undocumented.** ESPN can change it without notice. Every parser is
defensive, and a detail failure degrades to "no scorecard" rather than taking a
live score off the board. If a competition seems missing, check
`/api/health → espn_discovery`, or delete `data/espn_leagues.json` and restart
to force a fresh sweep.

Check what any feed actually returns, before changing any config:

```bash
python scripts/check_key.py                      # what each feed gives you now
python scripts/check_key.py --cricapi YOUR_KEY   # test a key before saving it
```

When the board is empty the app says *why* — quiet schedule vs. coverage gap
vs. broken feed are three different things and it distinguishes them.

---

## Click a match

Opening a match loads the full Crex-style detail: **innings-by-innings
scorecard** (every batter with dismissal, balls, 4s, 6s, strike rate; every
bowler with overs, maidens, runs, wickets, economy), **partnerships**,
**squads** with roles and batting/bowling styles, **officials**, venue and
capacity, and the match notes including the toss.

That detail is only fetched for matches you actually have open. A full
scorecard is ~250KB; pulling one for every match on the board every tick would
be slower and ruder than useless. Opening a match registers interest, the
engine deep-polls it while you watch, and interest lapses on its own when you
close the tab — no goodbye call needed.

Detail also runs on its own clock. Tying it to the fixture-list poll would mean
that on a quiet day, when the list drops to a 60s cadence, clicking a match
made you wait a minute for the scorecard.

---

## The speed claim, and how it's earned

Being faster than other score apps is three separate problems, and most of the
delay in a typical app is not in the network.

**1. Reads never touch the network.** A background engine owns every outbound
call and writes finished snapshots into an in-memory store. An API request
reads RAM. Predictions are computed *when the ball is observed*, not when you
ask, so the read path runs no model code at all.

**2. Feeds are raced, not queued.** Providers are polled concurrently and
merged by whichever has *seen more of the match*, measured in balls bowled
rather than clock time. Feeds disagree about the clock, but a feed reporting
14.3 overs has strictly more information than one reporting 14.1.

**3. The browser never polls.** One SSE connection; the server pushes on the
same tick the change was observed. This is the big one: polling every 15s means
a 7.5s average staleness no matter how fast the backend is.

Supporting details that matter more than they look: connections are pooled and
gzipped so a poll costs one round trip instead of a fresh TLS handshake;
identical payloads are dropped before waking anyone (typically ~60% of upstream
reads change nothing); and polling is tiered — competitions are swept slowly by
month for discovery, and only those with a match actually in progress are polled
at 1.5s, using cheap single-day queries.

Measure it rather than trusting it:

```bash
python run.py                  # one terminal
python scripts/benchmark.py    # another
```

Representative local run:

| | |
|---|---|
| API read (median) | **~7 ms** — served from RAM |
| Observation → browser | **~6 ms** |
| Same data by 15s polling | 7,500 ms — ~1,200× slower |
| Upstream reads deduped | **~60%** |

Two real bugs found while benchmarking, both worth knowing if you build
something similar:

- `localhost` resolves to `::1` before `127.0.0.1`. A server bound only to IPv4
  makes every request fail over — **~2 seconds per request** on Windows. Now
  binds dual-stack. Invisible if you test against `127.0.0.1`.
- On Windows, `SO_REUSEADDR` lets a *second* process bind a port another
  process is already listening on. Both accept connections and requests split
  between them at random, so you silently get another app's responses. Now
  fails loudly on a taken port instead.

---

## The three models

### Toss winner — the honest answer is 50/50

You get a toss prediction, but the headline number is pinned at 50/50 and
labelled as such. **A fair coin is memoryless.** No trend data changes the odds
of the next flip. A model claiming 63% for the home side would be inventing an
edge that does not exist, and would be wrong just as often as right while
looking authoritative.

What it tells you instead is true and checkable:

- **Who tosses and who calls.** By the Laws of Cricket the home captain tosses
  and the visiting captain calls. Home/away is resolved from venue country,
  city-in-team-name and neutral-venue detection, and it reports which rule it
  used.
- **Recent toss records**, clearly marked as trivia.
- **Whether the toss even matters at this ground** — how often the toss winner
  went on to win. That varies a lot by venue and is genuinely useful.

### Bat or bowl — this one is genuinely predictable

Captains aren't choosing at random. An additive log-odds model over venue toss
history, **dew** (the biggest driver in day/night games — a wet ball is hard to
grip), cloud and humidity (swing), rain risk (DLS favours the chaser), pitch
type, the ground's chase record, format and the captain's own habit.

Every response carries each factor's signed contribution, so the UI shows *why*
— and when it's wrong you can see which assumption broke.

### Match winner — two regimes

**Pre-match:** logistic over Elo (built chronologically, so a match is always
rated on what was known before it), home advantage, venue batting-order record
and expected dew.

**In-play:** a resource model, because once play starts match state overwhelms
reputation. It uses the published Duckworth-Lewis curve

```
Z(u, w) = Z0 · F(w) · (1 − exp(−b · u / F(w)))
```

the same function used to set revised targets in rain-affected matches.
Expected-remaining-runs versus runs-required, with variance narrowing as the
innings closes, behaves correctly at the boundaries: 1 when the target is
passed, 0 when the last wicket falls.

Tests get a separate draw-weighted heuristic, flagged low-confidence.

---

## ⚠️ Before trusting a prediction

**`data/historical_matches.csv` is synthetic** — 450 generated rows. The live
*scores* are real, but Elo ratings and venue records built from this file are
meaningless as cricket. One command fixes it:

```bash
python scripts/fetch_cricsheet.py     # real data from cricsheet.org
python scripts/check_venues.py        # find venue names needing aliases
```

Also: model weights are **informed priors, not coefficients fitted on labelled
data**. Fitting the bat/bowl model properly needs toss decisions with matched
historical weather, which isn't shipped. Every response says so and exposes its
factors. Sample sizes and confidence labels are carried through everywhere.

---

## Layout

```
run.py                  entry point
app/
  config.py             .env loading, all tunables
  store.py              in-memory hot store + pub/sub + focus tracking
  httpfast.py           pooled, gzipped HTTP
  engine.py             tiered polling; owns all network I/O
  fusion.py             merge feeds, freshest wins
  providers/            espn (default, keyless) · cricbuzz · cricapi · base
  models/               toss · decision · winner
  history.py            Elo, venue stats, head-to-head
  weather.py            Open-Meteo + derived cricket signals
  venues.py             fuzzy venue resolution (59 grounds)
  server.py             REST + SSE
web/                    index.html · app.js · style.css
data/                   historical_matches.csv · venues.json
scripts/                fetch_cricsheet.py · check_venues.py · benchmark.py
                        check_key.py — validate a key, see what it unlocks
```

## API

| Endpoint | |
|---|---|
| `GET /api/matches?level=&status=&q=` | list, ETag-aware, with coverage note |
| `GET /api/match/<id>` | full detail + scorecard (registers focus) |
| `GET /api/match/<id>/predictions` | just the models |
| `GET /api/stream?since=<v>` | **SSE live push** (`snapshot`/`update`/`detail`/`removed`) |
| `GET /api/health` | engine + per-provider latency |
| `GET /api/rankings?format=T20` | Elo table |
| `GET /api/venue?name=<venue>` | venue profile + weather |

## Adding a feed

Write a module in `app/providers/` exposing `NAME`, `available()` and
`fetch_matches()` returning the shape in `providers/base.py` — plus an optional
`fetch_detail(match)` for scorecards — then add it to `ALL` in
`providers/__init__.py`. Fusion, prediction, caching, focus and push all work
automatically.

## Credits

Live data [ESPN](https://www.espncricinfo.com) · historical data
[Cricsheet](https://cricsheet.org) · weather
[Open-Meteo](https://open-meteo.com) · UI inspired by
[Crex](https://crex.live).
