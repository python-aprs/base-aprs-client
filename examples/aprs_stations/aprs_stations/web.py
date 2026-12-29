"""
How the web UI reaches the API.

By default the Reflex backend mounts the API (``API``) and the UI calls it
in-process, through the same routes, auth and validation as any other
client. Set ``APRS_STATIONS_API_URL`` (such as ``http://controller:8000``)
to point the UI at an API served elsewhere by ``python -m aprs_stations
serve``; the Reflex backend then runs no stations itself.
"""

import os

import httpx

from .api import create_app

API_URL = os.environ.get("APRS_STATIONS_API_URL", "").rstrip("/")
API = None if API_URL else create_app()


class ApiError(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


def api_client(token: str = "") -> httpx.AsyncClient:
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    if API is None:
        return httpx.AsyncClient(base_url=API_URL, headers=headers, timeout=60.0)
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=API),
        base_url="http://api",
        headers=headers,
        timeout=60.0,
    )


async def request(token: str, method: str, path: str, **kwargs) -> object:
    """Call the API; returns the decoded JSON, or raises ``ApiError``."""
    try:
        async with api_client(token) as client:
            response = await client.request(method, path, **kwargs)
    except httpx.HTTPError as exc:
        raise ApiError(0, f"API unreachable: {exc}") from exc
    if response.status_code >= 400:
        try:
            detail = response.json().get("detail", response.text)
        except ValueError:
            detail = response.text
        if isinstance(detail, list):  # validation errors
            detail = "; ".join(
                f"{'.'.join(str(p) for p in d.get('loc', [])[1:])}: {d.get('msg')}"
                for d in detail
            )
        raise ApiError(response.status_code, str(detail))
    if response.status_code == 204 or not response.content:
        return None
    return response.json()
