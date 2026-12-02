"""
The database: users, ports (connections), stations, triggers and policies.

Models are SQLAlchemy 2.0 dataclasses (``MappedAsDataclass``) behind async
sessions on aiosqlite. Rows refer to their parents by id, without ORM
relationships, and are deleted with their parent (``ON DELETE CASCADE``).
"""

import datetime
import enum
import typing as t
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from sqlalchemy import JSON, ForeignKey, Index, String, UniqueConstraint, event, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, MappedAsDataclass, mapped_column

from base_aprs_client.store import UTCDateTime, utcnow

DEFAULT_DATABASE_URL = "sqlite+aiosqlite:///aprs_stations.db"


class Base(MappedAsDataclass, DeclarativeBase):
    type_annotation_map = {
        datetime.datetime: UTCDateTime,
        dict[str, t.Any]: JSON,
    }


class TriggerKind(enum.StrEnum):
    SCHEDULE = "schedule"
    """Fires every ``interval_seconds``."""
    EVENT = "event"
    """Fires when the station hears a matching packet."""


class PacketType(enum.StrEnum):
    """What a packet is, for trigger matching and transmit policies."""

    ANY = "any"
    MESSAGE = "message"
    ACK = "ack"
    BULLETIN = "bulletin"
    POSITION = "position"
    STATUS = "status"
    OBJECT = "object"
    ITEM = "item"
    OTHER = "other"


class OverLimit(enum.StrEnum):
    """What a throttle policy does with a packet sent too soon."""

    DROP = "drop"
    DEFER = "defer"
    """Hold it and send it when the interval has passed."""


def _id() -> t.Any:
    # nullable=False: an autoincrement key is never NULL, and SQLAlchemy
    # needs to know that to insert several rows at once
    return mapped_column(primary_key=True, default=None, nullable=False)


def _parent(table: str) -> t.Any:
    return mapped_column(ForeignKey(f"{table}.id", ondelete="CASCADE"), index=True)


class User(Base):
    __tablename__ = "user"

    username: Mapped[str] = mapped_column(String(64), unique=True)
    password_hash: Mapped[str] = mapped_column(repr=False)
    is_admin: Mapped[bool] = mapped_column(default=False)
    callsign: Mapped[str] = mapped_column(default="")
    """The operator's own callsign, for display."""
    created: Mapped[datetime.datetime] = mapped_column(default_factory=utcnow)
    id: Mapped[int] = _id()


class ApiToken(Base):
    """A bearer token: one per login, or a named token for scripts."""

    __tablename__ = "api_token"

    user_id: Mapped[int] = _parent("user")
    token_hash: Mapped[str] = mapped_column(unique=True, repr=False)
    name: Mapped[str] = mapped_column(default="login")
    created: Mapped[datetime.datetime] = mapped_column(default_factory=utcnow)
    last_used: Mapped[datetime.datetime | None] = mapped_column(default=None)
    id: Mapped[int] = _id()


class Port(Base):
    """
    A connection to the radio network: a KISS TNC or an APRS-IS login.

    One task per enabled port keeps it connected, hands what it hears to
    every station on the port, and transmits what they send. Stations are
    attached to ports (``StationPort``) and moved between them at runtime;
    only changing the port's own connection settings reconnects it.
    """

    __tablename__ = "port"

    owner_id: Mapped[int] = _parent("user")
    name: Mapped[str]
    url: Mapped[str]
    """``aprsis://host:port``, ``kiss+tcp://host:port`` or ``kiss+serial:///dev/tty...``"""
    login: Mapped[str] = mapped_column(default="")
    """APRS-IS: the callsign to log in as (the stations send as themselves)."""
    passcode: Mapped[str] = mapped_column(default="-1", repr=False)
    aprsis_filter: Mapped[str] = mapped_column(default="")
    enabled: Mapped[bool] = mapped_column(default=True)
    transmit: Mapped[bool] = mapped_column(default=True)
    """False: receive only. Nothing is sent on this port."""
    shared: Mapped[bool] = mapped_column(default=False)
    """Other users can put their stations on it (only admins can share)."""
    tags: Mapped[list[str]] = mapped_column(JSON, default_factory=list)
    """Added to every packet sent on this port."""
    created: Mapped[datetime.datetime] = mapped_column(default_factory=utcnow)
    id: Mapped[int] = _id()


class Station(Base):
    """A virtual station: a callsign with its own settings, on one or more ports."""

    __tablename__ = "station"

    owner_id: Mapped[int] = _parent("user")
    name: Mapped[str]
    callsign: Mapped[str]
    path: Mapped[str] = mapped_column(default="WIDE1-1,WIDE2-1")
    """The digipeater path for everything this station sends, unless a policy changes it."""
    enabled: Mapped[bool] = mapped_column(default=False)
    transmit: Mapped[bool] = mapped_column(default=True)
    """False: receive only. Nothing is sent, not even acks."""
    latitude: Mapped[float | None] = mapped_column(default=None)
    longitude: Mapped[float | None] = mapped_column(default=None)
    symbol: Mapped[str] = mapped_column(default="/-")
    """Symbol table and code, such as ``/-`` (house) or ``/>`` (car)."""
    comment: Mapped[str] = mapped_column(default="")
    tags: Mapped[list[str]] = mapped_column(JSON, default_factory=list)
    """Added to every packet this station sends."""
    created: Mapped[datetime.datetime] = mapped_column(default_factory=utcnow)
    id: Mapped[int] = _id()


class StationPort(Base):
    """A station runs on a port."""

    __tablename__ = "station_port"

    station_id: Mapped[int] = mapped_column(
        ForeignKey("station.id", ondelete="CASCADE"), primary_key=True
    )
    port_id: Mapped[int] = mapped_column(
        ForeignKey("port.id", ondelete="CASCADE"), primary_key=True, index=True
    )


class Trigger(Base):
    """Every T do Y (``schedule``), or on receiving X do Z (``event``)."""

    __tablename__ = "trigger"

    station_id: Mapped[int] = _parent("station")
    name: Mapped[str]
    kind: Mapped[TriggerKind]
    action: Mapped[str]
    """A name from ``actions.ACTIONS``."""
    params: Mapped[dict[str, t.Any]] = mapped_column(default_factory=dict)
    enabled: Mapped[bool] = mapped_column(default=True)
    # schedule
    interval_seconds: Mapped[int | None] = mapped_column(default=None)
    fire_on_start: Mapped[bool] = mapped_column(default=False)
    """Fire a few seconds after the station starts, then every interval."""
    tags: Mapped[list[str]] = mapped_column(JSON, default_factory=list)
    """Added to every packet this trigger sends. Templates, filled from the
    firing's values: ``port:{port}`` answers on the port a packet came in on.
    ``port:`` tags pick the station ports it sends on."""
    # when: every condition that is set must match (see ``events``)
    match_tags: Mapped[list[str]] = mapped_column(JSON, default_factory=list)
    """Tag patterns a heard packet must match, as in policies: ``type:message``,
    ``to:me``, ``src:KF7HVM-*``, ``port:Home TNC``, ``!type:ack``."""
    match_text: Mapped[str] = mapped_column(default="")
    """Regex searched in the message text, status or comment (case-insensitive)."""
    days: Mapped[str] = mapped_column(default="")
    """Days it fires on, such as ``mon,tue``; empty means every day."""
    start_time: Mapped[str] = mapped_column(default="")
    """Local ``HH:MM`` it starts firing; a window can cross midnight."""
    end_time: Mapped[str] = mapped_column(default="")
    within_km: Mapped[float | None] = mapped_column(default=None)
    """Only packets positioned this close to the station's own position."""
    cooldown_seconds: Mapped[int] = mapped_column(default=0)
    """After firing, ignore matching packets for this long (per sender)."""
    last_fired: Mapped[datetime.datetime | None] = mapped_column(default=None)
    fire_count: Mapped[int] = mapped_column(default=0)
    created: Mapped[datetime.datetime] = mapped_column(default_factory=utcnow)
    id: Mapped[int] = _id()


class Policy(Base):
    """
    A rule for outgoing packets, matched on their tags.

    Conditions: every tag pattern in ``match_tags`` matches one of the
    packet's tags (``!`` in front: none does), ``match_regex`` is found in
    the packet's TNC2 text, and now is within the schedule. Each condition
    left empty matches anything. A matching policy applies its effects:
    tags, path, block, throttle. See ``policies`` for how they cascade.

    A user's policy (``owner_id`` set) only sees packets tagged with its
    owner (``user:<name>``). A global policy (``owner_id`` None, admins
    only) sees every packet, after the user policies.
    """

    __tablename__ = "policy"

    owner_id: Mapped[int | None] = mapped_column(
        ForeignKey("user.id", ondelete="CASCADE"), index=True
    )
    name: Mapped[str]
    position: Mapped[int] = mapped_column(default=0)
    """Policies are tried in this order (then by id)."""
    enabled: Mapped[bool] = mapped_column(default=True)
    # conditions
    match_tags: Mapped[list[str]] = mapped_column(JSON, default_factory=list)
    match_regex: Mapped[str] = mapped_column(default="")
    days: Mapped[str] = mapped_column(default="")
    """Days it's active, such as ``mon,tue,sat``; empty: every day."""
    start_time: Mapped[str] = mapped_column(default="")
    end_time: Mapped[str] = mapped_column(default="")
    """``HH:MM`` local time; the window can cross midnight. Empty: all day."""
    # effects
    add_tags: Mapped[list[str]] = mapped_column(JSON, default_factory=list)
    remove_tags: Mapped[list[str]] = mapped_column(JSON, default_factory=list)
    set_path: Mapped[str | None] = mapped_column(default=None)
    block: Mapped[bool] = mapped_column(default=False)
    """Drop the packet."""
    min_interval_seconds: Mapped[float] = mapped_column(default=0.0)
    """At most one matching packet per interval (0: no limit)."""
    throttle_by: Mapped[str] = mapped_column(default="")
    """A tag name, such as ``src`` or ``port``: one limit per value. Empty: one for all."""
    over_limit: Mapped[OverLimit] = mapped_column(default=OverLimit.DROP)
    note: Mapped[str] = mapped_column(default="")
    id: Mapped[int] = _id()


class ThrottleMark(Base):
    """When a throttle last let a packet through, so limits survive a restart."""

    __tablename__ = "throttle_mark"

    policy_id: Mapped[int] = mapped_column(
        ForeignKey("policy.id", ondelete="CASCADE"), primary_key=True
    )
    key: Mapped[str] = mapped_column(primary_key=True)
    at: Mapped[datetime.datetime]


class TriggerRun(Base):
    """One firing of a trigger (or a manual send), and what came of it."""

    __tablename__ = "trigger_run"
    __table_args__ = (Index("ix_trigger_run_station_at", "station_id", "at"),)

    station_id: Mapped[int] = _parent("station")
    trigger_id: Mapped[int | None] = mapped_column(
        ForeignKey("trigger.id", ondelete="SET NULL"), default=None
    )
    trigger_name: Mapped[str] = mapped_column(default="")
    ok: Mapped[bool] = mapped_column(default=True)
    detail: Mapped[str] = mapped_column(default="")
    at: Mapped[datetime.datetime] = mapped_column(default_factory=utcnow)
    id: Mapped[int] = _id()


class PacketLog(Base):
    """A packet heard on a port, or sent (or held back) by a station on a port."""

    __tablename__ = "packet_log"
    __table_args__ = (
        Index("ix_packet_log_station_at", "station_id", "at"),
        Index("ix_packet_log_port_at", "port_id", "at"),
    )

    direction: Mapped[str]
    """``rx``, ``tx``, or ``held`` (stopped or deferred by a policy)."""
    tnc2: Mapped[str]
    packet_type: Mapped[PacketType]
    source: Mapped[str]
    port_id: Mapped[int | None] = mapped_column(
        ForeignKey("port.id", ondelete="CASCADE"), default=None
    )
    station_id: Mapped[int | None] = mapped_column(
        ForeignKey("station.id", ondelete="CASCADE"), default=None
    )
    """The station that sent it (None for packets heard)."""
    tags: Mapped[list[str]] = mapped_column(JSON, default_factory=list)
    detail: Mapped[str] = mapped_column(default="")
    """The policies that ran on it, or why it was held."""
    at: Mapped[datetime.datetime] = mapped_column(default_factory=utcnow)
    id: Mapped[int] = _id()


class HeardPosition(Base):
    """The last position heard on a port from each callsign (or object)."""

    __tablename__ = "heard_position"
    __table_args__ = (UniqueConstraint("port_id", "callsign"),)

    port_id: Mapped[int] = _parent("port")
    callsign: Mapped[str]
    latitude: Mapped[float]
    longitude: Mapped[float]
    symbol: Mapped[str] = mapped_column(default="")
    comment: Mapped[str] = mapped_column(default="")
    heard_at: Mapped[datetime.datetime] = mapped_column(default_factory=utcnow)
    id: Mapped[int] = _id()


class Database:
    """The engine and session factory for one database URL."""

    def __init__(self, url: str = DEFAULT_DATABASE_URL) -> None:
        self.url = url
        kwargs: dict[str, t.Any] = {}
        if url.endswith(":memory:"):
            # one shared connection, or each session sees an empty database
            from sqlalchemy.pool import StaticPool

            kwargs = {
                "poolclass": StaticPool,
                "connect_args": {"check_same_thread": False},
            }
        self.engine = create_async_engine(url, **kwargs)
        if url.startswith("sqlite"):
            event.listen(self.engine.sync_engine, "connect", _sqlite_pragmas)
        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False)

    async def create_all(self) -> None:
        async with self.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)

    @asynccontextmanager
    async def session(self) -> AsyncIterator[AsyncSession]:
        async with self.sessions() as session:
            yield session

    async def get(self, model: type[Base], id: int) -> t.Any:
        async with self.session() as session:
            return await session.get(model, id)

    async def all(self, statement: t.Any) -> list[t.Any]:
        async with self.session() as session:
            return list((await session.scalars(statement)).all())

    async def add(self, *rows: Base) -> None:
        async with self.session() as session:
            session.add_all(rows)
            await session.commit()

    async def users_exist(self) -> bool:
        async with self.session() as session:
            return (await session.scalar(select(User.id).limit(1))) is not None

    async def dispose(self) -> None:
        await self.engine.dispose()


def _sqlite_pragmas(dbapi_connection: t.Any, _record: t.Any) -> None:
    cursor = dbapi_connection.cursor()
    cursor.execute("PRAGMA foreign_keys=ON")
    cursor.execute("PRAGMA journal_mode=WAL")
    cursor.execute("PRAGMA busy_timeout=5000")
    cursor.close()
