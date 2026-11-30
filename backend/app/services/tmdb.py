import asyncio
import weakref

import httpx
from fastapi import HTTPException

from ..config import settings
from .cache import cache

BASE_URL = "https://api.themoviedb.org/3"

# One client per event loop, reused for every TMDb call. Opening a new client per request means
# a new TLS context and handshake each time, which is slow on small hosted CPUs.
_clients: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, httpx.AsyncClient]" = weakref.WeakKeyDictionary()


def _client() -> httpx.AsyncClient:
    loop = asyncio.get_running_loop()
    client = _clients.get(loop)
    if client is None or client.is_closed:
        client = httpx.AsyncClient(
            base_url=BASE_URL,
            timeout=10,
            limits=httpx.Limits(max_connections=20, max_keepalive_connections=20),
        )
        _clients[loop] = client
    return client


async def close_client() -> None:
    try:
        client = _clients.pop(asyncio.get_running_loop(), None)
    except RuntimeError:
        return
    if client is not None:
        await client.aclose()


async def tmdb_get(path: str, params: dict | None = None) -> dict:
    """GET a TMDb v3 endpoint with caching. Accepts either a v3 API key or a v4 read access token."""
    clean = {k: v for k, v in (params or {}).items() if v is not None}
    key = (path, tuple(sorted(clean.items())))
    if key in cache:
        return cache[key]

    headers = {}
    token = settings.tmdb_api_key
    if len(token) > 40:  # v4 read access token (JWT)
        headers["Authorization"] = f"Bearer {token}"
    else:
        clean["api_key"] = token

    try:
        resp = await _client().get(path, params=clean, headers=headers)
    except httpx.HTTPError as exc:
        raise HTTPException(status_code=502, detail="TMDb unreachable") from exc

    if resp.status_code == 404:
        raise HTTPException(status_code=404, detail="Not found on TMDb")
    if resp.status_code != 200:
        raise HTTPException(status_code=502, detail=f"TMDb error {resp.status_code}")

    data = resp.json()
    cache[key] = data
    return data
