"""
What a trigger does when it fires.

Each action is an ``Action``: a name, the parameters a user fills in, and an
async function that runs it. Every parameter but a secret one is a template
(see ``templates.FIELDS`` for the fields), rendered when the action reads it:
``params["text"]`` is the filled-in text. Read a parameter after a position
lookup and the ``pos_*`` fields are there too.

To add an action, write ``async def run(firing, params) -> str`` (the result
is shown in the station's activity log) and register an ``Action`` in
``ACTIONS``.
"""

import datetime
import typing as t
from collections.abc import Awaitable, Callable, Iterator, Mapping

import attrs
import httpx

if t.TYPE_CHECKING:
    from .runtime import Firing


class ActionError(Exception):
    """The action could not run; the message is shown in the activity log."""


@attrs.frozen
class Param:
    name: str
    label: str
    default: str = ""
    required: bool = False
    secret: bool = False
    """Shown masked in the API and UI, like a password."""
    help: str = ""

    def to_json(self) -> dict[str, t.Any]:
        return attrs.asdict(self)


class Params(Mapping[str, str]):
    """An action's parameters, each rendered as a template when it's read."""

    def __init__(
        self, raw: dict[str, str], render: Callable[[str], str], secret: set[str]
    ) -> None:
        self.raw, self._render, self.secret = raw, render, secret

    def __getitem__(self, name: str) -> str:
        value = self.raw[name]
        return value if name in self.secret else self._render(value)

    def __iter__(self) -> Iterator[str]:
        return iter(self.raw)

    def __len__(self) -> int:
        return len(self.raw)


Runner = Callable[["Firing", Params], Awaitable[str]]


@attrs.frozen
class Action:
    name: str
    label: str
    description: str
    params: tuple[Param, ...]
    run: Runner = attrs.field(repr=False)
    event_only: bool = False
    """Needs a received packet (such as replying to its sender)."""
    lookup: str = ""
    """The parameter naming a callsign whose last position the action looks up."""

    def to_json(self) -> dict[str, t.Any]:
        return {
            "name": self.name,
            "label": self.label,
            "description": self.description,
            "event_only": self.event_only,
            "lookup": self.lookup,
            "params": [p.to_json() for p in self.params],
        }

    def secret_params(self) -> set[str]:
        return {p.name for p in self.params if p.secret}

    def check(self, params: dict[str, t.Any]) -> dict[str, str]:
        """``params`` with defaults filled in; raises ValueError for a missing one."""
        out = {p.name: str(params.get(p.name, "") or p.default) for p in self.params}
        missing = [p.label for p in self.params if p.required and not out[p.name]]
        if missing:
            raise ValueError(f"{self.label} needs: {', '.join(missing)}")
        return out


# -- the actions --------------------------------------------------------------


async def _send_status(f: "Firing", p: Params) -> str:
    return f.send_status(p["text"])


async def _beacon(f: "Firing", p: Params) -> str:
    return f.send_position(p["comment"])


async def _send_message(f: "Firing", p: Params) -> str:
    return await f.send_message(p["to"], p["text"], ack=_yes(p["ack"]))


async def _reply(f: "Firing", p: Params) -> str:
    if f.packet is None:
        raise ActionError("nothing to reply to: this firing has no received packet")
    return await f.send_message(str(f.packet.source), p["text"], ack=False)


async def _send_bulletin(f: "Firing", p: Params) -> str:
    return f.send_bulletin(p["text"], p["id"])


async def _reply_position(f: "Firing", p: Params) -> str:
    if f.packet is None:
        raise ActionError("nothing to reply to: this firing has no received packet")
    callsign = p["callsign"].strip().upper()
    if not callsign:
        raise ActionError("no callsign to look up")
    if await f.lookup_position(callsign):
        text = p["text"]
    else:
        text = p["unknown_text"]
    return await f.send_message(str(f.packet.source), text, ack=False)


async def _relay(f: "Firing", p: Params) -> str:
    if f.packet is None:
        raise ActionError("nothing to relay: this firing has no received packet")
    return f.relay(p["mode"].strip().lower(), aliases=p["aliases"], path=p["path"])


TWILIO_API = "https://api.twilio.com/2010-04-01"


async def _twilio_sms(f: "Firing", p: Params) -> str:
    """Text the last known position of ``track`` with Twilio's Messages API."""
    track = p["track"].strip().upper() or f.station.callsign
    if not await f.lookup_position(track):
        raise ActionError(f"no position heard from {track} yet")
    body, sid, to = p["body"], p["account_sid"], p["to_number"]
    url = f"{TWILIO_API}/Accounts/{sid}/Messages.json"
    async with http_client() as client:
        try:
            response = await client.post(
                url,
                auth=(sid, p["auth_token"]),
                data={"From": p["from_number"], "To": to, "Body": body},
            )
        except httpx.HTTPError as exc:
            raise ActionError(f"could not reach Twilio: {exc}") from exc
    if response.status_code >= 400:
        try:
            reason = response.json().get("message", response.text)
        except ValueError:
            reason = response.text
        raise ActionError(f"Twilio said {response.status_code}: {reason}")
    return f"texted {to}: {body}"


async def _webhook(f: "Firing", p: Params) -> str:
    """POST the firing's values as JSON, with the rendered text."""
    url = p["url"]
    payload = {k: str(v) for k, v in f.values.items()} | {"text": p["text"]}
    async with http_client() as client:
        try:
            response = await client.post(url, json=payload)
        except httpx.HTTPError as exc:
            raise ActionError(f"could not reach {url}: {exc}") from exc
    if response.status_code >= 400:
        raise ActionError(f"{url} said {response.status_code}")
    return f"posted to {url} ({response.status_code})"


def http_client() -> httpx.AsyncClient:
    """The HTTP client actions use (tests replace it)."""
    return httpx.AsyncClient(timeout=15.0)


def _yes(value: str) -> bool:
    return value.strip().lower() in ("1", "y", "yes", "true", "on")


_TEXT_HELP = "Type { for fields: {call}, {time}, {from}, {text}, ..."

ACTIONS: dict[str, Action] = {
    a.name: a
    for a in [
        Action(
            "send_status",
            "Send a status",
            "Transmit a status report.",
            (Param("text", "Status text", required=True, help=_TEXT_HELP),),
            _send_status,
        ),
        Action(
            "beacon",
            "Beacon position",
            "Transmit the station's position (set it in the station's settings).",
            (Param("comment", "Comment", help=_TEXT_HELP),),
            _beacon,
        ),
        Action(
            "send_message",
            "Send a message",
            "Send an APRS message to a station.",
            (
                Param("to", "To", required=True, help="A callsign, or a template"),
                Param("text", "Text", required=True, help=_TEXT_HELP),
                Param("ack", "Ask for an ack (yes/no)", default="no"),
            ),
            _send_message,
        ),
        Action(
            "reply",
            "Reply to the sender",
            "Answer the station that sent the packet (an auto-responder).",
            (Param("text", "Reply", required=True, help=_TEXT_HELP),),
            _reply,
            event_only=True,
        ),
        Action(
            "reply_position",
            "Reply with a last known position",
            "Look up where a station was last heard, and message it to the sender. "
            "With a regex like ^where (?P<who>\\S+), use {who} as the callsign.",
            (
                Param("callsign", "Callsign to look up", default="{who}"),
                Param(
                    "text",
                    "Reply",
                    default="{pos_call} {pos_age} ago {pos_lat:.4f},{pos_lon:.4f} {pos_comment}",
                ),
                Param(
                    "unknown_text", "Reply when unknown", default="{pos_call} not heard"
                ),
            ),
            _reply_position,
            event_only=True,
            lookup="callsign",
        ),
        Action(
            "send_bulletin",
            "Send a bulletin",
            "Transmit a bulletin (BLN0-BLN9, or BLN<n><group>).",
            (
                Param("text", "Bulletin", required=True, help=_TEXT_HELP),
                Param("id", "Bulletin id", default="0", help="0-9, or 1WX for BLN1WX"),
            ),
            _send_bulletin,
        ),
        Action(
            "twilio_sms",
            "Text a position (Twilio)",
            "Send an SMS with the last known position of a callsign, through "
            "Twilio. Needs internet access.",
            (
                Param(
                    "track",
                    "Callsign to report",
                    help="Empty: this station. Anything heard on any of your stations works.",
                ),
                Param("to_number", "To phone number", required=True, help="+15551234567"),
                Param("from_number", "From (your Twilio number)", required=True),
                Param("account_sid", "Twilio account SID", required=True),
                Param("auth_token", "Twilio auth token", required=True, secret=True),
                Param(
                    "body",
                    "Text",
                    default="{pos_call} was at {pos_lat:.5f},{pos_lon:.5f} {pos_age} ago "
                    "({pos_time}). {pos_map}",
                ),
            ),
            _twilio_sms,
            lookup="track",
        ),
        Action(
            "relay",
            "Digipeat or gate it",
            "Send the packet it heard on again: as a digipeater, or as an igate "
            "between RF and APRS-IS. Add port: tags below to send it on another "
            "port than the one it came in on.",
            (
                Param(
                    "mode",
                    "How",
                    default="digipeat",
                    help="digipeat, igate (RF to APRS-IS: adds qAR), "
                    "third-party (APRS-IS to RF), or as-is",
                ),
                Param(
                    "aliases",
                    "Digipeat aliases",
                    default="WIDE",
                    help="WIDE: any WIDEn-N. WIDE1: WIDE1 only (fill-in). WIDE2-2: WIDE2 "
                    "with at most 2 hops. Its own call is always repeated.",
                ),
                Param(
                    "path",
                    "Path on RF",
                    default="{path}",
                    help="third-party only: the path to transmit with",
                ),
            ),
            _relay,
            event_only=True,
        ),
        Action(
            "webhook",
            "Call a webhook",
            "POST the firing's values as JSON to a URL (ntfy, Home Assistant, ...).",
            (
                Param("url", "URL", required=True),
                Param("text", "Text", default="{from}: {text}", help=_TEXT_HELP),
            ),
            _webhook,
        ),
    ]
}


def age(when: datetime.datetime, now: datetime.datetime | None = None) -> str:
    """
    How long ago ``when`` was, roughly.

    >>> t0 = datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC)
    >>> [age(t0, t0 + datetime.timedelta(seconds=s)) for s in (5, 300, 7500, 200000)]
    ['5s', '5m', '2h5m', '2d7h']
    """
    seconds = int(((now or datetime.datetime.now(datetime.UTC)) - when).total_seconds())
    if seconds < 60:
        return f"{max(seconds, 0)}s"
    minutes, hours, days = seconds // 60, seconds // 3600, seconds // 86400
    if minutes < 60:
        return f"{minutes}m"
    if hours < 24:
        return f"{hours}h{minutes % 60}m" if minutes % 60 else f"{hours}h"
    return f"{days}d{hours % 24}h" if hours % 24 else f"{days}d"
