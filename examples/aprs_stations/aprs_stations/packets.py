"""Reading packets: what type each is, and the values templates and triggers see."""

import math
import typing as t

from aprs import (
    APRSFrame,
    InformationField,
    ItemReport,
    Message,
    ObjectReport,
    PositionReport,
    StatusReport,
)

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
