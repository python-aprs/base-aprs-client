"""The REST API's CRUD, auth and validation (no station connects here)."""

from pathlib import Path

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


PORT = {"name": "IS", "url": "aprsis://localhost:1", "login": "n0call"}
STATION = {"name": "Home", "callsign": "n0call-10", "path": "wide1-1, wide2-1"}


async def test_station_crud_and_ownership(api):
    r = await api.post("/api/stations", json=STATION)
    assert r.status_code == 201, r.text
    station = r.json()
    assert station["callsign"] == "N0CALL-10"
    assert station["path"] == "WIDE1-1,WIDE2-1"
    assert station["tags"] == ["user:admin"]  # the creator, by default
    assert not station["enabled"]
    sid = station["id"]

    r = await api.patch(f"/api/stations/{sid}", json={"comment": "hi", "symbol": "/>"})
    assert r.json()["comment"] == "hi"
    assert r.json()["name"] == "Home"

    bob = await as_user(api, "bob")
    assert (await api.get("/api/stations", headers=bob)).json() == []
    assert (await api.get(f"/api/stations/{sid}", headers=bob)).status_code == 404
    r = await api.post("/api/users", headers=bob, json={"username": "x", "password": "y"})
    assert r.status_code == 403
    r = await api.post("/api/stations", headers=bob, json=STATION | {"name": "Bob's"})
    bobs = r.json()["id"]
    assert r.json()["tags"] == ["user:bob"]
    assert [s["id"] for s in (await api.get("/api/stations")).json()] == [sid]
    assert len((await api.get("/api/stations?all=true")).json()) == 2
    # an admin can manage anyone's station
    assert (await api.get(f"/api/stations/{bobs}")).status_code == 200

    assert (await api.delete(f"/api/stations/{sid}")).status_code == 204
    assert (await api.get(f"/api/stations/{sid}")).status_code == 404


async def test_station_validation(api):
    for bad in (
        {"callsign": "not a call"},
        {"path": "WIDE1-1,not valid"},
        {"latitude": 91},
        {"symbol": "/"},
        {"port_ids": [99]},
    ):
        r = await api.post("/api/stations", json=STATION | bad)
        assert r.status_code == 422, bad


async def test_ports_sharing_and_assignment(api):
    r = await api.post("/api/ports", json=PORT | {"tags": "radio:home, user:admin"})
    assert r.status_code == 201, r.text
    port = r.json()
    assert port["login"] == "N0CALL"
    assert port["tags"] == ["radio:home", "user:admin"]
    for bad in ({"url": "http://x"}, {"login": ""}):
        assert (await api.post("/api/ports", json=PORT | bad)).status_code == 422, bad

    bob = await as_user(api, "bob")
    # bob can't see or use the admin's port until it's shared
    assert (await api.get("/api/ports", headers=bob)).json() == []
    r = await api.post(
        "/api/stations", headers=bob, json=STATION | {"port_ids": [port["id"]]}
    )
    assert r.status_code == 422
    r = await api.post("/api/ports", headers=bob, json=PORT | {"shared": True})
    assert r.status_code == 403  # only admins share

    await api.patch(f"/api/ports/{port['id']}", json={"shared": True})
    seen = (await api.get("/api/ports", headers=bob)).json()
    assert [p["id"] for p in seen] == [port["id"]]
    assert seen[0]["passcode"] == "********" and not seen[0]["can_edit"]
    r = await api.patch(f"/api/ports/{port['id']}", headers=bob, json={"name": "x"})
    assert r.status_code == 403

    r = await api.post(
        "/api/stations", headers=bob, json=STATION | {"port_ids": [port["id"]]}
    )
    assert r.status_code == 201, r.text
    sid = r.json()["id"]
    assert r.json()["port_ids"] == [port["id"]]
    r = await api.patch(f"/api/stations/{sid}", headers=bob, json={"port_ids": []})
    assert r.json()["port_ids"] == []

    # deleting a port leaves its stations, without it
    await api.patch(f"/api/stations/{sid}", headers=bob, json={"port_ids": [port["id"]]})
    assert (await api.delete(f"/api/ports/{port['id']}")).status_code == 204
    r = await api.get(f"/api/stations/{sid}", headers=bob)
    assert r.json()["port_ids"] == []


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
        base | {"days": "someday", "params": {"text": "x"}},
        base | {"start_time": "25:00", "params": {"text": "x"}},
        base | {"params": {"text": "{call.__class__}"}},  # templates are plain fields
        base | {"params": {"text": "x"}, "tags": ["port:{port"]},
    ]
    for body in cases:
        assert (await api.post(url, json=body)).status_code == 422, body
    assert (await api.post(url, json=base | {"params": {"text": "x"}})).status_code == 201


async def test_policy_crud_and_scopes(api):
    r = await api.post(
        "/api/policies",
        json={
            "name": "status limit",
            "match_tags": "type:status",
            "min_interval_seconds": 600,
            "over_limit": "defer",
            "set_path": "wide1-2",
        },
    )
    assert r.status_code == 201, r.text
    mine = r.json()
    assert mine["match_tags"] == ["type:status"]
    assert mine["set_path"] == "WIDE1-2"
    assert not mine["is_global"]
    assert "1 per 600s" in mine["summary"]
    r = await api.patch(f"/api/policies/{mine['id']}", json={"days": "sat,sun"})
    assert r.json()["days"] == "sat,sun"
    for bad in ({"days": "someday"}, {"start_time": "25:00"}, {"match_regex": "("}):
        r = await api.patch(f"/api/policies/{mine['id']}", json=bad)
        assert r.status_code == 422, bad

    r = await api.post(
        "/api/policies", json={"name": "night", "block": True, "is_global": True}
    )
    assert r.status_code == 201
    glob = r.json()
    assert glob["is_global"] and glob["owner_id"] is None

    bob = await as_user(api, "bob")
    r = await api.post(
        "/api/policies", headers=bob, json={"name": "x", "is_global": True}
    )
    assert r.status_code == 403
    r = await api.post("/api/policies", headers=bob, json={"name": "bob's"})
    bobs = r.json()
    # bob sees his and the global ones, in the order they run, and can't edit global ones
    seen = (await api.get("/api/policies", headers=bob)).json()
    assert [p["name"] for p in seen] == ["bob's", "night"]
    assert [p["can_edit"] for p in seen] == [True, False]
    r = await api.patch(f"/api/policies/{glob['id']}", headers=bob, json={"block": False})
    assert r.status_code == 403
    r = await api.get(f"/api/policies/{mine['id']}", headers=bob)
    assert r.status_code == 404
    assert len((await api.get("/api/policies?all=true")).json()) == 3

    assert (
        await api.delete(f"/api/policies/{bobs['id']}", headers=bob)
    ).status_code == 204


async def test_policy_dry_run(api):
    await api.post(
        "/api/policies",
        json={"name": "tag wx", "match_regex": ":_", "add_tags": ["kind:wx"]},
    )
    await api.post(
        "/api/policies",
        json={
            "name": "no wx",
            "match_tags": ["kind:wx", "port:rf"],
            "block": True,
            "is_global": True,
        },
    )
    test = {"tnc2": "N0CALL-13>APRS:_10090556c220s004g005t077", "tags": ["port:rf"]}
    r = (await api.post("/api/policies/test", json=test)).json()
    assert r["verdict"] == "drop"
    assert r["trace"] == ["tag wx", "no wx"]
    r = (await api.post("/api/policies/test", json=test | {"tags": []})).json()
    assert r["verdict"] == "send" and "kind:wx" in r["tags"]


async def test_deleting_a_user_deletes_their_stations(api):
    bob = await as_user(api, "bob")
    await api.post("/api/stations", headers=bob, json=STATION)
    await api.post("/api/ports", headers=bob, json=PORT)
    users = (await api.get("/api/users")).json()
    bob_id = next(u["id"] for u in users if u["username"] == "bob")
    assert (await api.delete(f"/api/users/{bob_id}")).status_code == 204
    assert (await api.get("/api/stations?all=true")).json() == []
    assert (await api.get("/api/ports")).json() == []


async def test_manual_send_needs_a_running_station(api):
    sid = (await api.post("/api/stations", json=STATION)).json()["id"]
    r = await api.post(f"/api/stations/{sid}/send", json={"kind": "status", "text": "hi"})
    assert r.status_code == 409
    assert (await api.get(f"/api/stations/{sid}")).json()["status"]["state"] == "off"


async def test_templates_reference_matches_the_readme(api):
    fields = (await api.get("/api/templates")).json()
    names = {f["name"] for f in fields}
    assert {"call", "from", "port", "pos_lat", "<group>"} <= names
    readme = (Path(__file__).parent.parent / "README.md").read_text()
    for name in names:
        assert f"`{{{name}}}`" in readme, f"README's template reference lacks {{{name}}}"
