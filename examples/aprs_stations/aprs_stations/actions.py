"""
What a trigger does when it fires.

Each action is an ``Action``: a name, the parameters a user fills in, and an
async function that runs it. Text parameters are templates (see
``templates``), filled from the firing's values: the station (``{call}``,
``{name}``), the time (``{time}``, ``{date}``), and for an event, the packet
(``{from}``, ``{text}``, ``{type}``, ``{lat}``, ``{lon}``, plus any named
groups of the trigger's regex). Actions that look up a position add
``{pos_call}``, ``{pos_lat}``, ``{pos_lon}``, ``{pos_age}``, ``{pos_time}``,
``{pos_comment}`` and ``{pos_map}`` (an OpenStreetMap link).

To add an action, write ``async def run(ctx, params) -> str`` (the result is
shown in the station's activity log) and register an ``Action`` in
``ACTIONS``.
"""

import datetime
import typing as t
from collections.abc import Awaitable, Callable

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


Runner = Callable[["Firing", dict[str, str]], Awaitable[str]]


@attrs.frozen
class Action:
    name: str
    label: str
    description: str
    params: tuple[Param, ...]
    run: Runner = attrs.field(repr=False)
    event_only: bool = False
    """Needs a received packet (such as replying to its sender)."""

    def to_json(self) -> dict[str, t.Any]:
        return {
            "name": self.name,
            "label": self.label,
            "description": self.description,
            "event_only": self.event_only,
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


async def _send_status(f: "Firing", p: dict[str, str]) -> str:
    return f.send_status(f.render(p["text"]))


async def _beacon(f: "Firing", p: dict[str, str]) -> str:
    return f.send_position(f.render(p["comment"]))


async def _send_message(f: "Firing", p: dict[str, str]) -> str:
    return await f.send_message(
        f.render(p["to"]), f.render(p["text"]), ack=_yes(p["ack"])
    )


async def _reply(f: "Firing", p: dict[str, str]) -> str:
    if f.packet is None:
        raise ActionError("nothing to reply to: this firing has no received packet")
    return await f.send_message(str(f.packet.source), f.render(p["text"]), ack=False)


async def _send_bulletin(f: "Firing", p: dict[str, str]) -> str:
    return f.send_bulletin(f.render(p["text"]), p["id"])


async def _reply_position(f: "Firing", p: dict[str, str]) -> str:
    if f.packet is None:
        raise ActionError("nothing to reply to: this firing has no received packet")
    callsign = f.render(p["callsign"]).strip().upper()
    if not callsign:
        raise ActionError("no callsign to look up")
    if await f.lookup_position(callsign):
        text = f.render(p["text"])
    else:
        text = f.render(p["unknown_text"])
    return await f.send_message(str(f.packet.source), text, ack=False)


TWILIO_API = "https://api.twilio.com/2010-04-01"


async def _twilio_sms(f: "Firing", p: dict[str, str]) -> str:
    """Text the last known position of ``track`` with Twilio's Messages API."""
    track = f.render(p["track"]).strip().upper() or f.station.callsign
    if not await f.lookup_position(track):
        raise ActionError(f"no position heard from {track} yet")
    body = f.render(p["body"])
    url = f"{TWILIO_API}/Accounts/{p['account_sid']}/Messages.json"
    async with http_client() as client:
        try:
            response = await client.post(
                url,
                auth=(p["account_sid"], p["auth_token"]),
                data={"From": p["from_number"], "To": p["to_number"], "Body": body},
            )
        except httpx.HTTPError as exc:
            raise ActionError(f"could not reach Twilio: {exc}") from exc
    if response.status_code >= 400:
        try:
            reason = response.json().get("message", response.text)
        except ValueError:
            reason = response.text
        raise ActionError(f"Twilio said {response.status_code}: {reason}")
    return f"texted {p['to_number']}: {body}"


async def _webhook(f: "Firing", p: dict[str, str]) -> str:
    """POST the firing's values as JSON, with the rendered text."""
    payload = {k: str(v) for k, v in f.values.items()} | {"text": f.render(p["text"])}
    async with http_client() as client:
        try:
            response = await client.post(f.render(p["url"]), json=payload)
        except httpx.HTTPError as exc:
            raise ActionError(f"could not reach {p['url']}: {exc}") from exc
    if response.status_code >= 400:
        raise ActionError(f"{p['url']} said {response.status_code}")
    return f"posted to {p['url']} ({response.status_code})"


def http_client() -> httpx.AsyncClient:
    """The HTTP client actions use (tests replace it)."""
    return httpx.AsyncClient(timeout=15.0)


def _yes(value: str) -> bool:
    return value.strip().lower() in ("1", "y", "yes", "true", "on")


_TEXT_HELP = "A template: {call}, {time}, {from}, {text}, ..."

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
