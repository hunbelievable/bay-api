# /v1 reference

All routes are `GET` and return JSON. Times are Unix epoch seconds (float, UTC). Ids are UUID
strings that stay the same when the capture project rebuilds its projections: store those, never
a number from anywhere else. A field that needs an optional capture is `null` when it was not
captured, never missing.

Lists return `{"data": [...], "next": "<cursor>" | null}`. Pass `next` back as `after` for the
following page. `limit` is 1 to 500 (default 100).

For trusted networks only. Who is served is set in `[access]` (see the README): a web page that is
not allowed, or a caller from a public address, gets `forbidden`.

Polling: `/v1/state` and everything under one round (`/v1/rounds/{id}` and its parts, `/v1/shots/{id}`)
are kept until the database changes, so polling them often is cheap. Each answer carries an `ETag`; send
it back as `If-None-Match` and the answer is `304 Not Modified`, with no body, until it has changed. A web
page may send it (the header is allowed and `ETag` is exposed to the suite's pages). `/v1/state`'s tag
leaves out what moves with the clock alone (`server_time` and the screen readings' `age_s`), so a 304
means nothing else changed. A program that sends no `If-None-Match` gets 200 with a fresh body, as before.
The list of rounds is history: it is not kept, and nothing should poll it.

Errors: `{"error": {"code": "...", "message": "..."}}` with these codes: `not_found` (404),
`bad_parameter` and `bad_cursor` (400), `unauthorized` (401), `forbidden` (403), `method_not_allowed` (405),
`ids_not_ready` and `database_unavailable` (503), `internal` (500).

## GET /v1/health

| Field | Meaning |
|---|---|
| `status` | `ok`, or `no_data` when no shot is stored |
| `data` | `rounds`, `shots`, `newest_shot_at` |
| `gspro` | `versions_seen`, `latest_seen`, `verified`, `compatibility` (`verified`, `unverified`, `unknown`) |
| `capabilities` | `ids`, `events`, `scorecards`, `club_data`, `screen_data`: which of these have data |

## GET /v1/state

What is happening now, in one answer. Every key is always present; a part is `null` when there is
nothing to report or its source has not run.

| Key | Meaning |
|---|---|
| `server_time` | when this was answered |
| `round` | the current round (the one with the latest shot, else the latest started), shaped as in `/v1/rounds`; null when none is stored |
| `turn`, `turn_ready` | the `turn` of `/v1/rounds/{id}/turn`, its `source` and open `penalty` included. `turn_ready` false means bay-rules has not worked this round out; true with a null `turn` means nobody is up |
| `last_shot` | the round's latest shot, shaped as in `/v1/shots/{id}` |
| `screen.lie` | the slope under the ball: `status`, `up_deg` (+ up, - down), `right_deg` (+ right, - left), `age_s`, `source` (`streamer`: GSPro's own event stream, 4.2.2 and later; `screen`: read off the screen; null with no value). Null with neither captured |
| `screen.wind` | `status`, `speed`, `unit`, `direction_deg` (clockwise from toward the target), `age_s` |
| `club` | the club GSPro last told the launch monitor: `code`, `name`, `set_at`. Null without wire capture. It can be left from an earlier round: compare `set_at` |
| `dialog` | a GSPro dialog waiting on a tap in a round in progress: `kind`, `player`, `hole`, `opened_at`, `inferred` |

For a streamed slope `status` is `ok` and `age_s` counts from the start of the turn. Otherwise `status` is the newest screen reading's (`ok`, `moving`, `fading`, `blank`, `no_panel`, ...). While
the panel is moving or fading the last still value is given, for a few minutes at most; `age_s` says
how old a value is, and the values are null when there is none to give.

`dialog.inferred` is true when GSPro logged nothing for the dialog and it was worked out from the log
going quiet after a shot (the relief menu): treat it as likely, not certain. `player` and `hole` are
then null.

The screen, the club and the inferred dialog are what the capture project's projector last stored:
if it is not running they stand still. Read `age_s` and `set_at`.

## GET /v1/rounds

Newest first. Each round: `id`, `course` (GSPro's folder name), `course_name` (the name GSPro
shows, null if the course's files were never captured), `started_at`, `ended_at`, `in_progress`,
`gspro_version` (null if the build's launch line was not captured), `course_version` (an opaque
id for the version of the course's files the round started on, null if none were captured; two rounds
with the same value were played on identical course files), `players` (`index`, `name`: everyone
named for the round or with a shot in it; `name` is null when nothing named them),
`shot_count`, `holes_played` (holes with a shot), `synthetic` (true when a swing-bot session overlaps it: leave it out of stats).

## GET /v1/rounds/{id}

The round plus `holes` (`hole`, `par`, `handicap_index`, `tee`, `pin`; positions are `{x, y, z}` in
GSPro world coordinates, null when unknown) and `teams` (`player`, `team`, scramble only).

## GET /v1/rounds/{id}/holes/{hole}

One hole, for drawing it, as the course was when the round was played. Positions are `{x, y, z}` in
GSPro world coordinates (metres).

| Field | Meaning |
|---|---|
| `round_id`, `hole`, `par`, `handicap_index` | the round's own holes, else the course's; null when unknown |
| `tee_box`, `pin_day` | which tee box the round is played from and which pin day GSPro uses, as bay-rules worked them out; null until known |
| `tees` | every tee box: `name`, `position` |
| `aim_points` | the points a tee shot is measured along, in order (none, one or two) |
| `green_center` | a position, or null |
| `pins` | per day: `day`, `position`, `active` (null while the pin day is unknown) |
| `hazards` | outlines (`outline`: points with `x`, `z`) of the hazards that come within 80 m of the green's centre, with `island_green` |

The course parts are empty (`[]`, null) when the course's files were not captured. A hole the round
knows nothing about is `not_found`. The shots on the hole are `/v1/rounds/{id}/shots?hole=N`.

## GET /v1/rounds/{id}/scorecard

`holes` (`hole`, `par`: the round's holes), `holes_completed` (holes at least one player has
finished), `players` and `teams`.

Per player, per hole: `hole`, `par`, `strokes`, `to_par`, `conceded`, `in_progress`, `team`, and
`totals` (`holes_finished`, `strokes`, `to_par`). Computed by bay-rules, not here.

A hole a player is still playing is `in_progress`: `strokes` is the count so far, `to_par` is null,
and the totals leave it out. In a scramble every team member carries the team's score. `to_par` is
null where the course's par is unknown. `computed_at` says when the scorecard was last refreshed.
Without bay-rules running the route answers `503 context_not_ready`.

`teams` is null outside a scramble. Each team: `team` (its id), `players` (indexes), `holes` (`hole`,
`par`, `strokes`, `to_par`, `conceded`, `in_progress`) and `balls_used` (`player`, `hole`, `balls`:
how many of that player's balls the team played there).

## GET /v1/rounds/{id}/handicaps

Handicap strokes (pops) and net scores, computed by bay-rules. `gspro_counts` is true once GSPro
has logged handicap strokes in the round: the only sign that GSPro itself is counting handicaps (the setup
toggle is in no readable file). `players` is empty in a scramble.

Per player: `index`, `name`, `hcp` (GSPro's own number: a golfer receiving 8 strokes is -8, a plus
handicap of 3 is 3; null when nothing is known), `source` (`profile`: from their saved handicap, or
`gspro_log`: only from GSPro's own lines; null with no handicap), `net_strokes`, `net_to_par`,
`net_holes` (how many finished holes the net totals cover: fewer than the player has finished means a
partial total) and `holes`.

Per hole: `hole`, `pops` (strokes taken there, for every hole of the round, played or not; negative
for a plus handicap), `gspro_pops` (what GSPro logged once the hole was played, else null; it wins over
the saved handicap's figure), `source` (`gspro` or `computed`) and `net` (strokes less pops, only for a
finished hole). Pops by saved handicap and stroke index are confirmed against GSPro; plus handicaps and
courses with fewer than 18 stroke indexes are not yet. Without bay-rules running the route answers
`503 context_not_ready`.

## GET /v1/rounds/{id}/stats

Skins and statistics, computed by bay-rules.

| Field | Meaning |
|---|---|
| `skins` | `pending` (skins still carrying) and `holes`: per hole a `winner` (null for a tie or an undecided hole) and `winner_is_team` (a scramble: the winner is a team id, and every member's `skins_won` is the team's) |
| `team_skins` | a scramble: per team, `team` and `skins_won`; else null |
| `fir_eligible` | par 4 and 5 holes played, what `fir` counts out of |
| `players[]` | `skins_won`, `gir`, `fir`, `putts` (real putts plus auto-putted and conceded strokes), `longest_drive_yd` (a tee shot at rest on the fairway), `sand` (`opportunities`, `saves`), `proximity` |
| `proximity` | average distance left by the distance a shot started from: the band `from_yd` up to `to_yd` (yards: 10-30, 30-50, 50-100, then every 25 to 225), `average_left_m` (metres), `shots` |
| `closest_to_pin` | per hole, tee shots that finished on the green, nearest first |

GIR, FIR and closest to pin use where GSPro's own records say the ball came to rest, falling back to
the first bounce in the log only for rounds captured without them. A hole a player is still playing
is no result and is left out of skins and sand saves. Without bay-rules running the route
answers `503 context_not_ready`.

## GET /v1/events

A live stream of what happens, as [server-sent events](https://html.spec.whatwg.org/multipage/server-sent-events.html)
(`text/event-stream`). Each event has an `id` (its `seq`), an `event` name (its `type`) and a JSON `data`
line holding the whole event:

```
id: 412
event: shot.recorded
data: {"seq":412,"type":"shot.recorded","at":1788212345.2,"round_id":"...","data":{...}}
```

| `type` | When | `data` |
|---|---|---|
| `round.started` | a round began | `course`, `gspro_version` |
| `round.ended` | GSPro said the round is complete | (empty) |
| `shot.recorded` | a shot has landed and is stored | `shot_id`, `player`, `hole`, `fired_at` |
| `shot.rested` | GSPro's own record of a shot named where the ball came to rest, usually a moment after `shot.recorded`; none if no record ever matches the shot | `shot_id`, `player`, `hole`, `resting_surface` |
| `hole.completed` | a player finished a hole | `player`, `hole`, `strokes`, `to_par`, `conceded` |
| `penalty.opened`, `penalty.cleared` | GSPro's event stream reported water (`hazard`) or out of bounds (`ob`), and later that relief was taken (GSPro 4.2.2 and later) | `kind`, `player`, `hole`, `stroke`; `penalty.cleared` adds `cleared_stroke` and `opened_at` |
| `turn.changed` | the turn in play moved, or an earlier answer was corrected: the newest one is the turn (only while a round is live) | `hole`, `player`, `rotation`, `on_tee`, `shot_number`, `source`, `penalty` (as in `/turn`, with the `stroke` it was hit at) |
| `prompt.opened`, `prompt.closed` | a GSPro dialog is waiting on a tap (hazard options, a scramble pick) | `kind`, `player`, `hole` |
| `club.changed` | the club GSPro hands the launch monitor changed (only while a round is live; the same club sent again is no change). Each round's first one says the club in effect when it began | `code`, `name`, `set_at`: `/v1/state`'s `club`. `at` is `set_at` |
| `screen.changed` | what a page draws of the screen readings changed (only while a round is live): a new slope or wind, or a carried reading passing its time. A reading's `status` and `age_s` changing is no event, so a panel that moves and settles on the same numbers says nothing | `lie` (`up_deg`, `right_deg`) and `wind` (`speed`, `unit`, `direction_deg`), each as `/v1/state`'s `screen` has it without `status`, `age_s` and `source`; null when never read, all nulls once a carried value has expired. `at` is when the newest changed reading was taken (or expired) |

`at` is when it happened in GSPro (Unix seconds), `seq` is the order they were recorded. Ids inside
`data` are the same UUIDs the rest of the API uses; fetch `/v1/shots/{id}` or `/v1/rounds/{id}/stats`
for the detail. `shot.rested` is written only for the round in play. `club.changed` and `screen.changed` follow what GSPro shows now: they are written as the scoring service sees the change (every half second by default), so a page that draws the club, slope or wind can read `/v1/state` on them instead of polling it.

**Resuming.** A new listener starts from now, so it is not flooded with history; `?since=0` asks for
everything. A reconnecting browser sends `Last-Event-ID` itself and picks up after the last event it saw,
or pass `?since=N`. Events are never renumbered, even if the capture project replays its history.
The stream sends a `: keepalive` comment every 15 seconds when idle. One reader in the server watches the
log for every open stream and wakes them when something is written, so a listener costs a waiting
connection, not a database query every half second; `[events] max_streams` (64) is the limit, and more
listeners than that get `503 too_many_streams`.

**What it does not say.** A shot is stored only once it has come to rest, so there is no event for the
moment it is fired: `shot.recorded` carries `fired_at` for that. `hole.completed` is announced once; if a
hole is later reopened (a retake) it is not announced again. There is no event for a launch monitor or
collector going down yet.

**A browser's `EventSource` cannot send an `Authorization` header.** With a token set, read the stream
with `fetch` and parse it, or keep the API on the loopback without one. A token never goes in the URL.

## GET /v1/events/recent

The same events as a JSON page, for tools without server-sent events: `?since=N&limit=`. Returns
`{"data": [...], "next": N, "latest": N}`: pass `next` back as `since`.

## GET /v1/rounds/{id}/pace

Per player, computed by bay-rules: `avg_prep_s`, `max_prep_s`, `total_prep_s`, `shots_timed` and
`last_fired_at`. A player's preparation is the time from when the latest ball (anyone's) came to rest
to their own swing, so it measures how long the group waited on them. A gap of ten minutes or more is a
pause or a break and is left out. Players with no timed shot have nulls and `shots_timed` 0.

## GET /v1/rounds/{id}/turn

The turn in play, computed by bay-rules after every shot and, on GSPro 4.2.2 and later, whenever
GSPro's event stream names a new turn. `turn` is null once the round has ended, or when nobody is up yet.

| Field | Meaning |
|---|---|
| `source` | who named the player, hole and stroke: `feed` (GSPro's event stream) or `log` (worked out from play: an older GSPro, or the stream could not be relied on) |
| `penalty` | `null`, or the water or out-of-bounds penalty whose relief is not chosen yet: `kind` (`hazard`, `ob`), `since` (epoch seconds). The penalized player is the one up |
| `hole`, `par`, `rotation` | the hole the next ball is played on; `classic`, `putt_out`, `play_out` or `scramble` |
| `player` | who is up (`index`, `name`) |
| `on_tee`, `on_green`, `lie` | `lie` is where GSPro's own record says the ball rests (null if unknown) |
| `shot_number`, `to_par` | the stroke they are about to play (null while `penalty` is open: GSPro gives it when relief is chosen), and their score to par before this hole |
| `tee_box`, `pin_day` | which tee box the round is played from and which pin day GSPro uses, null until known |
| `distance` | `to_pin_m` and `to_pin_yd` (from the tee box along the hole's route, or from the ball), `hole_flat_yd`, `elevation_to_pin_yd`. Null when the course's geometry was not captured |
| `order` | everyone in play order, with `done` for those who have finished the hole |
| `next_up` | who plays after them (`index`, `name`, `hole`), null when it is not settled, on the last hole and in a scramble |

Which tee box, which pin and which route come from the version of the course the round was played on,
as captured. GSPro does not log whose turn it is: with `source` `log` it is worked out from play, so a
rotation style changed mid-hole can read wrongly until the next shot. The rest (distance, lie, order,
who is next) is worked out from the log either way.

## GET /v1/rounds/{id}/shots

In the order played, or newest first with `order=desc`. Filters: `player` (index), `hole`. A shot:

| Field | Meaning |
|---|---|
| `id`, `round_id` | UUIDs |
| `player`, `player_name`, `hole`, `shot_in_hole` | `shot_in_hole` counts that player's shots on the hole, filters do not change it |
| `running_score` | GSPro's running score after the shot. Not a hole result: a hole is only a result once the player has finished it |
| `fired_at`, `recorded_at` | the strike as logged, and when GSPro finished logging the shot |
| `launch` | `ball_speed_mph`, `vla_deg`, `hla_deg`, `total_spin_rpm`, `spin_axis_deg` (what the launch monitor measured; a mouse-mode shot has no real ball speed) |
| `result` | `carry_yd` (the monitor's, before GSPro's lie penalty), `roll_ft` (absent on v4), `distance_to_pin_m` (remaining after the ball stops), `first_bounce_surface` (not where it finished), `resting_surface` (where it did, from GSPro's own record of the shot: `Fairway`, `Rough`, `Deep Rough`, `Green`, `Sand`, `Semi Rough`, `Tee`; null without that record, or when bay-rules has not worked the round out), `position`, `on_green`, `holeout_message` (GSPro's words for a finished hole, else null), `holed`, `putt`, `hazard`, `water`, `mulligan` |
| `club` | `name`, `speed_mph`, `path_deg`, or null without wire capture |
| `conditions` | `lie` (`up_deg`, `right_deg`, `source`: `streamer` or `screen`) and `wind` (`speed`, `unit`, `direction_deg`), each with a `status`, or null with nothing captured |

## GET /v1/shots/{id}

One shot, same shape.
