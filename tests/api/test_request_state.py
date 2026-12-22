"""Tests for the per-request state set by ``RequestIdMiddleware``."""

import asyncio

import httpx
import pytest
from fastapi import FastAPI, Request
from starlette.types import ASGIApp, Receive, Scope, Send

from qfa.api.app import RequestIdMiddleware


def _share_state(app: ASGIApp, state: dict[str, object]) -> ASGIApp:
    """Hand every request the same state dict, as gunicorn's ASGI worker does."""

    async def wrapper(scope: Scope, receive: Receive, send: Send) -> None:
        scope["state"] = state
        await app(scope, receive, send)

    return wrapper


@pytest.mark.asyncio
async def test_overlapping_requests_keep_their_own_request_id():
    both_in_flight = asyncio.Barrier(2)
    app = FastAPI()

    @app.get("/")
    async def endpoint(request: Request) -> dict[str, str]:
        await both_in_flight.wait()
        return {
            "request_id": request.state.request_id,
            "lifespan_value": request.state.lifespan_value,
        }

    app.add_middleware(RequestIdMiddleware)
    shared_state: dict[str, object] = {"lifespan_value": "kept"}
    transport = httpx.ASGITransport(app=_share_state(app, shared_state))

    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        responses = await asyncio.wait_for(
            asyncio.gather(client.get("/"), client.get("/")), timeout=10
        )

    for response in responses:
        assert response.json()["request_id"] == response.headers["X-Request-ID"]
        assert response.json()["lifespan_value"] == "kept"
    assert shared_state == {"lifespan_value": "kept"}
