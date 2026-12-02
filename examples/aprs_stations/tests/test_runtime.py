"""Stations running against the APRS-IS simulator: triggers, policies, logs."""

import asyncio

import httpx
import pytest
from aprs import APRSFrame
from aprs_stations import actions, runtime
from aprs_stations import api as api_module

from base_aprs_client import AsyncClient

from .conftest import eventually


@pytest.fixture(autouse=True)
def fast(monkeypatch):
    monkeypatch.setattr(api_module, "MIN_INTERVAL_SECONDS", 1)
    monkeypatch.setattr(runtime, "START_DELAY", 0.1)
    monkeypatch.setattr(runtime, "MIN_REFIRE_SECONDS", 0.0)


@pytest.fixture
async def peer(sim):
    """Another station on the simulator, N0CALL-1."""
    client = AsyncClient.aprsis("N0CALL-1", sim.host, sim.port, reconnect=None)
    async with client:
        yield client


async def make_station(api, sim, **fields):
    body = {
        "name": "Test",
        "callsign": "N0CALL-10",
        "connection": f"aprsis://{sim.host}:{sim.port}",
        "enabled": True,
        "latitude": 47.6,
        "longitude": -122.3,
    } | fields
    r = await api.post("/api/stations", json=body)
    assert r.status_code == 201, r.text
    sid = r.json()["id"]

    async def connected():
        r = await api.get(f"/api/stations/{sid}/status")
        return r.json()["state"] == "connected"

    if body["enabled"]:
        await eventually(connected)
    return sid


async def add(api, sid, what, **body):
    r = await api.post(f"/api/stations/{sid}/{what}", json=body)
    assert r.status_code == 201, r.text
    return r.json()


async def runs(api, sid, n=1):
    async def got():
        rows = (await api.get(f"/api/stations/{sid}/runs")).json()
        return rows if len(rows) >= n else None

    return await eventually(got)


async def heard_by(client: AsyncClient, predicate, timeout=10.0):
    async def wait():
        while True:
            frame = await client.recv()
            if predicate(frame):
                return frame

    return await asyncio.wait_for(wait(), timeout)


async def test_event_trigger_auto_replies(api, sim, peer):
    sid = await make_station(api, sim)
    await add(
        api,
        sid,
        "triggers",
        name="pong",
        kind="event",
        event_type="message",
        match_text=r"^ping (?P<word>\w+)",
        action="reply",
        params={"text": "pong {word} from {call}"},
    )
    await peer.wait_connected(5)
    await peer.send_message("N0CALL-10", "ping hello", ack=True)
    frame = await heard_by(peer, lambda f: b"pong" in bytes(f.info))
    assert frame.info.text == b"pong hello from N0CALL-10"
    (run,) = await runs(api, sid)
    assert run["ok"] and run["trigger_name"] == "pong"
    trigger = (await api.get(f"/api/stations/{sid}/triggers")).json()[0]
    assert trigger["fire_count"] == 1


async def test_schedule_trigger_and_path_policy(api, sim, peer):
    sid = await make_station(api, sim, path="WIDE1-1")
    await add(api, sid, "policies", packet_type="status", path="WIDE1-2")
    await add(
        api,
        sid,
        "triggers",
        name="status",
        kind="schedule",
        interval_seconds=60,
        fire_on_start=True,
        action="send_status",
        params={"text": "{name} on the air"},
    )
    frame = await heard_by(peer, lambda f: str(f.source) == "N0CALL-10")
    assert frame.info.status == b"Test on the air"
    assert [str(a) for a in frame.path][:1] == ["WIDE1-2"]


async def test_throttle_drops_and_defers(api, sim, peer):
    sid = await make_station(api, sim)
    policy = await add(
        api, sid, "policies", packet_type="status", min_interval_seconds=60
    )
    send = f"/api/stations/{sid}/send"
    assert (await api.post(send, json={"kind": "status", "text": "one"})).json()["ok"]
    r = (await api.post(send, json={"kind": "status", "text": "two"})).json()
    assert not r["ok"] and "dropped" in r["detail"]
    # other packet types aren't limited
    assert (await api.post(send, json={"kind": "bulletin", "text": "b"})).json()["ok"]

    await api.patch(
        f"/api/policies/{policy['id']}",
        json={"over_limit": "defer", "min_interval_seconds": 1},
    )
    await api.post(send, json={"kind": "status", "text": "three"})
    r = (await api.post(send, json={"kind": "status", "text": "four"})).json()
    assert "deferred" in r["detail"]
    frame = await heard_by(
        peer,
        lambda f: (
            f.info.__class__.__name__ == "StatusReport" and b"four" in bytes(f.info)
        ),
    )
    assert frame is not None
    packets = (await api.get(f"/api/stations/{sid}/packets?direction=held")).json()
    assert {p["packet_type"] for p in packets} == {"status"}


async def test_receive_only_sends_nothing(api, sim, peer):
    sid = await make_station(api, sim, transmit=False)
    r = (
        await api.post(f"/api/stations/{sid}/send", json={"kind": "status", "text": "x"})
    ).json()
    assert not r["ok"] and "receive only" in r["detail"]


async def test_positions_and_reply_position(api, sim, peer):
    sid = await make_station(api, sim)
    await add(
        api,
        sid,
        "triggers",
        name="where",
        kind="event",
        match_text=r"^where (?P<who>\S+)",
        action="reply_position",
        params={},
    )
    await peer.wait_connected(5)
    peer.send(
        APRSFrame.from_str("N0CALL-9>APRS:!4903.50N/07201.75W>driving").info
    )  # a beacon from the peer's connection, as N0CALL-1
    await eventually(lambda: _heard(api, sid))
    await peer.send_message("N0CALL-10", "where n0call-1")
    frame = await heard_by(
        peer, lambda f: b"ago" in bytes(f.info) or b"not heard" in bytes(f.info)
    )
    assert frame.info.text.startswith(b"N0CALL-1 "), frame
    assert b"49.0583,-72.0292 driving" in frame.info.text

    await peer.send_message("N0CALL-10", "where nobody")
    frame = await heard_by(peer, lambda f: b"not heard" in bytes(f.info))
    assert frame.info.text == b"NOBODY not heard"

    r = await api.get("/api/positions/n0call-1")
    assert r.json()["latitude"] == pytest.approx(49.0583, abs=1e-4)


async def _heard(api, sid):
    return (await api.get(f"/api/stations/{sid}/heard")).json()


async def test_twilio_texts_last_known_position(api, sim, peer, monkeypatch):
    sent = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(201, json={"sid": "SM1"})

    monkeypatch.setattr(
        actions,
        "http_client",
        lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )
    sid = await make_station(api, sim)
    trigger = await add(
        api,
        sid,
        "triggers",
        name="text home",
        kind="schedule",
        interval_seconds=6 * 3600,
        action="twilio_sms",
        params={
            "track": "N0CALL-1",
            "to_number": "+15550001111",
            "from_number": "+15550002222",
            "account_sid": "AC123",
            "auth_token": "tok",
        },
    )
    fire = f"/api/triggers/{trigger['id']}/fire"
    r = (await api.post(fire)).json()
    assert not r["ok"] and "no position heard from N0CALL-1" in r["detail"]

    await peer.wait_connected(5)
    peer.send(APRSFrame.from_str("N0CALL-1>APRS:!4903.50N/07201.75W>").info)
    await eventually(lambda: _heard(api, sid))
    r = (await api.post(fire)).json()
    assert r["ok"], r
    (request,) = sent
    assert request.url.path == "/2010-04-01/Accounts/AC123/Messages.json"
    body = dict(httpx.QueryParams(request.content.decode()))
    assert body["To"] == "+15550001111"
    assert body["Body"].startswith("N0CALL-1 was at 49.05833,-72.02917")
    assert "openstreetmap.org" in body["Body"]


async def test_toggle_and_reconfigure_while_running(api, sim, peer):
    a = await make_station(api, sim, callsign="N0CALL-10")
    b = await make_station(api, sim, callsign="N0CALL-11", name="Other")
    status = {s["station_id"]: s["state"] for s in (await api.get("/api/status")).json()}
    assert status == {a: "connected", b: "connected"}

    await api.patch(f"/api/stations/{a}", json={"enabled": False})
    status = {s["station_id"]: s["state"] for s in (await api.get("/api/status")).json()}
    assert status == {a: "off", b: "connected"}

    # a path change applies without reconnecting
    sup = api._transport.app.state.supervisor
    runner = sup.runners[b]
    await api.patch(f"/api/stations/{b}", json={"path": "WIDE2-1"})
    assert sup.runners[b] is runner
    assert [str(x) for x in runner.client.default_path] == ["WIDE2-1"]
    # a callsign change reconnects
    await api.patch(f"/api/stations/{b}", json={"callsign": "N0CALL-12"})
    assert sup.runners[b] is not runner


async def test_throttle_survives_a_restart(api, sim, peer):
    sid = await make_station(api, sim)
    await add(api, sid, "policies", packet_type="status", min_interval_seconds=600)
    send = f"/api/stations/{sid}/send"
    assert (await api.post(send, json={"kind": "status", "text": "one"})).json()["ok"]
    sup = api._transport.app.state.supervisor
    await sup.runners[sid].stop()  # flushes the packet log
    del sup.runners[sid]
    await sup.sync(sid)
    await eventually(lambda: sup.runners[sid].status.state == "connected")
    r = (await api.post(send, json={"kind": "status", "text": "two"})).json()
    assert not r["ok"] and "dropped" in r["detail"]
