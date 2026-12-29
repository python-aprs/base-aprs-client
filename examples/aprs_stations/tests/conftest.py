import asyncio
import time

import httpx
import pytest
from aprs_stations.api import create_app

from base_aprs_client import APRSISSimulator


async def eventually(predicate, timeout=10.0):
    deadline = time.monotonic() + timeout
    while True:
        result = predicate()
        if asyncio.iscoroutine(result):
            result = await result
        if result:
            return result
        if time.monotonic() > deadline:
            raise TimeoutError("condition not met")
        await asyncio.sleep(0.05)


@pytest.fixture
def sim():
    with APRSISSimulator() as s:
        yield s


@pytest.fixture
async def app(tmp_path):
    app = create_app(f"sqlite+aiosqlite:///{tmp_path / 'test.db'}")
    async with app.router.lifespan_context(app):
        yield app


@pytest.fixture
async def anon(app):
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        yield client


@pytest.fixture
async def api(anon):
    """Logged in as the first user, an admin."""
    r = await anon.post("/api/setup", json={"username": "admin", "password": "pw"})
    assert r.status_code == 201, r.text
    anon.headers["Authorization"] = f"Bearer {r.json()['token']}"
    return anon
