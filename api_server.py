"""bay-api: a read-only local HTTP API over GSPro data captured by bay-capture.

    python api_server.py

Routes (all GET, JSON; see docs/API.md):

    /v1/health
    /v1/state                       what is happening now
    /v1/rounds                      ?limit=&after=
    /v1/rounds/{id}
    /v1/rounds/{id}/holes/{hole}
    /v1/rounds/{id}/scorecard
    /v1/rounds/{id}/handicaps
    /v1/rounds/{id}/stats
    /v1/rounds/{id}/pace
    /v1/events                      server-sent events; ?since=N or Last-Event-ID resumes
    /v1/events/recent               the same events as a JSON page: ?since=N&limit=
    /v1/rounds/{id}/turn
    /v1/rounds/{id}/shots           ?player=&hole=&order=asc|desc&limit=&after=
    /v1/shots/{id}

/v1/state and the per-round answers are kept until the database changes (PRAGMA data_version), so
pollers between two writes cost a lookup. Each carries an ETag; a caller that sends it back in
If-None-Match gets 304 until something changed. /v1/state's tag leaves out what moves with the clock
alone (server_time, the screen readings' age_s).

For trusted networks only. [access] in config says who reaches it (this PC, or the local
network), which web pages may read it, and whether a bearer token is needed. Callers from a
public address are refused. The database is opened read-only. Errors are
{"error": {"code": ..., "message": ...}} and never carry internals.
"""
import hmac
import ipaddress
import json
import os
import re
import sqlite3
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import api_config as cfg
import v1
import webguard

BIND = {"lan": "0.0.0.0", "pc": "127.0.0.1"}     # [access] network -> the address listened on
SHARED_SPACE = ipaddress.ip_network("100.64.0.0/10")     # carrier NAT, and Tailscale
ID = r"([0-9a-fA-F-]{36})"


def db_uri(path):
    return "file:%s?mode=ro" % str(path).replace("\\", "/")


def connect(path):
    conn = sqlite3.connect(db_uri(path), uri=True, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn


# Answers that depend on the database alone, kept until it changes: everything about one round, and
# /v1/state (whose clock-dependent parts are rendered per request). Lists of rounds and /v1/health are not
# kept: the first reads history, which nothing polls, the second is cheap and carries the time.
CACHED = re.compile(r"/v1/state|/v1/rounds/%s(/(holes/[0-9]{1,2}|scorecard|handicaps|stats|pace|turn"
                    r"|shots))?|/v1/shots/%s" % (ID, ID))
CACHE_ENTRIES = 256         # the newest answers kept; a round has about a dozen
CACHE_MAX_AGE_S = 30.0      # rebuilt at least this often, whatever the database says
GONE = (BrokenPipeError, ConnectionResetError, ConnectionAbortedError)    # the caller hung up


class Answers:
    """The cache: answers built since the database last changed. PRAGMA data_version, asked on a connection
    of its own that never reads anything else (so it never holds a read open and never holds back a
    checkpoint), changes whenever another connection commits. Each key is built by one thread at a time;
    the others wait for its answer."""

    def __init__(self, db_path):
        self.db_path = db_path
        self.lock = threading.Lock()
        self.watch = None
        self.entries = {}       # key -> (data_version, built monotonic, value)
        self.building = {}      # key -> lock

    def version(self):
        """The database's change counter, or None when it cannot be read (then nothing is kept)."""
        with self.lock:
            try:
                if self.watch is None:
                    if not os.path.exists(self.db_path):
                        return None
                    self.watch = connect(self.db_path)
                return self.watch.execute("PRAGMA data_version").fetchall()[0][0]
            except sqlite3.Error:
                if self.watch is not None:
                    self.watch.close()
                self.watch = None
                return None

    def get(self, key, build):
        """The value kept for `key` while the database is unchanged, else build() (and keep it)."""
        version = self.version()
        if version is None:
            return build()
        with self.lock:
            gate = self.building.setdefault(key, threading.Lock())
        with gate:
            with self.lock:
                hit = self.entries.get(key)
            if hit and hit[0] == version and time.monotonic() - hit[1] < CACHE_MAX_AGE_S:
                return hit[2]
            value = build()
            with self.lock:
                self.entries.pop(key, None)
                self.entries[key] = (version, time.monotonic(), value)
                while len(self.entries) > CACHE_ENTRIES:
                    old = next(iter(self.entries))
                    del self.entries[old]
                    self.building.pop(old, None)
            return value

    def close(self):
        with self.lock:
            if self.watch is not None:
                self.watch.close()
            self.watch = None
            self.entries.clear()


def build(db_path, path, params, verified):
    """route() on a connection of its own, closed after."""
    try:
        conn = connect(db_path)
    except sqlite3.OperationalError:
        raise v1.ApiError(503, "database_unavailable", "The database cannot be opened.")
    try:
        if path == "/v1/state":
            return v1.state_parts(conn.cursor())
        return route(conn, path, params, verified)
    finally:
        conn.close()


def route(conn, path, params, verified):
    """The JSON body for a GET of `path`, or an ApiError."""
    cur = conn.cursor()
    if path == "/v1/health":
        return v1.health(cur, verified)
    if path == "/v1/state":
        return v1.get_state(cur)
    if path == "/v1/rounds":
        return v1.list_rounds(cur, params)
    if m := re.fullmatch(r"/v1/rounds/%s" % ID, path):
        return v1.get_round(cur, m.group(1).lower())
    if m := re.fullmatch(r"/v1/rounds/%s/holes/([0-9]{1,2})" % ID, path):
        return v1.get_hole(cur, m.group(1).lower(), int(m.group(2)))
    if m := re.fullmatch(r"/v1/rounds/%s/scorecard" % ID, path):
        return v1.get_scorecard(cur, m.group(1).lower())
    if m := re.fullmatch(r"/v1/rounds/%s/handicaps" % ID, path):
        return v1.get_handicaps(cur, m.group(1).lower())
    if path == "/v1/events/recent":
        return v1.list_events(cur, params)
    if m := re.fullmatch(r"/v1/rounds/%s/pace" % ID, path):
        return v1.get_pace(cur, m.group(1).lower())
    if m := re.fullmatch(r"/v1/rounds/%s/turn" % ID, path):
        return v1.get_turn(cur, m.group(1).lower())
    if m := re.fullmatch(r"/v1/rounds/%s/stats" % ID, path):
        return v1.get_stats(cur, m.group(1).lower())
    if m := re.fullmatch(r"/v1/rounds/%s/shots" % ID, path):
        return v1.list_round_shots(cur, m.group(1).lower(), params)
    if m := re.fullmatch(r"/v1/shots/%s" % ID, path):
        return v1.get_shot(cur, m.group(1).lower())
    raise v1.ApiError(404, "not_found", "No such route.")


DEFAULT_EVENTS = {"poll_seconds": 0.5, "keepalive_seconds": 15.0, "max_streams": 64}


class EventHub:
    """One reader of the event log for every open stream. A thread looks for a newer event every poll_seconds
    (one cheap MAX(seq) on its own connection) and wakes the streams; a stream reads the log only when there is
    something after its own point. So a listener costs a waiting thread, not a query every half second, and
    many screens can listen at once. Started by the first stream; a daemon thread, it ends with the process."""

    def __init__(self, db_path, poll_seconds):
        self.db_path, self.poll = db_path, float(poll_seconds)
        self.latest = None          # the newest seq seen; None until the first look
        self.changed = threading.Condition()
        self.started = False
        self.start_lock = threading.Lock()

    def _look(self, conn):
        try:
            n = v1.latest_event_seq(conn.cursor())
        except sqlite3.Error:
            return                  # the table is not there yet, or the database is busy: look again soon
        if n != self.latest:
            with self.changed:
                self.latest = n
                self.changed.notify_all()

    def _run(self):
        conn = None
        while True:
            try:
                if conn is None:
                    conn = connect(self.db_path)
                self._look(conn)
            except sqlite3.Error:
                conn = None
            time.sleep(self.poll)

    def start(self):
        with self.start_lock:
            if not self.started:
                self.started = True
                threading.Thread(target=self._run, name="event-hub", daemon=True).start()

    def wait_after(self, seq, timeout):
        """Until an event after `seq` is known, or `timeout` seconds. True when there may be one to read."""
        self.start()
        with self.changed:
            if self.latest is not None and self.latest > seq:
                return True
            self.changed.wait(timeout)
            return self.latest is None or self.latest > seq


class ApiServer(ThreadingHTTPServer):
    """Knows when to stop its open event streams: shutdown() ends them, or they would hold it up."""

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.stopping = threading.Event()

    def shutdown(self):
        self.stopping.set()
        super().shutdown()

    def server_close(self):
        super().server_close()
        answers = getattr(self, "answers", None)
        if answers is not None:
            answers.close()

    def handle_error(self, request, client_address):
        """A caller that hung up mid-answer is one quiet line, not a traceback."""
        if isinstance(sys.exc_info()[1], GONE):
            sys.stderr.write("[api] %s went away\n" % client_address[0])
            return
        super().handle_error(request, client_address)


def trusted_address(address):
    """Whether a caller's address is on this PC or a private network."""
    try:
        ip = ipaddress.ip_address(address.split("%")[0])
    except ValueError:
        return False
    return ip.is_private or ip.is_loopback or ip.is_link_local or (ip.version == 4 and ip in SHARED_SPACE)


def make_handler(db_path, token, origins, verified, events=None, app_ports=(), answers=None):
    ev = dict(DEFAULT_EVENTS, **(events or {}))
    streams = threading.BoundedSemaphore(int(ev["max_streams"]))
    hub = EventHub(db_path, ev["poll_seconds"])
    answers = answers or Answers(db_path)

    class Handler(webguard.Guard, BaseHTTPRequestHandler):
        server_version = "bay-api"
        def guard_refusal(self):
            if not trusted_address(self.client_address[0]):
                return "%s is not on this PC or a private network" % self.client_address[0]
            if token:
                return None         # the token is the guard, and the API may be reached by any name
            asking = self.headers.get_all("Origin")
            if asking and len(asking) == 1 and asking[0] in origins:
                asking = None       # a page named in [access] origins: only the Host check is left
            ports = (self.server.server_address[1],) + tuple(app_ports)
            return webguard.refusal(self.headers.get_all("Host"), asking, ports)

        def log_message(self, fmt, *args):
            sys.stderr.write("[api] %s\n" % (fmt % args))

        def _cors(self):
            origin = self.headers.get("Origin")
            if origin and (origin in origins or self._suite_page(origin)):
                self.send_header("Access-Control-Allow-Origin", origin)
                self.send_header("Access-Control-Expose-Headers", "ETag")     # so a page can send it back
            self.send_header("Vary", "Origin")

        def _suite_page(self, origin):
            return bool(app_ports) and webguard.refusal(
                self.headers.get_all("Host"), [origin], tuple(app_ports)) is None

        def _send(self, status, body, etag=None):
            data = json.dumps(body, separators=(",", ":")).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            if etag:
                self.send_header("ETag", etag)
            self._cors()
            self.end_headers()
            self.wfile.write(data)

        def _not_modified(self, etag):
            self.send_response(304)
            self.send_header("ETag", etag)
            self.send_header("Cache-Control", "no-store")
            self._cors()
            self.end_headers()

        def _answer(self, path, params):
            """(body, etag) for a GET of `path`: kept answers while the database is unchanged."""
            if not CACHED.fullmatch(path):
                return build(db_path, path, params, verified), None
            key = path + "?" + "&".join("%s=%s" % (k, v) for k, vs in sorted(params.items()) for v in vs)
            if path == "/v1/state":
                body = v1.render_state(answers.get(key, lambda: build(db_path, path, params, verified)))
                return body, v1.state_etag(body)
            return answers.get(key, lambda: (lambda b: (b, v1.etag(b)))(build(db_path, path, params, verified)))

        def _error(self, status, code, message):
            self._send(status, {"error": {"code": code, "message": message}})

        def _authorized(self):
            if not token:
                return True
            got = self.headers.get("Authorization", "")
            return got.startswith("Bearer ") and hmac.compare_digest(got[7:], token)

        def do_OPTIONS(self):
            self.send_response(204)
            self._cors()
            self.send_header("Access-Control-Allow-Methods", "GET, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Authorization, If-None-Match")
            self.send_header("Access-Control-Max-Age", "600")     # a poller is not asked again every request
            self.send_header("Content-Length", "0")
            self.end_headers()

        def _stream_events(self, params):
            """Server-sent events: the event log from a point on, then each new event as it is written.
            Starts after Last-Event-ID (what a reconnecting browser sends) or ?since=N; with neither it
            starts from now, so a new listener is not flooded with history (since=0 asks for all of it)."""
            try:
                header = self.headers.get("Last-Event-ID")
                since = int(header) if header and header.isdigit() else v1.int_param(params, "since")
                if since is not None and since < 0:
                    raise v1.ApiError(400, "bad_parameter", "'since' must not be negative.")
                conn = connect(db_path)
            except sqlite3.OperationalError:
                raise v1.ApiError(503, "database_unavailable", "The database cannot be opened.")
            try:
                cur = conn.cursor()
                v1.require_events(cur)
                if not streams.acquire(blocking=False):
                    raise v1.ApiError(503, "too_many_streams", "Too many listeners; try again shortly.")
                try:
                    if since is None:
                        since = v1.latest_event_seq(cur)
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                    self.send_header("Cache-Control", "no-store")
                    self.send_header("X-Accel-Buffering", "no")
                    self._cors()
                    self.end_headers()
                    self.wfile.write(b"retry: 2000\n\n")
                    self.wfile.flush()
                    quiet_since = time.monotonic()
                    fresh = True        # read once at the start: the hub may not have looked yet
                    while not self.server.stopping.is_set():
                        batch = v1.events_after(cur, since, 100) if fresh else []
                        for e in batch:
                            self.wfile.write(("id: %d\nevent: %s\ndata: %s\n\n"
                                              % (e["seq"], e["type"], json.dumps(e, separators=(",", ":")))).encode())
                            since = e["seq"]
                        if batch:
                            self.wfile.flush()
                            quiet_since = time.monotonic()
                            continue
                        if time.monotonic() - quiet_since >= float(ev["keepalive_seconds"]):
                            self.wfile.write(b": keepalive\n\n")
                            self.wfile.flush()
                            quiet_since = time.monotonic()
                        # the hub wakes this when something newer is written; the short timeout is
                        # only so a server shutdown or a keepalive is not held up
                        fresh = hub.wait_after(since, min(1.0, float(ev["keepalive_seconds"])))
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                    pass        # the listener went away
                finally:
                    streams.release()
            finally:
                conn.close()

        def do_GET(self):
            if not self._authorized():
                self.send_response(401)
                self.send_header("WWW-Authenticate", "Bearer")
                body = json.dumps({"error": {"code": "unauthorized",
                                             "message": "A bearer token is required."}}).encode()
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            parsed = urlparse(self.path)
            if parsed.path.rstrip("/") == "/v1/events":
                try:
                    self._stream_events(parse_qs(parsed.query))
                except v1.ApiError as e:
                    self._error(e.status, e.code, e.message)
                except Exception as e:
                    sys.stderr.write("[api] internal error on %s: %r\n" % (self.path, e))
                return
            try:
                body, etag = self._answer(parsed.path.rstrip("/") or "/", parse_qs(parsed.query))
                if etag and etag in [t.strip() for t in self.headers.get("If-None-Match", "").split(",")]:
                    self._not_modified(etag)
                else:
                    self._send(200, body, etag)
            except GONE:
                sys.stderr.write("[api] %s went away during %s\n" % (self.client_address[0], self.path))
            except v1.ApiError as e:
                self._error(e.status, e.code, e.message)
            except Exception as e:  # never leak SQL, paths or tracebacks to a client
                sys.stderr.write("[api] internal error on %s: %r\n" % (self.path, e))
                try:
                    self._error(500, "internal", "Internal error.")
                except GONE:
                    pass

        def _read_only(self):
            self.send_response(405)
            self.send_header("Allow", "GET, OPTIONS")
            body = json.dumps({"error": {"code": "method_not_allowed",
                                         "message": "This API is read-only."}}).encode()
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        do_POST = do_PUT = do_PATCH = do_DELETE = _read_only

    return Handler


def make_server(host, port, db_path, token="", origins=(), verified=(), events=None, app_ports=()):
    answers = Answers(db_path)
    server = ApiServer((host, port), make_handler(db_path, token, list(origins), list(verified), events,
                                                  tuple(app_ports), answers))
    server.answers = answers
    return server


def access_settings(get):
    """make_server's arguments from [access], or SystemExit saying what is wrong. A setting that
    would be ignored stops the start: someone who set it expects it to hold."""
    for old, new in (("server.host", "network"), ("auth.token", "token"), ("cors.origins", "origins")):
        if get(old, None) is not None:
            raise SystemExit("config.toml: [%s] %s is now [access] %s (see config.example.toml)."
                             % (*old.split("."), new))
    network = get("access.network")
    if network not in BIND:
        raise SystemExit('config.toml: [access] network is "lan" or "pc", not %r.' % network)
    return {"host": BIND[network], "token": get("access.token"), "origins": get("access.origins"),
            "app_ports": get("access.app_ports")}


def main():
    port = cfg.get("server.port")
    access = access_settings(cfg.get)
    server = make_server(port=port, db_path=cfg.path("paths.db"), verified=cfg.get("compat.verified"),
                         events=dict(cfg.get("events")), **access)
    print("bay-api: http://127.0.0.1:%d/v1/health   (database %s, read-only)" % (port, cfg.path("paths.db")))
    print("bay-api: %s; token %s" % (
        "this PC only" if access["host"] == BIND["pc"] else "reachable from your local network: trusted networks only",
        "required" if access["token"] else "not required"))
    server.serve_forever()


if __name__ == "__main__":
    main()
