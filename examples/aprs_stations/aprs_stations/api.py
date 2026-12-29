"""
The REST API: every create, read, update and delete the web UI uses.

It runs on its own (``uv run python -m aprs_stations serve``, docs at
``/api/docs``), or inside the Reflex app, which mounts it. Either way the
process that serves the API also runs the ports and stations, so run one of
them, with one worker.

Authenticate with ``POST /api/auth/login`` (or a token made at
``POST /api/me/tokens``) and send ``Authorization: Bearer <token>``. The
first user is made with ``POST /api/setup`` while there are no users, and
is an admin. Admins add users.

- **Ports** are connections (a TNC, an APRS-IS login). Users make their own;
  an admin's port can be shared, so everyone's stations can use it.
- **Stations** belong to a user and run on any of the ports they can use.
- **Triggers** belong to a station.
- **Policies** are a user's (they see that user's packets) or global (admins
  only; they see every packet). See ``policies``.

Stations, ports and triggers have static ``tags`` added to every packet
they send; they default to ``user:<creator>``.
"""

import datetime
import os
import re
import typing as t
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from aprs import APRSFrame
from fastapi import APIRouter, Depends, FastAPI, HTTPException, Query, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import delete, or_, select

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
    Port,
    Station,
    StationPort,
    Trigger,
    TriggerKind,
    TriggerRun,
    User,
)
from .policies import (
    OutPacket,
    PolicyEngine,
    check_policy,
    check_schedule,
    describe,
    normalize_tags,
)
from .runtime import Supervisor
from .templates import FIELDS, WHEN, TemplateError
from .templates import fields as template_fields

SECRET_MASK = "********"
"""Secrets read back as this; sending it back keeps the stored value."""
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


def _tags(value: list[str] | str | None) -> list[str] | None:
    return None if value is None else normalize_tags(value)


class Credentials(BaseModel):
    username: str = Field(min_length=1, max_length=64, pattern=r"^[^\s:,]+$")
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


class PortFields(BaseModel):
    name: str = Field(default="", max_length=100)
    url: str = ""
    login: str = ""
    passcode: str = "-1"
    aprsis_filter: str = ""
    enabled: bool = True
    transmit: bool = True
    shared: bool = False
    tags: list[str] | None = None

    @field_validator("login")
    @classmethod
    def _check_login(cls, v: str) -> str:
        return _callsign(v) if v else v

    _norm_tags = field_validator("tags", mode="before")(lambda cls, v: _tags(v))


class PortIn(PortFields):
    name: str = Field(min_length=1, max_length=100)
    url: str


class PortStatusOut(BaseModel):
    state: str
    since: datetime.datetime | None
    last_error: str
    rx: int
    tx: int
    last_rx: datetime.datetime | None
    last_tx: datetime.datetime | None


class PortOut(Out):
    id: int
    owner_id: int
    owner: str = ""
    name: str
    url: str
    login: str
    passcode: str
    aprsis_filter: str
    enabled: bool
    transmit: bool
    shared: bool
    tags: list[str]
    created: datetime.datetime
    can_edit: bool = False
    status: PortStatusOut | None = None


class StationFields(BaseModel):
    name: str = Field(default="", max_length=100)
    callsign: str = ""
    port_ids: list[int] | None = None
    path: str = "WIDE1-1,WIDE2-1"
    enabled: bool = False
    transmit: bool = True
    latitude: float | None = Field(default=None, ge=-90, le=90)
    longitude: float | None = Field(default=None, ge=-180, le=180)
    symbol: str = Field(default="/-", min_length=2, max_length=2)
    comment: str = Field(default="", max_length=43)
    tags: list[str] | None = None

    @field_validator("callsign")
    @classmethod
    def _check_callsign(cls, v: str) -> str:
        return _callsign(v) if v else v

    @field_validator("path")
    @classmethod
    def _check_path(cls, v: str) -> str:
        return _path(v) or ""

    _norm_tags = field_validator("tags", mode="before")(lambda cls, v: _tags(v))


class StationIn(StationFields):
    name: str = Field(min_length=1, max_length=100)
    callsign: str


class StationStatusOut(BaseModel):
    station_id: int
    state: str
    since: datetime.datetime | None
    rx: int
    tx: int
    held: int
    deferred: int
    last_rx: datetime.datetime | None
    last_tx: datetime.datetime | None


class StationOut(Out):
    id: int
    owner_id: int
    name: str
    callsign: str
    port_ids: list[int] = []
    path: str
    enabled: bool
    transmit: bool
    latitude: float | None
    longitude: float | None
    symbol: str
    comment: str
    tags: list[str]
    created: datetime.datetime
    status: StationStatusOut | None = None


class TriggerFields(BaseModel):
    name: str = Field(default="", max_length=100)
    kind: TriggerKind = TriggerKind.SCHEDULE
    action: str = ""
    params: dict[str, t.Any] = Field(default_factory=dict)
    enabled: bool = True
    tags: list[str] | None = None
    interval_seconds: int | None = None
    fire_on_start: bool = False
    match_tags: list[str] = Field(default_factory=list)
    match_text: str = ""
    days: str = ""
    start_time: str = ""
    end_time: str = ""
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

    _norm_tags = field_validator("tags", mode="before")(lambda cls, v: _tags(v))
    _norm_match = field_validator("match_tags", mode="before")(
        lambda cls, v: _tags(v) or []
    )


class TemplateFieldOut(BaseModel):
    name: str
    when: str
    available: str
    description: str
    example: str


class PreviewParam(BaseModel):
    value: str
    error: str


class PreviewPacket(BaseModel):
    tnc2: str
    at: datetime.datetime
    port: str
    tags: list[str]


class PreviewOut(BaseModel):
    packet: PreviewPacket | None
    """The most recent packet heard on the station's ports that matches."""
    scanned: int
    values: dict[str, str]
    """The template fields, filled from that packet."""
    params: dict[str, PreviewParam]
    """Each parameter filled in (secret ones are left out)."""
    tags: list[str]
    tags_error: str
    output: str
    """For a relay: the packet it would send, or why it wouldn't."""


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
    tags: list[str]
    interval_seconds: int | None
    fire_on_start: bool
    match_tags: list[str]
    match_text: str
    days: str
    start_time: str
    end_time: str
    within_km: float | None
    cooldown_seconds: int
    last_fired: datetime.datetime | None
    fire_count: int


class PolicyFields(BaseModel):
    name: str = Field(default="", max_length=100)
    position: int = 0
    enabled: bool = True
    match_tags: list[str] = Field(default_factory=list)
    match_regex: str = ""
    days: str = ""
    start_time: str = ""
    end_time: str = ""
    add_tags: list[str] = Field(default_factory=list)
    remove_tags: list[str] = Field(default_factory=list)
    set_path: str | None = None
    block: bool = False
    min_interval_seconds: float = Field(default=0.0, ge=0)
    throttle_by: str = ""
    over_limit: OverLimit = OverLimit.DROP
    note: str = Field(default="", max_length=200)

    @field_validator("set_path")
    @classmethod
    def _check_path(cls, v: str | None) -> str | None:
        return None if v is None else _path(v)

    _norm = field_validator("match_tags", "add_tags", "remove_tags", mode="before")(
        lambda cls, v: _tags(v) or []
    )


class PolicyIn(PolicyFields):
    name: str = Field(min_length=1, max_length=100)
    is_global: bool = False
    """Applies to every user's packets (admins only)."""


class PolicyOut(Out):
    id: int
    owner_id: int | None
    owner: str = ""
    is_global: bool = False
    name: str
    position: int
    enabled: bool
    match_tags: list[str]
    match_regex: str
    days: str
    start_time: str
    end_time: str
    add_tags: list[str]
    remove_tags: list[str]
    set_path: str | None
    block: bool
    min_interval_seconds: float
    throttle_by: str
    over_limit: OverLimit
    note: str
    summary: str = ""
    can_edit: bool = False


class PolicyTestIn(BaseModel):
    tnc2: str = Field(description="A packet, such as N0CALL-5>APRS:>on the air")
    tags: list[str] = Field(default_factory=list)


class PolicyTestOut(BaseModel):
    verdict: str
    reason: str
    trace: list[str]
    tags: list[str]
    tnc2: str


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
    port_id: int | None
    station_id: int | None
    tags: list[str]
    detail: str
    at: datetime.datetime


class HeardOut(Out):
    id: int
    port_id: int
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


def _bad(message: str) -> HTTPException:
    return HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, message)


def _not_found(what: str) -> HTTPException:
    return HTTPException(status.HTTP_404_NOT_FOUND, f"no such {what}")


async def _owned_station(db: Database, user: User, station_id: int) -> Station:
    station = await db.get(Station, station_id)
    if station is None or (station.owner_id != user.id and not user.is_admin):
        raise _not_found("station")
    return station


async def _owned_trigger(db: Database, user: User, trigger_id: int) -> Trigger:
    trigger = await db.get(Trigger, trigger_id)
    if trigger is None:
        raise _not_found("trigger")
    await _owned_station(db, user, trigger.station_id)
    return trigger


def _usable_ports(user_id: int) -> t.Any:
    """The ports ``user_id`` can put stations on: theirs, and shared ones."""
    return select(Port.id).where(or_(Port.owner_id == user_id, Port.shared.is_(True)))


async def _visible_port(db: Database, user: User, port_id: int) -> Port:
    port = await db.get(Port, port_id)
    if port is None or not (port.owner_id == user.id or port.shared or user.is_admin):
        raise _not_found("port")
    return port


async def _editable_port(db: Database, user: User, port_id: int) -> Port:
    port = await _visible_port(db, user, port_id)
    if port.owner_id != user.id and not user.is_admin:
        raise HTTPException(
            status.HTTP_403_FORBIDDEN, "only its owner or an admin can change a port"
        )
    return port


async def _editable_policy(db: Database, user: User, policy_id: int) -> Policy:
    policy = await db.get(Policy, policy_id)
    if policy is None or not (
        policy.owner_id is None or policy.owner_id == user.id or user.is_admin
    ):
        raise _not_found("policy")
    if not user.is_admin and policy.owner_id != user.id:
        raise HTTPException(
            status.HTTP_403_FORBIDDEN, "only admins can change global policies"
        )
    return policy


def _user_callsign(value: str) -> str:
    try:
        return _callsign(value) if value else ""
    except ValueError as exc:
        raise _bad(str(exc)) from exc


def _check_port(port: Port, user: User) -> None:
    try:
        connector_from_url(port.url, port.login or "N0CALL")
    except ValueError as exc:
        raise _bad(str(exc)) from exc
    if port.url.lower().startswith("aprsis") and not port.login:
        raise _bad("an APRS-IS port needs a login callsign")
    if port.shared and not user.is_admin:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "only admins can share a port")


async def _check_ports(db: Database, owner_id: int, port_ids: list[int]) -> None:
    usable = set(await db.all(_usable_ports(owner_id)))
    for port_id in port_ids:
        if port_id not in usable:
            raise _bad(
                f"port {port_id} doesn't exist or isn't shared with the station's owner"
            )


async def _set_ports(db: Database, station_id: int, port_ids: list[int]) -> None:
    async with db.session() as session:
        await session.execute(
            delete(StationPort).where(StationPort.station_id == station_id)
        )
        session.add_all(
            StationPort(station_id=station_id, port_id=p) for p in dict.fromkeys(port_ids)
        )
        await session.commit()


async def _port_ids(db: Database, station_id: int) -> list[int]:
    return await db.all(
        select(StationPort.port_id)
        .where(StationPort.station_id == station_id)
        .order_by(StationPort.port_id)
    )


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
        check_schedule(trigger)
    except ValueError as exc:
        raise _bad(str(exc)) from exc
    secret = spec.secret_params()
    for name, value in trigger.params.items():
        if name not in secret:
            _check_template(value, f"{name}")
    for tag in trigger.tags:
        _check_template(tag, "tag")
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


def _check_template(text: str, what: str) -> None:
    try:
        template_fields(str(text))
    except TemplateError as exc:
        raise _bad(f"{what}: {exc}") from exc


def _check_policy(policy: Policy) -> None:
    try:
        check_policy(policy)
    except ValueError as exc:
        raise _bad(str(exc)) from exc


async def _save(db: Database, row: t.Any) -> t.Any:
    async with db.session() as session:
        row = await session.merge(row)
        await session.commit()
    return row


async def _remove(db: Database, row: t.Any) -> None:
    async with db.session() as session:
        await session.execute(delete(type(row)).where(type(row).id == row.id))
        await session.commit()


async def _usernames(db: Database) -> dict[int, str]:
    return {u.id: u.username for u in await db.all(select(User))}


# -- the app ------------------------------------------------------------------


def create_app(database_url: str | None = None) -> FastAPI:
    """
    The API, with its own database, ports and stations, started by its
    lifespan. ``database_url`` defaults to ``$APRS_STATIONS_DB`` or
    ``aprs_stations.db``.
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
        summary="Run APRS stations on shared ports, with triggers and tag-based policies",
        lifespan=lifespan,
        docs_url="/api/docs",
        redoc_url="/api/redoc",
        openapi_url="/api/openapi.json",
    )
    app.include_router(_auth_routes())
    app.include_router(_port_routes())
    app.include_router(_station_routes())
    app.include_router(_trigger_routes())
    app.include_router(_policy_routes())
    return app


# -- setup, login, users ------------------------------------------------------


def _auth_routes() -> APIRouter:
    r = APIRouter(prefix="/api")

    @r.get("/health", tags=["setup"])
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    @r.get("/setup", tags=["setup"])
    async def setup_needed(db: Db) -> SetupOut:
        return SetupOut(needs_admin=not await db.users_exist())

    @r.post("/setup", tags=["setup"], status_code=201)
    async def setup(db: Db, sup: Sup, body: Credentials) -> LoginOut:
        """Make the first user, an admin. Only works while there are no users."""
        if await db.users_exist():
            raise HTTPException(status.HTTP_409_CONFLICT, "already set up; log in")
        user = User(
            username=body.username,
            password_hash=auth.hash_password(body.password),
            is_admin=True,
        )
        await db.add(user)
        await sup.sync_policies()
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
            raise _not_found("token")
        await _remove(db, row)

    @r.get("/users", tags=["users"])
    async def users(db: Db, _: Admin) -> list[UserOut]:
        return [
            UserOut.model_validate(u)
            for u in await db.all(select(User).order_by(User.id))
        ]

    @r.post("/users", tags=["users"], status_code=201)
    async def create_user(db: Db, sup: Sup, _: Admin, body: UserIn) -> UserOut:
        if await db.all(select(User).where(User.username == body.username)):
            raise HTTPException(status.HTTP_409_CONFLICT, "that username is taken")
        user = User(
            username=body.username,
            password_hash=auth.hash_password(body.password),
            is_admin=body.is_admin,
            callsign=_user_callsign(body.callsign),
        )
        await db.add(user)
        await sup.sync_policies()
        return UserOut.model_validate(user)

    @r.patch("/users/{user_id}", tags=["users"])
    async def update_user(db: Db, me: Admin, user_id: int, body: UserPatch) -> UserOut:
        user = await db.get(User, user_id)
        if user is None:
            raise _not_found("user")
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
        """Deletes the user's stations, ports and policies too."""
        if user_id == me.id:
            raise _bad("you can't delete yourself")
        user = await db.get(User, user_id)
        if user is None:
            raise _not_found("user")
        await _remove(db, user)
        await sup.sync_user(user_id)

    @r.get("/actions", tags=["triggers"])
    async def actions() -> list[dict[str, t.Any]]:
        """What triggers can do, and the parameters each action takes."""
        return [a.to_json() for a in ACTIONS.values()]

    @r.get("/templates", tags=["triggers"])
    async def templates() -> list[TemplateFieldOut]:
        """
        Every field action parameters and trigger tags can use, as
        ``{name}`` (or ``{name:.4f}`` with a format), and when it's there.
        """
        return [
            TemplateFieldOut(
                name=f.name,
                when=f.when,
                available=WHEN[f.when],
                description=f.description,
                example=f.example,
            )
            for f in FIELDS
        ]

    return r


# -- ports --------------------------------------------------------------------


def _port_out(port: Port, user: User, sup: Supervisor, owners: dict[int, str]) -> PortOut:
    out = PortOut.model_validate(port)
    out.owner = owners.get(port.owner_id, "")
    out.can_edit = port.owner_id == user.id or user.is_admin
    if not out.can_edit:
        out.passcode = SECRET_MASK
    s = sup.port_status(port.id)
    out.status = PortStatusOut(**{f: getattr(s, f) for f in PortStatusOut.model_fields})
    return out


def _port_routes() -> APIRouter:
    r = APIRouter(prefix="/api", tags=["ports"])

    @r.get("/ports")
    async def ports(db: Db, sup: Sup, user: Me) -> list[PortOut]:
        """Your ports and shared ones (admins: all)."""
        query = select(Port).order_by(Port.id)
        if not user.is_admin:
            query = query.where(or_(Port.owner_id == user.id, Port.shared.is_(True)))
        owners = await _usernames(db)
        return [_port_out(p, user, sup, owners) for p in await db.all(query)]

    @r.post("/ports", status_code=201)
    async def create_port(db: Db, sup: Sup, user: Me, body: PortIn) -> PortOut:
        data = body.model_dump()
        if data["tags"] is None:
            data["tags"] = [f"user:{user.username}"]
        port = Port(owner_id=user.id, **data)
        _check_port(port, user)
        await db.add(port)
        await sup.sync_port(port.id)
        return _port_out(port, user, sup, await _usernames(db))

    @r.get("/ports/{port_id}")
    async def get_port(db: Db, sup: Sup, user: Me, port_id: int) -> PortOut:
        port = await _visible_port(db, user, port_id)
        return _port_out(port, user, sup, await _usernames(db))

    @r.patch("/ports/{port_id}")
    async def update_port(
        db: Db, sup: Sup, user: Me, port_id: int, body: PortFields
    ) -> PortOut:
        """Changing the URL, login, passcode or filter reconnects the port."""
        port = await _editable_port(db, user, port_id)
        for key, value in body.model_dump(exclude_unset=True).items():
            if key in ("name", "url") and not value:
                raise _bad(f"{key} can't be empty")
            if key == "passcode" and value == SECRET_MASK:
                continue
            setattr(port, key, value if value is not None else [])
        _check_port(port, user)
        port = await _save(db, port)
        await sup.sync_port(port_id)
        return _port_out(port, user, sup, await _usernames(db))

    @r.delete("/ports/{port_id}", status_code=204)
    async def delete_port(db: Db, sup: Sup, user: Me, port_id: int) -> None:
        """Stations on the port stay, without it."""
        port = await _editable_port(db, user, port_id)
        await _remove(db, port)
        await sup.sync_port(port_id)
        for station_id in list(sup.stations):
            await sup.sync_station(station_id)

    @r.get("/ports/{port_id}/packets", tags=["logs"])
    async def port_packets(
        db: Db,
        user: Me,
        port_id: int,
        limit: t.Annotated[int, Query(ge=1, le=1000)] = 100,
        direction: str | None = None,
    ) -> list[PacketOut]:
        await _visible_port(db, user, port_id)
        query = select(PacketLog).where(PacketLog.port_id == port_id)
        if direction:
            query = query.where(PacketLog.direction == direction)
        rows = await db.all(query.order_by(PacketLog.id.desc()).limit(limit))
        return [PacketOut.model_validate(row) for row in rows]

    return r


# -- stations -----------------------------------------------------------------


async def _station_out(db: Database, sup: Supervisor, station: Station) -> StationOut:
    out = StationOut.model_validate(station)
    out.port_ids = await _port_ids(db, station.id)
    s = sup.station_status(station.id)
    out.status = StationStatusOut(
        station_id=station.id,
        deferred=sup.deferred(station.id),
        **{
            f: getattr(s, f)
            for f in ("state", "since", "rx", "tx", "held", "last_rx", "last_tx")
        },
    )
    return out


def _station_routes() -> APIRouter:
    r = APIRouter(prefix="/api", tags=["stations"])

    @r.get("/stations")
    async def stations(
        db: Db,
        sup: Sup,
        user: Me,
        all: t.Annotated[bool, Query(description="admins: everyone's")] = False,
    ) -> list[StationOut]:
        query = select(Station).order_by(Station.id)
        if not (all and user.is_admin):
            query = query.where(Station.owner_id == user.id)
        return [await _station_out(db, sup, s) for s in await db.all(query)]

    @r.post("/stations", status_code=201)
    async def create_station(db: Db, sup: Sup, user: Me, body: StationIn) -> StationOut:
        data = body.model_dump()
        port_ids = data.pop("port_ids") or []
        if data["tags"] is None:
            data["tags"] = [f"user:{user.username}"]
        await _check_ports(db, user.id, port_ids)
        station = Station(owner_id=user.id, **data)
        await db.add(station)
        await _set_ports(db, station.id, port_ids)
        await sup.sync_station(station.id)
        return await _station_out(db, sup, station)

    @r.get("/stations/{station_id}")
    async def get_station(db: Db, sup: Sup, user: Me, station_id: int) -> StationOut:
        return await _station_out(db, sup, await _owned_station(db, user, station_id))

    @r.patch("/stations/{station_id}")
    async def update_station(
        db: Db, sup: Sup, user: Me, station_id: int, body: StationFields
    ) -> StationOut:
        """
        Change any fields; ``{"enabled": true}`` turns the station on, and
        ``{"port_ids": [1, 2]}`` moves it to those ports. Nothing reconnects.
        """
        station = await _owned_station(db, user, station_id)
        data = body.model_dump(exclude_unset=True)
        port_ids = data.pop("port_ids", None)
        for key, value in data.items():
            if key in ("name", "callsign") and not value:
                raise _bad(f"{key} can't be empty")
            setattr(station, key, value if value is not None else [])
        if port_ids is not None:
            await _check_ports(db, station.owner_id, port_ids)
        station = await _save(db, station)
        if port_ids is not None:
            await _set_ports(db, station_id, port_ids)
        await sup.sync_station(station_id)
        return await _station_out(db, sup, station)

    @r.delete("/stations/{station_id}", status_code=204)
    async def delete_station(db: Db, sup: Sup, user: Me, station_id: int) -> None:
        await _remove(db, await _owned_station(db, user, station_id))
        await sup.sync_station(station_id)

    @r.post("/stations/{station_id}/send")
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
        """What the station sent and held, and what its ports heard."""
        await _owned_station(db, user, station_id)
        ports = select(StationPort.port_id).where(StationPort.station_id == station_id)
        query = select(PacketLog).where(
            or_(
                PacketLog.station_id == station_id,
                (PacketLog.direction == "rx") & PacketLog.port_id.in_(ports),
            )
        )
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
        """The last position of each station (and object) heard on the station's ports."""
        await _owned_station(db, user, station_id)
        ports = select(StationPort.port_id).where(StationPort.station_id == station_id)
        rows = await db.all(
            select(HeardPosition)
            .where(HeardPosition.port_id.in_(ports))
            .order_by(HeardPosition.heard_at.desc())
            .limit(limit)
        )
        return [HeardOut.model_validate(row) for row in rows]

    @r.get("/positions/{callsign}", tags=["logs"])
    async def last_position(db: Db, sup: Sup, user: Me, callsign: str) -> HeardOut:
        """The last position of ``callsign`` heard on any port you can use."""
        heard = await sup.last_position(user.id, callsign)
        if heard is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, f"{callsign} not heard")
        return HeardOut.model_validate(heard)

    return r


# -- triggers -----------------------------------------------------------------


def _trigger_routes() -> APIRouter:
    r = APIRouter(prefix="/api", tags=["triggers"])

    @r.get("/stations/{station_id}/triggers")
    async def triggers(db: Db, user: Me, station_id: int) -> list[TriggerOut]:
        await _owned_station(db, user, station_id)
        rows = await db.all(
            select(Trigger).where(Trigger.station_id == station_id).order_by(Trigger.id)
        )
        return [_mask(row) for row in rows]

    @r.post("/stations/{station_id}/triggers", status_code=201)
    async def create_trigger(
        db: Db, sup: Sup, user: Me, station_id: int, body: TriggerIn
    ) -> TriggerOut:
        await _owned_station(db, user, station_id)
        data = body.model_dump()
        if data["tags"] is None:
            data["tags"] = [f"user:{user.username}"]
        trigger = Trigger(station_id=station_id, **data)
        _check_trigger(trigger)
        await db.add(trigger)
        await sup.sync_station(station_id)
        return _mask(trigger)

    @r.post("/stations/{station_id}/triggers/preview")
    async def preview_trigger(
        db: Db, sup: Sup, user: Me, station_id: int, body: TriggerFields
    ) -> PreviewOut:
        """
        Try a trigger without saving or firing it: the most recent packet heard
        on the station's ports that it matches (ignoring its days and hours),
        and what its action and tags would be for that packet.
        """
        await _owned_station(db, user, station_id)
        data = body.model_dump()
        data["tags"] = data["tags"] or []
        trigger = Trigger(station_id=station_id, **data)
        try:
            return PreviewOut.model_validate(await sup.preview(station_id, trigger))
        except ActionError as exc:
            raise _bad(str(exc)) from exc

    @r.get("/triggers/{trigger_id}")
    async def get_trigger(db: Db, user: Me, trigger_id: int) -> TriggerOut:
        return _mask(await _owned_trigger(db, user, trigger_id))

    @r.patch("/triggers/{trigger_id}")
    async def update_trigger(
        db: Db, sup: Sup, user: Me, trigger_id: int, body: TriggerFields
    ) -> TriggerOut:
        trigger = await _owned_trigger(db, user, trigger_id)
        old_params = dict(trigger.params)
        for key, value in body.model_dump(exclude_unset=True).items():
            setattr(trigger, key, value if value is not None or key != "tags" else [])
        _check_trigger(trigger, old_params)
        trigger = await _save(db, trigger)
        await sup.sync_station(trigger.station_id)
        return _mask(trigger)

    @r.delete("/triggers/{trigger_id}", status_code=204)
    async def delete_trigger(db: Db, sup: Sup, user: Me, trigger_id: int) -> None:
        trigger = await _owned_trigger(db, user, trigger_id)
        await _remove(db, trigger)
        await sup.sync_station(trigger.station_id)

    @r.post("/triggers/{trigger_id}/fire")
    async def fire_trigger(db: Db, sup: Sup, user: Me, trigger_id: int) -> RunOut:
        """Fire a trigger now, to try it. Event triggers fire without a packet."""
        trigger = await _owned_trigger(db, user, trigger_id)
        try:
            run = await sup.fire(trigger)
        except ActionError as exc:
            raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
        return RunOut.model_validate(run)

    return r


# -- policies -----------------------------------------------------------------


def _policy_out(policy: Policy, user: User, owners: dict[int, str]) -> PolicyOut:
    out = PolicyOut.model_validate(policy)
    out.is_global = policy.owner_id is None
    out.owner = owners.get(policy.owner_id, "") if policy.owner_id else ""
    out.summary = describe(policy)
    out.can_edit = user.is_admin or policy.owner_id == user.id
    return out


def _policy_routes() -> APIRouter:
    r = APIRouter(prefix="/api", tags=["policies"])

    @r.get("/policies")
    async def policies(
        db: Db,
        user: Me,
        all: t.Annotated[bool, Query(description="admins: every user's")] = False,
    ) -> list[PolicyOut]:
        """Your policies and the global ones, in the order they run."""
        query = select(Policy)
        if not (all and user.is_admin):
            query = query.where(
                or_(Policy.owner_id == user.id, Policy.owner_id.is_(None))
            )
        rows = await db.all(query)
        # the order they run in: user policies, then global ones
        rows.sort(key=lambda p: (p.owner_id is None, p.position, p.id))
        owners = await _usernames(db)
        return [_policy_out(p, user, owners) for p in rows]

    @r.post("/policies", status_code=201)
    async def create_policy(db: Db, sup: Sup, user: Me, body: PolicyIn) -> PolicyOut:
        data = body.model_dump()
        is_global = data.pop("is_global")
        if is_global and not user.is_admin:
            raise HTTPException(
                status.HTTP_403_FORBIDDEN, "only admins can make global policies"
            )
        policy = Policy(owner_id=None if is_global else user.id, **data)
        _check_policy(policy)
        await db.add(policy)
        await sup.sync_policies()
        return _policy_out(policy, user, await _usernames(db))

    @r.get("/policies/{policy_id}")
    async def get_policy(db: Db, user: Me, policy_id: int) -> PolicyOut:
        policy = await db.get(Policy, policy_id)
        if policy is None or not (policy.owner_id in (None, user.id) or user.is_admin):
            raise _not_found("policy")
        return _policy_out(policy, user, await _usernames(db))

    @r.patch("/policies/{policy_id}")
    async def update_policy(
        db: Db, sup: Sup, user: Me, policy_id: int, body: PolicyFields
    ) -> PolicyOut:
        policy = await _editable_policy(db, user, policy_id)
        for key, value in body.model_dump(exclude_unset=True).items():
            setattr(policy, key, value)
        _check_policy(policy)
        policy = await _save(db, policy)
        await sup.sync_policies()
        return _policy_out(policy, user, await _usernames(db))

    @r.delete("/policies/{policy_id}", status_code=204)
    async def delete_policy(db: Db, sup: Sup, user: Me, policy_id: int) -> None:
        await _remove(db, await _editable_policy(db, user, policy_id))
        await sup.sync_policies()

    @r.post("/policies/test")
    async def test_policies(sup: Sup, user: Me, body: PolicyTestIn) -> PolicyTestOut:
        """
        What the policies would do to a packet with these tags (your
        ``user:`` tag is added), without sending it or using up a throttle.
        """
        try:
            frame = APRSFrame.from_str(body.tnc2)
        except Exception as exc:  # noqa: BLE001 - any parse error is the caller's
            raise _bad(f"not a packet: {exc}") from exc
        engine = PolicyEngine(clock=sup.engine.clock)
        engine.set_policies(sup.engine.policies, sup.engine.usernames)
        engine.marks = dict(sup.engine.marks)
        engine.backlog = set(sup.engine.backlog)
        packet = OutPacket(
            frame, set(normalize_tags(body.tags)) | {f"user:{user.username}"}
        )
        result = engine.evaluate(packet)
        return PolicyTestOut(
            verdict=result.verdict.value,
            reason=result.reason,
            trace=packet.trace,
            tags=sorted(packet.tags),
            tnc2=str(packet.frame),
        )

    return r
