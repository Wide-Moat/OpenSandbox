# Copyright 2026 The OpenSandbox Authors
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""WM-41: the server's shared HTTP clients keep no cookies between requests.

The clients under test are the ones the server builds for itself -- the proxy's in the
application's lifespan, the identity one in the tenant provider's start() -- with only their
transport replaced. Nothing here is a symbol upstream lacks; upstream keeps the cookies.
"""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import httpx
import pytest
from fastapi.testclient import TestClient

import opensandbox_server.main as main
from opensandbox_server.api import lifecycle
from opensandbox_server.api.schema import Endpoint
from opensandbox_server.config import TenantsConfig

_ASYNC_CLIENT = httpx.AsyncClient
_CLIENT = httpx.Client
SET_COOKIES = ["session=first; Path=/; HttpOnly", "theme=dark; Path=/; Max-Age=3600"]


@pytest.fixture
def proxy(monkeypatch):
    """The running application, every sandbox at one address, and the requests it got there."""
    requests: list[httpx.Request] = []

    def backend(request: httpx.Request) -> httpx.Response:
        requests.append(request)

        async def body():
            yield b"ok"

        return httpx.Response(200, headers=[("set-cookie", c) for c in SET_COOKIES], content=body())

    def client(*args, **kwargs):
        return _ASYNC_CLIENT(*args, **{**kwargs, "transport": httpx.MockTransport(backend)})

    async def nothing(*args, **kwargs):
        return None

    service = SimpleNamespace(
        get_endpoint=lambda *a, **k: Endpoint(endpoint="10.0.0.5:8080", headers={}),
        close=lambda: None,
        aclose=nothing,
    )
    monkeypatch.setattr(lifecycle, "sandbox_service", service)
    monkeypatch.setattr(main, "sandbox_service", service)
    monkeypatch.setattr(main, "snapshot_service", MagicMock())
    monkeypatch.setattr(main, "tenant_provider", None)
    monkeypatch.setattr(main, "api_key_confirm", lambda **kwargs: None)
    monkeypatch.setattr(main, "validate_secure_runtime_on_startup", nothing)
    monkeypatch.setattr(main, "require_extension_service", lambda service: service)
    monkeypatch.setattr(main, "start_renew_intent_consumer", nothing)
    monkeypatch.setattr(main, "close_snapshot_repository", lambda: None)
    state = dict(main.app.state._state)
    try:
        with patch("httpx.AsyncClient", side_effect=client), TestClient(main.app) as running:
            yield SimpleNamespace(client=running, requests=requests)
    finally:
        main.app.state._state.clear()
        main.app.state._state.update(state)


def test_wm41_the_proxy_client_keeps_no_cookies(proxy):
    for path in (
        "/sandboxes/one/proxy/8080/login",
        "/sandboxes/one/proxy/8080/app",
        "/v1/sandboxes/two/proxy/8080/app",
    ):
        # Each request is another caller's: the test client's own cookies go too.
        proxy.client.cookies.clear()
        answer = proxy.client.get(path)
        assert answer.status_code == 200
        assert answer.headers.get_list("set-cookie") == SET_COOKIES, "the caller gets every cookie as set"
    assert len(proxy.requests) == 3
    assert [request.headers.get("cookie") for request in proxy.requests] == [None, None, None]


def test_wm41_the_identity_client_keeps_no_cookies():
    asked: list[tuple[str, str | None]] = []

    def identity(request: httpx.Request) -> httpx.Response:
        key = request.headers["OPEN-SANDBOX-API-KEY"]
        asked.append((key, request.headers.get("cookie")))
        return httpx.Response(
            200,
            headers={"set-cookie": f"session={key}; Path=/"},
            json={"namespace": "sandboxes", "subject": key, "ttl": 60},
        )

    def client(*args, **kwargs):
        return _CLIENT(*args, **{**kwargs, "transport": httpx.MockTransport(identity)})

    tenants = TenantsConfig(provider="http", endpoint="http://identity.invalid/tenant")
    provider = main._build_tenant_provider(SimpleNamespace(tenants=tenants))
    with patch("httpx.Client", side_effect=client):
        provider.start()
    try:
        provider.lookup("key-one")
        provider.lookup("key-two")
    finally:
        provider.close()
    assert asked == [("key-one", None), ("key-two", None)]
