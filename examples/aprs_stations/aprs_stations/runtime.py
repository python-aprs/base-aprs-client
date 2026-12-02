"""
Runs the enabled stations: one ``StationRunner`` per station, all on one loop.

Each runner owns an ``AsyncClient`` on the station's connection, logs what
it hears and sends, remembers the last position of each callsign heard,
fires the station's triggers, and passes everything it transmits (acks and
retries included) through the station's policies (``TxGate``).

The ``Supervisor`` starts a runner for each enabled station and is told
(``sync``) when a station, trigger or policy changes, so edits apply
without a restart. Only a change to the connection itself (callsign,
connection URL, passcode, filter) reconnects.
"""

import asyncio
import collections
import contextlib
import datetime
import fnmatch
import logging
import math
import re
import time
import typing as t

import attrs
from aprs import (
    APRSFrame,
    InformationField,
    ItemReport,
    Message,
    ObjectReport,
    Position,
    PositionReport,
    StatusReport,
)
from sqlalchemy import delete, func, select, update

from base_aprs_client import (
    AsyncClient,
    MaximumRetryExceeded,
    MessageRejected,
    NotConnected,
)
from base_aprs_client.aio import ReconnectPolicy
from base_aprs_client.common import path_split, truncate_message
from base_aprs_client.store import utcnow

from .actions import ACTIONS, ActionError, age
from .models import (
    Database,
    HeardPosition,
    OverLimit,
    PacketLog,
    PacketType,
    Policy,
    Station,
    Trigger,
    TriggerKind,
    TriggerRun,
)
from .templates import TemplateError, render

logger = logging.getLogger(__name__)

KEEP_PACKETS = 5000
"""Packets kept in each station's log."""
KEEP_RUNS = 1000
"""Trigger runs kept in each station's activity log."""
MAX_DEFERRED = 50
"""Packets a defer policy holds before it drops the oldest."""
MIN_REFIRE_SECONDS = 5.0
"""An event trigger never fires twice this quickly for the same sender."""
START_DELAY = 3.0
"""Seconds after a station starts before ``fire_on_start`` triggers fire."""
CONNECTION_FIELDS = ("callsign", "connection", "passcode", "aprsis_filter")


# -- packets ------------------------------------------------------------------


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


def _same_call(a: str, b: str) -> bool:
    return a.strip().upper() == b.strip().upper()


# -- configuration snapshots --------------------------------------------------


@attrs.define
class StationConfig:
    """A station with its triggers and policies, as loaded from the database."""

    station: Station
    triggers: list[Trigger]
    policies: list[Policy]

    @classmethod
    async def load(cls, db: Database, station_id: int) -> "StationConfig | None":
        async with db.session() as session:
            station = await session.get(Station, station_id)
            if station is None:
                return None
            triggers = (
                await session.scalars(
                    select(Trigger)
                    .where(Trigger.station_id == station_id)
                    .order_by(Trigger.id)
                )
            ).all()
            policies = (
                await session.scalars(
                    select(Policy)
                    .where(Policy.station_id == station_id)
                    .order_by(Policy.id)
                )
            ).all()
        return cls(station, list(triggers), list(policies))

    def connection_key(self) -> tuple:
        return tuple(getattr(self.station, f) for f in CONNECTION_FIELDS)


# -- transmit policies --------------------------------------------------------


@attrs.define(eq=False)
class StationClient(AsyncClient):
    """An ``AsyncClient`` whose every transmission passes through a ``TxGate``."""

    gate: "TxGate | None" = None

    def write(self, frame: APRSFrame, record: bool = True) -> None:
        if self.gate is not None:
            gated = self.gate.check(frame)
            if gated is None:
                return
            frame = gated
        super().write(frame, record)


class Held(Exception):
    """A policy held a packet back (dropped, or deferred to send later)."""


class TxGate:
    """
    Applies a station's policies to each packet it sends.

    The path policy for the packet's type (or ``any``) replaces the path.
    Each throttle policy that matches allows one packet per interval, and
    drops or defers the rest. Acks are only throttled by an ``ack`` policy,
    so a throttle on ``any`` never stops the station acking messages.
    """

    def __init__(self, runner: "StationRunner") -> None:
        self.runner = runner
        self.last_sent: dict[int, float] = {}
        self.deferred: dict[int, collections.deque[APRSFrame]] = {}
        self.timers: dict[int, asyncio.TimerHandle] = {}
        self.held_reason = ""
        self.last_frame: APRSFrame | None = None
        """The last frame let through, as sent (after any path change)."""
        self._flushing: APRSFrame | None = None

    @property
    def deferred_count(self) -> int:
        return sum(len(q) for q in self.deferred.values())

    def _matching(self, kind: PacketType) -> list[Policy]:
        out = []
        for policy in self.runner.config.policies:
            if not policy.enabled:
                continue
            if policy.packet_type == kind or (
                policy.packet_type == PacketType.ANY and kind != PacketType.ACK
            ):
                out.append(policy)
        return out

    def check(self, frame: APRSFrame) -> APRSFrame | None:
        """The frame to send (maybe re-pathed), or None if a policy holds it."""
        self.held_reason = ""
        station = self.runner.config.station
        kind = classify(frame.info)
        if not station.transmit:
            return self._hold(frame, kind, "receive only")
        policies = self._matching(kind)
        # the most specific path policy wins
        paths = [p for p in policies if p.path is not None]
        paths.sort(key=lambda p: p.packet_type == PacketType.ANY)
        if paths and _same_call(str(frame.source), station.callsign):
            frame = APRSFrame.ui(
                destination=frame.destination,
                source=frame.source,
                path=path_split(paths[0].path),
                info=frame.info,
            )
        now = time.monotonic()
        throttles = [p for p in policies if p.min_interval_seconds > 0]
        for policy in throttles:
            queue = self.deferred.get(policy.id)
            queued_ahead = queue and frame is not self._flushing
            wait = (
                self.last_sent.get(policy.id, -math.inf)
                + policy.min_interval_seconds
                - now
            )
            if wait <= 0 and not queued_ahead:
                continue
            what = f"{kind.value} limited to 1 per {policy.min_interval_seconds:g}s"
            if policy.over_limit == OverLimit.DEFER:
                self._defer(policy, frame, max(wait, 0.0))
                return self._hold(frame, kind, f"deferred: {what}", log=False)
            return self._hold(frame, kind, f"dropped: {what}")
        for policy in throttles:
            self.last_sent[policy.id] = now
        self.last_frame = frame
        return frame

    def _hold(
        self, frame: APRSFrame, kind: PacketType, reason: str, log: bool = True
    ) -> None:
        self.held_reason = reason
        if log:
            self.runner.held(frame, kind, reason)
        return None

    def _defer(self, policy: Policy, frame: APRSFrame, wait: float) -> None:
        queue = self.deferred.setdefault(policy.id, collections.deque())
        if frame is self._flushing:
            queue.appendleft(frame)
        else:
            if len(queue) >= MAX_DEFERRED:
                dropped = queue.popleft()
                self.runner.held(
                    dropped, classify(dropped.info), "dropped: defer queue full"
                )
            queue.append(frame)
            self.runner.held(
                frame, classify(frame.info), f"deferred {wait:.0f}s by policy"
            )
        if policy.id not in self.timers:
            loop = asyncio.get_running_loop()
            self.timers[policy.id] = loop.call_later(wait, self._flush, policy.id)

    def _flush(self, policy_id: int) -> None:
        self.timers.pop(policy_id, None)
        queue = self.deferred.get(policy_id)
        if not queue:
            return
        frame = queue.popleft()
        client = self.runner.client
        self._flushing = frame
        try:
            if client is None or not client.connected:
                queue.appendleft(frame)
                loop = asyncio.get_running_loop()
                self.timers[policy_id] = loop.call_later(5.0, self._flush, policy_id)
                return
            client.write(frame)  # re-checked: it may wait on another policy
        except Exception:  # pylint: disable=broad-except
            logger.exception("Could not send deferred frame %s", frame)
        finally:
            self._flushing = None
        if queue and policy_id not in self.timers:
            self._flush_later(policy_id)

    def _flush_later(self, policy_id: int) -> None:
        policy = next((p for p in self.runner.config.policies if p.id == policy_id), None)
        interval = policy.min_interval_seconds if policy else 0.0
        loop = asyncio.get_running_loop()
        self.timers[policy_id] = loop.call_later(interval, self._flush, policy_id)

    def reset(self) -> None:
        """Forget policies that were removed (their queues are dropped)."""
        live = {p.id for p in self.runner.config.policies if p.enabled}
        for policy_id in list(self.deferred):
            if policy_id not in live:
                self.deferred.pop(policy_id)
                timer = self.timers.pop(policy_id, None)
                if timer:
                    timer.cancel()

    def close(self) -> None:
        for timer in self.timers.values():
            timer.cancel()
        self.timers.clear()


# -- trigger firings ----------------------------------------------------------


class Firing:
    """
    One run of an action: the station, the packet that fired it (for an
    event), the template values, and what the action can do.
    """

    def __init__(
        self,
        runner: "StationRunner",
        trigger: Trigger | None,
        packet: APRSFrame | None = None,
        extra: dict[str, t.Any] | None = None,
    ) -> None:
        self.runner = runner
        self.trigger = trigger
        self.packet = packet
        self.station = runner.config.station
        now = datetime.datetime.now().astimezone()
        self.values: dict[str, t.Any] = {
            "call": self.station.callsign,
            "name": self.station.name,
            "time": now.strftime("%H:%M"),
            "date": now.strftime("%Y-%m-%d"),
            "utc": utcnow().strftime("%Y-%m-%dT%H:%MZ"),
        }
        if packet is not None:
            self.values |= packet_values(packet)
        if extra:
            self.values |= extra

    def render(self, template: str) -> str:
        return render(template, self.values)

    def _client(self) -> AsyncClient:
        client = self.runner.client
        if client is None or not client.connected:
            raise ActionError("not connected")
        return client

    def _sent(self, frame: APRSFrame | None) -> str:
        gate = self.runner.gate
        if gate.held_reason:
            raise ActionError(f"held by policy ({gate.held_reason}): {frame}")
        return f"sent {gate.last_frame or frame}"

    def send_status(self, text: str) -> str:
        if not text:
            raise ActionError("empty status")
        return self._sent(self._client().send_status(text[:62]))

    def send_position(self, comment: str) -> str:
        s = self.station
        if s.latitude is None or s.longitude is None:
            raise ActionError("the station has no position set")
        table, code = (s.symbol or "/-").ljust(2, "-")[:2]
        position = Position(
            lat=s.latitude,
            long=s.longitude,
            sym_table_id=table.encode(),
            symbol_code=code.encode(),
        )
        return self._sent(self._client().send_position(position, comment=comment[:43]))

    def send_bulletin(self, text: str, id: str = "0") -> str:
        return self._sent(self._client().send_bulletin(text, id=id or "0"))

    async def send_message(self, to: str, text: str, ack: bool = False) -> str:
        to = to.strip().upper()
        if not to or not text:
            raise ActionError("a message needs a recipient and text")
        client = self._client()
        futures = client.submit_message(to, truncate_message(text), ack=ack)
        if self.runner.gate.held_reason:
            for future in futures:
                future.cancel()
            raise ActionError(f"held by policy ({self.runner.gate.held_reason})")
        if not ack:
            return f"messaged {to}: {text}"
        try:
            (frame,) = await asyncio.gather(*futures)
        except MaximumRetryExceeded:
            raise ActionError(f"{to} never acked: {text}") from None
        except MessageRejected:
            raise ActionError(f"{to} rejected: {text}") from None
        return f"messaged {to}, acked: {text}"

    async def lookup_position(self, callsign: str) -> bool:
        """
        Add ``pos_*`` values for the last position heard from ``callsign``
        on any of the owner's stations. False if none was heard.
        """
        self.values["pos_call"] = callsign
        db = self.runner.supervisor.db
        async with db.session() as session:
            owner_stations = select(Station.id).where(
                Station.owner_id == self.station.owner_id
            )
            heard = await session.scalar(
                select(HeardPosition)
                .where(
                    HeardPosition.station_id.in_(owner_stations),
                    func.upper(HeardPosition.callsign) == callsign.upper(),
                )
                .order_by(HeardPosition.heard_at.desc())
                .limit(1)
            )
        if heard is None:
            s = self.station
            if _same_call(callsign, s.callsign) and s.latitude is not None:
                lat, lon, when, comment = s.latitude, s.longitude, utcnow(), s.comment
            else:
                return False
        else:
            lat, lon, when, comment = (
                heard.latitude,
                heard.longitude,
                heard.heard_at,
                heard.comment,
            )
        assert lon is not None
        self.values |= {
            "pos_lat": lat,
            "pos_lon": lon,
            "pos_age": age(when),
            "pos_time": when.astimezone().strftime("%Y-%m-%d %H:%M %Z"),
            "pos_comment": comment,
            "pos_map": map_url(lat, lon),
        }
        return True


# -- one station --------------------------------------------------------------


@attrs.define(eq=False)
class StationStatus:
    state: str = "off"
    """off, connecting, connected, reconnecting or error."""
    since: datetime.datetime | None = None
    last_error: str = ""
    rx: int = 0
    tx: int = 0
    held: int = 0
    last_rx: datetime.datetime | None = None
    last_tx: datetime.datetime | None = None


class StationRunner:
    def __init__(self, supervisor: "Supervisor", config: StationConfig) -> None:
        self.supervisor = supervisor
        self.config = config
        self.client: StationClient | None = None
        self.gate = TxGate(self)
        self.status = StationStatus()
        self._tasks: set[asyncio.Task] = set()
        self._schedules: dict[int, asyncio.Task] = {}
        self._cooldowns: dict[tuple[int, str], float] = {}
        self._packets: list[PacketLog] = []
        self._positions: dict[str, HeardPosition] = {}
        self._flush_wakeup = asyncio.Event()
        self._closing = False

    @property
    def station_id(self) -> int:
        return self.config.station.id

    @property
    def db(self) -> Database:
        return self.supervisor.db

    def _spawn(self, coro: t.Coroutine) -> asyncio.Task:
        task = asyncio.ensure_future(coro)
        self._tasks.add(task)
        task.add_done_callback(self._task_done)
        return task

    def _task_done(self, task: asyncio.Task) -> None:
        self._tasks.discard(task)
        if not task.cancelled() and task.exception() is not None:
            logger.error("Station task failed", exc_info=task.exception())

    # -- lifecycle --

    async def start(self) -> None:
        await self._seed_throttles()
        self._set_state("connecting")
        self._spawn(self._run_connection())
        self._spawn(self._run_flusher())
        self._start_schedules()

    async def _seed_throttles(self) -> None:
        """Count packets sent before a restart, so a restart can't bypass a limit."""
        now_mono, now = time.monotonic(), utcnow()
        async with self.db.session() as session:
            for policy in self.config.policies:
                if not policy.enabled or policy.min_interval_seconds <= 0:
                    continue
                query = select(func.max(PacketLog.at)).where(
                    PacketLog.station_id == self.station_id, PacketLog.direction == "tx"
                )
                if policy.packet_type == PacketType.ANY:
                    query = query.where(PacketLog.packet_type != PacketType.ACK)
                else:
                    query = query.where(PacketLog.packet_type == policy.packet_type)
                last = await session.scalar(query)
                if last is not None:
                    elapsed = (now - last).total_seconds()
                    self.gate.last_sent[policy.id] = now_mono - elapsed

    async def _run_connection(self) -> None:
        s = self.config.station
        delays = ReconnectPolicy(initial_delay=2.0, max_delay=120.0).delays()
        while not self._closing:
            client = StationClient.connect(
                s.callsign,
                s.connection,
                passcode=s.passcode or "-1",
                filter=s.aprsis_filter or None,
                default_path=s.path,
                reconnect=ReconnectPolicy(initial_delay=2.0, max_delay=120.0),
            )
            client.gate = self.gate
            client.on_frame(self._on_frame)
            client.on_message(self._on_message)
            client.on_transmit(self._on_transmit)
            client.connect_handlers.append(lambda _p: self._set_state("connected"))
            try:
                await asyncio.wait_for(client.start(), timeout=30)
            except (OSError, TimeoutError, ValueError) as exc:
                self.status.last_error = f"connect failed: {exc or type(exc).__name__}"
                self._set_state("error")
                with contextlib.suppress(Exception):
                    await client.close()
                await asyncio.sleep(next(delays))
                continue
            self.client = client
            self.status.last_error = ""
            self._set_state("connected")
            await self._watch_connection(client)
            return

    async def _watch_connection(self, client: StationClient) -> None:
        """Show reconnects in the status (the client reconnects by itself)."""
        while not self._closing:
            await asyncio.sleep(1.0)
            if client.connected and self.status.state != "connected":
                self._set_state("connected")
            elif not client.connected and self.status.state == "connected":
                self._set_state("reconnecting")

    def _set_state(self, state: str) -> None:
        if state != self.status.state:
            self.status.state = state
            self.status.since = utcnow()

    async def stop(self) -> None:
        self._closing = True
        self.gate.close()
        for task in self._schedules.values():
            task.cancel()
        tasks = [task for task in self._tasks if task is not asyncio.current_task()]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, *self._schedules.values(), return_exceptions=True)
        if self.client is not None:
            await self.client.close()
            self.client = None
        await self._flush()
        self._set_state("off")

    async def update(self, config: StationConfig) -> bool:
        """
        Apply new settings. Returns False if the connection changed, in which
        case the caller restarts the runner instead.
        """
        if config.connection_key() != self.config.connection_key():
            return False
        self.config = config
        if self.client is not None:
            self.client.default_path = path_split(config.station.path)
        self.gate.reset()
        self._start_schedules()
        return True

    # -- schedules --

    def _start_schedules(self) -> None:
        for task in self._schedules.values():
            task.cancel()
        self._schedules = {
            trigger.id: asyncio.ensure_future(self._run_schedule(trigger))
            for trigger in self.config.triggers
            if trigger.enabled
            and trigger.kind == TriggerKind.SCHEDULE
            and trigger.interval_seconds
        }

    async def _run_schedule(self, trigger: Trigger) -> None:
        interval = float(trigger.interval_seconds or 0)
        if trigger.fire_on_start or trigger.last_fired is None:
            # beacon-style triggers start right away; others after one interval
            first = START_DELAY if trigger.fire_on_start else interval
        else:
            since = (utcnow() - trigger.last_fired).total_seconds()
            first = max(interval - since, START_DELAY)
        await asyncio.sleep(first)
        while not self._closing:
            started = time.monotonic()
            # wait for a connection rather than logging a failure each interval
            while not (self.client and self.client.connected) and not self._closing:
                await asyncio.sleep(2.0)
            await self.fire(trigger)
            await asyncio.sleep(max(interval - (time.monotonic() - started), 1.0))

    # -- receiving --

    def _on_frame(self, frame: APRSFrame) -> None:
        kind = classify(frame.info)
        self.status.rx += 1
        self.status.last_rx = utcnow()
        self._log(frame, kind, "rx")
        values = packet_values(frame)
        if values["lat"] is not None:
            callsign = values["object"] or str(frame.source)
            self._positions[callsign.upper()] = HeardPosition(
                station_id=self.station_id,
                callsign=callsign,
                latitude=values["lat"],
                longitude=values["lon"],
                symbol=_symbol(frame.info),
                comment=values["comment"],
            )
        if kind != PacketType.MESSAGE:  # messages to us come through _on_message
            self._dispatch(frame, kind, values)

    def _on_message(self, message: Message, frame: APRSFrame) -> None:
        self._dispatch(frame, PacketType.MESSAGE, packet_values(frame))

    def _dispatch(self, frame: APRSFrame, kind: PacketType, values: dict) -> None:
        source = str(frame.source)
        if _same_call(source, self.config.station.callsign):
            return  # never fire on our own packets
        for trigger in self.config.triggers:
            if trigger.kind != TriggerKind.EVENT or not trigger.enabled:
                continue
            groups = self.matches(trigger, kind, values)
            if groups is None:
                continue
            key = (trigger.id, source.upper())
            now = time.monotonic()
            cooldown = max(float(trigger.cooldown_seconds), MIN_REFIRE_SECONDS)
            if now - self._cooldowns.get(key, -math.inf) < cooldown:
                continue
            self._cooldowns[key] = now
            self._spawn(self.fire(trigger, frame, groups))

    def matches(
        self, trigger: Trigger, kind: PacketType, values: dict
    ) -> dict[str, str] | None:
        """The regex groups if ``trigger`` matches the packet, else None."""
        if trigger.event_type != PacketType.ANY and trigger.event_type != kind:
            return None
        if trigger.match_from and not fnmatch.fnmatchcase(
            values["from"].upper(), trigger.match_from.strip().upper()
        ):
            return None
        groups: dict[str, str] = {}
        if trigger.match_text:
            try:
                match = re.search(trigger.match_text, values["text"], re.IGNORECASE)
            except re.error:
                return None
            if match is None:
                return None
            groups = {k: v or "" for k, v in match.groupdict().items()}
        if trigger.within_km is not None:
            s = self.config.station
            if values["lat"] is None or s.latitude is None or s.longitude is None:
                return None
            km = distance_km(s.latitude, s.longitude, values["lat"], values["lon"])
            if km > trigger.within_km:
                return None
            groups["km"] = f"{km:.1f}"
        return groups

    # -- sending --

    def _on_transmit(self, frame: APRSFrame) -> None:
        self.status.tx += 1
        self.status.last_tx = utcnow()
        self._log(frame, classify(frame.info), "tx")

    def held(self, frame: APRSFrame, kind: PacketType, reason: str) -> None:
        self.status.held += 1
        logger.info("%s held %s: %s", self.config.station.callsign, frame, reason)
        self._log(frame, kind, "held")

    async def fire(
        self,
        trigger: Trigger | None,
        packet: APRSFrame | None = None,
        extra: dict[str, t.Any] | None = None,
        *,
        action: str | None = None,
        params: dict[str, t.Any] | None = None,
        label: str = "",
    ) -> TriggerRun:
        """Run ``trigger``'s action (or ``action`` with ``params``) and log the run."""
        name = action or (trigger.action if trigger else "")
        spec = ACTIONS.get(name)
        firing = Firing(self, trigger, packet, extra)
        try:
            if spec is None:
                raise ActionError(f"unknown action {name!r}")
            checked = spec.check(
                params if params is not None else trigger.params if trigger else {}
            )
            detail = await spec.run(firing, checked)
            ok = True
        except (ActionError, TemplateError, ValueError, NotConnected) as exc:
            detail, ok = str(exc), False
        except Exception as exc:  # pylint: disable=broad-except
            logger.exception("Action %s failed", name)
            detail, ok = f"{type(exc).__name__}: {exc}", False
        run = TriggerRun(
            station_id=self.station_id,
            trigger_id=trigger.id if trigger else None,
            trigger_name=label or (trigger.name if trigger else name),
            ok=ok,
            detail=detail,
        )
        async with self.db.session() as session:
            session.add(run)
            if trigger is not None:
                trigger.last_fired = run.at
                trigger.fire_count += 1
                await session.execute(
                    update(Trigger)
                    .where(Trigger.id == trigger.id)
                    .values(last_fired=run.at, fire_count=Trigger.fire_count + 1)
                )
            await session.commit()
        return run

    # -- the logs --

    def _log(self, frame: APRSFrame, kind: PacketType, direction: str) -> None:
        self._packets.append(
            PacketLog(
                station_id=self.station_id,
                direction=direction,
                tnc2=str(frame),
                packet_type=kind,
                source=str(frame.source),
            )
        )
        self._flush_wakeup.set()

    async def _run_flusher(self) -> None:
        flushes = 0
        while not self._closing:
            await self._flush_wakeup.wait()
            await asyncio.sleep(1.0)  # write in batches
            self._flush_wakeup.clear()
            try:
                await self._flush()
                flushes += 1
                if flushes % 100 == 1:
                    await self._prune()
            except Exception:  # pylint: disable=broad-except
                logger.exception("Could not write the packet log")

    async def _flush(self) -> None:
        packets, self._packets = self._packets, []
        positions, self._positions = list(self._positions.values()), {}
        if not packets and not positions:
            return
        async with self.db.session() as session:
            session.add_all(packets)
            for heard in positions:
                await session.execute(
                    delete(HeardPosition).where(
                        HeardPosition.station_id == heard.station_id,
                        func.upper(HeardPosition.callsign) == heard.callsign.upper(),
                    )
                )
                session.add(heard)
            await session.commit()

    async def _prune(self) -> None:
        async with self.db.session() as session:
            for model, keep in ((PacketLog, KEEP_PACKETS), (TriggerRun, KEEP_RUNS)):
                cutoff = await session.scalar(
                    select(model.id)
                    .where(model.station_id == self.station_id)
                    .order_by(model.id.desc())
                    .offset(keep)
                    .limit(1)
                )
                if cutoff is not None:
                    await session.execute(
                        delete(model).where(
                            model.station_id == self.station_id, model.id <= cutoff
                        )
                    )
            await session.commit()


def _symbol(info: InformationField) -> str:
    table = getattr(info, "sym_table_id", b"") or b""
    code = getattr(info, "symbol_code", b"") or b""
    return (table + code).decode("latin1")


# -- all stations -------------------------------------------------------------


class Supervisor:
    """Runs every enabled station, and applies changes as they're made."""

    def __init__(self, db: Database) -> None:
        self.db = db
        self.runners: dict[int, StationRunner] = {}
        self._lock = asyncio.Lock()

    async def start(self) -> None:
        ids = await self.db.all(select(Station.id).where(Station.enabled.is_(True)))
        for station_id in ids:
            await self.sync(station_id)

    async def stop(self) -> None:
        async with self._lock:
            runners, self.runners = list(self.runners.values()), {}
            await asyncio.gather(*(r.stop() for r in runners), return_exceptions=True)

    async def sync(self, station_id: int) -> None:
        """Start, update, restart or stop a station to match the database."""
        async with self._lock:
            config = await StationConfig.load(self.db, station_id)
            runner = self.runners.get(station_id)
            if config is None or not config.station.enabled:
                if runner is not None:
                    del self.runners[station_id]
                    await runner.stop()
                return
            if runner is not None:
                if await runner.update(config):
                    return
                del self.runners[station_id]
                await runner.stop()
            runner = StationRunner(self, config)
            self.runners[station_id] = runner
            await runner.start()

    def status(self, station_id: int) -> StationStatus:
        runner = self.runners.get(station_id)
        return runner.status if runner else StationStatus()

    def deferred(self, station_id: int) -> int:
        runner = self.runners.get(station_id)
        return runner.gate.deferred_count if runner else 0

    async def fire(self, trigger: Trigger) -> TriggerRun:
        """Fire ``trigger`` now, by hand (an event trigger gets no packet)."""
        runner = self.runners.get(trigger.station_id)
        if runner is None:
            raise ActionError("the station is off")
        return await runner.fire(trigger, label=f"{trigger.name} (by hand)")

    async def run_action(
        self, station_id: int, action: str, params: dict[str, t.Any], label: str
    ) -> TriggerRun:
        """Run an action once on a station, outside any trigger (manual sends)."""
        runner = self.runners.get(station_id)
        if runner is None:
            raise ActionError("the station is off")
        return await runner.fire(None, action=action, params=params, label=label)
