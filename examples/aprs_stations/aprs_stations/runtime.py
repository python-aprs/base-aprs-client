"""
Runs the ports and stations, all on one event loop.

A **port** is a connection to the radio network (a KISS TNC, or an APRS-IS
login). One ``PortRunner`` task per enabled port keeps it connected,
reconnecting as needed, and hands every packet it hears to each station on
the port.

A **station** is virtual: a callsign with its own settings, triggers and
tags, running on any number of ports. Each ``StationRunner`` has an
``AsyncClient`` (acks, retries, duplicate suppression) whose connection is a
``StationLink``: it reads what the station's ports hear, and passes what the
station sends to the ``Supervisor``. Moving a station between ports changes
the link's port list, so nothing reconnects.

Everything a station sends (acks and retries included) goes out on each of
its ports through ``Supervisor.transmit``: the packet is tagged (see
``policies``), the user and global policies run on it, and it's written to
the port, held back, or deferred.
"""

import asyncio
import contextvars
import datetime
import fnmatch
import logging
import math
import re
import time
import typing as t
from collections import deque

import attrs
from aprs import APRSFrame, Message, Position
from sqlalchemy import delete, func, or_, select, update

from base_aprs_client import AsyncClient, MaximumRetryExceeded, MessageRejected
from base_aprs_client.aio import ReconnectPolicy, connector_from_url
from base_aprs_client.common import path_split, truncate_message
from base_aprs_client.store import utcnow

from .actions import ACTIONS, ActionError, age
from .models import (
    Database,
    HeardPosition,
    PacketLog,
    PacketType,
    Policy,
    Port,
    Station,
    StationPort,
    ThrottleMark,
    Trigger,
    TriggerKind,
    TriggerRun,
    User,
)
from .packets import (
    classify,
    destination,
    distance_km,
    map_url,
    packet_values,
    same_call,
    symbol,
)
from .policies import OutPacket, PolicyEngine, Verdict
from .templates import TemplateError, render

logger = logging.getLogger(__name__)

KEEP_PACKETS = 50_000
"""Packets kept in the log (heard and sent, all ports)."""
KEEP_RUNS = 1000
"""Trigger runs kept in each station's activity log."""
MAX_DEFERRED = 50
"""Packets a throttle holds before it drops the oldest."""
MIN_REFIRE_SECONDS = 5.0
"""An event trigger never fires twice this quickly for the same sender."""
START_DELAY = 3.0
"""Seconds after a station starts before ``fire_on_start`` triggers fire."""
DUPLICATE_SECONDS = 30.0
"""A packet heard again within this long (say, on a second port) is passed on once."""
CONNECT_TIMEOUT = 30.0
PORT_CONNECTION_FIELDS = ("url", "login", "passcode", "aprsis_filter")

TX_TAGS: contextvars.ContextVar[frozenset[str]] = contextvars.ContextVar(
    "TX_TAGS", default=frozenset()
)
"""Tags for packets sent from here on: a trigger's tags while it runs. Message
retries are scheduled in the same context, so they keep their trigger's tags."""


# -- ports --------------------------------------------------------------------


@attrs.define(eq=False)
class PortStatus:
    state: str = "off"
    """off, connecting, connected, reconnecting or error."""
    since: datetime.datetime | None = None
    last_error: str = ""
    rx: int = 0
    tx: int = 0
    last_rx: datetime.datetime | None = None
    last_tx: datetime.datetime | None = None


class PortRunner:
    """Keeps one port connected; passes what it hears to the supervisor."""

    def __init__(self, supervisor: "Supervisor", port: Port) -> None:
        self.supervisor = supervisor
        self.port = port
        self.protocol: t.Any = None
        self.status = PortStatus()
        self._task: asyncio.Task | None = None

    def connection_key(self) -> tuple:
        return tuple(getattr(self.port, f) for f in PORT_CONNECTION_FIELDS)

    @property
    def connected(self) -> bool:
        return self.status.state == "connected" and self.protocol is not None

    def _set_state(self, state: str, error: str = "") -> None:
        if state != self.status.state:
            self.status.state = state
            self.status.since = utcnow()
        if error or state == "connected":
            self.status.last_error = error

    def start(self) -> None:
        self._set_state("connecting")
        self._task = asyncio.ensure_future(self._run())

    async def _run(self) -> None:
        p = self.port
        connector = connector_from_url(
            p.url,
            p.login or "N0CALL",
            passcode=p.passcode or "-1",
            filter=p.aprsis_filter or None,
        )
        delays = ReconnectPolicy(initial_delay=2.0, max_delay=120.0).delays()
        while True:
            try:
                self.protocol = await asyncio.wait_for(connector(), CONNECT_TIMEOUT)
            except (OSError, TimeoutError, ValueError) as exc:
                self.protocol = None
                self._set_state("error", f"connect failed: {exc or type(exc).__name__}")
                await asyncio.sleep(next(delays))
                continue
            delays = ReconnectPolicy(initial_delay=2.0, max_delay=120.0).delays()
            self._set_state("connected")
            logger.info("port %s connected", p.name)
            try:
                async for frame in self.protocol.read():
                    self.status.rx += 1
                    self.status.last_rx = utcnow()
                    self.supervisor.on_receive(self, frame)
            finally:
                transport = getattr(self.protocol, "transport", None)
                self.protocol = None
                if transport is not None:
                    transport.close()
            self._set_state("reconnecting", "connection lost")
            await asyncio.sleep(next(delays))

    def write(self, frame: APRSFrame) -> None:
        if not self.connected:
            raise ConnectionError(f"port {self.port.name} is {self.status.state}")
        self.protocol.write(frame)
        self.status.tx += 1
        self.status.last_tx = utcnow()

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
        self._set_state("off")


# -- stations -----------------------------------------------------------------


class StationLink:
    """
    The "connection" a station's ``AsyncClient`` runs on: frames from the
    station's ports in, frames to the supervisor out. It never drops, so the
    client never reconnects; the ports do that.
    """

    def __init__(self, runner: "StationRunner") -> None:
        self.runner = runner
        self.transport = self  # AsyncClient.close() closes the transport
        self._queue: asyncio.Queue[APRSFrame | None] = asyncio.Queue(maxsize=10_000)
        self._seen: dict[tuple[str, bytes], float] = {}

    def feed(self, frame: APRSFrame) -> None:
        """A port heard ``frame``; pass it on unless it's a recent duplicate."""
        now = time.monotonic()
        key = (str(frame.source).upper(), bytes(frame.info))
        if now - self._seen.get(key, -math.inf) < DUPLICATE_SECONDS:
            return
        self._seen[key] = now
        if len(self._seen) > 5000:
            horizon = now - DUPLICATE_SECONDS
            self._seen = {k: v for k, v in self._seen.items() if v >= horizon}
        if self._queue.full():
            self._queue.get_nowait()
        self._queue.put_nowait(frame)

    async def read(self) -> t.AsyncIterator[APRSFrame]:
        while True:
            frame = await self._queue.get()
            if frame is None:
                return
            yield frame

    def write(self, frame: APRSFrame) -> None:
        self.runner.supervisor.transmit(self.runner, frame)

    def close(self) -> None:
        self._queue.put_nowait(None)


@attrs.define
class StationConfig:
    """A station with its triggers and ports, as loaded from the database."""

    station: Station
    triggers: list[Trigger]
    port_ids: list[int]
    owner: str
    """The owner's username, for ``user:`` tags."""

    @classmethod
    async def load(cls, db: Database, station_id: int) -> "StationConfig | None":
        async with db.session() as session:
            station = await session.get(Station, station_id)
            if station is None:
                return None
            owner = await session.get(User, station.owner_id)
            triggers = await session.scalars(
                select(Trigger)
                .where(Trigger.station_id == station_id)
                .order_by(Trigger.id)
            )
            port_ids = await session.scalars(
                select(StationPort.port_id)
                .where(StationPort.station_id == station_id)
                .order_by(StationPort.port_id)
            )
            return cls(
                station, list(triggers), list(port_ids), owner.username if owner else ""
            )


@attrs.define(eq=False)
class StationStatus:
    state: str = "off"
    """off, on the air (a port is connected), no ports, or waiting (no port connected)."""
    since: datetime.datetime | None = None
    rx: int = 0
    tx: int = 0
    held: int = 0
    last_rx: datetime.datetime | None = None
    last_tx: datetime.datetime | None = None


@attrs.define
class Outcome:
    """What happened to one copy of a packet sent on one port."""

    port: str
    verdict: str
    """sent, deferred or held."""
    frame: APRSFrame
    reason: str = ""

    def __str__(self) -> str:
        if self.verdict == "sent":
            return f"sent on {self.port}: {self.frame}"
        where = f" on {self.port}" if self.port else ""
        return f"{self.verdict}{where} ({self.reason}): {self.frame}"


class StationRunner:
    def __init__(self, supervisor: "Supervisor", config: StationConfig) -> None:
        self.supervisor = supervisor
        self.config = config
        self.link = StationLink(self)
        self.client: AsyncClient | None = None
        self.status = StationStatus(state="on", since=utcnow())
        self.last_outcomes: list[Outcome] = []
        self._tasks: set[asyncio.Task] = set()
        self._schedules: dict[int, asyncio.Task] = {}
        self._cooldowns: dict[tuple[int, str], float] = {}
        self._closing = False

    @property
    def station_id(self) -> int:
        return self.config.station.id

    @property
    def db(self) -> Database:
        return self.supervisor.db

    def on_air(self) -> bool:
        """At least one of the station's ports is connected."""
        return any(
            (p := self.supervisor.ports.get(pid)) is not None and p.connected
            for pid in self.config.port_ids
        )

    def state(self) -> str:
        if not self.config.port_ids:
            return "no ports"
        return "on the air" if self.on_air() else "waiting"

    def _spawn(self, coro: t.Coroutine) -> asyncio.Task:
        task = asyncio.ensure_future(coro)
        self._tasks.add(task)
        task.add_done_callback(self._task_done)
        return task

    def _task_done(self, task: asyncio.Task) -> None:
        self._tasks.discard(task)
        if not task.cancelled() and task.exception() is not None:
            logger.error("Station task failed", exc_info=task.exception())

    async def start(self) -> None:
        s = self.config.station
        client = AsyncClient(mycall=s.callsign, default_path=s.path, reconnect=None)
        client.on_frame(self._on_frame)
        client.on_message(self._on_message)
        await client.start(protocol=self.link)  # ty: ignore[invalid-argument-type]
        self.client = client
        self._start_schedules()

    async def stop(self) -> None:
        self._closing = True
        tasks = [*self._schedules.values(), *self._tasks]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if self.client is not None:
            await self.client.close()
            self.client = None
        self.status.state = "off"

    def update(self, config: StationConfig) -> bool:
        """Apply new settings; False if the callsign changed (restart instead)."""
        if not same_call(config.station.callsign, self.config.station.callsign):
            return False
        self.config = config
        if self.client is not None:
            self.client.default_path = path_split(config.station.path)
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
            # wait for a port rather than logging a failure each interval
            while not self.on_air() and not self._closing:
                await asyncio.sleep(2.0)
            await self.fire(trigger)
            await asyncio.sleep(max(interval - (time.monotonic() - started), 1.0))

    # -- receiving --

    def _on_frame(self, frame: APRSFrame) -> None:
        self.status.rx += 1
        self.status.last_rx = utcnow()
        kind = classify(frame.info)
        if kind != PacketType.MESSAGE:  # messages to us come through _on_message
            self._dispatch(frame, kind, packet_values(frame))

    def _on_message(self, message: Message, frame: APRSFrame) -> None:
        self._dispatch(frame, PacketType.MESSAGE, packet_values(frame))

    def _dispatch(self, frame: APRSFrame, kind: PacketType, values: dict) -> None:
        source = str(frame.source)
        if same_call(source, self.config.station.callsign):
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

    # -- firing --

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
        tags = {"origin:trigger" if trigger else "origin:manual"}
        if trigger is not None:
            tags |= {f"trigger:{trigger.name}", *trigger.tags}
        token = TX_TAGS.set(frozenset(tags))
        try:
            if spec is None:
                raise ActionError(f"unknown action {name!r}")
            checked = spec.check(
                params if params is not None else trigger.params if trigger else {}
            )
            detail = await spec.run(firing, checked)
            ok = True
        except (ActionError, TemplateError, ValueError) as exc:
            detail, ok = str(exc), False
        except Exception as exc:  # pylint: disable=broad-except
            logger.exception("Action %s failed", name)
            detail, ok = f"{type(exc).__name__}: {exc}", False
        finally:
            TX_TAGS.reset(token)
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


class Firing:
    """
    One run of an action: the station, the packet that fired it (for an
    event), the template values, and what the action can do.
    """

    def __init__(
        self,
        runner: StationRunner,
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
        if self.runner.client is None:
            raise ActionError("the station is off")
        self.runner.last_outcomes = []
        return self.runner.client

    def _sent(self) -> str:
        """What happened to the packet just sent, on each port."""
        outcomes = self.runner.last_outcomes
        text = "; ".join(str(o) for o in outcomes) or "not sent"
        if not any(o.verdict in ("sent", "deferred") for o in outcomes):
            raise ActionError(text)
        return text

    def send_status(self, text: str) -> str:
        if not text:
            raise ActionError("empty status")
        self._client().send_status(text[:62])
        return self._sent()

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
        self._client().send_position(position, comment=comment[:43])
        return self._sent()

    def send_bulletin(self, text: str, id: str = "0") -> str:
        self._client().send_bulletin(text, id=id or "0")
        return self._sent()

    async def send_message(self, to: str, text: str, ack: bool = False) -> str:
        to = to.strip().upper()
        if not to or not text:
            raise ActionError("a message needs a recipient and text")
        client = self._client()
        futures = client.submit_message(to, truncate_message(text), ack=ack)
        try:
            sent = self._sent()
        except ActionError:
            for future in futures:
                future.cancel()  # stop the retries too
            raise
        if not ack:
            return sent
        try:
            await asyncio.gather(*futures)
        except MaximumRetryExceeded:
            raise ActionError(f"{to} never acked: {text}") from None
        except MessageRejected:
            raise ActionError(f"{to} rejected: {text}") from None
        return f"{sent} (acked)"

    async def lookup_position(self, callsign: str) -> bool:
        """
        Add ``pos_*`` values for the last position heard from ``callsign``
        on any port the station's owner can use. False if none was heard.
        """
        self.values["pos_call"] = callsign
        heard = await self.runner.supervisor.last_position(
            self.station.owner_id, callsign
        )
        if heard is None:
            s = self.station
            if not (same_call(callsign, s.callsign) and s.latitude is not None):
                return False
            lat, lon, when, comment = s.latitude, s.longitude, utcnow(), s.comment
        else:
            lat, lon, when, comment = (
                heard.latitude,
                heard.longitude,
                heard.heard_at,
                heard.comment,
            )
        assert lat is not None and lon is not None
        self.values |= {
            "pos_lat": lat,
            "pos_lon": lon,
            "pos_age": age(when),
            "pos_time": when.astimezone().strftime("%Y-%m-%d %H:%M %Z"),
            "pos_comment": comment,
            "pos_map": map_url(lat, lon),
        }
        return True


# -- the supervisor -----------------------------------------------------------


def packet_tags(frame: APRSFrame, config: StationConfig) -> set[str]:
    """
    The tags every packet a station sends carries.

    >>> config = StationConfig(
    ...     Station(owner_id=1, name="My Mobile", callsign="KF7HVM-5", tags=["net:tue"]),
    ...     [], [], "kf7hvm")
    >>> sorted(packet_tags(APRSFrame.from_str("KF7HVM-5>APRS::N7DEM-5  :hi{1"), config))
    ['dest:N7DEM-5', 'net:tue', 'src:KF7HVM-5', 'station:My Mobile', 'type:message', 'user:kf7hvm']
    """
    return {
        f"user:{config.owner}",
        f"station:{config.station.name}",
        f"src:{frame.source}",
        f"dest:{destination(frame)}",
        f"type:{classify(frame.info).value}",
        *config.station.tags,
    }


class Supervisor:
    """
    Runs every enabled port and station, applies changes as they're made,
    and sends what the stations transmit through the policies.
    """

    def __init__(self, db: Database) -> None:
        self.db = db
        self.ports: dict[int, PortRunner] = {}
        self.port_rows: dict[int, Port] = {}
        self.stations: dict[int, StationRunner] = {}
        self.engine = PolicyEngine()
        self._lock = asyncio.Lock()
        self._deferred: dict[tuple[int, str], deque[OutPacket]] = {}
        self._timers: dict[tuple[int, str], asyncio.TimerHandle] = {}
        self._log: list[PacketLog] = []
        self._positions: dict[tuple[int, str], HeardPosition] = {}
        self._marks: dict[tuple[int, str], datetime.datetime] = {}
        self._flush_wakeup = asyncio.Event()
        self._flusher: asyncio.Task | None = None

    # -- lifecycle --

    async def start(self) -> None:
        await self.sync_policies()
        now_mono, now = time.monotonic(), utcnow()
        for mark in await self.db.all(select(ThrottleMark)):
            elapsed = (now - mark.at).total_seconds()
            self.engine.marks[(mark.policy_id, mark.key)] = now_mono - elapsed
        self._flusher = asyncio.ensure_future(self._run_flusher())
        for port_id in await self.db.all(select(Port.id)):
            await self.sync_port(port_id)
        for station_id in await self.db.all(
            select(Station.id).where(Station.enabled.is_(True))
        ):
            await self.sync_station(station_id)

    async def stop(self) -> None:
        async with self._lock:
            stations, self.stations = list(self.stations.values()), {}
            await asyncio.gather(*(s.stop() for s in stations), return_exceptions=True)
            ports, self.ports = list(self.ports.values()), {}
            await asyncio.gather(*(p.stop() for p in ports), return_exceptions=True)
        for timer in self._timers.values():
            timer.cancel()
        if self._flusher is not None:
            self._flusher.cancel()
            await asyncio.gather(self._flusher, return_exceptions=True)
        try:
            await self._flush()
        except Exception:  # pylint: disable=broad-except
            logger.exception("Could not write the packet log")

    async def sync_port(self, port_id: int) -> None:
        """Start, update, reconnect or stop a port to match the database."""
        async with self._lock:
            port = await self.db.get(Port, port_id)
            runner = self.ports.get(port_id)
            if port is None:
                self.port_rows.pop(port_id, None)
            else:
                self.port_rows[port_id] = port
            if port is None or not port.enabled:
                if runner is not None:
                    del self.ports[port_id]
                    await runner.stop()
                return
            if runner is not None:
                old = runner.connection_key()
                runner.port = port
                if runner.connection_key() == old:
                    return  # a name, tags or transmit change: no reconnect
                await runner.stop()
            runner = PortRunner(self, port)
            self.ports[port_id] = runner
            runner.start()

    async def sync_station(self, station_id: int) -> None:
        """Start, update, restart or stop a station to match the database."""
        async with self._lock:
            config = await StationConfig.load(self.db, station_id)
            runner = self.stations.get(station_id)
            if config is None or not config.station.enabled:
                if runner is not None:
                    del self.stations[station_id]
                    await runner.stop()
                return
            if runner is not None:
                if runner.update(config):
                    return
                del self.stations[station_id]
                await runner.stop()
            runner = StationRunner(self, config)
            self.stations[station_id] = runner
            await runner.start()

    async def sync_policies(self) -> None:
        policies = await self.db.all(select(Policy))
        users = {u.id: u.username for u in await self.db.all(select(User))}
        self.engine.set_policies(policies, users)

    async def sync_user(self, user_id: int) -> None:
        """A user was deleted or renamed: their stations, ports and policies follow."""
        for station_id in list(self.stations):
            await self.sync_station(station_id)
        for port_id in list(self.port_rows):
            await self.sync_port(port_id)
        await self.sync_policies()

    # -- receiving --

    def on_receive(self, port: PortRunner, frame: APRSFrame) -> None:
        kind = classify(frame.info)
        self._log.append(
            PacketLog(
                direction="rx",
                tnc2=str(frame),
                packet_type=kind,
                source=str(frame.source),
                port_id=port.port.id,
            )
        )
        values = packet_values(frame)
        if values["lat"] is not None:
            callsign = values["object"] or str(frame.source)
            self._positions[(port.port.id, callsign.upper())] = HeardPosition(
                port_id=port.port.id,
                callsign=callsign,
                latitude=values["lat"],
                longitude=values["lon"],
                symbol=symbol(frame.info),
                comment=values["comment"],
            )
        self._flush_wakeup.set()
        for runner in self.stations.values():
            if port.port.id in runner.config.port_ids:
                runner.link.feed(frame)

    # -- sending --

    def transmit(self, station: StationRunner, frame: APRSFrame) -> list[Outcome]:
        """
        Send a station's packet on each of its ports, through the policies.
        Also kept on ``station.last_outcomes``, for the action that sent it.
        """
        config = station.config
        tags = packet_tags(frame, config) | TX_TAGS.get()
        outcomes: list[Outcome] = []
        if not config.station.transmit:
            outcomes.append(
                self._held(station, None, frame, tags, "station is receive only")
            )
        elif not config.port_ids:
            outcomes.append(
                self._held(station, None, frame, tags, "station has no ports")
            )
        for port_id in config.port_ids if config.station.transmit else []:
            row = self.port_rows.get(port_id)
            name = row.name if row else f"port {port_id}"
            if row is None or not row.enabled:
                outcomes.append(self._held(station, row, frame, tags, f"{name} is off"))
                continue
            if not row.transmit:
                outcomes.append(
                    self._held(station, row, frame, tags, f"{name} is receive only")
                )
                continue
            port_tags = {f"port:{row.name}", f"port:{row.url}", *row.tags}
            packet = OutPacket(frame, tags | port_tags, config.station.id, port_id)
            outcomes.append(self._send(packet))
        station.last_outcomes = outcomes
        return outcomes

    def _send(self, packet: OutPacket) -> Outcome:
        row = self.port_rows[packet.port_id or 0]
        station = self.stations.get(packet.station_id or 0)
        result = self.engine.evaluate(packet)
        if result.verdict == Verdict.DROP:
            return self._held(
                station, row, packet.frame, packet.tags, result.reason, packet
            )
        if result.verdict == Verdict.DEFER:
            assert result.throttle is not None
            self._defer(packet, result.throttle, result.wait)
            self._record(station, row, packet, "held", result.reason)
            return Outcome(row.name, "deferred", packet.frame, result.reason)
        port = self.ports.get(row.id)
        try:
            if port is None:
                raise ConnectionError(f"{row.name} is off")
            port.write(packet.frame)
        except ConnectionError as exc:
            return self._held(station, row, packet.frame, packet.tags, str(exc), packet)
        for key in self.engine.commit(packet):
            self._marks[key] = utcnow()
        if station is not None:
            station.status.tx += 1
            station.status.last_tx = utcnow()
        self._record(station, row, packet, "tx", "")
        return Outcome(row.name, "sent", packet.frame)

    def _held(
        self,
        station: StationRunner | None,
        row: Port | None,
        frame: APRSFrame,
        tags: set[str],
        reason: str,
        packet: OutPacket | None = None,
    ) -> Outcome:
        if station is not None:
            station.status.held += 1
        packet = packet or OutPacket(frame, set(tags), station and station.station_id)
        self._record(station, row, packet, "held", reason)
        logger.info("held %s: %s", frame, reason)
        return Outcome(row.name if row else "", "held", frame, reason)

    def _record(
        self,
        station: StationRunner | None,
        row: Port | None,
        packet: OutPacket,
        direction: str,
        reason: str,
    ) -> None:
        detail = " → ".join(packet.trace)
        if reason:
            detail = f"{reason}; policies: {detail}" if detail else reason
        self._log.append(
            PacketLog(
                direction=direction,
                tnc2=str(packet.frame),
                packet_type=classify(packet.frame.info),
                source=str(packet.frame.source),
                port_id=row.id if row else None,
                station_id=station.station_id if station else packet.station_id,
                tags=sorted(packet.tags),
                detail=detail,
            )
        )
        self._flush_wakeup.set()

    def _defer(self, packet: OutPacket, key: tuple[int, str], wait: float) -> None:
        queue = self._deferred.setdefault(key, deque())
        if len(queue) >= MAX_DEFERRED:
            dropped = queue.popleft()
            row = self.port_rows.get(dropped.port_id or 0)
            self._held(
                None, row, dropped.frame, dropped.tags, "throttle queue full", dropped
            )
        queue.append(packet)
        self.engine.backlog.add(key)
        if key not in self._timers:
            loop = asyncio.get_running_loop()
            self._timers[key] = loop.call_later(wait, self._release, key)

    def _release(self, key: tuple[int, str]) -> None:
        """A throttle's interval passed: send the next packet waiting on it."""
        self._timers.pop(key, None)
        queue = self._deferred.get(key)
        if not queue:
            self.engine.backlog.discard(key)
            return
        packet = queue.popleft()
        if not queue:
            self.engine.backlog.discard(key)
        packet.released.add(key)
        if packet.port_id in self.port_rows:
            self._send(packet)
        if queue:
            policy = next((p for p in self.engine.policies if p.id == key[0]), None)
            interval = policy.min_interval_seconds if policy else 0.0
            self._timers[key] = asyncio.get_running_loop().call_later(
                interval, self._release, key
            )

    def deferred(self, station_id: int) -> int:
        return sum(
            1 for q in self._deferred.values() for p in q if p.station_id == station_id
        )

    # -- queries --

    async def last_position(self, owner_id: int, callsign: str) -> HeardPosition | None:
        """The last position of ``callsign`` heard on a port ``owner_id`` can use."""
        await self._flush()
        usable = select(Port.id).where(
            or_(Port.owner_id == owner_id, Port.shared.is_(True))
        )
        async with self.db.session() as session:
            return await session.scalar(
                select(HeardPosition)
                .where(
                    HeardPosition.port_id.in_(usable),
                    func.upper(HeardPosition.callsign) == callsign.upper(),
                )
                .order_by(HeardPosition.heard_at.desc())
                .limit(1)
            )

    def station_status(self, station_id: int) -> StationStatus:
        runner = self.stations.get(station_id)
        if runner is None:
            return StationStatus()
        runner.status.state = runner.state()
        return runner.status

    def port_status(self, port_id: int) -> PortStatus:
        runner = self.ports.get(port_id)
        return runner.status if runner else PortStatus()

    async def fire(self, trigger: Trigger) -> TriggerRun:
        """Fire ``trigger`` now, by hand (an event trigger gets no packet)."""
        runner = self.stations.get(trigger.station_id)
        if runner is None:
            raise ActionError("the station is off")
        return await runner.fire(trigger, label=f"{trigger.name} (by hand)")

    async def run_action(
        self, station_id: int, action: str, params: dict[str, t.Any], label: str
    ) -> TriggerRun:
        """Run an action once on a station, outside any trigger (manual sends)."""
        runner = self.stations.get(station_id)
        if runner is None:
            raise ActionError("the station is off")
        return await runner.fire(None, action=action, params=params, label=label)

    # -- the logs --

    async def _run_flusher(self) -> None:
        flushes = 0
        while True:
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
        log, self._log = self._log, []
        positions, self._positions = list(self._positions.values()), {}
        marks, self._marks = self._marks, {}
        if not log and not positions and not marks:
            return
        live_ports = set(self.port_rows)
        async with self.db.session() as session:
            session.add_all(
                p for p in log if p.port_id is None or p.port_id in live_ports
            )
            for heard in positions:
                if heard.port_id not in live_ports:
                    continue
                await session.execute(
                    delete(HeardPosition).where(
                        HeardPosition.port_id == heard.port_id,
                        func.upper(HeardPosition.callsign) == heard.callsign.upper(),
                    )
                )
                session.add(heard)
            live_policies = {p.id for p in self.engine.policies}
            for (policy_id, key), at in marks.items():
                if policy_id in live_policies:
                    await session.merge(ThrottleMark(policy_id=policy_id, key=key, at=at))
            await session.commit()

    async def _prune(self) -> None:
        async with self.db.session() as session:
            cutoff = await session.scalar(
                select(PacketLog.id)
                .order_by(PacketLog.id.desc())
                .offset(KEEP_PACKETS)
                .limit(1)
            )
            if cutoff is not None:
                await session.execute(delete(PacketLog).where(PacketLog.id <= cutoff))
            for station_id in list(self.stations):
                cutoff = await session.scalar(
                    select(TriggerRun.id)
                    .where(TriggerRun.station_id == station_id)
                    .order_by(TriggerRun.id.desc())
                    .offset(KEEP_RUNS)
                    .limit(1)
                )
                if cutoff is not None:
                    await session.execute(
                        delete(TriggerRun).where(
                            TriggerRun.station_id == station_id, TriggerRun.id <= cutoff
                        )
                    )
            await session.commit()
