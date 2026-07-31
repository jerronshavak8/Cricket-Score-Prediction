"""
A small, fast HTTP GET client built on http.client.

Why not just urllib.request? urllib opens a brand-new TCP + TLS connection for
every single call. At a 1.5s poll cadence across several matches and providers
that is thousands of redundant TLS handshakes an hour, and each one adds
roughly 100-300ms of pure latency before a single byte of score data moves.

This keeps one keep-alive connection per (host, thread) and reuses it, so a
poll costs one round trip instead of four. It also asks for gzip, which cuts
scoreboard JSON by ~70% on the wire.

Standard library only -- nothing to install.
"""
import gzip
import http.client
import json
import ssl
import threading
import time
import urllib.parse
import zlib

_local = threading.local()
_SSL_CTX = ssl.create_default_context()

DEFAULT_HEADERS = {
    "Accept": "application/json",
    "Accept-Encoding": "gzip, deflate",
    "User-Agent": "cricket-predictor/2.0 (+https://cricsheet.org)",
    "Connection": "keep-alive",
}


class HttpError(Exception):
    def __init__(self, status, message):
        super().__init__(f"HTTP {status}: {message}")
        self.status = status


def _pool():
    if not hasattr(_local, "conns"):
        _local.conns = {}
    return _local.conns


def _connection(scheme, host, timeout):
    key = (scheme, host)
    conn = _pool().get(key)
    if conn is None:
        if scheme == "https":
            conn = http.client.HTTPSConnection(host, timeout=timeout, context=_SSL_CTX)
        else:
            conn = http.client.HTTPConnection(host, timeout=timeout)
        _pool()[key] = conn
    return conn


def _drop(scheme, host):
    conn = _pool().pop((scheme, host), None)
    if conn is not None:
        try:
            conn.close()
        except OSError:
            pass


def _decode(resp, raw):
    encoding = (resp.getheader("Content-Encoding") or "").lower()
    if encoding == "gzip":
        return gzip.decompress(raw)
    if encoding == "deflate":
        try:
            return zlib.decompress(raw)
        except zlib.error:
            return zlib.decompress(raw, -zlib.MAX_WBITS)
    return raw


def get_json(url, headers=None, timeout=5.0, params=None, retries=1):
    """
    GET a URL and parse JSON. Returns (payload, latency_ms).

    On a connection-level failure the pooled socket is dropped and retried once,
    because a keep-alive connection the far end silently closed is by far the
    most common failure here and it always succeeds on a fresh socket.
    """
    if params:
        sep = "&" if "?" in url else "?"
        url = f"{url}{sep}{urllib.parse.urlencode(params)}"

    parsed = urllib.parse.urlsplit(url)
    scheme, host = parsed.scheme, parsed.netloc
    path = parsed.path + (f"?{parsed.query}" if parsed.query else "")
    merged = dict(DEFAULT_HEADERS)
    if headers:
        merged.update(headers)

    last_error = None
    for attempt in range(retries + 1):
        started = time.perf_counter()
        try:
            conn = _connection(scheme, host, timeout)
            conn.request("GET", path, headers=merged)
            resp = conn.getresponse()
            raw = resp.read()
            latency_ms = (time.perf_counter() - started) * 1000
            if resp.status >= 400:
                _drop(scheme, host)
                raise HttpError(resp.status, raw[:200].decode("utf-8", "replace"))
            body = _decode(resp, raw)
            if not body:
                return None, latency_ms
            return json.loads(body.decode("utf-8", "replace")), latency_ms
        except HttpError:
            raise
        except (http.client.HTTPException, OSError, ValueError) as exc:
            last_error = exc
            _drop(scheme, host)
            if attempt >= retries:
                break
    raise HttpError(0, f"{type(last_error).__name__}: {last_error}")


def close_all():
    for (scheme, host) in list(_pool()):
        _drop(scheme, host)
