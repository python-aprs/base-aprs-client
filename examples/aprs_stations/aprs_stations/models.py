"""
The database: users, their stations, and each station's triggers and policies.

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


class Station(Base):
    """One APRS station: a callsign on a connection, with its own settings."""

    __tablename__ = "station"

    owner_id: Mapped[int] = _parent("user")
    name: Mapped[str]
    callsign: Mapped[str]
    connection: Mapped[str]
    """``aprsis://host:port``, ``kiss+tcp://host:port`` or ``kiss+serial:///dev/tty...``"""
    passcode: Mapped[str] = mapped_column(default="-1", repr=False)
    aprsis_filter: Mapped[str] = mapped_column(default="")
    path: Mapped[str] = mapped_column(default="WIDE1-1,WIDE2-1")
    """The digipeater path for everything this station sends, unless a policy says otherwise."""
    enabled: Mapped[bool] = mapped_column(default=False)
    transmit: Mapped[bool] = mapped_column(default=True)
    """False: receive only. Nothing is sent, not even acks."""
    latitude: Mapped[float | None] = mapped_column(default=None)
    longitude: Mapped[float | None] = mapped_column(default=None)
    symbol: Mapped[str] = mapped_column(default="/-")
    """Symbol table and code, such as ``/-`` (house) or ``/>`` (car)."""
    comment: Mapped[str] = mapped_column(default="")
    created: Mapped[datetime.datetime] = mapped_column(default_factory=utcnow)
    id: Mapped[int] = _id()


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
    # event: every condition that is set must match
    event_type: Mapped[PacketType] = mapped_column(default=PacketType.MESSAGE)
    """For ``message``, only messages addressed to this station match."""
    match_from: Mapped[str] = mapped_column(default="")
    """Callsign glob, such as ``KF7HVM-*``; empty matches anyone."""
    match_text: Mapped[str] = mapped_column(default="")
    """Regex searched in the message text, status or comment (case-insensitive)."""
    within_km: Mapped[float | None] = mapped_column(default=None)
    """Only packets positioned this close to the station's own position."""
    cooldown_seconds: Mapped[int] = mapped_column(default=0)
    """After firing, ignore matching packets for this long (per sender)."""
    last_fired: Mapped[datetime.datetime | None] = mapped_column(default=None)
    fire_count: Mapped[int] = mapped_column(default=0)
    created: Mapped[datetime.datetime] = mapped_column(default_factory=utcnow)
    id: Mapped[int] = _id()


class Policy(Base):
    """A transmit rule for one packet type (or ``any``)."""

    __tablename__ = "policy"

    station_id: Mapped[int] = _parent("station")
    packet_type: Mapped[PacketType] = mapped_column(default=PacketType.ANY)
    path: Mapped[str | None] = mapped_column(default=None)
    """Send this packet type on this path instead of the station's."""
    min_interval_seconds: Mapped[float] = mapped_column(default=0.0)
    """At most one packet of this type per interval (0: no limit)."""
    over_limit: Mapped[OverLimit] = mapped_column(default=OverLimit.DROP)
    enabled: Mapped[bool] = mapped_column(default=True)
    note: Mapped[str] = mapped_column(default="")
    id: Mapped[int] = _id()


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
    """A packet a station heard or sent."""

    __tablename__ = "packet_log"
    __table_args__ = (Index("ix_packet_log_station_at", "station_id", "at"),)

    station_id: Mapped[int] = _parent("station")
    direction: Mapped[str]
    """``rx``, ``tx``, or ``held`` (stopped or deferred by a policy)."""
    tnc2: Mapped[str]
    packet_type: Mapped[PacketType]
    source: Mapped[str]
    at: Mapped[datetime.datetime] = mapped_column(default_factory=utcnow)
    id: Mapped[int] = _id()


class HeardPosition(Base):
    """The last position a station heard from each callsign."""

    __tablename__ = "heard_position"
    __table_args__ = (UniqueConstraint("station_id", "callsign"),)

    station_id: Mapped[int] = _parent("station")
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
