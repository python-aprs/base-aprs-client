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
    """The field names a template uses."""
    try:
        return [name for _, name, _, _ in _formatter.parse(template) if name]
    except ValueError as exc:
        raise TemplateError(f"{template!r}: {exc}") from exc
