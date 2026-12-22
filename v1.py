"""The /v1 data routes: what they return, built from the projected tables.

Everything here is read-only and takes an open sqlite3 connection, so it is tested without
a server. The shapes are the contract: names carry their unit (`carry_yd`, `roll_ft`,
`distance_to_pin_m`), times are Unix epoch seconds as floats (UTC), ids are the UUIDs that
bay-capture's mcp/identity.py keeps stable across a replay. Never put a
`shots.id` or a `round_id` in a response: they change when the projections are rebuilt.

Fields that need an optional capture (club data from the wire, lie and wind from the
screen) are null when it was not captured, never absent.
"""
import base64
import hashlib
import json
from datetime import datetime, timedelta, timezone

API_VERSION = "1"
DEFAULT_LIMIT = 100
MAX_LIMIT = 500
SYNTHETIC_GRACE = timedelta(minutes=2)   # a bot pings every minute while connected


class ApiError(Exception):
    def __init__(self, status, code, message):
        super().__init__(message)
        self.status, self.code, self.message = status, code, message


# -- small helpers -------------------------------------------------------------------

def epoch(iso):
    """A UTC ISO string from the projections as Unix seconds, or None."""
    if not iso:
        return None
    try:
        t = datetime.fromisoformat(iso)
    except ValueError:
        return None
    return (t if t.tzinfo else t.replace(tzinfo=timezone.utc)).timestamp()


def _t(iso):
    e = epoch(iso)
    return None if e is None else datetime.fromtimestamp(e, timezone.utc)


def _round(v, nd=3):
    return None if v is None else round(v, nd)


def _xyz(x, y, z):
    return None if x is None or y is None or z is None else {"x": x, "y": y, "z": z}


def encode_cursor(obj):
    return base64.urlsafe_b64encode(json.dumps(obj).encode()).decode().rstrip("=")


def decode_cursor(text):
    try:
        c = json.loads(base64.urlsafe_b64decode(text + "=" * (-len(text) % 4)))
        if isinstance(c, dict):
            return c
    except (ValueError, TypeError):
        pass
    raise ApiError(400, "bad_cursor", "The 'after' cursor is not one this API issued.")


def int_param(params, key):
    v = params.get(key, [None])[0]
    if v is None or v == "":
        return None
    try:
        return int(v)
    except ValueError:
        raise ApiError(400, "bad_parameter", "'%s' must be an integer." % key)


def limit_param(params):
    n = int_param(params, "limit")
    if n is None:
        return DEFAULT_LIMIT
    if not 1 <= n <= MAX_LIMIT:
        raise ApiError(400, "bad_parameter", "'limit' must be between 1 and %d." % MAX_LIMIT)
    return n


def _has_table(cur, name):
    return cur.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None


def _require_ids(cur):
    if not (_has_table(cur, "uid_index") and _has_table(cur, "entity_uids")):
        raise ApiError(503, "ids_not_ready",
                       "The database has no stable ids yet: run bay-capture's projector "
                       "(a version with mcp/identity.py) over it.")


# -- synthetic (robot) rounds ----------------------------------------------------------

def _synthetic_sessions(cur, rounds):
    """The swing-bot sessions that may overlap any of `rounds` (rows with started_at and ended_at), as
    stored. The table gains a session for every bot shot, so only those near the rounds' times are read:
    the filter compares the stored text a day wide, which no difference of format within a day defeats,
    and _windows then decides exactly."""
    starts = [r["started_at"] for r in rounds if r["started_at"]]
    if not starts or not _has_table(cur, "synthetic_sessions"):
        return []
    first = _t(min(starts))
    if first is None:
        return cur.execute("SELECT started_at, last_seen, ended_at FROM synthetic_sessions").fetchall()
    ends = [r["ended_at"] for r in rounds]
    last = None if None in ends else _t(max(ends))
    day = timedelta(days=1)
    return cur.execute(
        "SELECT started_at, last_seen, ended_at FROM synthetic_sessions "
        "WHERE COALESCE(ended_at, last_seen, started_at) >= ? AND (? IS NULL OR started_at <= ?)",
        ((first - day).isoformat(), last and (last + day).isoformat(), last and (last + day).isoformat())).fetchall()


def _windows(sessions, now):
    """[(start, end)] of the sessions: an open one lasts until now, or SYNTHETIC_GRACE after it was last seen."""
    out = []
    for started, seen, ended in sessions:
        a = _t(started)
        if a is None:
            continue
        end = _t(ended) or min(now, (_t(seen) or a) + SYNTHETIC_GRACE)
        out.append((a, end))
    return out


def _round_sessions(cur, r):
    """For one round: whether a finished bot session overlaps it, and the sessions still open (rows), whose
    overlap depends on the time. Read in SQL, so the thousands of finished sessions are never parsed here."""
    if not r["started_at"] or not _has_table(cur, "synthetic_sessions"):
        return False, []
    first = _t(r["started_at"])
    if first is None:
        return False, []
    last = _t(r["ended_at"])
    # The table has no index to help. Newest first, so the first match ends the search in a bot's round.
    closed = cur.execute(
        "SELECT 1 FROM synthetic_sessions WHERE ended_at IS NOT NULL AND ended_at >= ? "
        "AND julianday(ended_at) >= julianday(?) AND (? IS NULL OR julianday(started_at) <= julianday(?)) "
        "ORDER BY id DESC LIMIT 1",
        ((first - timedelta(days=1)).isoformat(), first.isoformat(), last and last.isoformat(),
         last and last.isoformat())).fetchone() is not None
    still_open = cur.execute("SELECT started_at, last_seen, ended_at FROM synthetic_sessions "
                             "WHERE ended_at IS NULL").fetchall()
    return closed, still_open


def _synthetic_windows(cur, rounds):
    return _windows(_synthetic_sessions(cur, rounds), datetime.now(timezone.utc))


def _is_synthetic(windows, started, ended, now=None):
    a, b = _t(started), _t(ended) or now or datetime.now(timezone.utc)
    return bool(a) and any(ws <= b and a <= we for ws, we in windows)


# -- rounds ----------------------------------------------------------------------------

def _players(cur, round_id):
    """Everyone named for the round or with a shot in it; `name` is null when nothing named them."""
    return [{"index": r[0], "name": r[1]} for r in cur.execute(
        "SELECT p.idx, n.name FROM (SELECT player_index AS idx FROM round_players WHERE round_id = ? "
        "UNION SELECT player FROM shots WHERE round_id = ? AND player IS NOT NULL) p "
        "LEFT JOIN round_players n ON n.round_id = ? AND n.player_index = p.idx ORDER BY p.idx",
        (round_id, round_id, round_id))]


def _course_name(cur, slug, version):
    """The name GSPro shows for the course: from the version of its files the round was played on,
    else from the newest version captured. None when none was."""
    if not slug or not _has_table(cur, "course_versions"):
        return None
    row = cur.execute(
        "SELECT display_name FROM course_versions WHERE course = ? COLLATE NOCASE AND display_name IS NOT NULL "
        "AND display_name != '' ORDER BY (course_version IS ?) DESC, rowid DESC LIMIT 1", (slug, version)).fetchone()
    return row[0] if row else None


def _round_obj(cur, r, windows, now=None):
    return {
        "id": r["uid"],
        "course": r["course"],
        "course_name": _course_name(cur, r["course"], r["course_version"]),
        "started_at": epoch(r["started_at"]),
        "ended_at": epoch(r["ended_at"]),
        "in_progress": r["ended_at"] is None,
        "gspro_version": r["gspro_version"],
        "course_version": r["course_version"],
        "players": _players(cur, r["round_id"]),
        "shot_count": r["shot_count"],
        "holes_played": r["holes_played"],
        "synthetic": _is_synthetic(windows, r["started_at"], r["ended_at"], now),
    }


_ROUND_SELECT = (
    "SELECT r.round_id, r.course, r.started_at, r.ended_at, r.gspro_version, r.course_version, u.uid, "
    "(SELECT COUNT(*) FROM shots s WHERE s.round_id = r.round_id) AS shot_count, "
    "(SELECT COUNT(DISTINCT hole) FROM shots s WHERE s.round_id = r.round_id) AS holes_played "
    "FROM rounds r JOIN uid_index u ON u.kind='round' AND u.row_id = r.round_id ")


def list_rounds(cur, params):
    _require_ids(cur)
    limit = limit_param(params)
    after = params.get("after", [None])[0]
    sql, args = _ROUND_SELECT, []
    if after:
        c = decode_cursor(after)
        sql += "WHERE (r.started_at < ? OR (r.started_at = ? AND r.round_id < ?)) "
        args += [c.get("t"), c.get("t"), c.get("r")]
    sql += "ORDER BY r.started_at DESC, r.round_id DESC LIMIT ?"
    rows = cur.execute(sql, args + [limit + 1]).fetchall()
    more = len(rows) > limit
    rows = rows[:limit]
    windows = _synthetic_windows(cur, rows)
    data = [_round_obj(cur, r, windows) for r in rows]
    nxt = encode_cursor({"t": rows[-1]["started_at"], "r": rows[-1]["round_id"]}) if more else None
    return {"data": data, "next": nxt}


def _round_row(cur, uid):
    _require_ids(cur)
    r = cur.execute(_ROUND_SELECT + "WHERE u.uid = ?", (uid,)).fetchone()
    if r is None:
        raise ApiError(404, "not_found", "No round with that id.")
    return r


def get_round(cur, uid):
    r = _round_row(cur, uid)
    out = _round_obj(cur, r, [])
    closed, sessions = _round_sessions(cur, r)
    now = datetime.now(timezone.utc)
    out["synthetic"] = closed or _is_synthetic(_windows(sessions, now), r["started_at"], r["ended_at"], now)
    out["holes"] = [{
        "hole": h["hole"], "par": h["par"], "handicap_index": h["handicap_index"],
        "tee": _xyz(h["tee_x"], h["tee_y"], h["tee_z"]),
        "pin": _xyz(h["pin_x"], h["pin_y"], h["pin_z"]),
    } for h in cur.execute("SELECT * FROM round_holes WHERE round_id=? ORDER BY hole", (r["round_id"],))]
    out["teams"] = [{"player": t[0], "team": t[1]} for t in cur.execute(
        "SELECT player, team FROM round_teams WHERE round_id=? ORDER BY player", (r["round_id"],))]
    return out


# -- a hole, as the course was when the round was played -----------------------------------------

HAZARD_REACH_M = 80     # a hazard is given with a hole when it comes this close to the green's centre


def _position(r):
    return {"x": r["x"], "y": r["y"], "z": r["z"]}


def get_hole(cur, uid, hole):
    """One hole of a round: par, and the tees, aim points, green, pins and nearby hazards of the course
    version the round was played on. The course parts are empty when its files were not captured."""
    r = _round_row(cur, uid)
    rid, version = r["round_id"], r["course_version"]
    own = cur.execute("SELECT par, handicap_index FROM round_holes WHERE round_id=? AND hole=?",
                      (rid, hole)).fetchone()
    course = None
    tees, pins = [], []
    if version and _has_table(cur, "course_tees"):
        course = cur.execute("SELECT par, handicap_index FROM course_holes WHERE course_version=? AND hole=?",
                             (version, hole)).fetchone()
        tees = cur.execute("SELECT tee_type, kind, x, y, z FROM course_tees WHERE course_version=? AND hole=? "
                           "AND x IS NOT NULL ORDER BY rowid", (version, hole)).fetchall()
        pins = cur.execute("SELECT day, x, y, z FROM course_pins WHERE course_version=? AND hole=? ORDER BY rowid",
                           (version, hole)).fetchall()
    played = cur.execute("SELECT 1 FROM shots WHERE round_id=? AND hole=? LIMIT 1", (rid, hole)).fetchone()
    if not (own or course or tees or pins or played):
        raise ApiError(404, "not_found", "The round has no such hole.")

    def first(key):
        return next((row[key] for row in (own, course) if row and row[key] is not None), None)

    chosen = None
    if _has_table(cur, "context_round_course"):
        chosen = cur.execute("SELECT tee_box, pin_day FROM context_round_course WHERE round_uid=?", (uid,)).fetchone()
    tee_box, pin_day = (chosen["tee_box"], chosen["pin_day"]) if chosen else (None, None)
    points = {t["kind"]: _position(t) for t in tees if t["kind"] != "tee"}
    green = points.get("green_center")
    hazards = []
    if green and _has_table(cur, "course_hazards"):
        outlines = {}
        for h in cur.execute("SELECT hazard, island_green, x, z FROM course_hazards WHERE course_version=? "
                             "ORDER BY hazard, point", (version,)):
            outlines.setdefault((h["hazard"], bool(h["island_green"])), []).append({"x": h["x"], "z": h["z"]})
        hazards = [{"island_green": island, "outline": outline}
                   for (_, island), outline in sorted(outlines.items())
                   if any(abs(p["x"] - green["x"]) <= HAZARD_REACH_M and abs(p["z"] - green["z"]) <= HAZARD_REACH_M
                          for p in outline)]
    return {
        "round_id": uid,
        "hole": hole,
        "par": first("par"),
        "handicap_index": first("handicap_index"),
        "tee_box": tee_box,
        "pin_day": pin_day,
        "tees": [{"name": t["tee_type"], "position": _position(t)} for t in tees if t["kind"] == "tee"],
        "aim_points": [points[k] for k in ("aim1", "aim2") if k in points],
        "green_center": green,
        "pins": [{"day": p["day"], "position": _position(p),
                  "active": None if pin_day is None else p["day"] == pin_day} for p in pins],
        "hazards": hazards,
    }


# -- shots -----------------------------------------------------------------------------

# One round's shots with everything joined. The window function numbers each player's
# shots per hole over the whole round, so the outer filters cannot change shot_in_hole.
_SHOTS_OF_ROUND = (
    "SELECT * FROM ("
    "SELECT s.*, su.uid AS uid, ru.uid AS round_uid, "
    "ROW_NUMBER() OVER (PARTITION BY s.player, s.hole ORDER BY s.id) AS shot_in_hole, "
    "c.lie_status, c.up_deg, c.right_deg, c.wind_status, c.wind_speed, c.wind_unit, c.wind_dir_deg, "
    "p.name AS player_name "
    "FROM shots s "
    "JOIN uid_index su ON su.kind='shot' AND su.row_id = s.id "
    "JOIN uid_index ru ON ru.kind='round' AND ru.row_id = s.round_id "
    "LEFT JOIN shot_conditions c ON c.shot_id = s.id "
    "LEFT JOIN round_players p ON p.round_id = s.round_id AND p.player_index = s.player "
    "WHERE s.round_id = ?) ")


def _shots_of_round(cur):
    """_SHOTS_OF_ROUND, with where the slope came from on a database whose capture records it."""
    if any(r["name"] == "lie_source" for r in cur.execute("PRAGMA table_info(shot_conditions)").fetchall()):
        return _SHOTS_OF_ROUND.replace("c.lie_status, ", "c.lie_status, c.lie_source, ")
    return _SHOTS_OF_ROUND.replace("c.lie_status, ", "c.lie_status, NULL AS lie_source, ")


def _one_shot(cur, shot_id):
    """One shot as _SHOTS_OF_ROUND gives it, numbered in its hole by counting rather than by numbering
    every shot of the round."""
    sql = (_shots_of_round(cur).replace(
        "ROW_NUMBER() OVER (PARTITION BY s.player, s.hole ORDER BY s.id) AS shot_in_hole",
        "(SELECT COUNT(*) FROM shots x WHERE x.round_id = s.round_id AND x.player IS s.player "
        "AND x.hole IS s.hole AND x.id <= s.id) AS shot_in_hole")
        .replace("WHERE s.round_id = ?) ", "WHERE s.id = ?) "))
    return cur.execute(sql, (shot_id,)).fetchone()


def _resting(cur, round_uid, shot_uid=None):
    """{shot uid: where it came to rest}, as bay-rules stored it: the round's shots, or one."""
    if not _has_table(cur, "context_shot_lies"):
        return {}
    if shot_uid is not None:
        return {r[0]: r[1] for r in cur.execute(
            "SELECT shot_uid, resting_surface FROM context_shot_lies WHERE round_uid=? AND shot_uid=?",
            (round_uid, shot_uid))}
    return {r[0]: r[1] for r in cur.execute(
        "SELECT shot_uid, resting_surface FROM context_shot_lies WHERE round_uid=?", (round_uid,))}


def _shot_obj(s, resting):
    has_club = any(s[k] is not None for k in ("club_name", "club_speed", "club_path"))
    has_conditions = s["lie_status"] is not None or s["wind_status"] is not None
    return {
        "id": s["uid"],
        "round_id": s["round_uid"],
        "player": s["player"],
        "player_name": s["player_name"],
        "hole": s["hole"],
        "shot_in_hole": s["shot_in_hole"],
        "running_score": s["score"],
        "fired_at": epoch(s["fired_at"]),
        "recorded_at": epoch(s["created_at"]),
        "launch": {
            "ball_speed_mph": s["launch_speed"],
            "vla_deg": s["vla"],
            "hla_deg": s["hla"],
            "total_spin_rpm": s["total_spin"],
            "spin_axis_deg": s["spin_axis"],
        },
        "result": {
            "carry_yd": s["carry"],
            "roll_ft": s["roll_ft"],
            "distance_to_pin_m": _round(s["distance_to_pin"], 4),
            "first_bounce_surface": s["surface"],
            "resting_surface": resting.get(s["uid"]),
            "position": _xyz(s["x"], s["y"], s["z"]),
            "holed": bool(s["holed"]),
            "on_green": bool(s["on_green"]),
            "holeout_message": s["holeout_message"],
            "putt": bool(s["putt"]),
            "hazard": bool(s["hazard"]),
            "water": bool(s["hazard_water"]),
            "mulligan": bool(s["mulligan"]),
        },
        "club": ({"name": s["club_name"], "speed_mph": s["club_speed"], "path_deg": s["club_path"]}
                 if has_club else None),
        "conditions": ({
            "lie": {"status": s["lie_status"], "up_deg": s["up_deg"], "right_deg": s["right_deg"],
                    "source": s["lie_source"] or (None if s["up_deg"] is None else "screen")},
            "wind": {"status": s["wind_status"], "speed": s["wind_speed"], "unit": s["wind_unit"],
                     "direction_deg": s["wind_dir_deg"]},
        } if has_conditions else None),
    }


def list_round_shots(cur, uid, params):
    r = _round_row(cur, uid)
    limit = limit_param(params)
    where, args = [], [r["round_id"]]
    for key in ("player", "hole"):
        v = int_param(params, key)
        if v is not None:
            where.append("%s = ?" % key)
            args.append(v)
    order = params.get("order", ["asc"])[0]
    if order not in ("asc", "desc"):
        raise ApiError(400, "bad_parameter", "'order' is 'asc' or 'desc'.")
    after = params.get("after", [None])[0]
    if after:
        where.append("id > ?" if order == "asc" else "id < ?")
        args.append(decode_cursor(after).get("i"))
    sql = (_shots_of_round(cur) + ("WHERE " + " AND ".join(where) + " " if where else "")
           + "ORDER BY id %s LIMIT ?" % order.upper())
    rows = cur.execute(sql, args + [limit + 1]).fetchall()
    more = len(rows) > limit
    rows = rows[:limit]
    nxt = encode_cursor({"i": rows[-1]["id"]}) if more else None
    resting = _resting(cur, uid)
    return {"data": [_shot_obj(s, resting) for s in rows], "next": nxt}


def get_shot(cur, uid):
    _require_ids(cur)
    row = cur.execute("SELECT row_id FROM uid_index WHERE kind='shot' AND uid=?", (uid,)).fetchone()
    shot = cur.execute("SELECT id, round_id FROM shots WHERE id=?", (row[0],)).fetchone() if row else None
    if shot is None:
        raise ApiError(404, "not_found", "No shot with that id.")
    s = _one_shot(cur, shot["id"])
    if s is None:
        raise ApiError(404, "not_found", "No shot with that id.")
    return _shot_obj(s, _resting(cur, s["round_uid"]))


# -- scorecard (derived by bay-rules) ----------------------------------------------

def get_scorecard(cur, uid):
    """A round's scorecard, as bay-rules computed it. This API never applies the scoring
    rules itself: it serves the rows."""
    r = _round_row(cur, uid)
    if not _has_table(cur, "context_rounds"):
        raise ApiError(503, "context_not_ready",
                       "No scorecards yet: run bay-rules's service over the database.")
    meta = cur.execute("SELECT computed_at FROM context_rounds WHERE round_uid=?", (uid,)).fetchone()
    if meta is None:
        raise ApiError(503, "context_not_ready", "This round's scorecard has not been computed yet.")
    totals = {t["player"]: t for t in cur.execute(
        "SELECT * FROM context_totals WHERE round_uid=?", (uid,))}
    holes = {}
    for h in cur.execute("SELECT * FROM context_scorecard WHERE round_uid=? ORDER BY player, hole", (uid,)):
        holes.setdefault(h["player"], []).append({
            "hole": h["hole"], "par": h["par"], "strokes": h["strokes"], "to_par": h["to_par"],
            "conceded": bool(h["conceded"]), "in_progress": bool(h["in_progress"]), "team": h["team"]})
    names = {p["index"]: p["name"] for p in _players(cur, r["round_id"])}
    return {
        "round_id": uid,
        "computed_at": epoch(meta["computed_at"]),
        "holes": [{"hole": h["hole"], "par": h["par"]} for h in cur.execute(
            "SELECT hole, par FROM context_holes WHERE round_uid=? ORDER BY hole", (uid,))],
        "holes_completed": [h[0] for h in cur.execute(
            "SELECT DISTINCT hole FROM hole_events WHERE round_id=? ORDER BY hole", (r["round_id"],))],
        "players": [{
            "index": p,
            "name": names.get(p),
            "holes": holes.get(p, []),
            "totals": {"holes_finished": totals[p]["holes_finished"], "strokes": totals[p]["strokes"],
                       "to_par": totals[p]["to_par"]} if p in totals else None,
        } for p in sorted(set(holes) | set(totals))],
        "teams": _teams(cur, uid),
    }


def get_handicaps(cur, uid):
    """A round's handicap strokes (pops) and net scores, as bay-rules computed them. Nothing is worked
    out here. `players` is empty in a scramble, and lists a player with `hcp` null when nothing is known
    of their handicap."""
    r = _round_row(cur, uid)
    if not _has_table(cur, "context_rounds"):
        raise ApiError(503, "context_not_ready",
                       "No scorecards yet: run bay-rules's service over the database.")
    meta = cur.execute("SELECT computed_at FROM context_rounds WHERE round_uid=?", (uid,)).fetchone()
    if meta is None or not _has_table(cur, "context_handicaps"):
        raise ApiError(503, "context_not_ready", "This round's handicaps have not been computed yet.")
    flag = cur.execute("SELECT gspro_counts FROM context_round_handicap WHERE round_uid=?", (uid,)).fetchone()
    names = {p["index"]: p["name"] for p in _players(cur, r["round_id"])}
    pops = {}
    for h in cur.execute("SELECT * FROM context_pops WHERE round_uid=? ORDER BY player, hole", (uid,)):
        pops.setdefault(h["player"], []).append({
            "hole": h["hole"], "pops": h["pops"], "gspro_pops": h["gspro_pops"], "source": h["source"],
            "net": h["net"]})
    return {
        "round_id": uid,
        "computed_at": epoch(meta["computed_at"]),
        "gspro_counts": bool(flag["gspro_counts"]) if flag else False,
        "players": [{
            "index": p["player"], "name": names.get(p["player"]), "hcp": p["hcp"], "source": p["source"],
            "net_strokes": p["net_strokes"], "net_to_par": p["net_to_par"], "net_holes": p["net_holes"],
            "holes": pops.get(p["player"], []),
        } for p in cur.execute("SELECT * FROM context_handicaps WHERE round_uid=? ORDER BY player", (uid,))],
    }


def _teams(cur, uid):
    """A scramble's teams as bay-rules stored them: members, the team's score on each hole, and how
    many of each member's balls it played. None outside a scramble."""
    members = {}
    for m in cur.execute("SELECT player, team FROM context_teams WHERE round_uid=? ORDER BY player", (uid,)):
        members.setdefault(m["team"], []).append(m["player"])
    if not members:
        return None
    return [{
        "team": team,
        "players": members[team],
        "holes": [{"hole": h["hole"], "par": h["par"], "strokes": h["strokes"], "to_par": h["to_par"],
                   "conceded": bool(h["conceded"]), "in_progress": bool(h["in_progress"])}
                  for h in cur.execute("SELECT * FROM context_team_scores WHERE round_uid=? AND team=? "
                                       "ORDER BY hole", (uid, team))],
        "balls_used": [{"player": b["player"], "hole": b["hole"], "balls": b["balls"]} for b in cur.execute(
            "SELECT b.player, b.hole, b.balls FROM context_balls_used b JOIN context_teams t "
            "ON t.round_uid = b.round_uid AND t.player = b.player WHERE b.round_uid=? AND t.team=? "
            "ORDER BY b.hole, b.player", (uid, team))],
    } for team in sorted(members)]


def get_stats(cur, uid):
    """A round's skins and statistics, as bay-rules computed them."""
    r = _round_row(cur, uid)
    if not _has_table(cur, "context_round_stats"):
        raise ApiError(503, "context_not_ready",
                       "No statistics yet: run bay-rules's service over the database.")
    meta = cur.execute("SELECT computed_at FROM context_rounds WHERE round_uid=?", (uid,)).fetchone()
    head = cur.execute("SELECT * FROM context_round_stats WHERE round_uid=?", (uid,)).fetchone()
    if meta is None or head is None:
        raise ApiError(503, "context_not_ready", "This round's statistics have not been computed yet.")
    names = {p["index"]: p["name"] for p in _players(cur, r["round_id"])}
    skins = {s["player"]: s["skins_won"] for s in cur.execute(
        "SELECT player, skins_won FROM context_skins WHERE round_uid=?", (uid,))}
    winners = [{"hole": w["hole"], "winner": w["winner"], "winner_is_team": bool(w["winner_is_team"])}
               for w in cur.execute("SELECT * FROM context_hole_winners WHERE round_uid=? ORDER BY hole", (uid,))]
    prox = {}
    for x in cur.execute("SELECT * FROM context_proximity WHERE round_uid=? ORDER BY player, band_from_yd", (uid,)):
        prox.setdefault(x["player"], []).append({
            "from_yd": x["band_from_yd"], "to_yd": x["band_to_yd"], "average_left_m": x["average_left_m"],
            "shots": x["shots"]})
    players = [{
        "index": p["player"], "name": names.get(p["player"]),
        "skins_won": skins.get(p["player"], 0),
        "gir": p["gir"], "fir": p["fir"], "putts": p["putts"],
        "longest_drive_yd": p["longest_drive_yd"],
        "sand": {"opportunities": p["sand_opportunities"], "saves": p["sand_saves"]},
        "proximity": prox.get(p["player"], []),
    } for p in cur.execute("SELECT * FROM context_player_stats WHERE round_uid=? ORDER BY player", (uid,))]
    ctp = {}
    for c in cur.execute("SELECT * FROM context_ctp WHERE round_uid=? ORDER BY hole, rank", (uid,)):
        ctp.setdefault(c["hole"], []).append({"rank": c["rank"], "player": c["player"],
                                              "distance_to_pin_m": c["distance_to_pin_m"]})
    return {
        "round_id": uid,
        "computed_at": epoch(meta["computed_at"]),
        "skins": {"pending": head["skins_pending"], "holes": winners},
        "team_skins": ([{"team": t["team"], "skins_won": t["skins_won"]} for t in cur.execute(
            "SELECT team, skins_won FROM context_team_skins WHERE round_uid=? ORDER BY team", (uid,))]
            or None),
        "fir_eligible": head["fir_eligible"],
        "players": players,
        "closest_to_pin": [{"hole": h, "entries": e} for h, e in sorted(ctp.items())],
    }


def get_turn(cur, uid):
    """The turn in play for a round, as bay-rules computed it: who is up, from how far, who is next.
    `turn` is null once the round has ended, or when nobody is up yet. `source` says who named the player,
    hole and stroke ("feed": GSPro's event stream; "log"), `penalty` the one whose relief is not chosen."""
    r = _round_row(cur, uid)
    if not _has_table(cur, "context_turn"):
        raise ApiError(503, "context_not_ready",
                       "No turn state yet: run bay-rules's service over the database.")
    meta = cur.execute("SELECT computed_at FROM context_rounds WHERE round_uid=?", (uid,)).fetchone()
    if meta is None:
        raise ApiError(503, "context_not_ready", "This round's turn has not been computed yet.")
    t = cur.execute("SELECT * FROM context_turn WHERE round_uid=?", (uid,)).fetchone()
    out = {"round_id": uid, "computed_at": epoch(meta["computed_at"]), "turn": None}
    if t is None:
        return out
    names = {p["index"]: p["name"] for p in _players(cur, r["round_id"])}
    # A player with no stored name still has a label in the turn: bay-rules named them "Player N".
    label = lambda p: names.get(p) or "Player %d" % (p + 1)  # noqa: E731
    # A database bay-rules last wrote before it took the turn from GSPro's event stream has no source column
    streamed = "source" in t.keys()
    out["turn"] = {
        "source": t["source"] if streamed else "log",
        "penalty": ({"kind": t["penalty"], "since": t["penalty_since"]} if streamed and t["penalty"] else None),
        "hole": t["hole"], "par": t["par"], "rotation": t["rotation"],
        "player": {"index": t["player"], "name": label(t["player"])},
        "on_tee": bool(t["on_tee"]), "on_green": bool(t["on_green"]),
        "lie": t["lie"], "shot_number": t["shot_number"], "to_par": t["to_par"],
        "tee_box": t["tee_box"], "pin_day": t["pin_day"],
        "distance": {"to_pin_m": t["distance_m"], "to_pin_yd": t["distance_yd"],
                     "hole_flat_yd": t["flat_yd"], "elevation_to_pin_yd": t["elevation_yd"]},
        "order": [{"index": o["player"], "name": label(o["player"]), "done": bool(o["done"])}
                  for o in cur.execute("SELECT * FROM context_turn_order WHERE round_uid=? ORDER BY position",
                                       (uid,))],
        "next_up": ({"index": t["next_up_player"], "name": label(t["next_up_player"]), "hole": t["next_up_hole"]}
                    if t["next_up_player"] is not None else None),
    }
    return out


def get_pace(cur, uid):
    """Pace of play per player, as bay-rules computed it."""
    r = _round_row(cur, uid)
    if not _has_table(cur, "context_pace"):
        raise ApiError(503, "context_not_ready", "No pace of play yet: run bay-rules's service over the database.")
    meta = cur.execute("SELECT computed_at FROM context_rounds WHERE round_uid=?", (uid,)).fetchone()
    if meta is None:
        raise ApiError(503, "context_not_ready", "This round's pace has not been computed yet.")
    names = {p["index"]: p["name"] for p in _players(cur, r["round_id"])}
    return {
        "round_id": uid,
        "computed_at": epoch(meta["computed_at"]),
        "players": [{
            "index": p["player"], "name": names.get(p["player"]),
            "avg_prep_s": p["avg_prep_s"], "max_prep_s": p["max_prep_s"], "total_prep_s": p["total_prep_s"],
            "shots_timed": p["shots_timed"], "last_fired_at": epoch(p["last_fired_at"]),
        } for p in cur.execute("SELECT * FROM context_pace WHERE round_uid=? ORDER BY player", (uid,))],
    }


# -- the present ------------------------------------------------------------------------

# The round in play: the one with the latest shot, else the latest started. Only the rounds of the newest
# RECENT_SHOTS shots and the newest RECENT_ROUNDS rounds are weighed: shots are numbered in the order they
# are stored, which strays from their created_at by a minute at most, and reading every round's shots
# took most of a /v1/state.
RECENT_SHOTS = 2000
RECENT_ROUNDS = 5
_CURRENT_ROUND = ("SELECT u.uid FROM rounds r JOIN uid_index u ON u.kind='round' AND u.row_id = r.round_id "
                  "LEFT JOIN shots s ON s.round_id = r.round_id "
                  "WHERE r.round_id IN (SELECT round_id FROM shots WHERE id > (SELECT MAX(id) FROM shots) - %d "
                  "UNION SELECT round_id FROM (SELECT round_id FROM rounds ORDER BY started_at DESC LIMIT %d)) "
                  "GROUP BY r.round_id ORDER BY COALESCE(MAX(s.created_at), r.started_at) DESC LIMIT 1"
                  % (RECENT_SHOTS, RECENT_ROUNDS))


def _live(cur):
    if not _has_table(cur, "live_state"):
        return {}
    return {r["key"]: json.loads(r["value"]) for r in cur.execute("SELECT key, value FROM live_state")}


def _screen(stored, now, names):
    """A lie or wind reading as served: null when never read. `names` maps response key to stored key.
    A carried value past the time the capture project gave it is left out."""
    if stored is None:
        return None
    values, expires = stored["values"], epoch(stored["expires_at"])
    if values is None or (expires is not None and now > expires):
        values = {}
    seen = epoch(stored["value_at"]) if values else None
    return {"status": stored["status"], **{out: values.get(key) for out, key in names.items()},
            "age_s": None if seen is None else round(max(0.0, now - seen), 2)}


def _dialog(cur, round_id, live):
    """The GSPro dialog waiting on a tap in a round in progress, or None."""
    if _has_table(cur, "screen_prompts"):
        p = cur.execute("SELECT kind, player, hole, opened_at FROM screen_prompts WHERE round_id=? "
                        "AND closed_at IS NULL ORDER BY id DESC LIMIT 1", (round_id,)).fetchone()
        if p:
            return {"kind": p["kind"], "player": p["player"], "hole": p["hole"],
                    "opened_at": epoch(p["opened_at"]), "inferred": False}
    menu = live.get("menu")
    if menu:
        return {"kind": menu["kind"], "player": None, "hole": None, "opened_at": epoch(menu["since"]),
                "inferred": True}
    return None


def state_parts(cur):
    """Everything /v1/state reads from the database, for render_state. Only the round in play is read.
    The parts stay right until the database changes, so the server keeps them until it does."""
    _require_ids(cur)
    live = _live(cur)
    parts = {"live": live, "round": None, "bot_played": False, "sessions": [], "started_at": None, "ended_at": None,
             "turn": None, "turn_ready": False, "last_shot": None, "dialog": None}
    row = cur.execute(_CURRENT_ROUND).fetchone()
    if row is None:
        return parts
    uid = row["uid"]
    r = _round_row(cur, uid)
    parts["round"] = _round_obj(cur, r, [])         # `synthetic` is decided at render time
    parts["bot_played"], parts["sessions"] = _round_sessions(cur, r)
    parts["started_at"], parts["ended_at"] = r["started_at"], r["ended_at"]
    last = cur.execute("SELECT id FROM shots WHERE round_id=? ORDER BY id DESC LIMIT 1", (r["round_id"],)).fetchone()
    if last:
        s = _one_shot(cur, last["id"])
        parts["last_shot"] = _shot_obj(s, _resting(cur, uid, s["uid"])) if s else None
    try:
        parts["turn"] = get_turn(cur, uid)["turn"]
        parts["turn_ready"] = True
    except ApiError as e:
        if e.code != "context_not_ready":
            raise
    if r["ended_at"] is None:
        parts["dialog"] = _dialog(cur, r["round_id"], live)
    else:
        parts["turn"] = None      # a turn computed before the end is no turn now
    return parts


def render_state(parts, now=None):
    """The /v1/state answer from state_parts at `now` (epoch seconds): the clock, the age of the screen
    readings, a carried reading past its time and whether a bot was playing all depend on the time."""
    now = datetime.now(timezone.utc).timestamp() if now is None else now
    live = parts["live"]
    lie = _screen(live.get("lie"), now, {"up_deg": "up_deg", "right_deg": "right_deg"})
    if lie is not None:     # "streamer": GSPro's own event stream; else read off the screen
        lie["source"] = None if lie["up_deg"] is None else live["lie"].get("source", "screen")
    out = {"server_time": now, "round": None, "turn": parts["turn"], "turn_ready": parts["turn_ready"],
           "last_shot": parts["last_shot"],
           "screen": {"lie": lie,
                      "wind": _screen(live.get("wind"), now, {"speed": "wind_speed", "unit": "wind_unit",
                                                              "direction_deg": "wind_dir_deg"})},
           "club": None, "dialog": parts["dialog"]}
    club = live.get("club")
    if club:
        out["club"] = {"code": club["code"], "name": club["name"], "set_at": epoch(club["set_at"])}
    if parts["round"] is not None:
        at = datetime.fromtimestamp(now, timezone.utc)
        out["round"] = dict(parts["round"], synthetic=parts["bot_played"] or _is_synthetic(
            _windows(parts["sessions"], at), parts["started_at"], parts["ended_at"], at))
    return out


def state_etag(body):
    """A validator for a /v1/state answer that ignores what moves with the clock alone (server_time and
    the readings' age_s), so a poller is told 304 until something it would draw has changed."""
    screen = {k: (None if v is None else dict(v, age_s=None)) for k, v in body["screen"].items()}
    return etag(dict(body, server_time=None, screen=screen))


def etag(body):
    """An ETag for a JSON body: the same body always gives the same tag."""
    text = json.dumps(body, sort_keys=True, separators=(",", ":")).encode()
    return '"%s"' % hashlib.sha1(text).hexdigest()[:24]


def get_state(cur):
    """What is happening now, in one answer: the current round, the turn, the last shot, and what
    GSPro shows. Everything is read as stored; a part whose source has not run is null."""
    return render_state(state_parts(cur))


# -- events (derived by bay-rules) ---------------------------------------------------

def event_obj(r):
    return {"seq": r["seq"], "type": r["kind"], "at": r["at"], "round_id": r["round_uid"],
            "data": json.loads(r["data"])}


def require_events(cur):
    if not _has_table(cur, "context_events"):
        raise ApiError(503, "context_not_ready", "No events yet: run bay-rules's service over the database.")


def latest_event_seq(cur):
    return cur.execute("SELECT COALESCE(MAX(seq), 0) FROM context_events").fetchone()[0]


def events_after(cur, since, limit):
    return [event_obj(r) for r in cur.execute(
        "SELECT * FROM context_events WHERE seq > ? ORDER BY seq LIMIT ?", (since, limit))]


def list_events(cur, params):
    """One page of the event log after `since` (default 0: from the beginning). `next` is the seq to
    pass back as `since`; `latest` is the newest seq there is."""
    require_events(cur)
    limit = limit_param(params)
    since = int_param(params, "since") or 0
    if since < 0:
        raise ApiError(400, "bad_parameter", "'since' must not be negative.")
    data = events_after(cur, since, limit)
    return {"data": data, "next": data[-1]["seq"] if data else since, "latest": latest_event_seq(cur)}


# -- health ----------------------------------------------------------------------------

def health(cur, verified):
    count = lambda sql: cur.execute(sql).fetchone()[0]  # noqa: E731
    rounds = count("SELECT COUNT(*) FROM rounds")
    shots = count("SELECT COUNT(*) FROM shots")
    ids_ready = _has_table(cur, "uid_index")
    indexed = count("SELECT COUNT(*) FROM uid_index WHERE kind='shot'") if ids_ready else 0
    versions = [r[0] for r in cur.execute(
        "SELECT gspro_version FROM rounds WHERE gspro_version IS NOT NULL "
        "GROUP BY gspro_version ORDER BY MIN(started_at)")]
    latest = versions[-1] if versions else None
    if latest is None:
        compat = "unknown"          # no round carries a build: older rounds, or none yet
    elif latest in verified:
        compat = "verified"
    else:
        compat = "unverified"
    newest = cur.execute("SELECT MAX(COALESCE(fired_at, created_at)) FROM shots").fetchone()[0]
    return {
        "api_version": API_VERSION,
        "server_time": datetime.now(timezone.utc).timestamp(),
        "status": "ok" if shots else "no_data",
        "data": {"rounds": rounds, "shots": shots, "newest_shot_at": epoch(newest)},
        "gspro": {"versions_seen": versions, "latest_seen": latest, "verified": list(verified),
                  "compatibility": compat},
        "capabilities": {
            "ids": ids_ready and indexed >= shots,
            "club_data": count("SELECT COUNT(*) FROM shots WHERE club_name IS NOT NULL "
                               "OR club_speed IS NOT NULL") > 0,
            "events": _has_table(cur, "context_events") and latest_event_seq(cur) > 0,
            "scorecards": (_has_table(cur, "context_rounds") and
                           count("SELECT COUNT(*) FROM context_rounds") > 0),
            "screen_data": (_has_table(cur, "shot_conditions") and
                            count("SELECT COUNT(*) FROM shot_conditions "
                                  "WHERE lie_status='ok' OR wind_status='ok'") > 0),
        },
    }
