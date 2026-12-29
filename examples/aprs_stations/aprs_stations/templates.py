"""
Text templates for trigger actions: ``str.format`` fields, and nothing else.

Users on a shared server write these, so a field is a plain name, with an
optional format spec (``{lat:.4f}``). Attribute and index lookups
(``{x.__class__}``, ``{x[0]}``) are refused, so a template can't reach
anything but the values it's given.

>>> render("{call} at {lat:.2f},{lon:.2f}", {"call": "N0CALL", "lat": 47.6, "lon": -122.3})
'N0CALL at 47.60,-122.30'
>>> render("{call.__class__}", {"call": "N0CALL"})
Traceback (most recent call last):
...
aprs_stations.templates.TemplateError: {call.__class__}: only plain field names are allowed
"""

import string
import typing as t
from collections.abc import Mapping


class TemplateError(ValueError):
    pass


class _Formatter(string.Formatter):
    def get_field(self, field_name: str, args: t.Any, kwargs: t.Any) -> t.Any:
        if not field_name.isidentifier():
            raise TemplateError(
                f"{{{field_name}}}: only plain field names are allowed"
                if field_name
                else "{}: name the field, such as {call}"
            )
        try:
            return kwargs[field_name], field_name
        except KeyError:
            known = ", ".join("{%s}" % k for k in sorted(kwargs))
            raise TemplateError(
                f"unknown field {{{field_name}}}; known: {known}"
            ) from None


_formatter = _Formatter()


def render(template: str, values: Mapping[str, t.Any]) -> str:
    try:
        return _formatter.vformat(template, (), values)
    except TemplateError:
        raise
    except (ValueError, TypeError) as exc:
        raise TemplateError(f"{template!r}: {exc}") from exc


def fields(template: str) -> list[str]:
    """
    The field names a template uses; TemplateError if it can't be rendered.

    >>> fields("{from}: {lat:.4f}")
    ['from', 'lat']
    >>> fields("{x[0]}")
    Traceback (most recent call last):
    ...
    aprs_stations.templates.TemplateError: {x[0]}: only plain field names are allowed
    """
    try:
        names = [name for _, name, _, _ in _formatter.parse(template) if name is not None]
    except ValueError as exc:
        raise TemplateError(f"{template!r}: {exc}") from exc
    for name in names:
        if not name.isidentifier():
            raise TemplateError(
                f"{{{name}}}: only plain field names are allowed"
                if name
                else "{}: name the field, such as {call}"
            )
    return names


class Field(t.NamedTuple):
    name: str
    when: str
    """always, heard (a packet fired the trigger), regex, or lookup."""
    description: str
    example: str


FIELDS: tuple[Field, ...] = (
    Field("call", "always", "The station's callsign", "N0CALL-10"),
    Field("name", "always", "The station's name", "Home digi"),
    Field("path", "always", "The station's path", "WIDE1-1,WIDE2-1"),
    Field("time", "always", "Local time, HH:MM", "14:05"),
    Field("date", "always", "Local date, YYYY-MM-DD", "2026-12-02"),
    Field("utc", "always", "UTC date and time", "2026-12-02T22:05Z"),
    Field("from", "heard", "Who sent the packet", "KF7HVM-9"),
    Field("to", "heard", "A message's addressee (empty for other packets)", "N0CALL-10"),
    Field("tocall", "heard", "The AX.25 destination", "APDW16"),
    Field("type", "heard", "message, ack, bulletin, position, status, ...", "message"),
    Field("text", "heard", "The message text, status, or comment", "where KF7HVM-5"),
    Field("comment", "heard", "A position's comment", "on the way home"),
    Field("object", "heard", "An object's or item's name", "FIELDDAY"),
    Field("lat", "heard", "Latitude, if the packet has a position", "47.6062"),
    Field("lon", "heard", "Longitude, if the packet has a position", "-122.3321"),
    Field("km", "heard", "Distance from the station (with Within km)", "3.2"),
    Field("heard_path", "heard", "The packet's path as heard", "WIDE1*,WIDE2-1"),
    Field("raw", "heard", "The whole packet as TNC2 text", "KF7HVM-9>APDW16:..."),
    Field("port", "heard", "The port it was heard on (its name)", "Dire Wolf"),
    Field("port_url", "heard", "That port's connection URL", "kiss+tcp://localhost:8001"),
    Field("<group>", "regex", "Each named group of the regex, like {who}", "KF7HVM-5"),
    Field("pos_call", "lookup", "The callsign looked up", "KF7HVM-5"),
    Field("pos_lat", "lookup", "Its last latitude", "47.6062"),
    Field("pos_lon", "lookup", "Its last longitude", "-122.3321"),
    Field("pos_age", "lookup", "How long ago it was heard", "12m"),
    Field("pos_time", "lookup", "When it was heard, local time", "2026-12-02 13:53 PST"),
    Field("pos_comment", "lookup", "Its last comment", "mobile"),
    Field(
        "pos_map",
        "lookup",
        "An OpenStreetMap link to it",
        "https://www.openstreetmap.org/?...",
    ),
)
"""Every field a template can use. The README's reference table lists these."""

WHEN = {
    "always": "every firing",
    "heard": "when a heard packet fired the trigger",
    "regex": "when the trigger's regex has named groups",
    "lookup": "in actions that look up a position, after the lookup",
}


def completions(text: str, names: t.Iterable[str]) -> tuple[int, list[str]] | None:
    """
    If ``text`` ends inside an open ``{field``, where it starts and the
    names it could complete to.

    >>> completions("hi {fr", ["from", "free", "to"])
    (3, ['free', 'from'])
    >>> completions("{from} done", ["from"]) is None
    True
    """
    start = text.rfind("{")
    if start < 0 or "}" in text[start:] or (start and text[start - 1] == "{"):
        return None
    prefix = text[start + 1 :]
    if prefix and not prefix.isidentifier():
        return None
    return start, sorted(n for n in names if n.startswith(prefix))
