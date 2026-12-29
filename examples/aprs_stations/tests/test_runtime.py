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


async def make_port(api, sim, name="IS", login="N0CALL", **fields):
    body = {
        "name": name,
        "url": f"aprsis://{sim.host}:{sim.port}",
        "login": login,
    } | fields
    r = await api.post("/api/ports", json=body)
    assert r.status_code == 201, r.text
    pid = r.json()["id"]

    async def connected():
        r = await api.get(f"/api/ports/{pid}")
        return r.json()["status"]["state"] == "connected"

    await eventually(connected)
    return pid


async def make_station(api, sim, port_ids=None, **fields):
    if port_ids is None:
        port_ids = [await make_port(api, sim)]
    body = {
        "name": "Test",
        "callsign": "N0CALL-10",
        "enabled": True,
        "latitude": 47.6,
        "longitude": -122.3,
        "port_ids": port_ids,
    } | fields
    r = await api.post("/api/stations", json=body)
    assert r.status_code == 201, r.text
    return r.json()["id"]


async def policy(api, **body):
    r = await api.post("/api/policies", json={"name": "p"} | body)
    assert r.status_code == 201, r.text
    return r.json()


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
        match_tags=["type:message", "to:me"],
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
    await policy(api, match_tags=["type:status", "station:test"], set_path="WIDE1-2")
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
    limit = await policy(api, match_tags=["type:status"], min_interval_seconds=60)
    send = f"/api/stations/{sid}/send"
    assert (await api.post(send, json={"kind": "status", "text": "one"})).json()["ok"]
    r = (await api.post(send, json={"kind": "status", "text": "two"})).json()
    assert not r["ok"] and "dropped" in r["detail"]
    # other packet types aren't limited
    assert (await api.post(send, json={"kind": "bulletin", "text": "b"})).json()["ok"]

    await api.patch(
        f"/api/policies/{limit['id']}",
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


async def test_stations_share_a_port_and_move_without_reconnecting(api, sim, peer):
    one = await make_port(api, sim, name="one", login="N0CALL-50")
    two = await make_port(api, sim, name="two", login="N0CALL-51")
    a = await make_station(api, sim, port_ids=[one], callsign="N0CALL-10")
    b = await make_station(api, sim, port_ids=[one], callsign="N0CALL-11", name="Other")
    states = {
        s["id"]: s["status"]["state"] for s in (await api.get("/api/stations")).json()
    }
    assert states == {a: "on the air", b: "on the air"}

    sup = api._transport.app.state.supervisor
    port_one, station_b = sup.ports[one], sup.stations[b]
    await api.patch(f"/api/stations/{b}", json={"port_ids": [two]})
    await api.patch(f"/api/stations/{b}", json={"path": "WIDE2-1"})
    assert sup.ports[one] is port_one and sup.stations[b] is station_b
    assert [str(x) for x in station_b.client.default_path] == ["WIDE2-1"]
    r = (
        await api.post(f"/api/stations/{b}/send", json={"kind": "status", "text": "x"})
    ).json()
    assert r["ok"] and r["detail"].startswith("sent on two:")

    # renaming a port doesn't reconnect it; changing its login does
    await api.patch(f"/api/ports/{one}", json={"name": "uno"})
    assert sup.ports[one] is port_one
    await api.patch(f"/api/ports/{one}", json={"login": "N0CALL-52"})
    assert sup.ports[one] is not port_one

    await api.patch(f"/api/stations/{a}", json={"enabled": False})
    states = {
        s["id"]: s["status"]["state"] for s in (await api.get("/api/stations")).json()
    }
    assert states[a] == "off"


async def test_a_station_on_two_ports_sends_on_both(api, sim, peer):
    one = await make_port(api, sim, name="one", login="N0CALL-50")
    two = await make_port(api, sim, name="two", login="N0CALL-51", transmit=False)
    sid = await make_station(api, sim, port_ids=[one, two])
    r = (
        await api.post(f"/api/stations/{sid}/send", json={"kind": "status", "text": "x"})
    ).json()
    assert r["ok"]
    assert (
        "sent on one" in r["detail"]
        and "held on two (two is receive only)" in r["detail"]
    )


async def test_policies_cascade_on_tags(api, sim, peer):
    port = await make_port(api, sim, name="rf", tags=["band:2m"])
    sid = await make_station(api, sim, port_ids=[port], tags=["user:admin", "net:tue"])
    # the user's policy tags net statuses; a global policy blocks tagged packets on 2m
    await policy(
        api, name="mark", match_tags=["net:tue", "type:status"], add_tags=["quiet"]
    )
    await policy(
        api, name="hush", match_tags=["quiet", "band:2m"], block=True, is_global=True
    )
    send = f"/api/stations/{sid}/send"
    r = (await api.post(send, json={"kind": "status", "text": "x"})).json()
    assert not r["ok"] and "blocked by hush" in r["detail"]
    assert (await api.post(send, json={"kind": "bulletin", "text": "b"})).json()["ok"]

    async def held():
        rows = (await api.get(f"/api/stations/{sid}/packets?direction=held")).json()
        return rows

    (row,) = await eventually(held)
    assert row["detail"] == "blocked by hush; policies: mark → hush"
    assert {"quiet", "band:2m", "port:rf", "station:Test", "type:status"} <= set(
        row["tags"]
    )


async def test_message_retries_keep_their_trigger_tags(api, sim, peer, monkeypatch):

    sid = await make_station(api, sim)
    trigger = await add(
        api,
        sid,
        "triggers",
        name="nag",
        kind="schedule",
        interval_seconds=3600,
        action="send_message",
        tags=["urgent"],
        params={"to": "NOBODY", "text": "are you there", "ack": "yes"},
    )
    runner = api._transport.app.state.supervisor.stations[sid]
    runner.client.retry_period = 0.2
    runner.client.retries = 1
    await policy(api, match_tags=["urgent"], add_tags=["seen"])
    r = (await api.post(f"/api/triggers/{trigger['id']}/fire")).json()
    assert not r["ok"] and "never acked" in r["detail"]

    async def sent():
        rows = (await api.get(f"/api/stations/{sid}/packets?direction=tx")).json()
        return rows if len(rows) >= 2 else None

    rows = await eventually(sent)
    assert all({"urgent", "seen", "trigger:nag"} <= set(row["tags"]) for row in rows)


async def test_throttle_survives_a_restart(api, sim, peer):
    sid = await make_station(api, sim)
    await policy(api, match_tags=["type:status"], min_interval_seconds=600)
    send = f"/api/stations/{sid}/send"
    assert (await api.post(send, json={"kind": "status", "text": "one"})).json()["ok"]
    sup = api._transport.app.state.supervisor
    await sup.stop()  # writes the throttle marks
    await sup.start()
    await eventually(lambda: sup.stations[sid].on_air())
    r = (await api.post(send, json={"kind": "status", "text": "two"})).json()
    assert not r["ok"] and "dropped" in r["detail"]


def supervisor(api):
    return api._transport.app.state.supervisor


def hear(api, port_id, tnc2):
    """Pretend ``port_id`` heard a packet."""
    sup = supervisor(api)
    sup.on_receive(sup.ports[port_id], APRSFrame.from_str(tnc2))


async def tx_rows(api, sid, n=1):
    async def sent():
        rows = (await api.get(f"/api/stations/{sid}/packets?direction=tx")).json()
        return rows if len(rows) >= n else None

    return await eventually(sent)


async def test_digipeats_from_one_port_onto_another(api, sim, peer):
    rx = await make_port(api, sim, name="rx-hf", login="N0CALL-60")
    tx = await make_port(api, sim, name="tx-serial1", login="N0CALL-61")
    sid = await make_station(api, sim, port_ids=[rx, tx], callsign="N0CALL-10")
    await add(
        api,
        sid,
        "triggers",
        name="digi",
        kind="event",
        match_tags=["port:rx-*", "!type:message"],
        action="relay",
        params={"mode": "digipeat"},
        tags=["port:tx-serial1"],
    )
    hear(api, rx, "KF7HVM-9>APRS,WIDE1-1,WIDE2-1:>digi me")
    (row,) = await tx_rows(api, sid)
    assert row["tnc2"] == "KF7HVM-9>APRS,N0CALL-10,WIDE1*,WIDE2-1:>digi me"
    assert row["port_id"] == tx
    assert {"port:tx-serial1", "trigger:digi", "src:KF7HVM-9"} <= set(row["tags"])
    # the copy heard back is a duplicate (and already ours): not repeated again
    hear(api, rx, row["tnc2"])
    hear(api, rx, "KF7HVM-9>APRS,WIDE2-2:>again")
    rows = await tx_rows(api, sid, 2)
    assert rows[0]["tnc2"] == "KF7HVM-9>APRS,N0CALL-10*,WIDE2-1:>again"
    await asyncio.sleep(0.5)
    rows = (await api.get(f"/api/stations/{sid}/packets?direction=tx")).json()
    assert len(rows) == 2


async def test_port_tags_choose_where_it_sends(api, sim, peer):
    one = await make_port(api, sim, name="one", login="N0CALL-50")
    two = await make_port(api, sim, name="two", login="N0CALL-51")
    sid = await make_station(api, sim, port_ids=[one, two])
    await add(
        api,
        sid,
        "triggers",
        name="echo",
        kind="event",
        match_tags=["type:message", "to:me"],
        action="reply",
        params={"text": "heard you on {port}"},
        tags=["port:{port}"],
    )
    hear(api, two, "KF7HVM-9>APRS::N0CALL-10:hi{7")
    rows = await tx_rows(api, sid, 1)
    reply = next(r for r in rows if "heard you" in r["tnc2"])
    assert reply["port_id"] == two and "heard you on two" in reply["tnc2"]
    assert all(r["port_id"] == two for r in rows if "heard you" in r["tnc2"])

    bad = await add(
        api,
        sid,
        "triggers",
        name="nowhere",
        kind="schedule",
        interval_seconds=3600,
        action="send_status",
        params={"text": "x"},
        tags=["port:nowhere"],
    )
    r = (await api.post(f"/api/triggers/{bad['id']}/fire")).json()
    assert not r["ok"]
    assert "port:nowhere is not one of this station's ports" in r["detail"]


async def test_preview_finds_the_latest_match_and_fills_in_the_action(api, sim):
    port = await make_port(api, sim, name="rx-hf")
    sid = await make_station(api, sim, port_ids=[port])
    hear(api, port, "KF7HVM-9>APRS::N0CALL-10:where KF7HVM-5{1")
    hear(api, port, "KF7HVM-9>APRS::N0CALL-10:where N7DEM-5{2")
    hear(api, port, "KF7HVM-9>APRS:>a status")
    body = {
        "kind": "event",
        "action": "reply",
        "match_tags": ["type:message", "to:me", "port:rx-hf"],
        "match_text": r"^where (?P<who>\S+)",
        "params": {"text": "{who} heard on {port}, {bogus}"},
        "tags": ["port:{port}", "asked:{who}"],
    }
    r = await api.post(f"/api/stations/{sid}/triggers/preview", json=body)
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["packet"]["tnc2"].endswith("where N7DEM-5{2")
    assert "to:me" in out["packet"]["tags"] and out["packet"]["port"] == "rx-hf"
    assert out["values"]["who"] == "N7DEM-5" and out["values"]["from"] == "KF7HVM-9"
    assert "unknown field {bogus}" in out["params"]["text"]["error"]
    assert "asked:N7DEM-5" in out["tags"] and "port:rx-hf" in out["tags"]

    body["params"]["text"] = "{who} heard on {port}"
    body["match_text"] = "^nothing like this"
    out = (await api.post(f"/api/stations/{sid}/triggers/preview", json=body)).json()
    assert out["packet"] is None and out["scanned"] >= 3
    assert "unknown field {who}" in out["params"]["text"]["error"]


async def test_preview_shows_what_a_relay_would_send(api, sim):
    port = await make_port(api, sim, name="rx-hf")
    sid = await make_station(api, sim, port_ids=[port])
    hear(api, port, "KF7HVM-9>APRS,WIDE2-2:>status")
    body = {
        "kind": "event",
        "action": "relay",
        "match_tags": ["port:rx-*"],
        "params": {"mode": "digipeat"},
    }
    out = (await api.post(f"/api/stations/{sid}/triggers/preview", json=body)).json()
    assert out["output"] == "would send KF7HVM-9>APRS,N0CALL-10*,WIDE2-1:>status"
