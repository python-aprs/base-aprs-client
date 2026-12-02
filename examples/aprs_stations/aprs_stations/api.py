"""
The REST API: every create, read, update and delete the web UI uses.

It runs on its own (``uv run python -m aprs_stations serve``, docs at
``/docs``), or inside the Reflex app, which mounts it. Either way the
process that serves the API also runs the stations, so run one of them, with
one worker.

Authenticate with ``POST /api/auth/login`` (or a token made at
``POST /api/me/tokens``) and send ``Authorization: Bearer <token>``. The
first user is made with ``POST /api/setup`` while there are no users, and
is an admin. Admins add users; each user sees and changes only their own
stations, unless they're an admin.
"""

import datetime
import os
import re
import typing as t
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, HTTPException, Query, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import delete, func, select

from base_aprs_client.aio import connector_from_url
from base_aprs_client.store import utcnow

from . import auth
from .actions import ACTIONS, ActionError
from .models import (
    ApiToken,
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
    User,
)
from .runtime import Supervisor

SECRET_MASK = "********"
"""Secret action parameters read back as this; sending it back keeps the old value."""
MIN_INTERVAL_SECONDS = 30

CALLSIGN_RE = re.compile(r"^[A-Z0-9]{1,6}(-[A-Z0-9]{1,2})?$")
PATH_RE = re.compile(r"^[A-Z0-9]{1,6}(-\d{1,2})?\*?$")


# -- schemas ------------------------------------------------------------------


class Out(BaseModel):
    model_config = ConfigDict(from_attributes=True)


def _callsign(value: str) -> str:
    value = value.strip().upper()
    if not CALLSIGN_RE.match(value):
        raise ValueError(f"{value!r} is not a callsign (such as N0CALL or N0CALL-9)")
    return value


def _path(value: str | None) -> str | None:
    if value is None:
        return None
    hops = [h.strip().upper() for h in value.split(",") if h.strip()]
    for hop in hops:
        if not PATH_RE.match(hop):
            raise ValueError(f"{hop!r} is not a path hop (such as WIDE1-1)")
    if len(hops) > 8:
        raise ValueError("a path has at most 8 hops")
    return ",".join(hops)


class Credentials(BaseModel):
    username: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1)


class UserIn(Credentials):
    is_admin: bool = False
    callsign: str = ""


class UserPatch(BaseModel):
    password: str | None = Field(default=None, min_length=1)
    is_admin: bool | None = None
    callsign: str | None = None


class UserOut(Out):
    id: int
    username: str
    is_admin: bool
    callsign: str
    created: datetime.datetime


class LoginOut(BaseModel):
    token: str
    user: UserOut


class TokenIn(BaseModel):
    name: str = Field(min_length=1, max_length=64)


class TokenOut(Out):
    id: int
    name: str
    created: datetime.datetime
    last_used: datetime.datetime | None


class NewTokenOut(TokenOut):
    token: str
    """Shown once; only its hash is stored."""


class StationFields(BaseModel):
    name: str = Field(default="", max_length=100)
    callsign: str = ""
    connection: str = ""
    passcode: str = "-1"
    aprsis_filter: str = ""
    path: str = "WIDE1-1,WIDE2-1"
    enabled: bool = False
    transmit: bool = True
    latitude: float | None = Field(default=None, ge=-90, le=90)
    longitude: float | None = Field(default=None, ge=-180, le=180)
    symbol: str = Field(default="/-", min_length=2, max_length=2)
    comment: str = Field(default="", max_length=43)

    @field_validator("callsign")
    @classmethod
    def _check_callsign(cls, v: str) -> str:
        return _callsign(v) if v else v

    @field_validator("path")
    @classmethod
    def _check_path(cls, v: str) -> str:
        return _path(v) or ""


class StationIn(StationFields):
    name: str = Field(min_length=1, max_length=100)
    callsign: str
    connection: str


class StationOut(Out):
    id: int
    owner_id: int
    name: str
    callsign: str
    connection: str
    passcode: str
    aprsis_filter: str
    path: str
    enabled: bool
    transmit: bool
    latitude: float | None
    longitude: float | None
    symbol: str
    comment: str
    created: datetime.datetime


class StatusOut(BaseModel):
    station_id: int
    state: str
    since: datetime.datetime | None
    last_error: str
    rx: int
    tx: int
    held: int
    deferred: int
    last_rx: datetime.datetime | None
    last_tx: datetime.datetime | None


class TriggerFields(BaseModel):
    name: str = Field(default="", max_length=100)
    kind: TriggerKind = TriggerKind.SCHEDULE
    action: str = ""
    params: dict[str, t.Any] = Field(default_factory=dict)
    enabled: bool = True
    interval_seconds: int | None = None
    fire_on_start: bool = False
    event_type: PacketType = PacketType.MESSAGE
    match_from: str = ""
    match_text: str = ""
    within_km: float | None = Field(default=None, gt=0)
    cooldown_seconds: int = Field(default=0, ge=0)

    @field_validator("match_text")
    @classmethod
    def _check_regex(cls, v: str) -> str:
        try:
            re.compile(v)
        except re.error as exc:
            raise ValueError(f"not a regular expression: {exc}") from exc
        return v


class TriggerIn(TriggerFields):
    name: str = Field(min_length=1, max_length=100)
    kind: TriggerKind
    action: str


class TriggerOut(Out):
    id: int
    station_id: int
    name: str
    kind: TriggerKind
    action: str
    params: dict[str, t.Any]
    enabled: bool
    interval_seconds: int | None
    fire_on_start: bool
    event_type: PacketType
    match_from: str
    match_text: str
    within_km: float | None
    cooldown_seconds: int
    last_fired: datetime.datetime | None
    fire_count: int


class PolicyFields(BaseModel):
    packet_type: PacketType = PacketType.ANY
    path: str | None = None
    min_interval_seconds: float = Field(default=0.0, ge=0)
    over_limit: OverLimit = OverLimit.DROP
    enabled: bool = True
    note: str = Field(default="", max_length=200)

    @field_validator("path")
    @classmethod
    def _check_path(cls, v: str | None) -> str | None:
        return _path(v) if v else None


class PolicyOut(Out):
    id: int
    station_id: int
    packet_type: PacketType
    path: str | None
    min_interval_seconds: float
    over_limit: OverLimit
    enabled: bool
    note: str


class RunOut(Out):
    id: int
    station_id: int
    trigger_id: int | None
    trigger_name: str
    ok: bool
    detail: str
    at: datetime.datetime


class PacketOut(Out):
    id: int
    direction: str
    tnc2: str
    packet_type: PacketType
    source: str
    at: datetime.datetime


class HeardOut(Out):
    id: int
    station_id: int
    callsign: str
    latitude: float
    longitude: float
    symbol: str
    comment: str
    heard_at: datetime.datetime


class SendIn(BaseModel):
    kind: t.Literal["message", "status", "position", "bulletin"]
    text: str = ""
    to: str = ""
    ack: bool = False
    bulletin_id: str = "0"


class SetupOut(BaseModel):
    needs_admin: bool


# -- plumbing -----------------------------------------------------------------


def _db(request: Request) -> Database:
    return request.app.state.db


def _supervisor(request: Request) -> Supervisor:
    return request.app.state.supervisor


Db = t.Annotated[Database, Depends(_db)]
Sup = t.Annotated[Supervisor, Depends(_supervisor)]
_bearer = HTTPBearer(auto_error=False)


async def current_user(
    db: Db, creds: t.Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)]
) -> User:
    if creds is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "log in first")
    async with db.session() as session:
        token = await session.scalar(
            select(ApiToken).where(
                ApiToken.token_hash == auth.hash_token(creds.credentials)
            )
        )
        user = await session.get(User, token.user_id) if token else None
        if token is None or user is None:
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, "invalid or expired token")
        token.last_used = utcnow()
        await session.commit()
    return user


Me = t.Annotated[User, Depends(current_user)]


async def admin_user(user: Me) -> User:
    if not user.is_admin:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "admins only")
    return user


Admin = t.Annotated[User, Depends(admin_user)]


async def _owned_station(db: Database, user: User, station_id: int) -> Station:
    station = await db.get(Station, station_id)
    if station is None or (station.owner_id != user.id and not user.is_admin):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "no such station")
    return station


async def _owned(db: Database, user: User, model: type, id: int) -> t.Any:
    row = await db.get(model, id)
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"no such {model.__tablename__}")
    await _owned_station(db, user, row.station_id)
    return row


def _bad(message: str) -> HTTPException:
    return HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, message)


def _user_callsign(value: str) -> str:
    try:
        return _callsign(value) if value else ""
    except ValueError as exc:
        raise _bad(str(exc)) from exc


def _check_connection(callsign: str, connection: str) -> None:
    try:
        connector_from_url(connection, callsign)
    except ValueError as exc:
        raise _bad(str(exc)) from exc


def _mask(trigger: Trigger) -> TriggerOut:
    out = TriggerOut.model_validate(trigger)
    spec = ACTIONS.get(trigger.action)
    if spec is not None:
        out.params = {
            k: (SECRET_MASK if k in spec.secret_params() and v else v)
            for k, v in trigger.params.items()
        }
    return out


def _check_trigger(trigger: Trigger, old_params: dict[str, t.Any] | None = None) -> None:
    spec = ACTIONS.get(trigger.action)
    if spec is None:
        raise _bad(f"unknown action {trigger.action!r}; see GET /api/actions")
    if old_params:
        trigger.params = {
            k: (old_params.get(k, "") if v == SECRET_MASK else v)
            for k, v in trigger.params.items()
        }
    try:
        trigger.params = spec.check(trigger.params)
    except ValueError as exc:
        raise _bad(str(exc)) from exc
    if trigger.kind == TriggerKind.SCHEDULE:
        if (
            not trigger.interval_seconds
            or trigger.interval_seconds < MIN_INTERVAL_SECONDS
        ):
            raise _bad(
                f"a schedule needs an interval of at least {MIN_INTERVAL_SECONDS}s"
            )
        if spec.event_only:
            raise _bad(
                f"{spec.label} needs a received packet: use it on an event trigger"
            )


async def _save(db: Database, row: t.Any) -> t.Any:
    async with db.session() as session:
        row = await session.merge(row)
        await session.commit()
    return row


async def _remove(db: Database, row: t.Any) -> None:
    async with db.session() as session:
        await session.execute(delete(type(row)).where(type(row).id == row.id))
        await session.commit()


# -- the app ------------------------------------------------------------------


def create_app(database_url: str | None = None) -> FastAPI:
    """
    The API, with its own database and stations, started by its lifespan.
    ``database_url`` defaults to ``$APRS_STATIONS_DB`` or ``aprs_stations.db``.
    """
    url = database_url or os.environ.get(
        "APRS_STATIONS_DB", "sqlite+aiosqlite:///aprs_stations.db"
    )

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        db = Database(url)
        await db.create_all()
        supervisor = Supervisor(db)
        app.state.db, app.state.supervisor = db, supervisor
        await supervisor.start()
        try:
            yield
        finally:
            await supervisor.stop()
            await db.dispose()

    app = FastAPI(
        title="APRS Stations",
        summary="Run APRS stations with triggers and transmit policies",
        lifespan=lifespan,
        docs_url="/api/docs",
        redoc_url="/api/redoc",
        openapi_url="/api/openapi.json",
    )
    app.include_router(_routes())
    return app


def _routes():  # noqa: C901 - one function so the routes read top to bottom
    from fastapi import APIRouter

    r = APIRouter(prefix="/api")

    # -- setup and login --

    @r.get("/health", tags=["setup"])
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    @r.get("/setup", tags=["setup"])
    async def setup_needed(db: Db) -> SetupOut:
        return SetupOut(needs_admin=not await db.users_exist())

    @r.post("/setup", tags=["setup"], status_code=201)
    async def setup(db: Db, body: Credentials) -> LoginOut:
        """Make the first user, an admin. Only works while there are no users."""
        if await db.users_exist():
            raise HTTPException(status.HTTP_409_CONFLICT, "already set up; log in")
        user = User(
            username=body.username,
            password_hash=auth.hash_password(body.password),
            is_admin=True,
        )
        await db.add(user)
        return await _login(db, user)

    async def _login(db: Database, user: User, name: str = "login") -> LoginOut:
        token = auth.new_token()
        await db.add(
            ApiToken(user_id=user.id, token_hash=auth.hash_token(token), name=name)
        )
        return LoginOut(token=token, user=UserOut.model_validate(user))

    @r.post("/auth/login", tags=["auth"])
    async def login(db: Db, body: Credentials) -> LoginOut:
        users = await db.all(select(User).where(User.username == body.username))
        if not users or not auth.check_password(body.password, users[0].password_hash):
            raise HTTPException(
                status.HTTP_401_UNAUTHORIZED, "wrong username or password"
            )
        return await _login(db, users[0])

    @r.post("/auth/logout", tags=["auth"], status_code=204)
    async def logout(
        db: Db,
        user: Me,
        creds: t.Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)],
    ) -> None:
        assert creds is not None
        async with db.session() as session:
            await session.execute(
                delete(ApiToken).where(
                    ApiToken.token_hash == auth.hash_token(creds.credentials)
                )
            )
            await session.commit()

    # -- me --

    @r.get("/me", tags=["me"])
    async def me(user: Me) -> UserOut:
        return UserOut.model_validate(user)

    @r.patch("/me", tags=["me"])
    async def update_me(db: Db, user: Me, body: UserPatch) -> UserOut:
        if body.password:
            user.password_hash = auth.hash_password(body.password)
        if body.callsign is not None:
            user.callsign = _user_callsign(body.callsign)
        return UserOut.model_validate(await _save(db, user))

    @r.get("/me/tokens", tags=["me"])
    async def tokens(db: Db, user: Me) -> list[TokenOut]:
        rows = await db.all(
            select(ApiToken).where(ApiToken.user_id == user.id, ApiToken.name != "login")
        )
        return [TokenOut.model_validate(row) for row in rows]

    @r.post("/me/tokens", tags=["me"], status_code=201)
    async def create_token(db: Db, user: Me, body: TokenIn) -> NewTokenOut:
        """A token for scripts, such as ``curl -H "Authorization: Bearer ..."``."""
        token = auth.new_token()
        row = ApiToken(user_id=user.id, token_hash=auth.hash_token(token), name=body.name)
        await db.add(row)
        return NewTokenOut(token=token, **TokenOut.model_validate(row).model_dump())

    @r.delete("/me/tokens/{token_id}", tags=["me"], status_code=204)
    async def delete_token(db: Db, user: Me, token_id: int) -> None:
        row = await db.get(ApiToken, token_id)
        if row is None or row.user_id != user.id:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "no such token")
        await _remove(db, row)

    # -- users (admins) --

    @r.get("/users", tags=["users"])
    async def users(db: Db, _: Admin) -> list[UserOut]:
        return [
            UserOut.model_validate(u)
            for u in await db.all(select(User).order_by(User.id))
        ]

    @r.post("/users", tags=["users"], status_code=201)
    async def create_user(db: Db, _: Admin, body: UserIn) -> UserOut:
        if await db.all(select(User).where(User.username == body.username)):
            raise HTTPException(status.HTTP_409_CONFLICT, "that username is taken")
        user = User(
            username=body.username,
            password_hash=auth.hash_password(body.password),
            is_admin=body.is_admin,
            callsign=_user_callsign(body.callsign),
        )
        await db.add(user)
        return UserOut.model_validate(user)

    @r.patch("/users/{user_id}", tags=["users"])
    async def update_user(db: Db, me: Admin, user_id: int, body: UserPatch) -> UserOut:
        user = await db.get(User, user_id)
        if user is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "no such user")
        if body.password:
            user.password_hash = auth.hash_password(body.password)
        if body.is_admin is not None:
            if user.id == me.id and not body.is_admin:
                raise _bad("you can't remove your own admin rights")
            user.is_admin = body.is_admin
        if body.callsign is not None:
            user.callsign = _user_callsign(body.callsign)
        return UserOut.model_validate(await _save(db, user))

    @r.delete("/users/{user_id}", tags=["users"], status_code=204)
    async def delete_user(db: Db, sup: Sup, me: Admin, user_id: int) -> None:
        """Deletes the user's stations too."""
        if user_id == me.id:
            raise _bad("you can't delete yourself")
        user = await db.get(User, user_id)
        if user is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "no such user")
        station_ids = await db.all(select(Station.id).where(Station.owner_id == user_id))
        await _remove(db, user)
        for station_id in station_ids:
            await sup.sync(station_id)

    # -- actions --

    @r.get("/actions", tags=["triggers"])
    async def actions() -> list[dict[str, t.Any]]:
        """What triggers can do, and the parameters each action takes."""
        return [a.to_json() for a in ACTIONS.values()]

    # -- stations --

    @r.get("/stations", tags=["stations"])
    async def stations(
        db: Db,
        user: Me,
        all: t.Annotated[bool, Query(description="admins: everyone's")] = False,
    ) -> list[StationOut]:
        query = select(Station).order_by(Station.id)
        if not (all and user.is_admin):
            query = query.where(Station.owner_id == user.id)
        return [StationOut.model_validate(s) for s in await db.all(query)]

    @r.post("/stations", tags=["stations"], status_code=201)
    async def create_station(db: Db, sup: Sup, user: Me, body: StationIn) -> StationOut:
        _check_connection(body.callsign, body.connection)
        station = Station(owner_id=user.id, **body.model_dump())
        await db.add(station)
        await sup.sync(station.id)
        return StationOut.model_validate(station)

    @r.get("/stations/{station_id}", tags=["stations"])
    async def get_station(db: Db, user: Me, station_id: int) -> StationOut:
        return StationOut.model_validate(await _owned_station(db, user, station_id))

    @r.patch("/stations/{station_id}", tags=["stations"])
    async def update_station(
        db: Db, sup: Sup, user: Me, station_id: int, body: StationFields
    ) -> StationOut:
        """Change any fields; ``{"enabled": true}`` turns the station on."""
        station = await _owned_station(db, user, station_id)
        for key, value in body.model_dump(exclude_unset=True).items():
            if key in ("name", "callsign", "connection") and not value:
                raise _bad(f"{key} can't be empty")
            setattr(station, key, value)
        _check_connection(station.callsign, station.connection)
        station = await _save(db, station)
        await sup.sync(station_id)
        return StationOut.model_validate(station)

    @r.delete("/stations/{station_id}", tags=["stations"], status_code=204)
    async def delete_station(db: Db, sup: Sup, user: Me, station_id: int) -> None:
        await _remove(db, await _owned_station(db, user, station_id))
        await sup.sync(station_id)

    def _status(sup: Supervisor, station_id: int) -> StatusOut:
        s = sup.status(station_id)
        return StatusOut(
            station_id=station_id,
            state=s.state,
            since=s.since,
            last_error=s.last_error,
            rx=s.rx,
            tx=s.tx,
            held=s.held,
            deferred=sup.deferred(station_id),
            last_rx=s.last_rx,
            last_tx=s.last_tx,
        )

    @r.get("/status", tags=["stations"])
    async def all_status(db: Db, sup: Sup, user: Me) -> list[StatusOut]:
        """The running state of each of your stations."""
        ids = await db.all(select(Station.id).where(Station.owner_id == user.id))
        return [_status(sup, station_id) for station_id in ids]

    @r.get("/stations/{station_id}/status", tags=["stations"])
    async def station_status(db: Db, sup: Sup, user: Me, station_id: int) -> StatusOut:
        await _owned_station(db, user, station_id)
        return _status(sup, station_id)

    @r.post("/stations/{station_id}/send", tags=["stations"])
    async def send(db: Db, sup: Sup, user: Me, station_id: int, body: SendIn) -> RunOut:
        """Send something now, by hand. The result is in the station's activity log."""
        await _owned_station(db, user, station_id)
        action, params = {
            "message": (
                "send_message",
                {"to": body.to, "text": body.text, "ack": str(body.ack)},
            ),
            "status": ("send_status", {"text": body.text}),
            "position": ("beacon", {"comment": body.text}),
            "bulletin": ("send_bulletin", {"text": body.text, "id": body.bulletin_id}),
        }[body.kind]
        try:
            run = await sup.run_action(station_id, action, params, f"manual {body.kind}")
        except ActionError as exc:
            raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
        return RunOut.model_validate(run)

    @r.get("/stations/{station_id}/packets", tags=["logs"])
    async def packets(
        db: Db,
        user: Me,
        station_id: int,
        limit: t.Annotated[int, Query(ge=1, le=1000)] = 100,
        direction: str | None = None,
    ) -> list[PacketOut]:
        await _owned_station(db, user, station_id)
        query = select(PacketLog).where(PacketLog.station_id == station_id)
        if direction:
            query = query.where(PacketLog.direction == direction)
        rows = await db.all(query.order_by(PacketLog.id.desc()).limit(limit))
        return [PacketOut.model_validate(row) for row in rows]

    @r.get("/stations/{station_id}/runs", tags=["logs"])
    async def runs(
        db: Db,
        user: Me,
        station_id: int,
        limit: t.Annotated[int, Query(ge=1, le=1000)] = 100,
    ) -> list[RunOut]:
        """Each trigger firing and manual send, newest first."""
        await _owned_station(db, user, station_id)
        rows = await db.all(
            select(TriggerRun)
            .where(TriggerRun.station_id == station_id)
            .order_by(TriggerRun.id.desc())
            .limit(limit)
        )
        return [RunOut.model_validate(row) for row in rows]

    @r.get("/stations/{station_id}/heard", tags=["logs"])
    async def heard(
        db: Db,
        user: Me,
        station_id: int,
        limit: t.Annotated[int, Query(ge=1, le=5000)] = 500,
    ) -> list[HeardOut]:
        """The last position of each station (and object) heard, newest first."""
        await _owned_station(db, user, station_id)
        rows = await db.all(
            select(HeardPosition)
            .where(HeardPosition.station_id == station_id)
            .order_by(HeardPosition.heard_at.desc())
            .limit(limit)
        )
        return [HeardOut.model_validate(row) for row in rows]

    @r.get("/positions/{callsign}", tags=["logs"])
    async def last_position(db: Db, user: Me, callsign: str) -> HeardOut:
        """The last position of ``callsign`` heard by any of your stations."""
        mine = select(Station.id).where(Station.owner_id == user.id)
        rows = await db.all(
            select(HeardPosition)
            .where(
                HeardPosition.station_id.in_(mine),
                func.upper(HeardPosition.callsign) == callsign.upper(),
            )
            .order_by(HeardPosition.heard_at.desc())
            .limit(1)
        )
        if not rows:
            raise HTTPException(status.HTTP_404_NOT_FOUND, f"{callsign} not heard")
        return HeardOut.model_validate(rows[0])

    # -- triggers --

    @r.get("/stations/{station_id}/triggers", tags=["triggers"])
    async def triggers(db: Db, user: Me, station_id: int) -> list[TriggerOut]:
        await _owned_station(db, user, station_id)
        rows = await db.all(
            select(Trigger).where(Trigger.station_id == station_id).order_by(Trigger.id)
        )
        return [_mask(row) for row in rows]

    @r.post("/stations/{station_id}/triggers", tags=["triggers"], status_code=201)
    async def create_trigger(
        db: Db, sup: Sup, user: Me, station_id: int, body: TriggerIn
    ) -> TriggerOut:
        await _owned_station(db, user, station_id)
        trigger = Trigger(station_id=station_id, **body.model_dump())
        _check_trigger(trigger)
        await db.add(trigger)
        await sup.sync(station_id)
        return _mask(trigger)

    @r.get("/triggers/{trigger_id}", tags=["triggers"])
    async def get_trigger(db: Db, user: Me, trigger_id: int) -> TriggerOut:
        return _mask(await _owned(db, user, Trigger, trigger_id))

    @r.patch("/triggers/{trigger_id}", tags=["triggers"])
    async def update_trigger(
        db: Db, sup: Sup, user: Me, trigger_id: int, body: TriggerFields
    ) -> TriggerOut:
        trigger = await _owned(db, user, Trigger, trigger_id)
        old_params = dict(trigger.params)
        for key, value in body.model_dump(exclude_unset=True).items():
            setattr(trigger, key, value)
        _check_trigger(trigger, old_params)
        trigger = await _save(db, trigger)
        await sup.sync(trigger.station_id)
        return _mask(trigger)

    @r.delete("/triggers/{trigger_id}", tags=["triggers"], status_code=204)
    async def delete_trigger(db: Db, sup: Sup, user: Me, trigger_id: int) -> None:
        trigger = await _owned(db, user, Trigger, trigger_id)
        await _remove(db, trigger)
        await sup.sync(trigger.station_id)

    @r.post("/triggers/{trigger_id}/fire", tags=["triggers"])
    async def fire_trigger(db: Db, sup: Sup, user: Me, trigger_id: int) -> RunOut:
        """Fire a trigger now, to try it. Event triggers fire without a packet."""
        trigger = await _owned(db, user, Trigger, trigger_id)
        try:
            run = await sup.fire(trigger)
        except ActionError as exc:
            raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
        return RunOut.model_validate(run)

    # -- policies --

    @r.get("/stations/{station_id}/policies", tags=["policies"])
    async def policies(db: Db, user: Me, station_id: int) -> list[PolicyOut]:
        await _owned_station(db, user, station_id)
        rows = await db.all(
            select(Policy).where(Policy.station_id == station_id).order_by(Policy.id)
        )
        return [PolicyOut.model_validate(row) for row in rows]

    @r.post("/stations/{station_id}/policies", tags=["policies"], status_code=201)
    async def create_policy(
        db: Db, sup: Sup, user: Me, station_id: int, body: PolicyFields
    ) -> PolicyOut:
        await _owned_station(db, user, station_id)
        policy = Policy(station_id=station_id, **body.model_dump())
        await db.add(policy)
        await sup.sync(station_id)
        return PolicyOut.model_validate(policy)

    @r.get("/policies/{policy_id}", tags=["policies"])
    async def get_policy(db: Db, user: Me, policy_id: int) -> PolicyOut:
        return PolicyOut.model_validate(await _owned(db, user, Policy, policy_id))

    @r.patch("/policies/{policy_id}", tags=["policies"])
    async def update_policy(
        db: Db, sup: Sup, user: Me, policy_id: int, body: PolicyFields
    ) -> PolicyOut:
        policy = await _owned(db, user, Policy, policy_id)
        for key, value in body.model_dump(exclude_unset=True).items():
            setattr(policy, key, value)
        policy = await _save(db, policy)
        await sup.sync(policy.station_id)
        return PolicyOut.model_validate(policy)

    @r.delete("/policies/{policy_id}", tags=["policies"], status_code=204)
    async def delete_policy(db: Db, sup: Sup, user: Me, policy_id: int) -> None:
        policy = await _owned(db, user, Policy, policy_id)
        await _remove(db, policy)
        await sup.sync(policy.station_id)

    return r
