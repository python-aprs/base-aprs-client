"""
Reflex state for the web UI. Every read and change goes through the REST
API (``web.request``), with the logged-in user's token, so the UI can do
nothing a script with a token couldn't.
"""

import dataclasses
import functools
import re
import typing as t

import reflex as rx

from .templates import completions
from .web import ApiError, request

STATE_COLORS = {
    "connected": "green",
    "on the air": "green",
    "waiting": "amber",
    "no ports": "gray",
    "connecting": "amber",
    "reconnecting": "amber",
    "error": "red",
    "off": "gray",
}
SYMBOLS = {
    "/-": "House",
    "/>": "Car",
    "/k": "Truck",
    "/[": "Person",
    "/b": "Bicycle",
    "/#": "Digipeater",
    "/&": "Gateway",
    "/_": "Weather",
    "/o": "EOC",
    "/r": "Antenna",
}


def _form_value(value: str | bool) -> str:
    """Form fields are strings; a checkbox is "true" or "false"."""
    if isinstance(value, bool):
        return "true" if value else "false"
    return value


def _str(value: t.Any) -> str:
    return "" if value is None else str(value)


def every(seconds: int | None) -> str:
    """
    A friendly interval.

    >>> [every(s) for s in (45, 600, 3600, 21600, 5400, 86400)]
    ['every 45s', 'every 10 min', 'every hour', 'every 6 h', 'every 90 min', 'every day']
    """
    if not seconds:
        return "never"
    if seconds % 86400 == 0:
        days = seconds // 86400
        return "every day" if days == 1 else f"every {days} days"
    if seconds % 3600 == 0:
        hours = seconds // 3600
        return "every hour" if hours == 1 else f"every {hours} h"
    if seconds % 60 == 0:
        return f"every {seconds // 60} min"
    return f"every {seconds}s"


# -- rows shown in the UI -----------------------------------------------------


@dataclasses.dataclass
class StationRow:
    id: int = 0
    name: str = ""
    callsign: str = ""
    ports: str = ""
    """The names of its ports."""
    enabled: bool = False
    transmit: bool = True
    path: str = ""
    tags: str = ""
    state: str = "off"
    color: str = "gray"
    since: str = ""
    rx: int = 0
    tx: int = 0
    held: int = 0
    deferred: int = 0
    last_rx: str = ""


@dataclasses.dataclass
class PortRow:
    id: int = 0
    name: str = ""
    url: str = ""
    login: str = ""
    owner: str = ""
    enabled: bool = True
    transmit: bool = True
    shared: bool = False
    tags: str = ""
    can_edit: bool = False
    state: str = "off"
    color: str = "gray"
    since: str = ""
    last_error: str = ""
    rx: int = 0
    tx: int = 0
    last_rx: str = ""


@dataclasses.dataclass
class TriggerRow:
    id: int = 0
    name: str = ""
    kind: str = ""
    action: str = ""
    action_label: str = ""
    enabled: bool = True
    when: str = ""
    """In words: 'every 6 h', or 'message from N0CALL-* matching ^ping'."""
    tags: str = ""
    last_fired: str = ""
    fire_count: int = 0


@dataclasses.dataclass
class PolicyRow:
    id: int = 0
    name: str = ""
    owner: str = ""
    is_global: bool = False
    enabled: bool = True
    summary: str = ""
    note: str = ""
    can_edit: bool = False


@dataclasses.dataclass
class RunRow:
    id: int = 0
    name: str = ""
    ok: bool = True
    detail: str = ""
    at: str = ""


@dataclasses.dataclass
class PacketRow:
    id: int = 0
    direction: str = ""
    packet_type: str = ""
    tnc2: str = ""
    port: str = ""
    tags: str = ""
    detail: str = ""
    at: str = ""


@dataclasses.dataclass
class HeardRow:
    callsign: str = ""
    latitude: str = ""
    longitude: str = ""
    comment: str = ""
    symbol: str = ""
    port: str = ""
    heard_at: str = ""
    map_url: str = ""


@dataclasses.dataclass
class ParamRow:
    name: str = ""
    label: str = ""
    value: str = ""
    help: str = ""
    required: bool = False
    secret: bool = False
    preview: str = ""
    """The value filled in from the sample packet."""
    preview_error: str = ""


@dataclasses.dataclass
class FieldRow:
    """A template field, for the reference and for completing ``{``."""

    name: str = ""
    description: str = ""
    available: str = ""
    example: str = ""
    when: str = ""


@dataclasses.dataclass
class UserRow:
    id: int = 0
    username: str = ""
    callsign: str = ""
    is_admin: bool = False


@dataclasses.dataclass
class TokenRow:
    id: int = 0
    name: str = ""
    created: str = ""
    last_used: str = ""


def handles_api_errors(fn: t.Callable) -> t.Callable:
    """Show an API error as a toast; send the browser to log in on a 401."""

    @functools.wraps(fn)
    async def wrapper(self: "AuthState", *args: t.Any, **kwargs: t.Any) -> t.Any:
        try:
            return await fn(self, *args, **kwargs)
        except ApiError as exc:
            if exc.status == 401:
                self.token = ""
                return rx.redirect("/login")
            return rx.toast.error(str(exc), close_button=True)

    return wrapper


# -- states -------------------------------------------------------------------


class AuthState(rx.State):
    token: str = rx.LocalStorage("", name="aprs_stations_token")
    username: str = ""
    is_admin: bool = False
    needs_admin: bool = False

    async def api(self, method: str, path: str, **kwargs: t.Any) -> t.Any:
        return await request(self.token, method, path, **kwargs)

    @rx.event
    @handles_api_errors
    async def require_login(self):
        """``on_load`` for every page but the login page."""
        if not self.token:
            return rx.redirect("/login")
        me = await self.api("GET", "/api/me")
        self.username, self.is_admin = me["username"], me["is_admin"]

    @rx.event
    @handles_api_errors
    async def load_login(self):
        self.needs_admin = (await self.api("GET", "/api/setup"))["needs_admin"]

    @rx.event
    @handles_api_errors
    async def login(self, form: dict[str, str]):
        path = "/api/setup" if self.needs_admin else "/api/auth/login"
        body = {
            "username": form.get("username", ""),
            "password": form.get("password", ""),
        }
        out = await request("", "POST", path, json=body)
        self.token = out["token"]
        self.username = out["user"]["username"]
        self.is_admin = out["user"]["is_admin"]
        self.needs_admin = False
        return rx.redirect("/")

    @rx.event
    async def logout(self):
        try:
            await self.api("POST", "/api/auth/logout")
        except ApiError:
            pass
        self.token = ""
        return rx.redirect("/login")


def _station_row(s: dict, port_names: dict[int, str]) -> StationRow:
    status = s.get("status") or {}
    state = status.get("state", "off")
    return StationRow(
        id=s["id"],
        name=s["name"],
        callsign=s["callsign"],
        ports=", ".join(port_names.get(p, f"#{p}") for p in s["port_ids"]) or "no ports",
        enabled=s["enabled"],
        transmit=s["transmit"],
        path=s["path"],
        tags=" ".join(s["tags"]),
        state=state,
        color=STATE_COLORS.get(state, "gray"),
        since=_str(status.get("since")),
        rx=status.get("rx", 0),
        tx=status.get("tx", 0),
        held=status.get("held", 0),
        deferred=status.get("deferred", 0),
        last_rx=_str(status.get("last_rx")),
    )


def _port_row(p: dict) -> PortRow:
    status = p.get("status") or {}
    state = status.get("state", "off")
    return PortRow(
        id=p["id"],
        name=p["name"],
        url=p["url"],
        login=p["login"],
        owner=p["owner"],
        enabled=p["enabled"],
        transmit=p["transmit"],
        shared=p["shared"],
        tags=" ".join(p["tags"]),
        can_edit=p["can_edit"],
        state=state,
        color=STATE_COLORS.get(state, "gray"),
        since=_str(status.get("since")),
        last_error=status.get("last_error", ""),
        rx=status.get("rx", 0),
        tx=status.get("tx", 0),
        last_rx=_str(status.get("last_rx")),
    )


STATION_FORM = {
    "name": "",
    "callsign": "",
    "path": "WIDE1-1,WIDE2-1",
    "latitude": "",
    "longitude": "",
    "symbol": "/-",
    "comment": "",
    "transmit": "true",
    "tags": "",
}


def _split_tags(text: str) -> list[str]:
    """Tags typed in a field, separated by commas or spaces."""
    return [tag for tag in re.split(r"[,\s]+", text) if tag]


def _station_body(form: dict[str, str], port_ids: list[int]) -> dict[str, t.Any]:
    body: dict[str, t.Any] = {k: v.strip() for k, v in form.items() if k in STATION_FORM}
    for key in ("latitude", "longitude"):
        body[key] = float(body[key]) if body.get(key) else None
    body["transmit"] = form.get("transmit", "true") == "true"
    body["tags"] = (
        _split_tags(form.get("tags", "")) if form.get("tags", "").strip() else None
    )
    body["port_ids"] = port_ids
    return body


async def _port_choices(state: "AuthState") -> list[PortRow]:
    return [_port_row(p) for p in await state.api("GET", "/api/ports")]


class StationsState(AuthState):
    """The dashboard: the user's stations, and switching them on and off."""

    stations: list[StationRow] = []
    ports: list[PortRow] = []
    new_station: dict[str, str] = dict(STATION_FORM)
    new_ports: list[int] = []
    new_open: bool = False

    @rx.event
    @handles_api_errors
    async def load(self):
        if not self.token:
            return
        self.ports = await _port_choices(self)
        names = {p.id: p.name for p in self.ports}
        self.stations = [
            _station_row(s, names) for s in await self.api("GET", "/api/stations")
        ]

    @rx.event
    @handles_api_errors
    async def toggle(self, station_id: int, enabled: bool):
        await self.api("PATCH", f"/api/stations/{station_id}", json={"enabled": enabled})
        return StationsState.load

    @rx.event
    def set_new(self, key: str, value: str | bool):
        self.new_station[key] = _form_value(value)

    @rx.event
    def set_new_port(self, port_id: int, on: bool):
        self.new_ports = _toggled(self.new_ports, port_id, on)

    @rx.event
    def set_new_open(self, value: bool):
        self.new_open = value
        if value:
            self.new_station = dict(STATION_FORM)
            self.new_ports = [p.id for p in self.ports[:1]]

    @rx.event
    @handles_api_errors
    async def create(self):
        try:
            body = _station_body(self.new_station, self.new_ports)
        except ValueError:
            return rx.toast.error("latitude and longitude are numbers, like 47.6062")
        station = await self.api("POST", "/api/stations", json=body)
        self.new_open = False
        return rx.redirect(f"/station/{station['id']}")


def _toggled(ids: list[int], item: int, on: bool) -> list[int]:
    ids = [i for i in ids if i != item]
    return sorted([*ids, item]) if on else ids


class StationState(AuthState):
    """One station's page: its status, triggers, logs and settings."""

    station_id: int = 0
    station: StationRow = StationRow()
    settings: dict[str, str] = {}
    ports: list[PortRow] = []
    station_ports: list[int] = []
    triggers: list[TriggerRow] = []
    runs: list[RunRow] = []
    packets: list[PacketRow] = []
    heard: list[HeardRow] = []
    tab: str = "activity"
    packet_filter: str = "all"

    # the trigger dialog
    actions: list[dict[str, t.Any]] = []
    trigger_open: bool = False
    trigger_id: int = 0
    trigger: dict[str, str] = {}
    params: list[ParamRow] = []
    template_fields: list[FieldRow] = []
    complete_for: str = ""
    """The field being completed: ``param:<name>`` or ``tags``."""
    completions: list[FieldRow] = []
    # the preview: the latest matching packet, and the action filled in from it
    sample_tnc2: str = ""
    sample_port: str = ""
    sample_at: str = ""
    sample_tags: str = ""
    sample_note: str = ""
    preview_tags: str = ""
    preview_tags_error: str = ""
    preview_output: str = ""
    """What a relay would send, for the sample packet."""

    # sending by hand
    send_kind: str = "message"
    send_to: str = ""
    send_text: str = ""

    @rx.var
    def action_labels(self) -> dict[str, str]:
        return {a["name"]: a["label"] for a in self.actions}

    @rx.var
    def action_names(self) -> list[str]:
        kind = self.trigger.get("kind", "schedule")
        return [a["name"] for a in self.actions if kind == "event" or not a["event_only"]]

    @rx.var
    def action_description(self) -> str:
        for a in self.actions:
            if a["name"] == self.trigger.get("action"):
                return a["description"]
        return ""

    @rx.event
    @handles_api_errors
    async def load(self):
        if not self.token:
            return
        sid = self.sid or "0"  # the route's [sid]
        try:
            self.station_id = int(sid)
        except ValueError:
            return rx.redirect("/")
        self.actions = await self.api("GET", "/api/actions")
        self.template_fields = [
            FieldRow(
                name=f["name"],
                description=f["description"],
                available=f["available"],
                example=f["example"],
                when=f["when"],
            )
            for f in await self.api("GET", "/api/templates")
        ]
        self.ports = await _port_choices(self)
        s = await self.api("GET", f"/api/stations/{self.station_id}")
        self.settings = {
            k: (
                "true"
                if v is True
                else "false"
                if v is False
                else ", ".join(v)
                if isinstance(v, list)
                else _str(v)
            )
            for k, v in s.items()
            if k in STATION_FORM
        }
        self.station_ports = list(s["port_ids"])
        await self._refresh(s)

    async def _refresh(self, s: dict | None = None):
        sid = self.station_id
        if s is None:
            s = await self.api("GET", f"/api/stations/{sid}")
        self.station = _station_row(s, {p.id: p.name for p in self.ports})
        labels = {a["name"]: a["label"] for a in self.actions}
        self.triggers = [
            TriggerRow(
                id=tr["id"],
                name=tr["name"],
                kind=tr["kind"],
                action=tr["action"],
                action_label=labels.get(tr["action"], tr["action"]),
                enabled=tr["enabled"],
                when=_when(tr),
                tags=" ".join(tr["tags"]),
                last_fired=_str(tr["last_fired"]),
                fire_count=tr["fire_count"],
            )
            for tr in await self.api("GET", f"/api/stations/{sid}/triggers")
        ]
        await self._refresh_logs()

    async def _refresh_logs(self):
        sid = self.station_id
        names = {p.id: p.name for p in self.ports}
        self.runs = [
            RunRow(
                id=r["id"],
                name=r["trigger_name"],
                ok=r["ok"],
                detail=r["detail"],
                at=r["at"],
            )
            for r in await self.api(
                "GET", f"/api/stations/{sid}/runs", params={"limit": 50}
            )
        ]
        params: dict[str, t.Any] = {"limit": 100}
        if self.packet_filter != "all":
            params["direction"] = self.packet_filter
        self.packets = [
            PacketRow(
                id=p["id"],
                direction=p["direction"],
                packet_type=p["packet_type"],
                tnc2=p["tnc2"],
                port=names.get(p["port_id"], "") if p["port_id"] else "",
                tags=" ".join(p["tags"]),
                detail=p["detail"],
                at=p["at"],
            )
            for p in await self.api("GET", f"/api/stations/{sid}/packets", params=params)
        ]
        self.heard = [
            HeardRow(
                callsign=h["callsign"],
                latitude=f"{h['latitude']:.4f}",
                longitude=f"{h['longitude']:.4f}",
                comment=h["comment"],
                symbol=h["symbol"],
                port=names.get(h["port_id"], ""),
                heard_at=h["heard_at"],
                map_url=f"https://www.openstreetmap.org/?mlat={h['latitude']:.5f}"
                f"&mlon={h['longitude']:.5f}#map=14/{h['latitude']:.5f}/{h['longitude']:.5f}",
            )
            for h in await self.api(
                "GET", f"/api/stations/{sid}/heard", params={"limit": 200}
            )
        ]

    @rx.event
    @handles_api_errors
    async def tick(self, _: t.Any = None):
        """Polled every few seconds while the page is open."""
        if not self.token or not self.station_id:
            return
        s = await self.api("GET", f"/api/stations/{self.station_id}")
        self.station = _station_row(s, {p.id: p.name for p in self.ports})
        await self._refresh_logs()

    @rx.event
    def set_tab(self, tab: str):
        self.tab = tab

    @rx.event
    @handles_api_errors
    async def set_packet_filter(self, value: str | list[str]):
        self.packet_filter = value if isinstance(value, str) else value[0]
        await self._refresh_logs()

    # -- the station --

    @rx.event
    @handles_api_errors
    async def toggle(self, enabled: bool):
        s = await self.api(
            "PATCH", f"/api/stations/{self.station_id}", json={"enabled": enabled}
        )
        await self._refresh(s)

    @rx.event
    def set_setting(self, key: str, value: str | bool):
        self.settings[key] = _form_value(value)

    @rx.event
    @handles_api_errors
    async def set_port(self, port_id: int, on: bool):
        """Move the station onto or off a port right away (nothing reconnects)."""
        ports = _toggled(self.station_ports, port_id, on)
        s = await self.api(
            "PATCH", f"/api/stations/{self.station_id}", json={"port_ids": ports}
        )
        self.station_ports = list(s["port_ids"])
        await self._refresh(s)

    @rx.event
    @handles_api_errors
    async def save_settings(self):
        try:
            body = _station_body(self.settings, self.station_ports)
        except ValueError:
            return rx.toast.error("latitude and longitude are numbers, like 47.6062")
        body["tags"] = body["tags"] or []
        s = await self.api("PATCH", f"/api/stations/{self.station_id}", json=body)
        await self._refresh(s)
        return rx.toast.success("Saved")

    @rx.event
    @handles_api_errors
    async def delete_station(self):
        await self.api("DELETE", f"/api/stations/{self.station_id}")
        return rx.redirect("/")

    # -- triggers --

    def _params_for(self, action: str, values: dict[str, t.Any]) -> list[ParamRow]:
        spec = next((a for a in self.actions if a["name"] == action), None)
        if spec is None:
            return []
        return [
            ParamRow(
                name=p["name"],
                label=p["label"],
                value=_str(values.get(p["name"]) or p["default"]),
                help=p["help"],
                required=p["required"],
                secret=p["secret"],
            )
            for p in spec["params"]
        ]

    @rx.event
    async def new_trigger(self, kind: str):
        self.trigger_id = 0
        self.trigger = {
            "name": "",
            "kind": kind,
            "action": "send_status" if kind == "schedule" else "reply",
            "enabled": "true",
            "interval_minutes": "60",
            "fire_on_start": "false",
            "match_tags": "type:message, to:me" if kind == "event" else "",
            "match_text": "",
            "days": "",
            "start_time": "",
            "end_time": "",
            "within_km": "",
            "cooldown_seconds": "60",
            "tags": "",
        }
        self.params = self._params_for(self.trigger["action"], {})
        self.complete_for = ""
        self.trigger_open = True
        await self._preview()

    @rx.event
    @handles_api_errors
    async def edit_trigger(self, trigger_id: int):
        tr = await self.api("GET", f"/api/triggers/{trigger_id}")
        self.trigger_id = trigger_id
        self.trigger = {
            "name": tr["name"],
            "kind": tr["kind"],
            "action": tr["action"],
            "enabled": "true" if tr["enabled"] else "false",
            "interval_minutes": _str(
                round(tr["interval_seconds"] / 60, 2) if tr["interval_seconds"] else ""
            ).removesuffix(".0"),
            "fire_on_start": "true" if tr["fire_on_start"] else "false",
            "match_tags": ", ".join(tr["match_tags"]),
            "match_text": tr["match_text"],
            "days": tr["days"],
            "start_time": tr["start_time"],
            "end_time": tr["end_time"],
            "within_km": _str(tr["within_km"]),
            "cooldown_seconds": _str(tr["cooldown_seconds"]),
            "tags": ", ".join(tr["tags"]),
        }
        self.params = self._params_for(tr["action"], tr["params"])
        self.complete_for = ""
        self.trigger_open = True
        await self._preview()

    @rx.event
    def set_trigger_open(self, value: bool):
        self.trigger_open = value

    @rx.event
    async def set_trigger_field(self, key: str, value: str | bool):
        value = _form_value(value)
        self.trigger[key] = value
        if key == "kind" and value == "schedule":
            spec = next(
                (a for a in self.actions if a["name"] == self.trigger["action"]), {}
            )
            if spec.get("event_only"):
                self.trigger["action"] = "send_status"
                key = "action"
        if key in ("action", "kind"):
            old = {p.name: p.value for p in self.params}
            self.params = self._params_for(self.trigger["action"], old)
        if key == "action" and value == "relay":
            self.trigger["cooldown_seconds"] = "0"  # repeat every packet
        self._complete("tags" if key == "tags" else "", value)
        await self._preview()

    @rx.event
    async def set_param(self, name: str, value: str):
        for p in self.params:
            if p.name == name:
                p.value = value
                self._complete("" if p.secret else f"param:{name}", value)
        self.params = list(self.params)
        await self._preview()

    def _complete(self, field: str, text: str) -> None:
        """Offer template fields while ``text`` ends in an open ``{``."""
        spec = next((a for a in self.actions if a["name"] == self.trigger["action"]), {})
        usable = {"always"}
        if self.trigger.get("kind") == "event":
            usable.add("heard")
        if spec.get("lookup"):
            usable.add("lookup")
        names = [f.name for f in self.template_fields if f.when in usable]
        try:
            names += list(re.compile(self.trigger.get("match_text", "")).groupindex)
        except re.error:
            pass
        found = completions(text, names) if field else None
        if not found or not found[1]:
            self.complete_for, self.completions = "", []
            return
        info = {f.name: f for f in self.template_fields}
        self.complete_for = field
        self.completions = [
            info.get(n, FieldRow(name=n, description="from the regex")) for n in found[1]
        ][:12]

    @rx.event
    async def complete(self, name: str):
        """Finish the open ``{`` in the field being completed with ``{name}``."""
        field = self.complete_for
        if field == "tags":
            text = self.trigger["tags"]
        else:
            text = next((p.value for p in self.params if f"param:{p.name}" == field), "")
        found = completions(text, [name])
        if found is None:
            return
        text = text[: found[0]] + "{" + name + "}"
        self.complete_for, self.completions = "", []
        if field == "tags":
            self.trigger["tags"] = text
        else:
            for p in self.params:
                if f"param:{p.name}" == field:
                    p.value = text
            self.params = list(self.params)
        await self._preview()

    def _trigger_body(self) -> dict[str, t.Any]:
        """The trigger as the API takes it; ValueError for a bad number."""
        tr = self.trigger
        try:
            interval = (
                round(float(tr["interval_minutes"]) * 60)
                if tr["interval_minutes"]
                else None
            )
            within = float(tr["within_km"]) if tr["within_km"].strip() else None
            cooldown = int(tr["cooldown_seconds"] or 0)
        except ValueError:
            raise ValueError("interval, distance and cooldown are numbers") from None
        return {
            "name": tr["name"].strip(),
            "kind": tr["kind"],
            "action": tr["action"],
            "enabled": tr["enabled"] == "true",
            "interval_seconds": interval if tr["kind"] == "schedule" else None,
            "fire_on_start": tr["fire_on_start"] == "true",
            "match_tags": _split_tags(tr["match_tags"]),
            "match_text": tr["match_text"],
            "days": tr["days"].strip(),
            "start_time": tr["start_time"].strip(),
            "end_time": tr["end_time"].strip(),
            "within_km": within,
            "cooldown_seconds": cooldown,
            "params": {p.name: p.value for p in self.params},
            "tags": _split_tags(tr["tags"]),
        }

    async def _preview(self) -> None:
        """Find the latest packet the trigger matches, and fill in its action."""
        try:
            body = self._trigger_body()
            r = await self.api(
                "POST", f"/api/stations/{self.station_id}/triggers/preview", json=body
            )
        except (ValueError, ApiError) as exc:
            self.sample_note = str(exc)
            return
        packet = r["packet"]
        self.sample_tnc2 = packet["tnc2"] if packet else ""
        self.sample_port = packet["port"] if packet else ""
        self.sample_at = packet["at"] if packet else ""
        self.sample_tags = " ".join(packet["tags"]) if packet else ""
        if packet or self.trigger.get("kind") != "event":
            self.sample_note = ""
        else:
            self.sample_note = (
                f"None of the last {r['scanned']} packets heard on this station's "
                "ports match yet."
                if r["scanned"]
                else "Nothing heard on this station's ports yet."
            )
        for p in self.params:
            got = r["params"].get(p.name)
            p.preview = got["value"] if got else ""
            p.preview_error = got["error"] if got else ""
        self.params = list(self.params)
        self.preview_output = r["output"]
        self.preview_tags = " ".join(r["tags"])
        self.preview_tags_error = r["tags_error"]

    @rx.event
    @handles_api_errors
    async def save_trigger(self):
        try:
            body = self._trigger_body()
        except ValueError as exc:
            return rx.toast.error(str(exc))
        if not body["tags"] and not self.trigger_id:
            del body["tags"]  # the API's default: user:<me>
        if self.trigger_id:
            await self.api("PATCH", f"/api/triggers/{self.trigger_id}", json=body)
        else:
            await self.api("POST", f"/api/stations/{self.station_id}/triggers", json=body)
        self.trigger_open = False
        await self._refresh()

    @rx.event
    @handles_api_errors
    async def toggle_trigger(self, trigger_id: int, enabled: bool):
        await self.api("PATCH", f"/api/triggers/{trigger_id}", json={"enabled": enabled})
        await self._refresh()

    @rx.event
    @handles_api_errors
    async def delete_trigger(self, trigger_id: int):
        await self.api("DELETE", f"/api/triggers/{trigger_id}")
        await self._refresh()

    @rx.event
    @handles_api_errors
    async def fire_trigger(self, trigger_id: int):
        run = await self.api("POST", f"/api/triggers/{trigger_id}/fire")
        await self._refresh()
        if run["ok"]:
            return rx.toast.success(run["detail"])
        return rx.toast.warning(run["detail"], close_button=True)

    # -- sending by hand --

    @rx.event
    def set_send_kind(self, value: str):
        self.send_kind = value

    @rx.event
    def set_send_to(self, value: str):
        self.send_to = value

    @rx.event
    def set_send_text(self, value: str):
        self.send_text = value

    @rx.event
    @handles_api_errors
    async def send(self):
        run = await self.api(
            "POST",
            f"/api/stations/{self.station_id}/send",
            json={"kind": self.send_kind, "to": self.send_to, "text": self.send_text},
        )
        await self._refresh_logs()
        if run["ok"]:
            self.send_text = ""
            return rx.toast.success(run["detail"])
        return rx.toast.warning(run["detail"], close_button=True)


def _seconds(value: float) -> str:
    seconds = int(value)
    return every(seconds).removeprefix("every ") if seconds >= 60 else f"{value:g}s"


def _when(tr: dict[str, t.Any]) -> str:
    """
    A trigger's condition in words.

    >>> _when({"kind": "schedule", "interval_seconds": 21600, "days": "", "start_time": "",
    ...        "end_time": ""})
    'every 6 h'
    >>> _when({"kind": "event", "match_tags": ["type:message", "to:me"],
    ...        "match_text": "^ping", "within_km": None, "days": "sat",
    ...        "start_time": "08:00", "end_time": ""})
    'type:message to:me matching /^ping/ sat from 08:00'
    """
    if tr["kind"] == "schedule":
        parts = [every(tr["interval_seconds"])]
    else:
        parts = [" ".join(tr["match_tags"]) or "any packet"]
        if tr["match_text"]:
            parts.append(f"matching /{tr['match_text']}/")
        if tr["within_km"]:
            parts.append(f"within {tr['within_km']:g} km")
    if tr["days"]:
        parts.append(tr["days"])
    if tr["start_time"]:
        parts.append(f"from {tr['start_time']}")
    if tr["end_time"]:
        parts.append(f"until {tr['end_time']}")
    return " ".join(parts)


class AdminState(AuthState):
    """Users (for admins) and the user's own account and API tokens."""

    users: list[UserRow] = []
    tokens: list[TokenRow] = []
    new_token: str = ""

    @rx.event
    @handles_api_errors
    async def load(self):
        if not self.token:
            return
        me = await self.api("GET", "/api/me")
        if me["is_admin"]:
            self.users = [
                UserRow(
                    id=u["id"],
                    username=u["username"],
                    callsign=u["callsign"],
                    is_admin=u["is_admin"],
                )
                for u in await self.api("GET", "/api/users")
            ]
        self.tokens = [
            TokenRow(
                id=x["id"],
                name=x["name"],
                created=x["created"],
                last_used=_str(x["last_used"]),
            )
            for x in await self.api("GET", "/api/me/tokens")
        ]

    @rx.event
    @handles_api_errors
    async def add_user(self, form: dict[str, str]):
        await self.api(
            "POST",
            "/api/users",
            json={
                "username": form.get("username", "").strip(),
                "password": form.get("password", ""),
                "callsign": form.get("callsign", "").strip(),
                "is_admin": form.get("is_admin") == "on",
            },
        )
        await self.load()
        return rx.toast.success(f"Added {form.get('username')}")

    @rx.event
    @handles_api_errors
    async def delete_user(self, user_id: int):
        await self.api("DELETE", f"/api/users/{user_id}")
        await self.load()

    @rx.event
    @handles_api_errors
    async def set_admin(self, user_id: int, value: bool):
        await self.api("PATCH", f"/api/users/{user_id}", json={"is_admin": value})
        await self.load()

    @rx.event
    @handles_api_errors
    async def change_password(self, form: dict[str, str]):
        if not form.get("password"):
            return rx.toast.error("type a new password")
        await self.api("PATCH", "/api/me", json={"password": form["password"]})
        return rx.toast.success("Password changed")

    @rx.event
    @handles_api_errors
    async def create_token(self, form: dict[str, str]):
        out = await self.api(
            "POST", "/api/me/tokens", json={"name": form.get("name") or "script"}
        )
        self.new_token = out["token"]
        await self.load()

    @rx.event
    @handles_api_errors
    async def delete_token(self, token_id: int):
        await self.api("DELETE", f"/api/me/tokens/{token_id}")
        self.new_token = ""
        await self.load()


PORT_FORM = {
    "name": "",
    "url": "kiss+tcp://localhost:8001",
    "login": "",
    "passcode": "-1",
    "aprsis_filter": "",
    "transmit": "true",
    "shared": "false",
    "tags": "",
}


class PortsState(AuthState):
    """Ports: the connections stations run on."""

    ports: list[PortRow] = []
    port_open: bool = False
    port_id: int = 0
    port: dict[str, str] = dict(PORT_FORM)

    @rx.event
    @handles_api_errors
    async def load(self):
        if not self.token:
            return
        self.ports = await _port_choices(self)

    @rx.event
    @handles_api_errors
    async def toggle(self, port_id: int, enabled: bool):
        await self.api("PATCH", f"/api/ports/{port_id}", json={"enabled": enabled})
        await self.load()

    @rx.event
    def new_port(self):
        self.port_id = 0
        self.port = dict(PORT_FORM)
        self.port_open = True

    @rx.event
    @handles_api_errors
    async def edit_port(self, port_id: int):
        p = await self.api("GET", f"/api/ports/{port_id}")
        self.port_id = port_id
        self.port = {
            k: (
                "true"
                if p[k] is True
                else "false"
                if p[k] is False
                else ", ".join(p[k])
                if isinstance(p[k], list)
                else _str(p[k])
            )
            for k in PORT_FORM
        }
        self.port_open = True

    @rx.event
    def set_port_open(self, value: bool):
        self.port_open = value

    @rx.event
    def set_field(self, key: str, value: str | bool):
        self.port[key] = _form_value(value)

    @rx.event
    @handles_api_errors
    async def save(self):
        f = self.port
        body: dict[str, t.Any] = {
            k: f[k].strip() for k in ("name", "url", "login", "passcode", "aprsis_filter")
        }
        body["transmit"] = f["transmit"] == "true"
        body["shared"] = f["shared"] == "true"
        if f["tags"].strip() or self.port_id:
            body["tags"] = _split_tags(f["tags"])
        if self.port_id:
            await self.api("PATCH", f"/api/ports/{self.port_id}", json=body)
        else:
            await self.api("POST", "/api/ports", json=body)
        self.port_open = False
        await self.load()

    @rx.event
    @handles_api_errors
    async def delete(self, port_id: int):
        await self.api("DELETE", f"/api/ports/{port_id}")
        await self.load()


POLICY_FORM = {
    "name": "",
    "is_global": "false",
    "enabled": "true",
    "match_tags": "",
    "match_regex": "",
    "days": "",
    "start_time": "",
    "end_time": "",
    "add_tags": "",
    "remove_tags": "",
    "change_path": "false",
    "set_path": "",
    "block": "false",
    "min_interval_seconds": "0",
    "throttle_by": "",
    "over_limit": "drop",
    "note": "",
}


class PoliciesState(AuthState):
    """The user's policies and the global ones, in the order they run."""

    policies: list[PolicyRow] = []
    policy_open: bool = False
    policy_id: int = 0
    policy: dict[str, str] = dict(POLICY_FORM)
    test_tnc2: str = "N0CALL-9>APRS:>on the air"
    test_tags: str = "type:status station:Mobile"
    test_result: str = ""

    @rx.event
    @handles_api_errors
    async def load(self):
        if not self.token:
            return
        self.policies = [
            PolicyRow(
                id=p["id"],
                name=p["name"],
                owner=p["owner"],
                is_global=p["is_global"],
                enabled=p["enabled"],
                summary=p["summary"],
                note=p["note"],
                can_edit=p["can_edit"],
            )
            for p in await self.api("GET", "/api/policies")
        ]

    @rx.event
    def new_policy(self, is_global: bool = False):
        self.policy_id = 0
        self.policy = dict(POLICY_FORM) | {"is_global": "true" if is_global else "false"}
        self.policy_open = True

    @rx.event
    @handles_api_errors
    async def edit_policy(self, policy_id: int):
        p = await self.api("GET", f"/api/policies/{policy_id}")
        self.policy_id = policy_id
        form = {}
        for key in POLICY_FORM:
            value = p.get(key)
            if isinstance(value, bool):
                form[key] = "true" if value else "false"
            elif isinstance(value, list):
                form[key] = ", ".join(value)
            elif isinstance(value, float):
                form[key] = f"{value:g}"
            else:
                form[key] = _str(value)
        form["change_path"] = "true" if p["set_path"] is not None else "false"
        self.policy = form
        self.policy_open = True

    @rx.event
    def set_policy_open(self, value: bool):
        self.policy_open = value

    @rx.event
    def set_field(self, key: str, value: str | bool):
        self.policy[key] = _form_value(value)

    @rx.event
    @handles_api_errors
    async def save(self):
        f = self.policy
        try:
            interval = float(f["min_interval_seconds"] or 0)
        except ValueError:
            return rx.toast.error("the throttle interval is a number of seconds")
        body: dict[str, t.Any] = {
            "name": f["name"].strip(),
            "enabled": f["enabled"] == "true",
            "match_tags": _split_tags(f["match_tags"]),
            "match_regex": f["match_regex"],
            "days": f["days"].strip(),
            "start_time": f["start_time"].strip(),
            "end_time": f["end_time"].strip(),
            "add_tags": _split_tags(f["add_tags"]),
            "remove_tags": _split_tags(f["remove_tags"]),
            "set_path": f["set_path"].strip() if f["change_path"] == "true" else None,
            "block": f["block"] == "true",
            "min_interval_seconds": interval,
            "throttle_by": f["throttle_by"].strip(),
            "over_limit": f["over_limit"],
            "note": f["note"],
        }
        if self.policy_id:
            await self.api("PATCH", f"/api/policies/{self.policy_id}", json=body)
        else:
            body["is_global"] = f["is_global"] == "true"
            body["position"] = len(self.policies) * 10
            await self.api("POST", "/api/policies", json=body)
        self.policy_open = False
        await self.load()

    @rx.event
    @handles_api_errors
    async def toggle(self, policy_id: int, enabled: bool):
        await self.api("PATCH", f"/api/policies/{policy_id}", json={"enabled": enabled})
        await self.load()

    @rx.event
    @handles_api_errors
    async def delete(self, policy_id: int):
        await self.api("DELETE", f"/api/policies/{policy_id}")
        await self.load()

    @rx.event
    @handles_api_errors
    async def move(self, policy_id: int, step: int):
        """Move a policy up (-1) or down (1) among its own scope."""
        row = next((p for p in self.policies if p.id == policy_id), None)
        if row is None:
            return
        scope = [
            p
            for p in self.policies
            if p.is_global == row.is_global and p.owner == row.owner
        ]
        i = scope.index(row)
        j = i + step
        if not 0 <= j < len(scope):
            return
        scope[i], scope[j] = scope[j], scope[i]
        for position, p in enumerate(scope):
            await self.api(
                "PATCH", f"/api/policies/{p.id}", json={"position": position * 10}
            )
        await self.load()

    @rx.event
    def set_test_tnc2(self, value: str):
        self.test_tnc2 = value

    @rx.event
    def set_test_tags(self, value: str):
        self.test_tags = value

    @rx.event
    @handles_api_errors
    async def run_test(self):
        r = await self.api(
            "POST",
            "/api/policies/test",
            json={"tnc2": self.test_tnc2, "tags": _split_tags(self.test_tags)},
        )
        ran = " → ".join(r["trace"]) or "no policy matched"
        outcome = {"send": "sent", "drop": "dropped", "defer": "deferred"}[r["verdict"]]
        self.test_result = (
            f"{outcome.upper()}{': ' + r['reason'] if r['reason'] else ''}\n"
            f"policies: {ran}\npacket: {r['tnc2']}\ntags: {' '.join(r['tags'])}"
        )
