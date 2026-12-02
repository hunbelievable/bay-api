# bay-api

A read-only local HTTP API over GSPro data. GSPro has no public API; this serves what
[bay-capture](../bay-capture) captures from it, so add-ons can read rounds
and shots without parsing logs.

**Status: early.** What is happening now (`/v1/state`), rounds, shots, scorecards, skins and statistics, pace of play, the turn in play, events, and health. They are computed by
[bay-rules](../bay-rules) and served from its tables, so run that service too. A live event stream
(`/v1/events`, server-sent events) carries rounds, shots, holes, turns and GSPro's dialogs.

**Setting up:** with an AI agent, following [SETUP.md](../bay-capture/SETUP.md) in bay-capture.

## Run it

```
copy config.example.toml config.toml     # only if something differs
python api_server.py
```

then open `http://127.0.0.1:7486/v1/health`. It reads the projected database of
bay-capture (`[paths] db`), read-only, so that project's collectors and projector must
be running for there to be anything to serve. The database must have been through a projector
with `mcp/identity.py`: without stable ids the data routes answer `503 ids_not_ready`.

Standard library only, Python 3.11+. Tests (they build databases from the capture repo's fixtures,
so that repo must sit beside this one): `python -m unittest discover -s tests -t .`

## Trusted networks only

**Run this on a network you trust, such as your home LAN.** Do not forward its port to the
internet, and do not run it on guest, public or shared Wi-Fi. By default there is no password: any
program on your network can read your rounds, players' names included.

`[access]` in `config.toml` sets who it serves:

| Setting | Default | What it does |
|---|---|---|
| `network` | `"lan"` | `"lan"`: this PC and your local network. `"pc"`: this PC only |
| `app_ports` | `[7485, 7483, 7484]` | the suite's own web pages (scoreboard, floor, remote) that may read it; `[]` for none |
| `origins` | `[]` | other web pages that may read it, if you build on the API: `["http://localhost:3000"]` |
| `token` | empty | when set, every request must send `Authorization: Bearer <token>`. The suite's pages do not send one |

Whatever is set: callers from a public address are refused, a web page not named above is refused
(there is no wildcard), the database is opened read-only and every method but GET is refused. With
no token a request must also name this PC in its `Host` header (`webguard.py`), so a web site cannot
reach the API by pointing its own domain at it. The page settings limit web pages, not programs: to
limit those, set a token or `network = "pc"`.

Windows may ask to let Python through the firewall the first time: allow private networks only.

## Compatibility

GSPro does not announce changes to what it writes, so nothing here is promised: compatibility is
shown by testing. `/v1/health` lists the GSPro builds seen in the data, the builds listed as
verified in `[compat] verified`, and whether the newest seen build is `verified`, `unverified` or
`unknown`. The list ships empty: nothing is verified until a build has fixtures and a passing replay.

Reference: [docs/API.md](docs/API.md). Licence: AGPL-3.0-or-later (code), CC BY-SA 4.0 (docs).
