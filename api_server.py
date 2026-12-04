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

For trusted networks only. [access] in config says who reaches it (this PC, or the local
network), which web pages may read it, and whether a bearer token is needed. Callers from a
public address are refused. The database is opened read-only. Errors are
{"error": {"code": ..., "message": ...}} and never carry internals.
"""
import hmac
import ipaddress
import json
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


DEFAULT_EVENTS = {"poll_seconds": 0.5, "keepalive_seconds": 15.0, "max_streams": 16}


class ApiServer(ThreadingHTTPServer):
    """Knows when to stop its open event streams: shutdown() ends them, or they would hold it up."""

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.stopping = threading.Event()

    def shutdown(self):
        self.stopping.set()
        super().shutdown()


def trusted_address(address):
    """Whether a caller's address is on this PC or a private network."""
    try:
        ip = ipaddress.ip_address(address.split("%")[0])
    except ValueError:
        return False
    return ip.is_private or ip.is_loopback or ip.is_link_local or (ip.version == 4 and ip in SHARED_SPACE)


def make_handler(db_path, token, origins, verified, events=None, app_ports=()):
    ev = dict(DEFAULT_EVENTS, **(events or {}))
    streams = threading.BoundedSemaphore(int(ev["max_streams"]))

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
            self.send_header("Vary", "Origin")

        def _suite_page(self, origin):
            return bool(app_ports) and webguard.refusal(
                self.headers.get_all("Host"), [origin], tuple(app_ports)) is None

        def _send(self, status, body):
            data = json.dumps(body, separators=(",", ":")).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self._cors()
            self.end_headers()
            self.wfile.write(data)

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
            self.send_header("Access-Control-Allow-Headers", "Authorization")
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
                    while not self.server.stopping.is_set():
                        batch = v1.events_after(cur, since, 100)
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
                        self.server.stopping.wait(float(ev["poll_seconds"]))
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
                try:
                    conn = connect(db_path)
                except sqlite3.OperationalError:
                    raise v1.ApiError(503, "database_unavailable", "The database cannot be opened.")
                try:
                    body = route(conn, parsed.path.rstrip("/") or "/", parse_qs(parsed.query), verified)
                finally:
                    conn.close()
                self._send(200, body)
            except v1.ApiError as e:
                self._error(e.status, e.code, e.message)
            except Exception as e:  # never leak SQL, paths or tracebacks to a client
                sys.stderr.write("[api] internal error on %s: %r\n" % (self.path, e))
                self._error(500, "internal", "Internal error.")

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
    return ApiServer((host, port), make_handler(db_path, token, list(origins), list(verified), events,
                                                tuple(app_ports)))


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
