"""The /v1 contract, run against databases the real projector builds from bay-capture's
fixtures (so it needs that repo beside this one, but not GSPro).

    python -m unittest discover -s tests -t .

The key-set tests pin the shape of every response: change one on purpose, in a version bump,
and update the test with it.
"""
import http.client
import io
import json
import os
import sqlite3
import shutil
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
SIBLING = ROOT.parent / "bay-capture"
sys.path.insert(0, str(ROOT))
os.environ["GSPRO_API_CONFIG"] = str(Path(__file__).parent / "no_such_override.toml")   # defaults only

import api_server  # noqa: E402

CONTEXT = ROOT.parent / "bay-rules"
try:
    sys.path.insert(0, str(CONTEXT))
    os.environ.setdefault("GSPRO_CONTEXT_CONFIG", str(Path(__file__).parent / "no_such_override.toml"))
    import derive  # bay-rules: fills the scorecard tables  # noqa: E402
except ImportError:
    derive = None
try:
    sys.path.insert(0, str(SIBLING / "tests"))
    sys.path.insert(0, str(SIBLING))
    import run_fixtures  # noqa: E402
except ImportError:
    run_fixtures = None

TMP = None
DBS = {}


def setUpModule():
    global TMP
    if run_fixtures is None:
        raise unittest.SkipTest("bay-capture is not beside this repo")
    TMP = Path(tempfile.mkdtemp())
    for name in ("real_putts", "two_player_nine", "back_to_back", "scramble", "handicap_pops"):
        d = TMP / name
        d.mkdir()
        db = d / "t.sqlite"
        run_fixtures.load(SIBLING / "tests" / "fixtures" / name, db)
        run_fixtures.project(run_fixtures.write_config(d, db))
        DBS[name] = db
    if derive is not None:
        import sqlite3
        live = TMP / "live"                      # two_player_nine with its round reopened: a turn is in play
        live.mkdir()
        shutil.copy(DBS["two_player_nine"], live / "t.sqlite")
        c = sqlite3.connect(live / "t.sqlite")
        c.execute("UPDATE rounds SET ended_at = NULL")          # reopen it part-way through
        for t in ("shots", "hole_events", "hole_putts"):
            c.execute("DELETE FROM %s WHERE hole > 4" % t)
        c.commit()
        c.close()
        DBS["live"] = live / "t.sqlite"
        for name in ("real_putts", "two_player_nine", "live", "scramble", "handicap_pops"):   # back_to_back: no scorecards
            conn = sqlite3.connect(DBS[name])
            conn.row_factory = sqlite3.Row
            derive.refresh(conn)
            conn.close()


def tearDownModule():
    if TMP:
        shutil.rmtree(TMP, ignore_errors=True)


class Served:
    """A server on a free port over one database; get() returns (status, headers, body)."""

    def __init__(self, db, **kw):
        self.server = api_server.make_server("127.0.0.1", 0, db, **kw)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def get(self, path, headers=None, method="GET"):
        req = urllib.request.Request("http://127.0.0.1:%d%s" % (self.port, path), headers=headers or {}, method=method)
        try:
            with urllib.request.urlopen(req) as r:
                return r.status, r.headers, json.loads(r.read() or b"null")
        except urllib.error.HTTPError as e:
            return e.code, e.headers, json.loads(e.read() or b"null")

    def close(self):
        self.server.shutdown()
        self.server.server_close()


ROUND_KEYS = {"id", "course", "course_name", "started_at", "ended_at", "in_progress", "gspro_version",
              "course_version", "players", "shot_count", "holes_played", "synthetic"}
ROUND_DETAIL_KEYS = ROUND_KEYS | {"holes", "teams"}
SHOT_KEYS = {"id", "round_id", "player", "player_name", "hole", "shot_in_hole", "running_score",
             "fired_at", "recorded_at", "launch", "result", "club", "conditions"}
LAUNCH_KEYS = {"ball_speed_mph", "vla_deg", "hla_deg", "total_spin_rpm", "spin_axis_deg"}
RESULT_KEYS = {"carry_yd", "roll_ft", "distance_to_pin_m", "first_bounce_surface", "resting_surface",
               "position", "holed",
               "on_green", "holeout_message", "putt", "hazard", "water", "mulligan"}
HEALTH_KEYS = {"api_version", "server_time", "status", "data", "gspro", "capabilities"}


class Contract(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.s = Served(DBS["real_putts"])
        cls.s2 = Served(DBS["two_player_nine"])
        cls.s3 = Served(DBS["back_to_back"])

    @classmethod
    def tearDownClass(cls):
        for s in (cls.s, cls.s2, cls.s3):
            s.close()

    def test_health_shape_and_honest_compatibility(self):
        status, _, h = self.s.get("/v1/health")
        self.assertEqual(status, 200)
        self.assertEqual(set(h), HEALTH_KEYS)
        self.assertEqual(h["api_version"], "1")
        self.assertEqual(h["gspro"]["latest_seen"], "3.1.6.20")
        # Nothing is verified by default, so a seen build is reported as unverified.
        self.assertEqual(h["gspro"]["verified"], [])
        self.assertEqual(h["gspro"]["compatibility"], "unverified")
        self.assertTrue(h["capabilities"]["ids"])
        self.assertFalse(h["capabilities"]["club_data"])    # no wire capture in a fixture
        self.assertEqual(h["data"]["shots"], 13)

    def test_health_verified_build(self):
        s = Served(DBS["real_putts"], verified=["3.1.6.20"])
        try:
            self.assertEqual(s.get("/v1/health")[2]["gspro"]["compatibility"], "verified")
        finally:
            s.close()

    def test_health_without_a_build_is_unknown(self):
        status, _, h = self.s2.get("/v1/health")
        self.assertEqual(h["gspro"]["compatibility"], "unknown")
        self.assertIsNone(h["gspro"]["latest_seen"])

    def test_rounds_list(self):
        status, _, body = self.s.get("/v1/rounds")
        self.assertEqual(status, 200)
        self.assertEqual(set(body), {"data", "next"})
        self.assertIsNone(body["next"])
        r = body["data"][0]
        self.assertEqual(set(r), ROUND_KEYS)
        self.assertEqual(r["gspro_version"], "3.1.6.20")
        self.assertEqual(r["course"], "3s_greenville")
        self.assertEqual(r["shot_count"], 13)
        self.assertFalse(r["in_progress"])
        self.assertIsInstance(r["started_at"], float)
        self.assertEqual(len(r["id"]), 36)
        self.assertNotIn("round_id", r)

    def test_rounds_paginate_newest_first(self):
        _, _, page1 = self.s3.get("/v1/rounds?limit=1")
        self.assertEqual(len(page1["data"]), 1)
        self.assertIsNotNone(page1["next"])
        _, _, page2 = self.s3.get("/v1/rounds?limit=1&after=" + page1["next"])
        self.assertEqual(len(page2["data"]), 1)
        self.assertIsNone(page2["next"])
        self.assertGreater(page1["data"][0]["started_at"], page2["data"][0]["started_at"])
        self.assertNotEqual(page1["data"][0]["id"], page2["data"][0]["id"])

    def test_round_detail(self):
        rid = self.s.get("/v1/rounds")[2]["data"][0]["id"]
        status, _, r = self.s.get("/v1/rounds/" + rid)
        self.assertEqual(status, 200)
        self.assertEqual(set(r), ROUND_DETAIL_KEYS)
        self.assertEqual(r["id"], rid)
        self.assertTrue(r["holes"])
        self.assertEqual(set(r["holes"][0]), {"hole", "par", "handicap_index", "tee", "pin"})
        self.assertEqual(set(r["holes"][0]["tee"]), {"x", "y", "z"})

    def test_round_shots_shape_and_units(self):
        rid = self.s.get("/v1/rounds")[2]["data"][0]["id"]
        status, _, body = self.s.get("/v1/rounds/%s/shots" % rid)
        self.assertEqual(status, 200)
        self.assertEqual(len(body["data"]), 13)
        shot = body["data"][0]
        self.assertEqual(set(shot), SHOT_KEYS)
        self.assertEqual(set(shot["launch"]), LAUNCH_KEYS)
        self.assertEqual(set(shot["result"]), RESULT_KEYS)
        self.assertEqual(shot["round_id"], rid)
        # Optional captures are null, not missing.
        self.assertIsNone(shot["club"])
        self.assertIsNone(shot["conditions"])
        ids = [s["id"] for s in body["data"]]
        self.assertEqual(len(set(ids)), 13)
        self.assertEqual([s["shot_in_hole"] for s in body["data"] if s["hole"] == 1 and s["player"] == 1],
                         list(range(1, 1 + sum(1 for s in body["data"] if s["hole"] == 1 and s["player"] == 1))))

    def test_shot_filters_and_pages(self):
        rid = self.s2.get("/v1/rounds")[2]["data"][0]["id"]
        everything = self.s2.get("/v1/rounds/%s/shots?limit=500" % rid)[2]["data"]
        players = {s["player"] for s in everything}
        self.assertGreater(len(players), 1)
        p = sorted(players)[0]
        mine = self.s2.get("/v1/rounds/%s/shots?limit=500&player=%d" % (rid, p))[2]["data"]
        self.assertTrue(mine and all(s["player"] == p for s in mine))
        self.assertEqual(len(mine), sum(1 for s in everything if s["player"] == p))
        # shot_in_hole does not change with a filter.
        by_id = {s["id"]: s["shot_in_hole"] for s in everything}
        self.assertTrue(all(by_id[s["id"]] == s["shot_in_hole"] for s in mine))
        # Pages follow on without repeating or skipping.
        seen, after = [], None
        while True:
            _, _, page = self.s2.get("/v1/rounds/%s/shots?limit=7%s" % (rid, "&after=" + after if after else ""))
            seen += [s["id"] for s in page["data"]]
            after = page["next"]
            if not after:
                break
        self.assertEqual(seen, [s["id"] for s in everything])

    def test_shots_newest_first_page_back_to_the_start(self):
        s = Served(DBS["two_player_nine"])
        try:
            uid = s.get("/v1/rounds")[2]["data"][0]["id"]
            forward = [x["id"] for x in s.get("/v1/rounds/%s/shots?limit=500" % uid)[2]["data"]]
            back, after = [], ""
            while True:
                page = s.get("/v1/rounds/%s/shots?order=desc&limit=7%s" % (uid, after))[2]
                back += [x["id"] for x in page["data"]]
                if not page["next"]:
                    break
                after = "&after=" + page["next"]
            self.assertEqual(back, forward[::-1])
            self.assertEqual(s.get("/v1/rounds/%s/shots?order=sideways" % uid)[0], 400)
        finally:
            s.close()

    def test_a_player_nothing_named_is_still_a_player(self):
        d = Path(tempfile.mkdtemp(dir=TMP))
        db = d / "t.sqlite"
        shutil.copy(DBS["two_player_nine"], db)
        c = sqlite3.connect(db)
        c.execute("DELETE FROM round_players")
        c.commit()
        c.close()
        s = Served(db)
        try:
            players = s.get("/v1/rounds")[2]["data"][0]["players"]
            self.assertEqual(players, [{"index": 0, "name": None}, {"index": 1, "name": None}])
        finally:
            s.close()

    def test_single_shot(self):
        rid = self.s.get("/v1/rounds")[2]["data"][0]["id"]
        listed = self.s.get("/v1/rounds/%s/shots" % rid)[2]["data"][4]
        status, _, shot = self.s.get("/v1/shots/" + listed["id"])
        self.assertEqual(status, 200)
        self.assertEqual(shot, listed)

    def test_ids_never_expose_internal_numbers(self):
        rid = self.s.get("/v1/rounds")[2]["data"][0]["id"]
        text = json.dumps(self.s.get("/v1/rounds/%s/shots" % rid)[2])
        self.assertNotIn('"round_id": 351', text)
        self.assertNotIn('"round_id":351', text)

    def test_error_shape(self):
        for path, status, code in (
                ("/v1/nothing", 404, "not_found"),
                ("/v1/rounds/00000000-0000-0000-0000-000000000000", 404, "not_found"),
                ("/v1/shots/00000000-0000-0000-0000-000000000000", 404, "not_found"),
                ("/v1/rounds?limit=0", 400, "bad_parameter"),
                ("/v1/rounds?limit=abc", 400, "bad_parameter"),
                ("/v1/rounds?after=notacursor", 400, "bad_cursor")):
            s, _, body = self.s.get(path)
            self.assertEqual((s, set(body), body["error"]["code"]), (status, {"error"}, code), path)
            self.assertEqual(set(body["error"]), {"code", "message"})

    def test_read_only(self):
        for method in ("POST", "PUT", "DELETE"):
            s, h, body = self.s.get("/v1/rounds", method=method)
            self.assertEqual(s, 405)
            self.assertEqual(body["error"]["code"], "method_not_allowed")

    def test_missing_database_is_a_clean_503(self):
        s = Served(TMP / "nowhere" / "x.sqlite")
        try:
            status, _, body = s.get("/v1/health")
            self.assertEqual((status, body["error"]["code"]), (503, "database_unavailable"))
            self.assertNotIn("nowhere", json.dumps(body))
        finally:
            s.close()


EVENT_KEYS = {"seq", "type", "at", "round_id", "data"}


def sse(port, path="/v1/events", headers=None, want=None, wait=2.0):
    """Read a server-sent event stream: returns (status, content type, [(id, event, data dict)], comments).
    Stops after `want` events, or after `wait` seconds in all (keepalives would otherwise keep it going)."""
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=wait)
    conn.connect()
    sock = conn.sock            # a stream has no length, so the response takes over the connection's socket
    conn.request("GET", path, headers=headers or {})
    resp = conn.getresponse()
    out, comments, block = [], [], {}
    if resp.status != 200:
        body = json.loads(resp.read() or b"null")
        conn.close()
        return resp.status, resp.getheader("Content-Type"), body, []
    end = time.monotonic() + wait
    try:
        while want is None or len(out) < want:
            left = end - time.monotonic()
            if left <= 0:
                break
            sock.settimeout(left)
            line = resp.fp.readline().decode()
            if not line:
                break
            line = line.rstrip("\n")
            if line == "":
                if "data" in block:
                    out.append((int(block["id"]), block["event"], json.loads(block["data"])))
                block = {}
            elif line.startswith(":"):
                comments.append(line)
            else:
                k, _, v = line.partition(": ")
                block[k] = v
                if k == "retry":
                    comments.append(line)
    except (TimeoutError, OSError):
        pass        # nothing more within `wait`
    ctype = resp.getheader("Content-Type")
    conn.close()
    return 200, ctype, out, comments


@unittest.skipIf(derive is None, "bay-rules is not beside this repo")
class Events(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.s = Served(DBS["two_player_nine"], events={"poll_seconds": 0.05, "keepalive_seconds": 0.3})
        cls.none = Served(DBS["back_to_back"])
        cls.log = cls.s.get("/v1/events/recent?limit=500")[2]

    @classmethod
    def tearDownClass(cls):
        cls.s.close()
        cls.none.close()

    def test_the_json_page(self):
        body = self.log
        self.assertEqual(set(body), {"data", "next", "latest"})
        self.assertGreater(len(body["data"]), 20)
        self.assertEqual(set(body["data"][0]), EVENT_KEYS)
        self.assertEqual(body["data"][0]["type"], "round.started")
        self.assertEqual(body["data"][-1]["type"], "round.ended")
        seqs = [e["seq"] for e in body["data"]]
        self.assertEqual(seqs, sorted(seqs))
        self.assertEqual(body["next"], seqs[-1])
        self.assertEqual(body["latest"], seqs[-1])
        self.assertTrue(all(len(e["round_id"]) == 36 for e in body["data"]))

    def test_the_json_page_pages_without_gaps(self):
        seen, since = [], 0
        while True:
            _, _, page = self.s.get("/v1/events/recent?limit=7&since=%d" % since)
            if not page["data"]:
                break
            seen += [e["seq"] for e in page["data"]]
            since = page["next"]
        self.assertEqual(seen, [e["seq"] for e in self.log["data"]])

    def test_bad_parameters_and_no_events_are_clean_errors(self):
        self.assertEqual(self.s.get("/v1/events/recent?since=-1")[2]["error"]["code"], "bad_parameter")
        self.assertEqual(self.s.get("/v1/events/recent?since=x")[2]["error"]["code"], "bad_parameter")
        status, _, body = self.none.get("/v1/events/recent")
        self.assertEqual((status, body["error"]["code"]), (503, "context_not_ready"))
        status, _, body, _ = sse(self.none.port)
        self.assertEqual((status, body["error"]["code"]), (503, "context_not_ready"))

    def test_the_stream_replays_from_a_point(self):
        status, ctype, got, comments = sse(self.s.port, "/v1/events?since=0", want=len(self.log["data"]))
        self.assertEqual(status, 200)
        self.assertTrue(ctype.startswith("text/event-stream"))
        self.assertIn("retry: 2000", comments)
        self.assertEqual([i for i, _, _ in got], [e["seq"] for e in self.log["data"]])
        for (i, kind, data), e in zip(got, self.log["data"]):
            self.assertEqual((kind, data), (e["type"], e))      # the event name, and the same object as the page

    def test_a_reconnecting_listener_resumes_after_its_last_id(self):
        last = self.log["data"][-4]["seq"]
        _, _, got, _ = sse(self.s.port, "/v1/events", headers={"Last-Event-ID": str(last)}, want=10, wait=0.8)
        self.assertEqual([i for i, _, _ in got], [e["seq"] for e in self.log["data"][-3:]])

    def test_a_new_listener_starts_from_now_not_from_the_beginning(self):
        _, _, got, comments = sse(self.s.port, "/v1/events", wait=0.8)
        self.assertEqual(got, [])
        self.assertIn("retry: 2000", comments)

    def test_an_idle_stream_sends_keepalives(self):
        _, _, got, comments = sse(self.s.port, "/v1/events", wait=1.2)
        self.assertEqual(got, [])
        self.assertIn(": keepalive", comments)

    def test_an_event_written_while_listening_arrives(self):
        db = TMP / "live_events.sqlite"
        shutil.copy(DBS["two_player_nine"], db)
        s = Served(db, events={"poll_seconds": 0.05, "keepalive_seconds": 5})
        try:
            result = {}
            t = threading.Thread(target=lambda: result.update(r=sse(s.port, "/v1/events", want=1, wait=3)))
            t.start()
            time.sleep(0.4)             # the listener is connected and waiting
            w = sqlite3.connect(db)
            w.execute("INSERT INTO context_events (kind, natural_key, at, round_uid, data, created_at) "
                      "VALUES ('shot.recorded', 'test-live', 1.5, 'r', '{\"hello\": 1}', 'now')")
            w.commit()
            w.close()
            t.join(5)
            _, _, got, _ = result["r"]
            self.assertEqual(len(got), 1)
            self.assertEqual((got[0][1], got[0][2]["data"]), ("shot.recorded", {"hello": 1}))
        finally:
            s.close()

    def test_too_many_listeners_get_a_clean_503(self):
        s = Served(DBS["two_player_nine"], events={"poll_seconds": 0.05, "max_streams": 1})
        first = http.client.HTTPConnection("127.0.0.1", s.port, timeout=3)
        try:
            first.request("GET", "/v1/events")
            self.assertEqual(first.getresponse().status, 200)       # holds the only slot
            status, _, body, _ = sse(s.port, wait=1)
            self.assertEqual((status, body["error"]["code"]), (503, "too_many_streams"))
        finally:
            first.close()
            s.close()

    def test_the_stream_needs_the_token_too(self):
        s = Served(DBS["two_player_nine"], token="secret")
        try:
            self.assertEqual(sse(s.port, wait=0.5)[0], 401)
            status, _, _, _ = sse(s.port, headers={"Authorization": "Bearer secret"}, wait=0.4)
            self.assertEqual(status, 200)
        finally:
            s.close()

    def test_health_says_events_exist(self):
        self.assertTrue(self.s.get("/v1/health")[2]["capabilities"]["events"])
        self.assertFalse(self.none.get("/v1/health")[2]["capabilities"]["events"])


SCORECARD_KEYS = {"round_id", "computed_at", "holes", "holes_completed", "players", "teams"}
SCORECARD_PLAYER_KEYS = {"index", "name", "holes", "totals"}
SCORECARD_HOLE_KEYS = {"hole", "par", "strokes", "to_par", "conceded", "in_progress", "team"}
TOTALS_KEYS = {"holes_finished", "strokes", "to_par"}


@unittest.skipIf(derive is None, "bay-rules is not beside this repo")
class Scorecard(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.s = Served(DBS["two_player_nine"])
        cls.none = Served(DBS["back_to_back"])

    @classmethod
    def tearDownClass(cls):
        cls.s.close()
        cls.none.close()

    def test_shape(self):
        rid = self.s.get("/v1/rounds")[2]["data"][0]["id"]
        status, _, card = self.s.get("/v1/rounds/%s/scorecard" % rid)
        self.assertEqual(status, 200)
        self.assertEqual(set(card), SCORECARD_KEYS)
        self.assertEqual(card["round_id"], rid)
        self.assertGreater(len(card["players"]), 1)
        p = card["players"][0]
        self.assertEqual(set(p), SCORECARD_PLAYER_KEYS)
        self.assertEqual(set(p["holes"][0]), SCORECARD_HOLE_KEYS)
        self.assertEqual(set(p["totals"]), TOTALS_KEYS)

    def test_stats_shape(self):
        rid = self.s.get("/v1/rounds")[2]["data"][0]["id"]
        status, _, st = self.s.get("/v1/rounds/%s/stats" % rid)
        self.assertEqual(status, 200)
        self.assertEqual(set(st), {"round_id", "computed_at", "skins", "team_skins", "fir_eligible", "players",
                                   "closest_to_pin"})
        self.assertEqual(set(st["skins"]), {"pending", "holes"})
        for h in st["skins"]["holes"]:
            self.assertEqual(set(h), {"hole", "winner", "winner_is_team"})
        p = st["players"][0]
        self.assertEqual(set(p), {"index", "name", "skins_won", "gir", "fir", "putts", "longest_drive_yd",
                                  "sand", "proximity"})
        self.assertEqual(set(p["sand"]), {"opportunities", "saves"})
        # Stats and the scorecard come from the same computation: the same players.
        card = self.s.get("/v1/rounds/%s/scorecard" % rid)[2]
        self.assertEqual([x["index"] for x in st["players"]], [x["index"] for x in card["players"]])

    def test_pace(self):
        rid = self.s.get("/v1/rounds")[2]["data"][0]["id"]
        status, _, body = self.s.get("/v1/rounds/%s/pace" % rid)
        self.assertEqual(status, 200)
        self.assertEqual(set(body), {"round_id", "computed_at", "players"})
        p = body["players"][0]
        self.assertEqual(set(p), {"index", "name", "avg_prep_s", "max_prep_s", "total_prep_s", "shots_timed",
                                  "last_fired_at"})
        self.assertIsInstance(p["last_fired_at"], float)            # epoch seconds like every other time
        self.assertGreater(sum(x["shots_timed"] for x in body["players"]), 5)

    def test_pace_not_ready_is_a_clean_503(self):
        rid = self.none.get("/v1/rounds")[2]["data"][0]["id"]
        status, _, body = self.none.get("/v1/rounds/%s/pace" % rid)
        self.assertEqual((status, body["error"]["code"]), (503, "context_not_ready"))

    def test_turn_while_a_round_is_live(self):
        live = Served(DBS["live"])
        try:
            rid = live.get("/v1/rounds")[2]["data"][0]["id"]
            status, _, body = live.get("/v1/rounds/%s/turn" % rid)
            self.assertEqual(status, 200)
            self.assertEqual(set(body), {"round_id", "computed_at", "turn"})
            t = body["turn"]
            self.assertEqual(set(t), {"source", "penalty", "hole", "par", "rotation", "player", "on_tee", "on_green",
                                      "lie", "shot_number", "to_par", "tee_box", "pin_day", "distance", "order",
                                      "next_up"})
            self.assertEqual((t["source"], t["penalty"]), ("log", None))       # the fixtures have no event stream
            self.assertEqual(set(t["player"]), {"index", "name"})
            self.assertEqual(set(t["distance"]), {"to_pin_m", "to_pin_yd", "hole_flat_yd", "elevation_to_pin_yd"})
            self.assertEqual(set(t["order"][0]), {"index", "name", "done"})
            self.assertIn(t["player"]["index"], [o["index"] for o in t["order"]])
            self.assertTrue(t["player"]["name"])
        finally:
            live.close()

    def test_turn_from_the_event_stream_says_so_and_names_an_open_penalty(self):
        db = TMP / "feed_turn.sqlite"
        shutil.copy(DBS["live"], db)
        c = sqlite3.connect(db)
        c.execute("UPDATE context_turn SET source='feed', penalty='ob', penalty_since=1796000000.5, shot_number=NULL")
        c.commit()
        c.close()
        s = Served(db)
        try:
            rid = s.get("/v1/rounds")[2]["data"][0]["id"]
            t = s.get("/v1/rounds/%s/turn" % rid)[2]["turn"]
            self.assertEqual((t["source"], t["penalty"], t["shot_number"]),
                             ("feed", {"kind": "ob", "since": 1796000000.5}, None))
            self.assertEqual(s.get("/v1/state")[2]["turn"], t)
        finally:
            s.close()

    def test_turn_of_a_database_from_before_the_event_stream(self):
        db = TMP / "old_turn.sqlite"
        shutil.copy(DBS["live"], db)
        c = sqlite3.connect(db)
        for column in ("source", "penalty", "penalty_since"):
            c.execute("ALTER TABLE context_turn DROP COLUMN %s" % column)
        c.commit()
        c.close()
        s = Served(db)
        try:
            rid = s.get("/v1/rounds")[2]["data"][0]["id"]
            status, _, body = s.get("/v1/rounds/%s/turn" % rid)
            self.assertEqual((status, body["turn"]["source"], body["turn"]["penalty"]), (200, "log", None))
        finally:
            s.close()

    def test_turn_is_null_once_the_round_has_ended(self):
        rid = self.s.get("/v1/rounds")[2]["data"][0]["id"]        # two_player_nine ended
        status, _, body = self.s.get("/v1/rounds/%s/turn" % rid)
        self.assertEqual((status, body["turn"]), (200, None))

    def test_turn_not_ready_is_a_clean_503(self):
        rid = self.none.get("/v1/rounds")[2]["data"][0]["id"]
        status, _, body = self.none.get("/v1/rounds/%s/turn" % rid)
        self.assertEqual((status, body["error"]["code"]), (503, "context_not_ready"))

    def test_proximity_bands_are_named_in_yards(self):
        db = TMP / "prox.sqlite"
        shutil.copy(DBS["two_player_nine"], db)
        c = sqlite3.connect(db)
        uid = c.execute("SELECT round_uid FROM context_rounds").fetchone()[0]
        player = c.execute("SELECT player FROM context_player_stats WHERE round_uid=?", (uid,)).fetchone()[0]
        c.execute("DELETE FROM context_proximity")
        c.execute("INSERT INTO context_proximity (round_uid, player, band_from_yd, band_to_yd, average_left_m, shots) "
                  "VALUES (?,?,?,?,?,?)", (uid, player, 150, 175, 6.4, 3))
        c.commit()
        c.close()
        s = Served(db)
        try:
            st = s.get("/v1/rounds/%s/stats" % uid)[2]
        finally:
            s.close()
        mine = next(p for p in st["players"] if p["index"] == player)
        self.assertEqual(mine["proximity"], [{"from_yd": 150, "to_yd": 175, "average_left_m": 6.4, "shots": 3}])

    def test_stats_not_ready_is_a_clean_503(self):
        rid = self.none.get("/v1/rounds")[2]["data"][0]["id"]
        status, _, body = self.none.get("/v1/rounds/%s/stats" % rid)
        self.assertEqual((status, body["error"]["code"]), (503, "context_not_ready"))

    def test_totals_skip_holes_in_progress(self):
        rid = self.s.get("/v1/rounds")[2]["data"][0]["id"]
        for p in self.s.get("/v1/rounds/%s/scorecard" % rid)[2]["players"]:
            done = [h for h in p["holes"] if not h["in_progress"]]
            self.assertEqual(p["totals"]["holes_finished"], len(done))
            self.assertEqual(p["totals"]["strokes"], sum(h["strokes"] for h in done))
            self.assertTrue(all(h["to_par"] is None for h in p["holes"] if h["in_progress"]))

    def test_health_says_scorecards_exist(self):
        self.assertTrue(self.s.get("/v1/health")[2]["capabilities"]["scorecards"])
        self.assertFalse(self.none.get("/v1/health")[2]["capabilities"]["scorecards"])

    def test_not_ready_is_a_clean_503(self):
        rid = self.none.get("/v1/rounds")[2]["data"][0]["id"]
        status, _, body = self.none.get("/v1/rounds/%s/scorecard" % rid)
        self.assertEqual((status, body["error"]["code"]), (503, "context_not_ready"))


STATE_KEYS = {"server_time", "round", "turn", "turn_ready", "last_shot", "screen", "club", "dialog"}


@unittest.skipIf(derive is None, "bay-rules is not beside this repo")
class State(unittest.TestCase):
    def served(self, name="live", sql=(), live=None):
        """/v1/state over a copy of a fixture database, after `sql` and with `live` as live_state."""
        d = Path(tempfile.mkdtemp(dir=TMP))
        db = d / "t.sqlite"
        shutil.copy(DBS[name], db)
        c = sqlite3.connect(db)
        for statement in sql:
            c.execute(statement) if isinstance(statement, str) else c.execute(*statement)
        for key, value in (live or {}).items():
            c.execute("INSERT OR REPLACE INTO live_state VALUES (?,?,?)", (key, json.dumps(value), "2027-01-01"))
        c.commit()
        c.close()
        s = Served(db)
        try:
            status, _, body = s.get("/v1/state")
            self.assertEqual(status, 200, body)
            self.assertEqual(set(body), STATE_KEYS)
            return body, s.get("/v1/rounds")[2]["data"]
        finally:
            s.close()

    @staticmethod
    def at(seconds_ago):
        return datetime.fromtimestamp(time.time() - seconds_ago, timezone.utc).isoformat()

    def test_the_round_turn_and_last_shot_of_a_round_in_play(self):
        body, rounds = self.served()
        self.assertEqual(set(body["round"]), ROUND_KEYS)
        self.assertEqual(body["round"]["id"], rounds[0]["id"])
        self.assertTrue(body["round"]["in_progress"])
        self.assertTrue(body["turn_ready"])
        self.assertEqual(body["turn"]["hole"], 5)
        self.assertEqual(set(body["last_shot"]), SHOT_KEYS)
        self.assertEqual(body["last_shot"]["round_id"], body["round"]["id"])
        self.assertEqual(body["screen"], {"lie": None, "wind": None})
        self.assertEqual((body["club"], body["dialog"]), (None, None))

    def test_what_gspro_shows_now(self):
        body, _ = self.served(live={
            "lie": {"status": "ok", "values": {"up_deg": 2.4, "right_deg": -0.6}, "value_at": self.at(7),
                    "expires_at": None, "read_at": self.at(7)},
            "wind": {"status": "moving", "values": {"wind_speed": 12, "wind_unit": "MPH", "wind_dir_deg": 90},
                     "value_at": self.at(60), "expires_at": self.at(-240), "read_at": self.at(5)},
            "club": {"code": "I7", "name": "7 Iron", "set_at": self.at(3)}})
        lie, wind = body["screen"]["lie"], body["screen"]["wind"]
        self.assertEqual((lie["status"], lie["up_deg"], lie["right_deg"]), ("ok", 2.4, -0.6))
        self.assertAlmostEqual(lie["age_s"], 7, delta=3)
        self.assertEqual(set(wind), {"status", "speed", "unit", "direction_deg", "age_s"})
        self.assertEqual((wind["speed"], wind["unit"], wind["direction_deg"]), (12, "MPH", 90))
        self.assertEqual((body["club"]["name"], set(body["club"])), ("7 Iron", {"code", "name", "set_at"}))

    def test_the_slope_says_where_it_came_from(self):
        reading = {"status": "ok", "values": {"up_deg": 2.4, "right_deg": -0.6}, "value_at": self.at(7),
                   "expires_at": None, "read_at": self.at(7)}
        for stored, source in (({}, "screen"), ({"source": "streamer"}, "streamer")):
            body, _ = self.served(live={"lie": {**reading, **stored}})
            self.assertEqual(body["screen"]["lie"]["source"], source)

    def test_a_carried_value_past_its_time_is_left_out(self):
        body, _ = self.served(live={"lie": {
            "status": "moving", "values": {"up_deg": 2.4, "right_deg": -0.6}, "value_at": self.at(600),
            "expires_at": self.at(300), "read_at": self.at(590)}})
        self.assertEqual(body["screen"]["lie"], {"status": "moving", "up_deg": None, "right_deg": None,
                                                 "age_s": None, "source": None})

    def test_a_dialog_gspro_logged(self):
        body, _ = self.served(sql=[
            "INSERT INTO screen_prompts (round_id, kind, player, hole, opened_at) SELECT round_id, 'scramble', 1, 5, "
            "'2027-01-01T00:00:00+00:00' FROM rounds ORDER BY started_at DESC LIMIT 1"])
        self.assertEqual({k: body["dialog"][k] for k in ("kind", "player", "hole", "inferred")},
                         {"kind": "scramble", "player": 1, "hole": 5, "inferred": False})

    def test_an_inferred_menu_is_marked_so(self):
        body, _ = self.served(live={"menu": {"id": -5, "kind": "hazard", "since": self.at(20)}})
        self.assertEqual((body["dialog"]["kind"], body["dialog"]["inferred"], body["dialog"]["player"]),
                         ("hazard", True, None))

    def test_an_ended_round_has_no_turn_and_no_dialog(self):
        body, _ = self.served("two_player_nine",
                              live={"menu": {"id": -5, "kind": "hazard", "since": self.at(20)}})
        self.assertFalse(body["round"]["in_progress"])
        self.assertEqual((body["turn"], body["dialog"]), (None, None))
        self.assertIsNotNone(body["last_shot"])

    def test_without_the_scoring_service_the_rest_still_answers(self):
        body, _ = self.served(sql=["DROP TABLE context_turn"])
        self.assertEqual((body["turn"], body["turn_ready"]), (None, False))
        self.assertIsNotNone(body["last_shot"])

    @unittest.skipIf(derive is None, "bay-rules is not beside this repo")
    def test_the_club_and_screen_events_say_what_state_draws(self):
        """club.changed and screen.changed (bay-rules) carry /v1/state's club and screen values, so a page
        drawing them can wait for the event instead of polling /v1/state."""
        d = Path(tempfile.mkdtemp(dir=TMP))
        db = d / "t.sqlite"
        shutil.copy(DBS["live"], db)
        c = sqlite3.connect(db)
        c.row_factory = sqlite3.Row
        for key, value in {
                "lie": {"status": "ok", "values": {"up_deg": 2.4, "right_deg": -0.6}, "value_at": self.at(7),
                        "expires_at": None, "read_at": self.at(7), "source": "screen"},
                "wind": {"status": "ok", "values": {"wind_speed": 12, "wind_unit": "MPH", "wind_dir_deg": 90},
                         "value_at": self.at(5), "expires_at": None, "read_at": self.at(5)},
                "club": {"code": "I7", "name": "7 Iron", "set_at": self.at(3)}}.items():
            c.execute("INSERT OR REPLACE INTO live_state VALUES (?,?,?)", (key, json.dumps(value), "2027-01-01"))
        c.commit()
        derive.refresh(c)
        c.close()
        s = Served(db)
        try:
            state = s.get("/v1/state")[2]
            got = {e["type"]: e for e in s.get("/v1/events/recent?since=0&limit=500")[2]["data"]}
        finally:
            s.close()
        club, screen = got["club.changed"], got["screen.changed"]
        self.assertEqual((club["data"], club["at"], club["round_id"]),
                         (state["club"], state["club"]["set_at"], state["round"]["id"]))
        drawn = {k: {f: v for f, v in r.items() if f not in ("status", "age_s", "source")}
                 for k, r in state["screen"].items()}
        self.assertEqual(screen["data"], drawn)

    def test_a_database_from_before_live_state(self):
        body, _ = self.served(sql=["DROP TABLE live_state"])
        self.assertEqual((body["screen"], body["club"]), ({"lie": None, "wind": None}, None))

    def test_where_the_last_shot_came_to_rest(self):
        body, _ = self.served(sql=[
            "INSERT OR REPLACE INTO context_shot_lies SELECT r.uid, u.uid, 'Semi Rough' FROM shots s "
            "JOIN uid_index u ON u.kind='shot' AND u.row_id=s.id "
            "JOIN uid_index r ON r.kind='round' AND r.row_id=s.round_id ORDER BY s.id DESC LIMIT 1"])
        self.assertEqual(body["last_shot"]["result"]["resting_surface"], "Semi Rough")

    def test_no_rounds_yet(self):
        body, _ = self.served(sql=["DELETE FROM rounds"])
        self.assertEqual((body["round"], body["turn"], body["last_shot"], body["dialog"]),
                         (None, None, None, None))


@unittest.skipIf(derive is None, "bay-rules is not beside this repo")
class Course(unittest.TestCase):
    """A round on a course whose files were captured: its name and each hole's geometry."""

    @classmethod
    def setUpClass(cls):
        d = Path(tempfile.mkdtemp(dir=TMP))
        cls.db = d / "t.sqlite"
        shutil.copy(DBS["two_player_nine"], cls.db)
        c = sqlite3.connect(cls.db)
        rid, slug = c.execute("SELECT round_id, course FROM rounds ORDER BY started_at DESC LIMIT 1").fetchone()
        c.execute("UPDATE rounds SET course_version = 'played' WHERE round_id = ?", (rid,))
        for version, name in (("played", "Test Links"), ("later", "Test Links Renamed")):
            c.execute("INSERT INTO course_versions (course_version, course, status, display_name) "
                      "VALUES (?,?,'ok',?)", (version, slug.upper(), name))
        c.execute("INSERT INTO course_holes (course_version, hole, par) VALUES ('played', 12, 5)")
        for tee, kind, x in (("Blue", "tee", 0), ("AimPoint1", "aim1", 50), ("GreenCenterPoint", "green_center", 100)):
            c.execute("INSERT INTO course_tees (course_version, hole, tee_type, kind, x, y, z) "
                      "VALUES ('played', 1, ?, ?, ?, 2, 0)", (tee, kind, x))
        for day, x in (("Thursday", 101), ("Friday", 105)):
            c.execute("INSERT INTO course_pins (course_version, hole, day, x, y, z) VALUES ('played', 1, ?, ?, 2, 0)",
                      (day, x))
        for hazard, x in ((1, 130), (2, 500)):          # one by the green, one far from it
            c.execute("INSERT INTO course_hazards VALUES ('played', ?, 0, 0, ?, 0)", (hazard, x))
        uid = c.execute("SELECT uid FROM uid_index WHERE kind='round' AND row_id=?", (rid,)).fetchone()[0]
        c.execute("UPDATE context_round_course SET tee_box='Blue', pin_day='Friday' WHERE round_uid=?", (uid,))
        c.commit()
        c.close()
        cls.uid = uid
        cls.s = Served(cls.db)

    @classmethod
    def tearDownClass(cls):
        cls.s.close()

    def test_the_round_carries_the_name_of_the_version_it_was_played_on(self):
        body = self.s.get("/v1/rounds/%s" % self.uid)[2]
        self.assertEqual(body["course_name"], "Test Links")
        self.assertGreater(body["holes_played"], 1)

    def test_a_hole(self):
        status, _, body = self.s.get("/v1/rounds/%s/holes/1" % self.uid)
        self.assertEqual(status, 200, body)
        self.assertEqual(set(body), {"round_id", "hole", "par", "handicap_index", "tee_box", "pin_day", "tees",
                                     "aim_points", "green_center", "pins", "hazards"})
        self.assertEqual((body["tee_box"], body["pin_day"]), ("Blue", "Friday"))
        self.assertEqual(body["tees"], [{"name": "Blue", "position": {"x": 0, "y": 2, "z": 0}}])
        self.assertEqual(body["aim_points"], [{"x": 50, "y": 2, "z": 0}])
        self.assertEqual([(p["day"], p["active"]) for p in body["pins"]],
                         [("Thursday", False), ("Friday", True)])
        self.assertEqual(body["hazards"], [{"island_green": False, "outline": [{"x": 130, "z": 0}]}])

    def test_par_comes_from_the_course_for_a_hole_the_round_does_not_list(self):
        body = self.s.get("/v1/rounds/%s/holes/12" % self.uid)[2]
        self.assertEqual((body["par"], body["tees"], body["green_center"], body["hazards"]), (5, [], None, []))

    def test_no_such_hole(self):
        self.assertEqual(self.s.get("/v1/rounds/%s/holes/77" % self.uid)[0], 404)

    def test_a_round_whose_course_was_not_captured(self):
        s = Served(DBS["two_player_nine"])
        try:
            uid = s.get("/v1/rounds")[2]["data"][0]["id"]
            self.assertIsNone(s.get("/v1/rounds")[2]["data"][0]["course_name"])
            body = s.get("/v1/rounds/%s/holes/1" % uid)[2]
            self.assertEqual((body["tees"], body["pins"], body["green_center"]), ([], [], None))
            self.assertIsNotNone(body["par"])
        finally:
            s.close()


@unittest.skipIf(derive is None, "bay-rules is not beside this repo")
class Teams(unittest.TestCase):
    def get(self, name, route):
        s = Served(DBS[name])
        try:
            uid = s.get("/v1/rounds")[2]["data"][0]["id"]
            status, _, body = s.get("/v1/rounds/%s/%s" % (uid, route))
            self.assertEqual(status, 200, body)
            return body
        finally:
            s.close()

    def test_a_scrambles_teams_scores_and_balls_used(self):
        body = self.get("scramble", "scorecard")
        self.assertTrue(body["teams"])
        for team in body["teams"]:
            self.assertEqual(set(team), {"team", "players", "holes", "balls_used"})
            self.assertTrue(team["players"] and team["holes"])
            self.assertEqual(set(team["holes"][0]), {"hole", "par", "strokes", "to_par", "conceded", "in_progress"})
            self.assertTrue({b["player"] for b in team["balls_used"]} <= set(team["players"]))
        self.assertTrue(any(t["balls_used"] for t in body["teams"]))
        skins = self.get("scramble", "stats")["team_skins"]
        self.assertEqual([s["team"] for s in skins], [t["team"] for t in body["teams"]])

    def test_individual_play_has_no_teams(self):
        body = self.get("two_player_nine", "scorecard")
        self.assertIsNone(body["teams"])
        self.assertIsNone(self.get("two_player_nine", "stats")["team_skins"])
        self.assertEqual([h["hole"] for h in body["holes"]], sorted(h["hole"] for h in body["holes"]))
        self.assertTrue(body["holes_completed"])


class Handicaps(unittest.TestCase):
    """/v1/rounds/{id}/handicaps, from the capture repo's handicap_pops fixture: a real session, handicaps
    off and then on (GSPro's own pops, including two strokes; the fixture's profiles are scrubbed, so these
    players are known from GSPro's log alone)."""

    def get(self, name, index):
        s = Served(DBS[name])
        try:
            rounds = s.get("/v1/rounds")[2]["data"]
            status, _, body = s.get("/v1/rounds/%s/handicaps" % rounds[index]["id"])
            self.assertEqual(status, 200, body)
            return body
        finally:
            s.close()

    def test_the_shape_is_pinned(self):
        body = self.get("handicap_pops", 0)
        self.assertEqual(set(body), {"round_id", "computed_at", "gspro_counts", "players"})
        for p in body["players"]:
            self.assertEqual(set(p), {"index", "name", "hcp", "source", "net_strokes", "net_to_par",
                                      "net_holes", "holes"})
            for h in p["holes"]:
                self.assertEqual(set(h), {"hole", "pops", "gspro_pops", "source", "net"})

    def test_a_round_with_handicaps_on_carries_gsprs_own_pops(self):
        on = self.get("handicap_pops", 0)                  # newest first
        self.assertTrue(on["gspro_counts"])
        joe = next(p for p in on["players"] if p["index"] == 3)
        self.assertEqual(joe["source"], "gspro_log")
        got = {h["hole"]: h["gspro_pops"] for h in joe["holes"] if h["gspro_pops"] is not None}
        self.assertEqual([got[h] for h in (1, 2, 3, 4, 5)], [2, 1, 1, 1, 2])

    def test_a_round_with_handicaps_off_says_so(self):
        off = self.get("handicap_pops", 1)
        self.assertFalse(off["gspro_counts"])
        self.assertTrue(all(p["source"] is None and p["holes"] == [] for p in off["players"]))

    def test_a_scramble_has_no_individual_handicaps(self):
        self.assertEqual(self.get("scramble", 0)["players"], [])


class Security(unittest.TestCase):
    @staticmethod
    def settings(**over):
        values = {"access.network": "lan", "access.token": "", "access.origins": [],
                  "access.app_ports": [7485], **over}
        return lambda key, default=None: values.get(key, default)

    def test_the_network_setting_picks_the_address(self):
        self.assertEqual(api_server.access_settings(self.settings())["host"], "0.0.0.0")
        pc = api_server.access_settings(self.settings(**{"access.network": "pc"}))
        self.assertEqual(pc["host"], "127.0.0.1")
        with self.assertRaises(SystemExit):
            api_server.access_settings(self.settings(**{"access.network": "internet"}))

    def test_a_setting_under_its_old_name_stops_the_start(self):
        for old in ("server.host", "auth.token", "cors.origins"):
            with self.assertRaises(SystemExit, msg=old):
                api_server.access_settings(self.settings(**{old: "x"}))

    def test_the_documented_defaults_serve_the_suite_pages_on_the_lan_without_a_token(self):
        got = api_server.access_settings(api_server.cfg.get)
        self.assertEqual(got, {"host": "0.0.0.0", "token": "", "origins": [], "app_ports": [7485, 7483, 7484]})

    def test_only_private_and_local_callers_are_trusted(self):
        for ok in ("127.0.0.1", "192.168.1.20", "10.0.0.5", "172.16.4.4", "169.254.1.1", "100.100.1.1", "::1"):
            self.assertTrue(api_server.trusted_address(ok), ok)
        for no in ("8.8.8.8", "100.128.0.1", "172.32.0.1", "2606:4700::1111", "not-an-address"):
            self.assertFalse(api_server.trusted_address(no), no)

    def test_a_public_caller_is_refused_even_with_the_token(self):
        for token in ("", "secret"):
            s = Served(DBS["real_putts"], token=token)
            try:
                with mock.patch.object(api_server, "trusted_address", lambda a: False):
                    self.assertEqual(s.get("/v1/health", {"Authorization": "Bearer secret"})[0], 403, token)
            finally:
                s.close()

    def test_suite_pages_and_listed_pages_are_served_and_others_refused(self):
        s = Served(DBS["real_putts"], app_ports=[7485], origins=["http://builder.example:3000"])
        try:
            host = "127.0.0.1:%d" % s.port
            for origin in ("http://127.0.0.1:7485", "http://builder.example:3000"):
                status, headers, _ = s.get("/v1/health", {"Host": host, "Origin": origin})
                self.assertEqual((status, headers["Access-Control-Allow-Origin"]), (200, origin), origin)
            for origin in ("http://127.0.0.1:3000", "http://evil.example:7485", "http://builder.example:3001",
                           "null"):
                status, headers, _ = s.get("/v1/health", {"Host": host, "Origin": origin})
                self.assertEqual((status, headers["Access-Control-Allow-Origin"]), (403, None), origin)
            self.assertEqual(s.get("/v1/health")[0], 200)      # a program sends no Origin
        finally:
            s.close()

    def test_with_no_app_ports_the_suite_pages_are_refused(self):
        s = Served(DBS["real_putts"])
        try:
            self.assertEqual(s.get("/v1/health", {"Origin": "http://127.0.0.1:7485"})[0], 403)
        finally:
            s.close()

    def test_token(self):
        s = Served(DBS["real_putts"], token="secret")
        try:
            self.assertEqual(s.get("/v1/health")[0], 401)
            self.assertEqual(s.get("/v1/health", {"Authorization": "Bearer wrong"})[0], 401)
            self.assertEqual(s.get("/v1/health", {"Authorization": "Bearer secret"})[0], 200)
        finally:
            s.close()

    def test_cors_is_an_allowlist(self):
        s = Served(DBS["real_putts"], origins=["http://localhost:3000"])
        try:
            _, h, _ = s.get("/v1/health", {"Origin": "http://localhost:3000"})
            self.assertEqual(h["Access-Control-Allow-Origin"], "http://localhost:3000")
            _, h, _ = s.get("/v1/health", {"Origin": "http://evil.example"})
            self.assertIsNone(h["Access-Control-Allow-Origin"])
        finally:
            s.close()

    def test_a_foreign_host_is_refused_when_no_token_guards_the_api(self):
        s = Served(DBS["real_putts"])
        try:
            self.assertEqual(s.get("/v1/health", {"Host": "localhost"})[0], 200)
            self.assertEqual(s.get("/v1/health", {"Host": "evil.example"})[0], 403)
        finally:
            s.close()
        s = Served(DBS["real_putts"], token="secret")
        try:
            self.assertEqual(s.get("/v1/health", {"Host": "sim.example",
                                                  "Authorization": "Bearer secret"})[0], 200)
        finally:
            s.close()

    def test_database_is_opened_read_only(self):
        conn = api_server.connect(DBS["real_putts"])
        with self.assertRaises(Exception):
            conn.execute("DELETE FROM shots")
        conn.close()


@unittest.skipIf(derive is None, "bay-rules is not beside this repo")
class Present(unittest.TestCase):
    """The round at hand is answered fast: kept until the database changes, with an ETag a poller sends
    back to be told 304."""

    def setUp(self):
        d = Path(tempfile.mkdtemp(dir=TMP))
        self.db = d / "t.sqlite"
        shutil.copy(DBS["live"], self.db)
        self.writer = sqlite3.connect(self.db)
        self.writer.execute("PRAGMA journal_mode=WAL")          # as the capture project runs it
        self.s = Served(self.db)

    def tearDown(self):
        self.s.close()
        self.writer.close()

    def write(self, *sql):
        for statement in sql:
            self.writer.execute(*statement) if isinstance(statement, tuple) else self.writer.execute(statement)
        self.writer.commit()

    def test_an_answer_is_kept_until_the_database_changes(self):
        _, h1, first = self.s.get("/v1/state")
        _, h2, again = self.s.get("/v1/state")
        self.assertIsNone(first["club"])
        self.assertEqual(h1["ETag"], h2["ETag"])                 # the clock moved, nothing drawn did
        self.assertGreater(again["server_time"], first["server_time"])
        self.write(("INSERT OR REPLACE INTO live_state VALUES (?,?,?)",
                    ("club", json.dumps({"code": "I7", "name": "7 Iron", "set_at": "2027-01-01T00:00:00+00:00"}),
                     "2027-01-01")))
        _, h3, after = self.s.get("/v1/state")
        self.assertEqual(after["club"]["name"], "7 Iron")
        self.assertNotEqual(h3["ETag"], h1["ETag"])

    def test_a_poller_that_sends_the_etag_back_is_told_304_until_something_changed(self):
        _, h, _ = self.s.get("/v1/state")
        status, h304, body = self.s.get("/v1/state", {"If-None-Match": h["ETag"]})
        self.assertEqual((status, h304["ETag"], body), (304, h["ETag"], None))
        self.assertEqual(self.s.get("/v1/state", {"If-None-Match": '"other"'})[0], 200)
        self.write("UPDATE context_turn SET hole = 6")
        status, h2, body = self.s.get("/v1/state", {"If-None-Match": h["ETag"]})
        self.assertEqual((status, body["turn"]["hole"]), (200, 6))
        self.assertNotEqual(h2["ETag"], h["ETag"])

    def test_a_rounds_own_answers_are_kept_and_tagged_too(self):
        rid = self.s.get("/v1/state")[2]["round"]["id"]
        _, h, card = self.s.get("/v1/rounds/%s/turn" % rid)
        self.assertEqual(self.s.get("/v1/rounds/%s/turn" % rid, {"If-None-Match": h["ETag"]})[0], 304)
        self.write("UPDATE context_turn SET hole = 7")
        status, _, body = self.s.get("/v1/rounds/%s/turn" % rid, {"If-None-Match": h["ETag"]})
        self.assertEqual((status, body["turn"]["hole"]), (200, 7))

    def test_serving_never_holds_back_a_checkpoint(self):
        for _ in range(3):
            self.s.get("/v1/state")
            self.write("UPDATE context_turn SET hole = hole")
        busy, frames, done = self.writer.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
        self.assertEqual((busy, frames, done), (0, 0, 0))

    def test_a_caller_that_hangs_up_is_one_quiet_line(self):
        err = io.StringIO()
        gone = ConnectionAbortedError(10053, "gone")
        with mock.patch.object(api_server.v1, "render_state", side_effect=gone), mock.patch.object(sys, "stderr", err):
            with self.assertRaises(Exception):          # the server just closes: no 500 is sent
                urllib.request.urlopen("http://127.0.0.1:%d/v1/state" % self.s.port)
        log = err.getvalue()
        self.assertIn("went away", log)
        self.assertNotIn("internal error", log)
        self.assertNotIn("Traceback", log)

    def test_the_server_logs_a_hang_up_mid_answer_without_a_traceback(self):
        err = io.StringIO()
        with mock.patch.object(sys, "stderr", err):
            try:
                raise ConnectionAbortedError(10053, "gone")
            except ConnectionAbortedError:
                self.s.server.handle_error(None, ("127.0.0.1", 1))
        self.assertEqual(err.getvalue(), "[api] 127.0.0.1 went away" + chr(10))

    def test_a_page_may_send_the_etag_back(self):
        s = Served(self.db, app_ports=[7483])
        try:
            host = "127.0.0.1:%d" % s.port
            _, h, _ = s.get("/v1/state", {"Host": host, "Origin": "http://127.0.0.1:7483"})
            self.assertEqual(h["Access-Control-Expose-Headers"], "ETag")
            req = urllib.request.Request("http://%s/v1/state" % host, method="OPTIONS",
                                         headers={"Origin": "http://127.0.0.1:7483"})
            with urllib.request.urlopen(req) as r:
                self.assertIn("If-None-Match", r.headers["Access-Control-Allow-Headers"])
        finally:
            s.close()


if __name__ == "__main__":
    unittest.main()
