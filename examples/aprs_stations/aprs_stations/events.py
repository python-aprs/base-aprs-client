"""
Tags for packets heard, and matching them against event triggers.

A packet is tagged as soon as a port decodes it, the same way outgoing
packets are for policies: what it is (``type:message``), who it's from and
for (``src:KF7HVM-9``, ``dest:N0CALL-10``, the message addressee or else the
AX.25 destination), and the port that heard it (``port:Home TNC``,
``port:kiss+tcp://localhost:8001``, and the port's own tags). Those are kept
in the packet log.

Each station that hears it adds its own: ``station:<name>``,
``user:<owner>``, the station's tags, and ``to:me`` for a message, ack or
reject addressed to the station's callsign. An event trigger matches when
every one of its tag patterns matches (globs, ``!`` to negate, as in
policies), its regex is found in the text, now is in its days and hours,
and the packet is close enough.

>>> from .models import Port, Station
>>> port = Port(owner_id=1, name="rx-hf", url="kiss+tcp://localhost:8001", tags=["rf"])
>>> frame = APRSFrame.from_str("KF7HVM-9>APRS,WIDE1-1::N0CALL-10:where KF7HVM-5{3")
>>> sorted(rx_tags(frame, port))
['dest:N0CALL-10', 'port:kiss+tcp://localhost:8001', 'port:rx-hf', 'rf', 'src:KF7HVM-9', 'type:message']
>>> station = Station(owner_id=1, name="Home", callsign="N0CALL-10")
>>> tags = heard_tags(rx_tags(frame, port), frame, station, "kf7hvm")
>>> "to:me" in tags, "user:kf7hvm" in tags
(True, True)
>>> trigger = Trigger(station_id=1, name="where", kind=TriggerKind.EVENT, action="reply",
...                   match_tags=["type:message", "to:me", "port:rx-*"],
...                   match_text=r"^where (?P<who>\\S+)")
>>> match(trigger, tags, packet_values(frame), station)
{'who': 'KF7HVM-5'}
"""

import datetime
import re
import typing as t
from collections.abc import Iterable

from aprs import APRSFrame, Message

from .models import Port, Station, Trigger, TriggerKind
from .packets import classify, destination, distance_km, packet_values, same_call
from .policies import in_schedule, tag_matches

__all__ = ["frame_tags", "heard_tags", "match", "packet_values", "rx_tags"]


def frame_tags(frame: APRSFrame) -> set[str]:
    """What a packet is, and who it's from and for."""
    return {
        f"src:{frame.source}",
        f"dest:{destination(frame)}",
        f"type:{classify(frame.info).value}",
    }


def port_tags(port: Port) -> set[str]:
    return {f"port:{port.name}", f"port:{port.url}", *port.tags}


def rx_tags(frame: APRSFrame, port: Port | None) -> set[str]:
    """The tags of a packet heard on ``port``."""
    return frame_tags(frame) | (port_tags(port) if port is not None else set())


def heard_tags(
    tags: Iterable[str], frame: APRSFrame, station: Station, owner: str
) -> set[str]:
    """A heard packet's tags, plus the tags of the station hearing it."""
    out = {*tags, f"station:{station.name}", f"user:{owner}", *station.tags}
    info = frame.info
    if isinstance(info, Message) and same_call(
        info.addressee.decode("latin1"), station.callsign
    ):
        out.add("to:me")
    return out


def match(
    trigger: Trigger,
    tags: Iterable[str],
    values: dict[str, t.Any],
    station: Station,
    now: datetime.datetime | None = None,
    *,
    schedule: bool = True,
) -> dict[str, str] | None:
    """
    The values a match adds (regex groups, ``km``) if ``trigger`` matches
    the heard packet, else None. ``schedule=False`` ignores its days and hours.
    """
    if trigger.kind != TriggerKind.EVENT:
        return None
    tags = set(tags)
    if not all(tag_matches(p, tags) for p in trigger.match_tags if p.strip()):
        return None
    if schedule and not in_schedule(trigger, now or datetime.datetime.now()):
        return None
    found: dict[str, str] = {}
    if trigger.match_text:
        try:
            m = re.search(trigger.match_text, values["text"], re.IGNORECASE)
        except re.error:
            return None
        if m is None:
            return None
        found = {k: v or "" for k, v in m.groupdict().items()}
    if trigger.within_km is not None:
        if values["lat"] is None or station.latitude is None or station.longitude is None:
            return None
        km = distance_km(
            station.latitude, station.longitude, values["lat"], values["lon"]
        )
        if km > trigger.within_km:
            return None
        found["km"] = f"{km:.1f}"
    return found


def port_values(port: Port | None) -> dict[str, str]:
    return {"port": port.name if port else "", "port_url": port.url if port else ""}
