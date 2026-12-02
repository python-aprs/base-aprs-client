# APRS Stations

A server for running several APRS stations at once, each with its own
triggers and transmit policies, shared by several users. Run it on the
station's controller (a Raspberry Pi next to the radio, a field laptop) and
open it from any phone, tablet or laptop on the network. It works without
internet access: point a station at a KISS TNC such as Dire Wolf instead of
APRS-IS.

Built on `base-aprs-client`: a REST API (FastAPI) that does everything, and
a [Reflex](https://reflex.dev) web UI on top of it.

![The station list](screenshot-stations.png)

## What it does

* **Users.** Each user manages their own stations. The first account is an
  admin, who adds the others (a club's members, say). Admins can open
  anyone's station.
* **Ports.** A port is one connection: a KISS TNC (`kiss+tcp://` for Dire
  Wolf, `kiss+serial://` for a hardware TNC) or an APRS-IS login
  (`aprsis://`). Each port is one task that stays connected while it's on,
  reads everything it hears and hands it to the stations on it, and sends
  what they send. Only changing a port's connection, login, passcode or
  filter reconnects it. An admin can mark a port *shared* so every user's
  stations can run on it (the club's digi TNC, say).
* **Stations.** A virtual station: a callsign with its own path, position,
  symbol, beacon comment and triggers, running on one or more ports. It
  hears what all its ports hear and sends on all of them. Switch each
  station on and off on its own, and move it between ports while it runs;
  nothing reconnects. A station can be *receive only*: then it sends
  nothing, not even acks.
* **Triggers.** *Every T do Y* (a schedule) or *when I hear X do Z* (an
  event: a message to the station, a position, a status, or any packet,
  filtered by sender glob, a regex on the text, and distance from the
  station). When a trigger fires it runs an action:
  * send a status, beacon the station's position, send a message or bulletin
  * reply to the sender (an auto-responder)
  * reply with the last known position of a station (`where N0CALL-9`)
  * text the last known position of a station with Twilio ("text my
    wife where I am every 6 hours")
  * POST to a webhook (ntfy, Home Assistant, ...)

  Text is a template: `{call}`, `{name}`, `{time}`, `{date}`, and for events
  `{from}`, `{text}`, `{type}`, `{lat}`, `{lon}`, plus the named groups of
  the trigger's regex. `^where (?P<who>\S+)` makes `{who}` available.
  Position lookups add `{pos_call}`, `{pos_lat}`, `{pos_lon}`, `{pos_age}`,
  `{pos_time}`, `{pos_comment}` and `{pos_map}`.
* **Tags.** Every packet a station sends carries tags from where it came
  from: `type:status`, `src:N0CALL-9`, `dest:APZ069` (or the addressee of a
  message), `station:Mobile`, `port:Dire Wolf` and `port:kiss+tcp://...`,
  `user:alice`, `origin:trigger` or `origin:manual`, `trigger:Beacon`, plus
  the static tags set on its station, port and trigger. Those default to
  `user:<whoever made it>`.
* **Policies.** Ordered rules that run on every packet right before it is
  sent, acks and message retries included. A policy matches on tags (all of
  them; globs like `port:*serial*` and `!tag` work), a regex on the packet's
  TNC2 text, and a schedule (days and a time window). When it matches it can
  add and remove tags, set the path ("statuses from Mobile go out on
  WIDE1-2"), block the packet, or throttle it: at most one per interval,
  counted per value of a tag (`station`, `port`, ...) and dropping or
  deferring the rest. Limits count packets sent before a restart.

  Policies cascade. Each policy runs at most once per packet; when one
  changes the packet (a tag, the path), the policies that haven't run yet
  get another look, so one policy can tag packets for others to act on.
  A user's policies apply to packets tagged with their `user:` tag (every
  station, port and trigger they own, unless they change its tags) and run
  first, in their order. Then the global policies run on every packet on
  every port; only admins make those. Each sent or held packet in the log
  shows its tags and which policies ran. The Policies page can try a packet
  against them without sending it.
* **Logs.** Every packet heard (and on which port), sent and held back by a policy, each
  trigger's runs and what came of them, and the last position heard from
  every station and object.

Changes apply while everything runs. Only changing a port's connection
reconnects it.

![A station's activity](screenshot-activity.png)

![Policies](screenshot-policies.png)

![Ports](screenshot-ports.png)

![A station's triggers](screenshot-triggers.png)

## Running it

The app is its own [uv](https://docs.astral.sh/uv/) project, with
`base-aprs-client` installed from this checkout:

```
cd examples/aprs_stations
uv run reflex run
```

Open http://localhost:3000 (or the controller's address from another
device), and create the admin account. The database is `aprs_stations.db`
in the current directory; set `APRS_STATIONS_DB` to put it elsewhere
(any async SQLAlchemy URL, such as `sqlite+aiosqlite:////var/lib/aprs/stations.db`).

To use it from other devices, set `API_URL` to an address they can reach,
such as `API_URL=http://192.168.1.20:8000 uv run reflex run` (a Reflex
setting: the browser connects to the backend there). The stations run inside
the server process, so run one backend worker.
`reflex run --env prod` serves the built UI for everyday use.

### The API on its own

The REST API runs without the UI too, with the stations:

```
uv run python -m aprs_stations serve --port 8000
uv run python -m aprs_stations adduser alice --admin   # or POST /api/setup
```

Browse and try it at http://localhost:8000/api/docs. Log in with
`POST /api/auth/login`, or make a token for scripts on the Account page,
and send it as `Authorization: Bearer ...`:

```
TOKEN=...
curl -H "Authorization: Bearer $TOKEN" localhost:8000/api/stations
curl -H "Authorization: Bearer $TOKEN" -X PATCH localhost:8000/api/stations/1 \
     -H 'Content-Type: application/json' -d '{"enabled": true}'
curl -H "Authorization: Bearer $TOKEN" localhost:8000/api/positions/N0CALL-9
```

Under the Reflex app the API is served at the same paths (`/api/...`) on the
backend port. To run the UI against an API served elsewhere, set
`APRS_STATIONS_API_URL=http://controller:8000`; the UI's backend then runs no
stations itself.

### Trying it without a radio

Run the local APRS-IS relay, make a port on `aprsis://localhost:14588`
(login `N0CALL`, passcode `13023`), and a station on that port:

```
uv run python -m base_aprs_client.simulator &
uv run reflex run
```

Then talk to it from another terminal with the chat example
(`uv run python ../chat.py --call N0CALL-1 --to N0CALL-10 --aprsis localhost:14588`).

### Notes

* Any number of stations can run on one port, serial TNCs included, since
  the port holds the one connection. A station on several ports (an RF TNC
  and APRS-IS, say) hears a packet that arrives on both once.
* APRS-IS needs a passcode for your callsign to transmit; `-1` only listens.
  For an event trigger or a position lookup to see a station over APRS-IS,
  the port's filter must let it through (`b/N0CALL-*` for a buddy).
* Twilio and webhooks need internet access; without it their runs fail and
  say why in the activity log.
* Secret action parameters (the Twilio auth token) read back as
  `********` from the API, and sending that back keeps the stored value.
  They are stored in plain text in the database, so protect that file.

![The Twilio trigger](screenshot-twilio.png)

## The code

* `aprs_stations/models.py`: the database (SQLAlchemy dataclass models on aiosqlite)
* `aprs_stations/runtime.py`: runs the ports and stations, fires triggers, sends through the policies
* `aprs_stations/policies.py`: tag matching and the policy cascade
* `aprs_stations/packets.py`: classifying packets and reading their fields
* `aprs_stations/actions.py`: what triggers can do. Add an action there
* `aprs_stations/api.py`: the REST API
* `aprs_stations/state.py`, `aprs_stations/aprs_stations.py`: the web UI

`uv run pytest` runs the tests: the API, the policy engine, and ports and stations on the APRS-IS simulator.
