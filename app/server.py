"""
HTTP API + Server-Sent Events, on the standard library only.

The SSE endpoint is the third and largest part of the speed story. Conventional
score apps have the browser poll every few seconds, which means the average
score you look at is half a poll interval stale before it even renders. Here
the browser opens one long-lived connection and the server pushes the instant
the engine observes a change -- so the delay between "the feed reported a ball"
and "your screen shows it" is a socket write, not a timer.

Endpoints
    GET  /api/matches?level=&status=&q=     list (ETag-aware)
    GET  /api/match/<id>                    one match, full detail
    GET  /api/match/<id>/predictions        just the prediction block
    GET  /api/stream?since=<version>        SSE live push
    GET  /api/health                        engine + per-provider latency
    GET  /api/rankings?format=T20           Elo table from the loaded dataset
    GET  /api/venue?name=<venue>            venue profile + live weather
    GET  /                                  the web UI
"""
import json
import mimetypes
import os
import socket
import sys
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import config, history, venues, weather
from .engine import ENGINE
from .store import STORE

_SUMMARY_FIELDS = (
    "id", "status", "status_text", "team1", "team2", "team1_short", "team2_short",
    "competition", "format", "level", "venue", "start_time", "toss", "score_line",
    "scorecard", "state", "recent_balls", "result_winner", "result_text",
    "sources", "source_count", "sources_agree", "primary_source",
    "disagreement_note", "_version", "_updated_at",
)


def _summary(match):
    out = {k: match.get(k) for k in _SUMMARY_FIELDS if k in match}
    win = match.get("win_prediction") or {}
    out["win_probability"] = win.get("probability")
    out["win_favourite"] = win.get("favourite")
    out["win_phase"] = win.get("phase")
    out["draw_probability"] = win.get("draw_probability")
    toss_pred = match.get("toss_prediction") or {}
    out["toss_resolved"] = toss_pred.get("resolved", False)
    decision = match.get("decision_prediction") or {}
    out["predicted_decision"] = decision.get("predicted_choice")
    out["decision_confidence"] = decision.get("confidence")
    conditions = match.get("weather") or {}
    out["weather_brief"] = {
        "condition": conditions.get("condition"),
        "temp_c": conditions.get("temp_c"),
        "rain_pct": conditions.get("precip_probability_pct"),
    } if conditions.get("available") else None
    out["age_ms"] = round((time.time() - match.get("_updated_at", time.time())) * 1000)
    return out


def _espn_discovery():
    try:
        from .providers import espn
        return espn.discovery_status()
    except Exception:                                      # noqa: BLE001
        return None


def _coverage_note():
    """
    Explain an empty board honestly.

    Cricket has quiet weeks, and "no matches" is usually the correct answer
    rather than a bug -- but it is indistinguishable from a broken feed unless
    the API says which it is. It also flags the real coverage limit of the
    keyless default so a missing India-England ODI is not mistaken for a fault.
    """
    tracked = len(STORE.ids())
    keyed = config.HAS_KEYED_PROVIDER
    note = {
        "tracked": tracked,
        "keyless_default": config.ESPN_ENABLED,
        "keyed_provider_configured": keyed,
        "providers": config.summary()["providers"],
    }
    if not keyed:
        from .providers import espn
        note["active_competitions"] = espn.active_leagues()
        note["limitation"] = (
            "You are on the keyless ESPN feed. It carries every match in each "
            "competition it knows about -- including bilateral international "
            "series, which are discovered automatically rather than hardcoded. "
            "A keyed provider is still worth adding as a second opinion, since "
            "it lets the app cross-check feeds and flag a stalled one.")
        note["optional_upgrade"] = {
            "why": "second feed = cross-checking and faster failover, not more matches",
            "step_1": "Free key at https://cricketdata.org/ (no card)",
            "step_2": "Put CRICAPI_KEY=<your key> in .env",
            "step_3": "Verify with: python scripts/check_key.py",
        }
    if tracked == 0:
        note["why_empty"] = (
            "No covered competition has a match in progress or scheduled in the "
            "next few weeks. The feed is responding correctly -- this is an "
            "empty schedule, not a failure. If a competition is missing, the "
            "discovery sweep may not have found its id yet: check "
            "/api/health -> espn_discovery, or delete data/espn_leagues.json "
            "and restart to force a fresh sweep.")
    return note


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "cricket-predictor/2.0"

    def log_message(self, fmt, *args):
        if "/api/stream" in (self.path or ""):
            return                                     # SSE would spam the console
        print(f"  {self.address_string()} {fmt % args}")

    # ------------------------------------------------------------- helpers
    def _cors(self):
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "If-None-Match")

    def _json(self, payload, status=200, etag=None, max_age=0):
        body = json.dumps(payload, default=str).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", f"max-age={max_age}" if max_age else "no-store")
        if etag:
            self.send_header("ETag", etag)
        self._cors()
        self.end_headers()
        self.wfile.write(body)

    def _not_found(self, message="Not found"):
        self._json({"error": message}, status=404)

    def _static(self, rel_path):
        safe = os.path.normpath(rel_path).lstrip("\\/")
        full = os.path.join(config.WEB_DIR, safe)
        if not full.startswith(os.path.abspath(config.WEB_DIR)) or not os.path.isfile(full):
            return self._not_found()
        ctype = mimetypes.guess_type(full)[0] or "application/octet-stream"
        with open(full, "rb") as f:
            body = f.read()
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(body)

    # ------------------------------------------------------------- routing
    def do_OPTIONS(self):
        self.send_response(204)
        self._cors()
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self):
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path.rstrip("/") or "/"
        params = {k: v[0] for k, v in urllib.parse.parse_qs(parsed.query).items()}

        try:
            if path == "/" or path == "/index.html":
                return self._static("index.html")
            if not path.startswith("/api"):
                return self._static(path.lstrip("/"))

            if path == "/api/matches":
                return self._matches(params)
            if path == "/api/stream":
                return self._stream(params)
            if path == "/api/health":
                return self._health()
            if path == "/api/rankings":
                return self._rankings(params)
            if path == "/api/venue":
                return self._venue(params)
            if path.startswith("/api/match/"):
                rest = path[len("/api/match/"):]
                if rest.endswith("/predictions"):
                    return self._predictions(urllib.parse.unquote(rest[:-len("/predictions")]))
                return self._match(urllib.parse.unquote(rest))
            return self._not_found(f"No route for {path}")
        except BrokenPipeError:
            pass                                        # client navigated away
        except Exception as exc:                        # noqa: BLE001
            try:
                self._json({"error": f"{type(exc).__name__}: {exc}"}, status=500)
            except OSError:
                pass

    # ------------------------------------------------------------- endpoints
    def _matches(self, params):
        version = STORE.version()
        etag = f'W/"v{version}"'
        if self.headers.get("If-None-Match") == etag:
            self.send_response(304)
            self.send_header("ETag", etag)
            self.send_header("Content-Length", "0")
            self._cors()
            self.end_headers()
            return

        matches = STORE.snapshot()          # read-only: never mutated below
        level = (params.get("level") or "all").lower()
        status_filter = (params.get("status") or "all").lower()
        search = (params.get("q") or "").lower().strip()

        if level != "all":
            matches = [m for m in matches if (m.get("level") or "") == level]
        if status_filter != "all":
            if status_filter == "live":
                matches = [m for m in matches if m.get("status") in ("live", "innings break")]
            else:
                matches = [m for m in matches if m.get("status") == status_filter]
        if search:
            matches = [m for m in matches if search in
                       f"{m.get('team1','')} {m.get('team2','')} {m.get('competition','')} {m.get('venue','')}".lower()]

        matches.sort(key=lambda m: (
            {"live": 0, "innings break": 0, "upcoming": 1}.get(m.get("status"), 2),
            m.get("start_time") or "",
        ))
        self._json({
            "version": version,
            "count": len(matches),
            "total_tracked": len(STORE.ids()),
            "server_time": time.time(),
            "engine": ENGINE.status(),
            "coverage": _coverage_note(),
            "matches": [_summary(m) for m in matches],
        }, etag=etag)

    def _match(self, match_id):
        match = STORE.get(match_id)
        if not match:
            return self._not_found(f"No match with id '{match_id}'")
        # Opening a match registers interest, which is what makes the engine
        # start deep-polling its scorecard. Interest lapses on its own, so a
        # closed tab stops costing anything without needing a goodbye call.
        STORE.focus(match_id, config.FOCUS_TTL_S)
        match["history"] = {
            "head_to_head": history.head_to_head(match["team1"], match["team2"]),
            "form": {
                match["team1"]: history.recent_form(match["team1"], 10),
                match["team2"]: history.recent_form(match["team2"], 10),
            },
            "venue_profile": history.venue_profile(match.get("venue"), match.get("format")),
            "dataset": history.dataset_info(),
        }
        match["age_ms"] = round((time.time() - match.get("_updated_at", time.time())) * 1000)
        self._json(match)

    def _predictions(self, match_id):
        match = STORE.get(match_id)
        if not match:
            return self._not_found(f"No match with id '{match_id}'")
        STORE.focus(match_id, config.FOCUS_TTL_S)
        self._json({
            "id": match_id,
            "match": f"{match['team1']} vs {match['team2']}",
            "status": match.get("status"),
            "venue": match.get("venue"),
            "toss": match.get("toss_prediction"),
            "decision": match.get("decision_prediction"),
            "winner": match.get("win_prediction"),
            "weather": match.get("weather"),
            "error": match.get("prediction_error"),
            "age_ms": round((time.time() - match.get("_updated_at", time.time())) * 1000),
        })

    def _health(self):
        self._json({
            "ok": True,
            "config": config.summary(),
            "engine": ENGINE.status(),
            "store": STORE.stats(),
            "dataset": history.dataset_info(),
            "venues_known": len(venues.all_venues()),
            "espn_discovery": _espn_discovery(),
            "provider_budgets": __import__("app.ratelimit", fromlist=["x"]).status_all(),
        })

    def _rankings(self, params):
        fmt = params.get("format", "T20")
        self._json({
            "format": fmt,
            "note": "Elo built chronologically from the loaded historical dataset. "
                    "Replace data/historical_matches.csv with real Cricsheet data "
                    "(scripts/fetch_cricsheet.py) for meaningful ratings.",
            "dataset": history.dataset_info(),
            "rankings": history.top_ratings(fmt, limit=int(params.get("limit", 12))),
        })

    def _venue(self, params):
        name = params.get("name")
        if not name:
            return self._not_found("Pass ?name=<venue>")
        self._json({
            "profile": history.venue_profile(name, params.get("format")),
            "weather": weather.fetch(name),
        })

    # ------------------------------------------------------------- SSE
    def _stream(self, params):
        try:
            since = int(params.get("since", 0))
        except ValueError:
            since = 0

        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache, no-transform")
        self.send_header("Connection", "keep-alive")
        self.send_header("X-Accel-Buffering", "no")
        self._cors()
        self.end_headers()

        def send(event, data, event_id=None):
            chunk = ""
            if event_id is not None:
                chunk += f"id: {event_id}\n"
            chunk += f"event: {event}\ndata: {json.dumps(data, default=str)}\n\n"
            self.wfile.write(chunk.encode("utf-8"))
            self.wfile.flush()

        try:
            # Send the full current picture first so a fresh client renders
            # immediately instead of waiting for the next ball.
            snapshot = STORE.snapshot()
            send("snapshot", {
                "version": STORE.version(),
                "server_time": time.time(),
                "matches": [_summary(m) for m in snapshot],
            }, event_id=STORE.version())
            last_version = STORE.version()

            # Replay anything missed during a reconnect.
            if since and since < last_version:
                for event in STORE.events_since(since):
                    if event["kind"] == "removed":
                        send("removed", event, event_id=event["version"])

            last_keepalive = time.time()
            while True:
                new_version = STORE.wait_for_change(last_version, timeout=1.0)
                if new_version is None:
                    if time.time() - last_keepalive >= config.SSE_KEEPALIVE_S:
                        self.wfile.write(b": keepalive\n\n")
                        self.wfile.flush()
                        last_keepalive = time.time()
                    continue

                for event in STORE.events_since(last_version):
                    if event["kind"] == "removed":
                        send("removed", {"match_id": event["match_id"]},
                             event_id=event["version"])
                    elif event["kind"] == "detail":
                        send("detail", {
                            "version": event["version"],
                            "match_id": event["match_id"],
                            "detail": event["detail"],
                        }, event_id=event["version"])
                    else:
                        send("update", {
                            "version": event["version"],
                            "server_time": time.time(),
                            "match": _summary(event["match"]),
                        }, event_id=event["version"])
                last_version = new_version
                last_keepalive = time.time()
        except (BrokenPipeError, ConnectionResetError, OSError):
            return                                      # client disconnected


class Server(ThreadingHTTPServer):
    daemon_threads = True

    # On Windows, SO_REUSEADDR does NOT mean "reuse a port stuck in TIME_WAIT"
    # as it does on Unix -- it lets a second process bind a port another process
    # is already listening on. Both then accept connections and requests are
    # split between them at random, so you get another app's responses without
    # any error to explain it. Failing loudly on a taken port is far better.
    allow_reuse_address = os.name != "nt"

    def handle_error(self, request, client_address):
        """
        A browser closing a tab drops an SSE connection mid-write. That is normal
        and expected, not an error worth a stack trace -- and with several SSE
        clients it buries real errors in noise.
        """
        exc = sys.exc_info()[1]
        if isinstance(exc, (ConnectionResetError, ConnectionAbortedError,
                            BrokenPipeError, TimeoutError)):
            return
        super().handle_error(request, client_address)


class Server6(Server):
    address_family = socket.AF_INET6


def build_server():
    """
    Bind dual-stack when we can.

    On a modern OS, "localhost" resolves to ::1 before 127.0.0.1. A server bound
    only to IPv4 makes every client try IPv6 first, fail, and retry -- which on
    Windows costs roughly two seconds *per request*. That is catastrophic for an
    app whose entire premise is low latency, and it is invisible in testing if
    you happen to use 127.0.0.1 instead of localhost.

    Binding "::" with IPV6_V6ONLY off accepts both families on one socket, so
    localhost is fast no matter which address it resolves to. If the platform
    has no dual-stack support we fall back to plain IPv4.
    """
    wildcard = config.HOST in ("0.0.0.0", "", "*", "::")
    if wildcard and getattr(socket, "has_dualstack_ipv6", lambda: False)():
        try:
            httpd = Server6(("::", config.PORT), Handler, bind_and_activate=False)
            httpd.socket.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
            httpd.server_bind()
            httpd.server_activate()
            return httpd, "dual-stack (IPv4 + IPv6)"
        except OSError as exc:
            print(f"  note: dual-stack bind failed ({exc}); falling back to IPv4")
    return Server((config.HOST, config.PORT), Handler), "IPv4"


def serve():
    try:
        httpd, stack = build_server()
    except OSError as exc:
        print(f"\nCould not bind port {config.PORT}: {exc}")
        print("Another process is already listening there. Pick a free port:")
        print(f"    PORT=8099 python run.py")
        print("or set PORT in your .env file.\n")
        raise SystemExit(1)

    ENGINE.start()
    info = config.summary()
    print("=" * 62)
    print(f"  Cricket Predictor  ->  http://localhost:{config.PORT}")
    print(f"  providers : {', '.join(info['providers']) or 'none'}")
    print(f"  live poll : {info['poll_live_ms']}ms   weather: {info['weather']}")
    print(f"  network   : {stack}")
    print(f"  dataset   : {history.dataset_info()['matches']} historical matches")
    if not info["keyed_provider_configured"]:
        print("  note      : running on the keyless ESPN feed (real live data).")
        print("              covers franchise leagues, first-class comps and ICC")
        print("              events. for bilateral internationals add RAPIDAPI_KEY")
        print("              to .env -- see .env.example.")
    print("=" * 62)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nshutting down...")
    finally:
        ENGINE.stop()
        httpd.server_close()
