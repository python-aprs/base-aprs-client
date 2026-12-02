"""The REST API's CRUD, auth and validation (no station connects here)."""

import httpx


async def test_setup_only_once(anon):
    assert (await anon.get("/api/setup")).json() == {"needs_admin": True}
    r = await anon.post("/api/setup", json={"username": "a", "password": "b"})
    assert r.status_code == 201
    assert r.json()["user"]["is_admin"]
    assert (await anon.get("/api/setup")).json() == {"needs_admin": False}
    r = await anon.post("/api/setup", json={"username": "c", "password": "d"})
    assert r.status_code == 409


async def test_auth_required(anon):
    assert (await anon.get("/api/stations")).status_code == 401
    anon.headers["Authorization"] = "Bearer nope"
    assert (await anon.get("/api/stations")).status_code == 401


async def test_login_logout_and_tokens(api, anon):
    r = await api.post("/api/auth/login", json={"username": "admin", "password": "bad"})
    assert r.status_code == 401
    r = await api.post("/api/me/tokens", json={"name": "script"})
    token = r.json()["token"]
    assert [t["name"] for t in (await api.get("/api/me/tokens")).json()] == ["script"]
    script = {"Authorization": f"Bearer {token}"}
    assert (await api.get("/api/me", headers=script)).json()["username"] == "admin"
    await api.delete(f"/api/me/tokens/{r.json()['id']}")
    assert (await api.get("/api/me", headers=script)).status_code == 401
    assert (await api.post("/api/auth/logout")).status_code == 204
    assert (await api.get("/api/me")).status_code == 401


async def as_user(api: httpx.AsyncClient, name: str) -> dict[str, str]:
    r = await api.post("/api/users", json={"username": name, "password": "pw"})
    assert r.status_code == 201, r.text
    r = await api.post("/api/auth/login", json={"username": name, "password": "pw"})
    return {"Authorization": f"Bearer {r.json()['token']}"}


STATION = {
    "name": "Home",
    "callsign": "n0call-10",
    "connection": "aprsis://localhost:1",
    "path": "wide1-1, wide2-1",
}


async def test_station_crud_and_ownership(api):
    r = await api.post("/api/stations", json=STATION)
    assert r.status_code == 201, r.text
    station = r.json()
    assert station["callsign"] == "N0CALL-10"
    assert station["path"] == "WIDE1-1,WIDE2-1"
    assert not station["enabled"]
    sid = station["id"]

    r = await api.patch(f"/api/stations/{sid}", json={"comment": "hi", "symbol": "/>"})
    assert r.json()["comment"] == "hi"
    assert r.json()["name"] == "Home"

    bob = await as_user(api, "bob")
    assert (await api.get("/api/stations", headers=bob)).json() == []
    assert (await api.get(f"/api/stations/{sid}", headers=bob)).status_code == 404
    assert (
        await api.post("/api/users", headers=bob, json={"username": "x", "password": "y"})
    ).status_code == 403
    r = await api.post("/api/stations", headers=bob, json=STATION | {"name": "Bob's"})
    bobs = r.json()["id"]
    assert [s["id"] for s in (await api.get("/api/stations")).json()] == [sid]
    assert len((await api.get("/api/stations?all=true")).json()) == 2
    # an admin can manage anyone's station
    assert (await api.get(f"/api/stations/{bobs}")).status_code == 200

    assert (await api.delete(f"/api/stations/{sid}")).status_code == 204
    assert (await api.get(f"/api/stations/{sid}")).status_code == 404


async def test_station_validation(api):
    for bad in (
        {"callsign": "not a call"},
        {"connection": "http://example.com"},
        {"path": "WIDE1-1,not valid"},
        {"latitude": 91},
        {"symbol": "/"},
    ):
        r = await api.post("/api/stations", json=STATION | bad)
        assert r.status_code == 422, bad


async def test_trigger_crud_and_secret_masking(api):
    sid = (await api.post("/api/stations", json=STATION)).json()["id"]
    actions = {a["name"]: a for a in (await api.get("/api/actions")).json()}
    assert "twilio_sms" in actions
    r = await api.post(
        f"/api/stations/{sid}/triggers",
        json={
            "name": "Tell home",
            "kind": "schedule",
            "interval_seconds": 6 * 3600,
            "action": "twilio_sms",
            "params": {
                "track": "N0CALL-9",
                "to_number": "+15550001111",
                "from_number": "+15550002222",
                "account_sid": "AC123",
                "auth_token": "s3cret",
            },
        },
    )
    assert r.status_code == 201, r.text
    trigger = r.json()
    assert trigger["params"]["auth_token"] == "********"
    assert "{pos_lat" in trigger["params"]["body"]  # the default was filled in
    # sending the mask back keeps the secret
    r = await api.patch(
        f"/api/triggers/{trigger['id']}",
        json={"params": trigger["params"] | {"to_number": "+15550003333"}},
    )
    assert r.status_code == 200, r.text
    app = api._transport.app
    from aprs_stations.models import Trigger

    stored = await app.state.db.get(Trigger, trigger["id"])
    assert stored.params["auth_token"] == "s3cret"
    assert stored.params["to_number"] == "+15550003333"

    assert len((await api.get(f"/api/stations/{sid}/triggers")).json()) == 1
    assert (await api.delete(f"/api/triggers/{trigger['id']}")).status_code == 204
    assert (await api.get(f"/api/stations/{sid}/triggers")).json() == []


async def test_trigger_validation(api):
    sid = (await api.post("/api/stations", json=STATION)).json()["id"]
    url = f"/api/stations/{sid}/triggers"
    base = {
        "name": "t",
        "kind": "schedule",
        "interval_seconds": 600,
        "action": "send_status",
    }
    cases = [
        base | {"params": {}},  # the status text is required
        base | {"action": "nope", "params": {"text": "x"}},
        base | {"interval_seconds": 5, "params": {"text": "x"}},
        base | {"action": "reply", "params": {"text": "x"}},  # needs an event
        base | {"kind": "event", "match_text": "(", "params": {"text": "x"}},
    ]
    for body in cases:
        assert (await api.post(url, json=body)).status_code == 422, body
    assert (await api.post(url, json=base | {"params": {"text": "x"}})).status_code == 201


async def test_policy_crud(api):
    sid = (await api.post("/api/stations", json=STATION)).json()["id"]
    r = await api.post(
        f"/api/stations/{sid}/policies",
        json={
            "packet_type": "status",
            "min_interval_seconds": 600,
            "over_limit": "defer",
        },
    )
    assert r.status_code == 201, r.text
    pid = r.json()["id"]
    r = await api.patch(f"/api/policies/{pid}", json={"path": "wide1-2"})
    assert r.json()["path"] == "WIDE1-2"
    assert r.json()["over_limit"] == "defer"
    assert (
        await api.post(f"/api/stations/{sid}/policies", json={"path": "x y"})
    ).status_code == 422
    assert (await api.delete(f"/api/policies/{pid}")).status_code == 204


async def test_deleting_a_user_deletes_their_stations(api):
    bob = await as_user(api, "bob")
    await api.post("/api/stations", headers=bob, json=STATION)
    users = (await api.get("/api/users")).json()
    bob_id = next(u["id"] for u in users if u["username"] == "bob")
    assert (await api.delete(f"/api/users/{bob_id}")).status_code == 204
    assert (await api.get("/api/stations?all=true")).json() == []


async def test_manual_send_needs_a_running_station(api):
    sid = (await api.post("/api/stations", json=STATION)).json()["id"]
    r = await api.post(f"/api/stations/{sid}/send", json={"kind": "status", "text": "hi"})
    assert r.status_code == 409
    assert (await api.get(f"/api/stations/{sid}/status")).json()["state"] == "off"
