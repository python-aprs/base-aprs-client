"""Reading packets: what type each is, and the values templates and triggers see."""

import math
import typing as t

import attrs
from aprs import (
    APRSFrame,
    InformationField,
    ItemReport,
    Message,
    ObjectReport,
    PositionReport,
    StatusReport,
)
from ax253 import Address

from .models import PacketType


def classify(info: InformationField) -> PacketType:
    if isinstance(info, Message):
        if info.addressee.strip().upper().startswith(b"BLN"):
            return PacketType.BULLETIN
        if not info.number and info.text[:3].lower() in (b"ack", b"rej"):
            return PacketType.ACK
        return PacketType.MESSAGE
    if isinstance(info, PositionReport):
        return PacketType.POSITION
    if isinstance(info, StatusReport):
        return PacketType.STATUS
    if isinstance(info, ObjectReport):
        return PacketType.OBJECT
    if isinstance(info, ItemReport):
        return PacketType.ITEM
    return PacketType.OTHER


def _text(b: bytes | None) -> str:
    return (b or b"").decode("utf-8", errors="replace").strip()


def packet_values(frame: APRSFrame) -> dict[str, t.Any]:
    """The template values for a received packet."""
    info = frame.info
    kind = classify(info)
    values: dict[str, t.Any] = {
        "from": str(frame.source),
        "type": kind.value,
        "raw": str(frame),
        "tocall": str(frame.destination),
        "heard_path": ",".join(str(a) for a in frame.path),
        "to": "",
        "text": "",
        "comment": "",
        "object": "",
        "lat": None,
        "lon": None,
    }
    if isinstance(info, Message):
        values["to"] = _text(info.addressee)
        values["text"] = _text(info.text)
    elif isinstance(info, StatusReport):
        values["text"] = _text(info.status)
    elif isinstance(info, PositionReport | ObjectReport | ItemReport):
        values["comment"] = values["text"] = _text(info.comment)
        if isinstance(info, ObjectReport | ItemReport):
            values["object"] = _text(info.name)
    else:
        values["text"] = _text(bytes(info))
    lat, lon = getattr(info, "lat", None), getattr(info, "long", None)
    if lat is not None and lon is not None:
        values["lat"], values["lon"] = float(lat), float(lon)
    return values


def distance_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """
    Great-circle distance.

    >>> round(distance_km(47.6062, -122.3321, 45.5152, -122.6784))
    234
    """
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 6371.0 * 2 * math.asin(math.sqrt(a))


def map_url(lat: float, lon: float) -> str:
    return f"https://www.openstreetmap.org/?mlat={lat:.5f}&mlon={lon:.5f}#map=14/{lat:.5f}/{lon:.5f}"


def same_call(a: str, b: str) -> bool:
    return a.strip().upper() == b.strip().upper()


def symbol(info: InformationField) -> str:
    table = getattr(info, "sym_table_id", b"") or b""
    code = getattr(info, "symbol_code", b"") or b""
    return (table + code).decode("latin1")


def destination(frame: APRSFrame) -> str:
    """Who a packet is for: a message's addressee, else the AX.25 destination."""
    info = frame.info
    if isinstance(info, Message):
        return _text(info.addressee)
    return str(frame.destination)


# -- relaying: digipeating and gating ------------------------------------------


class RelayError(ValueError):
    """The packet can't be relayed that way; the message says why."""


NO_GATE = ("TCPIP", "TCPXX", "NOGATE", "RFONLY")
"""Path entries that mean a packet must not be gated to APRS-IS."""


def _path(text: str) -> list[Address]:
    return [Address.from_any(p) for p in text.replace(" ", "").split(",") if p]


def digipeat(frame: APRSFrame, mycall: str, aliases: str = "WIDE") -> APRSFrame:
    """
    The frame as a digipeater at ``mycall`` would repeat it.

    The next unused hop must be ``mycall`` itself, or a new-paradigm n-N
    alias with hops left that ``aliases`` (comma separated) allows:

    - ``WIDE``: any ``WIDEn-N``
    - ``WIDE1``: only ``WIDE1-1``, as a fill-in digipeater does
    - ``WIDE2-2``: ``WIDE2-N`` with N at most 2 (``WIDE2-7`` is refused)

    Each repeat inserts ``mycall`` as used, and counts the alias down; an
    alias with no hops left is marked used. Used hops keep their
    has-been-repeated bit, as AX.25 has it (TNC2 text shows a ``*`` on the
    last).

    >>> f = APRSFrame.from_str("KF7HVM-9>APRS,WIDE1-1,WIDE2-1:>hi")
    >>> str(digipeat(f, "N0CALL-10"))
    'KF7HVM-9>APRS,N0CALL-10,WIDE1*,WIDE2-1:>hi'
    >>> str(digipeat(APRSFrame.from_str("KF7HVM-9>APRS,DIGI*,WIDE2-2:>hi"), "N0CALL"))
    'KF7HVM-9>APRS,DIGI,N0CALL*,WIDE2-1:>hi'
    >>> str(digipeat(APRSFrame.from_str("KF7HVM-9>APRS,N0CALL:>hi"), "N0CALL"))
    'KF7HVM-9>APRS,N0CALL*:>hi'
    >>> digipeat(APRSFrame.from_str("KF7HVM-9>APRS,N0CALL*,WIDE2-1:>hi"), "N0CALL")
    Traceback (most recent call last):
    ...
    aprs_stations.packets.RelayError: N0CALL already repeated it

    A fill-in digipeater repeats WIDE1 only:

    >>> str(digipeat(f, "N0CALL", aliases="WIDE1"))
    'KF7HVM-9>APRS,N0CALL,WIDE1*,WIDE2-1:>hi'
    >>> digipeat(APRSFrame.from_str("KF7HVM-9>APRS,WIDE2-2:>hi"), "N0CALL", "WIDE1")
    Traceback (most recent call last):
    ...
    aprs_stations.packets.RelayError: the next hop is WIDE2-2, not N0CALL or WIDE1
    >>> digipeat(APRSFrame.from_str("KF7HVM-9>APRS,WIDE2-5:>hi"), "N0CALL", "WIDE1,WIDE2-2")
    Traceback (most recent call last):
    ...
    aprs_stations.packets.RelayError: the next hop is WIDE2-5, not N0CALL or WIDE1,WIDE2-2
    """
    me = Address.from_any(mycall)
    path = [attrs.evolve(a) for a in frame.path]
    if any(_same_address(a, me) and a.digi for a in path):
        raise RelayError(f"{mycall} already repeated it")
    hop = next((i for i, a in enumerate(path) if not a.digi), None)
    if hop is None:
        raise RelayError("its path is used up")
    nxt = path[hop]
    call = nxt.callsign.decode("latin1").upper()
    if _same_address(nxt, me):
        path[hop] = attrs.evolve(nxt, digi=True)
    elif nxt.ssid > 0 and any(
        _alias_allows(a, call, nxt.ssid) for a in aliases.split(",")
    ):
        left = nxt.ssid - 1
        path[hop] = attrs.evolve(nxt, ssid=left, digi=left == 0)
        path.insert(hop, attrs.evolve(me, digi=True))
        if len(path) > 8:
            raise RelayError("its path would be longer than 8 hops")
    else:
        raise RelayError(f"the next hop is {nxt}, not {mycall} or {aliases}")
    return attrs.evolve(frame, path=path)


def _alias_allows(alias: str, call: str, hops: int) -> bool:
    """Whether ``alias`` (``WIDE``, ``WIDE1``, ``WIDE2-2``) covers ``call``-``hops``."""
    name, _, most = alias.strip().upper().partition("-")
    if not name or (most and not most.isdigit()):
        return False
    if most and hops > int(most):
        return False
    if name[-1].isdigit():
        return call == name
    return call.startswith(name) and call[len(name) :].isdigit()


def _same_address(a: Address, b: Address) -> bool:
    return a.callsign.upper() == b.callsign.upper() and a.ssid == b.ssid


def gate_to_aprsis(frame: APRSFrame, mycall: str) -> APRSFrame:
    """
    A packet heard on RF, as an igate passes it to APRS-IS: with ``qAR`` and
    the igate's callsign added to the path.

    >>> str(gate_to_aprsis(APRSFrame.from_str("KF7HVM-9>APRS,WIDE1*,WIDE2-1:>hi"), "N0CALL-10"))
    'KF7HVM-9>APRS,WIDE1*,WIDE2-1,qAR,N0CALL-10:>hi'
    >>> gate_to_aprsis(APRSFrame.from_str("KF7HVM-9>APRS,TCPIP*:>hi"), "N0CALL")
    Traceback (most recent call last):
    ...
    aprs_stations.packets.RelayError: TCPIP in its path: it's not for gating to APRS-IS
    """
    for a in frame.path:
        call = a.callsign.decode("latin1").upper()
        if call in NO_GATE or call.startswith("Q"):
            raise RelayError(f"{call} in its path: it's not for gating to APRS-IS")
    text = str(frame)
    head, _, info = text.partition(":")
    try:
        return APRSFrame.from_str(f"{head},qAR,{mycall}:{info}")
    except Exception as exc:
        raise RelayError(f"could not add qAR,{mycall} to its path: {exc}") from exc


def gate_to_rf(
    frame: APRSFrame, mycall: str, path: str, tocall: str = "APZ069"
) -> APRSFrame:
    """
    A packet from APRS-IS, as an igate transmits it on RF: wrapped as
    third-party traffic from the igate.

    >>> str(gate_to_rf(APRSFrame.from_str("KF7HVM-9>APRS,TCPIP*,qAC,T2TEST::N0CALL-9 :hi{1"),
    ...                "N0CALL-10", "WIDE1-1"))
    'N0CALL-10>APZ069,WIDE1-1:}KF7HVM-9>APRS,TCPIP,N0CALL-10*::N0CALL-9 :hi{1'
    """
    inner = f"{frame.source}>{frame.destination},TCPIP,{mycall}*:".encode()
    info = bytes(frame.info)
    if info.startswith(b"}"):
        raise RelayError("it's already third-party traffic")
    try:
        return APRSFrame(
            destination=Address.from_any(tocall),
            source=Address.from_any(mycall),
            path=_path(path),
            info=b"}" + inner + info,
        )
    except Exception as exc:
        raise RelayError(f"could not wrap it for RF: {exc}") from exc
