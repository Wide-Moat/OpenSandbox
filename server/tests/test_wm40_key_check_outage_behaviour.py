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

"""WM-40: under ``[tenants] enforce_ownership`` the proxy tells a key check that cannot be
made from a key that was refused, and does not ask again for every call.

The whole path is real -- the auth middleware, the proxy routes, the HTTP tenant provider and
the Kubernetes service's ownership check. Only the edges are not: the identity endpoint and
the sandbox behind an httpx transport, the backend WebSocket, and the workloads. The provider's
clock is moved by hand, so an identity's age is exact.

The test_wm40_* tests use nothing upstream lacks (an unknown configuration key is ignored
there). Upstream has no owners and never asks again, so they fail there on what is answered.
"""

import asyncio
import threading
import time
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import pytest
from fastapi import FastAPI
from fastapi.exceptions import HTTPException
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect
from websockets.exceptions import ConnectionClosedError

import opensandbox_server.api.proxy as proxy_api
import opensandbox_server.main as main
from opensandbox_server.api import lifecycle, network_policy
from opensandbox_server.api.schema import Endpoint
from opensandbox_server.config import AppConfig
from opensandbox_server.middleware.auth import SANDBOX_API_KEY_HEADER, AuthMiddleware

NAMESPACE = "sandboxes"
ALICE = {SANDBOX_API_KEY_HEADER: "synthetic-key-alice"}
BOB = {SANDBOX_API_KEY_HEADER: "synthetic-key-bob"}
CALL = "/v1/sandboxes/sbx-alice/proxy/44772/files"
TERMINAL = "/v1/sandboxes/sbx-alice/proxy/44772/pty"


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class _Identity:
    """The identity endpoint: who a key belongs to, unless it is down."""

    def __init__(self) -> None:
        self.subjects = {
            ALICE[SANDBOX_API_KEY_HEADER]: "alice",
            BOB[SANDBOX_API_KEY_HEADER]: "bob",
        }
        self.failure = None
        self.asked = 0

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.asked += 1
        if self.failure is not None:
            return self.failure(request)
        subject = self.subjects.get(request.headers[SANDBOX_API_KEY_HEADER])
        if subject is None:
            return httpx.Response(401, json={"code": "UNAUTHORIZED"})
        return httpx.Response(200, json={"namespace": NAMESPACE, "subject": subject, "ttl": 60})

    def go_down(self, status_code: int = 503) -> None:
        self.failure = lambda request: httpx.Response(status_code)


class _Workloads:
    """Alice's sandbox and Bob's, in one namespace, as the BatchSandbox provider gives them."""

    def get_workload(self, sandbox_id: str, namespace: str):
        owner = {"sbx-alice": "alice", "sbx-bob": "bob"}.get(sandbox_id)
        if owner is None or namespace != NAMESPACE:
            return None
        return {
            "metadata": {
                "name": sandbox_id,
                "namespace": NAMESPACE,
                "labels": {"opensandbox.io/id": sandbox_id},
                "annotations": {"opensandbox.io/owner-subject": owner},
            }
        }

    def get_internal_endpoint(self, workload, port, sandbox_id):
        return Endpoint(endpoint=f"backend.invalid:{port}", headers={})


class _Terminal:
    """A backend WebSocket that greets, then echoes, and hangs up after 30 s of silence.

    The hang-up reaches the client as 1011, so a proxy that never closes a stream it should
    have closed fails a test here instead of blocking it.
    """

    subprotocol = None

    def __init__(self) -> None:
        self.messages: asyncio.Queue = asyncio.Queue()
        self.messages.put_nowait("terminal-ready")

    async def send(self, payload) -> None:
        await self.messages.put(payload)

    async def recv(self):
        try:
            return await asyncio.wait_for(self.messages.get(), timeout=30)
        except asyncio.TimeoutError:
            raise ConnectionClosedError(None, None) from None

    async def close(self, code: int = 1000, reason: str = "") -> None:
        return None


class _Connect:
    def __init__(self) -> None:
        self.count = 0

    def __call__(self, uri, **kwargs):
        self.count += 1
        return self

    async def __aenter__(self):
        return _Terminal()

    async def __aexit__(self, *exc) -> bool:
        return False


@pytest.fixture
def server(monkeypatch):
    """``server(**tenants)`` is the running server with those [tenants] settings added."""

    def start(**tenants):
        config = AppConfig.model_validate(
            {
                "runtime": {"type": "kubernetes", "execd_image": "execd:test"},
                "kubernetes": {
                    "namespace": NAMESPACE,
                    "workload_provider": "batchsandbox",
                },
                "tenants": {
                    "provider": "http",
                    "endpoint": "http://identity.invalid/tenant",
                    "max_stale_seconds": 0,
                    "enforce_ownership": True,
                    **tenants,
                },
            }
        )
        identity, clock = _Identity(), _Clock()
        provider = main._build_tenant_provider(config)
        provider._client = httpx.Client(transport=httpx.MockTransport(identity.handler))
        provider._clock = clock

        with patch("opensandbox_server.services.k8s.kubernetes_service.K8sClient"), patch(
            "opensandbox_server.services.k8s.kubernetes_service.create_workload_provider",
            return_value=_Workloads(),
        ):
            from opensandbox_server.services.k8s.kubernetes_service import KubernetesSandboxService

            service = KubernetesSandboxService(config)
        service.set_tenant_provider(provider)
        monkeypatch.setattr(lifecycle, "sandbox_service", service)
        monkeypatch.setattr(proxy_api, "get_config", lambda: config)

        reached: list[str] = []

        def backend(request: httpx.Request) -> httpx.Response:
            reached.append(f"{request.method} {request.url}")

            async def body():
                yield b"from the sandbox"

            return httpx.Response(200, content=body())

        connect = _Connect()
        monkeypatch.setattr(proxy_api.websockets, "connect", connect)

        app = FastAPI()
        app.add_middleware(AuthMiddleware, config=config, tenant_provider=provider)
        app.add_exception_handler(HTTPException, main.sandbox_http_exception_handler)
        for prefix in ("", "/v1"):
            app.include_router(proxy_api.router, prefix=prefix)
            app.include_router(network_policy.router, prefix=prefix)
        app.state.tenant_provider = provider
        app.state.http_client = httpx.AsyncClient(transport=httpx.MockTransport(backend))
        return SimpleNamespace(
            client=TestClient(app),
            identity=identity,
            clock=clock,
            provider=provider,
            reached=reached,
            terminals=connect,
        )

    return start


def _until(condition, what: str) -> None:
    deadline = time.monotonic() + 20
    while not condition():
        assert time.monotonic() < deadline, f"never happened: {what}"
        time.sleep(0.01)


# --- ordinary calls ---------------------------------------------------------------------


def test_wm40_a_burst_of_calls_makes_one_check_and_a_later_call_makes_another(server):
    s = server()
    for _ in range(50):
        assert s.client.get(CALL, headers=ALICE).status_code == 200
    assert s.identity.asked == 1, f"{s.identity.asked} checks for 50 calls in one moment"

    s.clock.now += 4.9
    assert s.client.get(CALL, headers=ALICE).status_code == 200
    assert s.identity.asked == 1
    s.clock.now += 0.2
    assert s.client.get(CALL, headers=ALICE).status_code == 200
    assert s.identity.asked == 2, "an identity older than the limit was accepted unasked"


def test_wm40_a_refused_key_lives_no_longer_than_the_limit_however_busy_it_is(server):
    """The age counts from the check, not from the last call that used it."""
    s = server()
    assert s.client.get(CALL, headers=ALICE).status_code == 200
    s.identity.subjects.clear()
    for _ in range(4):
        s.clock.now += 1.2
        assert s.client.get(CALL, headers=ALICE).status_code == 200
    s.clock.now += 0.3
    answered = len(s.reached)
    refused = s.client.get(CALL, headers=ALICE)
    assert refused.status_code == 401
    assert refused.json()["code"] == "INVALID_API_KEY"
    # And it is gone at once, not for another few seconds from some cache.
    assert s.client.get(CALL, headers=ALICE).status_code == 401
    assert len(s.reached) == answered


def test_wm40_an_unavailable_check_is_a_503_and_not_a_refusal(server):
    s = server()
    assert s.client.get(CALL, headers=ALICE).status_code == 200
    s.identity.go_down()
    s.clock.now += 3
    assert s.client.get(CALL, headers=ALICE).status_code == 200, "checked three seconds ago"
    s.clock.now += 3
    answered = len(s.reached)
    unavailable = s.client.get(CALL, headers=ALICE)
    assert unavailable.status_code == 503
    assert unavailable.json() == {
        "code": "TENANT_PROVIDER_UNAVAILABLE",
        "message": "Tenant authentication service is temporarily unavailable.",
    }
    assert len(s.reached) == answered, "a call with an unchecked key reached the sandbox"
    s.identity.failure = None
    assert s.client.get(CALL, headers=ALICE).status_code == 200


def test_wm40_the_limit_of_a_check_follows_the_tenants_timeout(server):
    """An endpoint that never answers: the check gives up when [tenants] timeout_seconds
    says, not after a fixed ten seconds of its own."""
    s = server(timeout_seconds=0.2)
    assert s.client.get(CALL, headers=ALICE).status_code == 200
    s.clock.now += 6
    release = threading.Event()

    def hang(request):
        release.wait(30)
        return httpx.Response(503)

    s.identity.failure = hang
    began = time.monotonic()
    try:
        answer = s.client.get(CALL, headers=ALICE)
    finally:
        release.set()
    assert answer.status_code == 503
    assert time.monotonic() - began < 8


# --- open streams -----------------------------------------------------------------------


def test_wm40_an_open_terminal_outlives_an_outage_and_not_a_refusal(server, monkeypatch):
    monkeypatch.setattr(proxy_api, "_PROXY_RECHECK_SECONDS", 0.02, raising=False)
    s = server()
    with s.client.websocket_connect(TERMINAL, headers=ALICE) as terminal:
        assert terminal.receive_text() == "terminal-ready"
        for failure in (
            lambda request: httpx.Response(503),
            lambda request: (_ for _ in ()).throw(httpx.ConnectError("refused", request=request)),
            lambda request: (_ for _ in ()).throw(httpx.ReadTimeout("slow", request=request)),
        ):
            s.identity.failure = failure
            asked = s.identity.asked
            _until(lambda: s.identity.asked >= asked + 3, "three failed checks of an open terminal")
            terminal.send_text("still here")
            assert terminal.receive_text() == "still here"
        s.identity.failure = None
        asked = s.identity.asked
        _until(lambda: s.identity.asked >= asked + 2, "a check after the outage")
        terminal.send_text("and after it")
        assert terminal.receive_text() == "and after it"

        s.identity.subjects.clear()
        with pytest.raises(WebSocketDisconnect) as closed:
            terminal.receive_text()
        assert closed.value.code == 1008


def test_wm40_an_outage_past_the_limit_closes_with_try_again_later(server, monkeypatch):
    monkeypatch.setattr(proxy_api, "_PROXY_RECHECK_SECONDS", 0.02, raising=False)
    s = server(proxy_stream_outage_grace_seconds=1.0)
    with s.client.websocket_connect(TERMINAL, headers=ALICE) as terminal:
        assert terminal.receive_text() == "terminal-ready"
        s.identity.go_down()
        asked = s.identity.asked
        _until(lambda: s.identity.asked >= asked + 2, "two failed checks of an open terminal")
        with pytest.raises(WebSocketDisconnect) as closed:
            terminal.receive_text()
        assert closed.value.code == 1013


def test_wm40_a_refusal_ends_the_patience_of_an_outage_at_once(server, monkeypatch):
    """The key is revoked while the check is away: the first answer closes the terminal."""
    monkeypatch.setattr(proxy_api, "_PROXY_RECHECK_SECONDS", 0.02, raising=False)
    s = server(proxy_stream_outage_grace_seconds=3600)
    with s.client.websocket_connect(TERMINAL, headers=ALICE) as terminal:
        assert terminal.receive_text() == "terminal-ready"
        s.identity.go_down()
        asked = s.identity.asked
        _until(lambda: s.identity.asked >= asked + 2, "two failed checks of an open terminal")
        s.identity.subjects[ALICE[SANDBOX_API_KEY_HEADER]] = "bob"
        s.identity.failure = None
        with pytest.raises(WebSocketDisconnect) as closed:
            terminal.receive_text()
        assert closed.value.code == 1008


@pytest.mark.parametrize("answer", ["403", "no subject", "not json"])
def test_an_answer_that_does_not_confirm_the_key_is_no_outage(server, monkeypatch, answer):
    """The endpoint is there and does not say whose the key is. Only silence is waited out."""
    monkeypatch.setattr(proxy_api, "_PROXY_RECHECK_SECONDS", 0.02)
    s = server(proxy_stream_outage_grace_seconds=3600)
    with s.client.websocket_connect(TERMINAL, headers=ALICE) as terminal:
        assert terminal.receive_text() == "terminal-ready"
        s.identity.failure = lambda request: {
            "403": httpx.Response(403),
            "no subject": httpx.Response(200, json={"namespace": NAMESPACE, "ttl": 60}),
            "not json": httpx.Response(200, text="<html>"),
        }[answer]
        with pytest.raises(WebSocketDisconnect) as closed:
            terminal.receive_text()
        assert closed.value.code == 1013


def test_wm40_a_terminal_opened_during_an_outage_is_told_to_try_again(server):
    s = server()
    # Known to the middleware's cache, so it is the proxy's own check that cannot be made.
    assert s.client.get(CALL, headers=ALICE).status_code == 200
    s.identity.go_down()
    for known in (True, False):
        with s.client.websocket_connect(TERMINAL, headers=ALICE) as terminal:
            with pytest.raises(WebSocketDisconnect) as closed:
                terminal.receive_text()
        assert closed.value.code == 1013, f"identity known before the outage: {known}"
    assert s.terminals.count == 0


# --- another person's key ---------------------------------------------------------------

_HTTP_ROUTES = [
    (method, f"{prefix}/sandboxes/sbx-alice/proxy/{port}{path}", None)
    for prefix in ("", "/v1")
    for port in (44772, 8080)
    for path in ("", "/files/upload")
    for method in ("GET", "POST", "PUT", "PATCH", "DELETE")
] + [
    (method, f"{prefix}/sandboxes/sbx-alice/networkpolicy", body)
    for prefix in ("", "/v1")
    for method, body in (
        ("GET", None),
        ("PUT", {"defaultAction": "allow", "egress": []}),
        ("PATCH", [{"action": "allow", "target": "example.com"}]),
        ("DELETE", ["example.com"]),
    )
]
_WS_ROUTES = [
    f"{prefix}/sandboxes/sbx-alice/proxy/44772{path}" for prefix in ("", "/v1") for path in ("", "/pty")
]


def _states(s):
    """Each state of the check in which Bob's key is tried, set up and named."""
    yield "answering, asked now"
    # Bob's identity was confirmed a moment ago, on his own sandbox; so was Alice's on hers.
    assert s.client.get("/v1/sandboxes/sbx-bob/proxy/44772/files", headers=BOB).status_code == 200
    assert s.client.get(CALL, headers=ALICE).status_code == 200
    yield "answered a moment ago, from the cache"
    s.identity.go_down()
    yield "unavailable, both identities in the cache"
    s.clock.now += 6
    yield "unavailable, both identities too old"
    s.clock.now += 3600
    yield "unavailable, nothing in the cache"


def test_wm40_another_persons_key_is_refused_on_every_http_route(server):
    s = server()
    for state in _states(s):
        s.reached.clear()
        # A burst from Alice beside Bob's calls, where hers can still be answered.
        s.client.get(CALL, headers=ALICE)
        hers = len(s.reached)
        for method, path, body in _HTTP_ROUTES:
            answer = s.client.request(method, path, headers=BOB, json=body)
            assert answer.status_code in (404, 503), f"{state}: {method} {path} -> {answer.status_code}"
            if "unavailable" not in state:
                assert answer.status_code == 404, f"{state}: {method} {path}"
        assert len(s.reached) == hers, f"{state}: Bob's call reached Alice's sandbox"


def test_wm40_another_persons_key_opens_no_terminal(server):
    s = server()
    for state in _states(s):
        for path in _WS_ROUTES:
            with s.client.websocket_connect(path, headers=BOB) as terminal:
                with pytest.raises(WebSocketDisconnect) as closed:
                    terminal.receive_text()
            assert closed.value.code in (1011, 1013), f"{state}: {path}"
    assert s.terminals.count == 0


def test_a_key_that_now_names_someone_else_is_refused(server):
    s = server()
    assert s.client.get(CALL, headers=ALICE).status_code == 200
    s.identity.subjects[ALICE[SANDBOX_API_KEY_HEADER]] = "bob"
    s.clock.now += 6
    assert s.client.get(CALL, headers=ALICE).status_code == 401


# --- the settings -----------------------------------------------------------------------


def test_zero_seconds_restores_a_check_for_every_call(server):
    s = server(proxy_identity_max_age_seconds=0)
    for _ in range(3):
        assert s.client.get(CALL, headers=ALICE).status_code == 200
    # The middleware's first lookup, then the proxy's own for each call.
    assert s.identity.asked == 4


def test_an_endpoint_that_allows_no_reuse_is_asked_for_every_call(server):
    s = server()
    s.identity.failure = lambda request: httpx.Response(
        200, json={"namespace": NAMESPACE, "subject": "alice", "ttl": 0}
    )
    for _ in range(3):
        assert s.client.get(CALL, headers=ALICE).status_code == 200
    assert s.identity.asked == 6


def test_the_age_of_an_identity_counts_from_the_question_not_the_answer(server):
    s = server()
    answer = s.identity.handler

    def slow(request):
        s.clock.now += 3
        return answer(request)

    s.provider._client = httpx.Client(transport=httpx.MockTransport(slow))
    assert s.client.get(CALL, headers=ALICE).status_code == 200
    s.clock.now += 2.5
    assert s.client.get(CALL, headers=ALICE).status_code == 200
    assert s.identity.asked == 2


@pytest.mark.parametrize(
    "setting, value",
    [
        ("proxy_identity_max_age_seconds", -1),
        ("proxy_identity_max_age_seconds", 31),
        ("proxy_identity_max_age_seconds", float("inf")),
        ("proxy_stream_outage_grace_seconds", -1),
        ("proxy_stream_outage_grace_seconds", float("inf")),
    ],
)
def test_the_settings_are_bounded(server, setting, value):
    with pytest.raises(ValueError, match=setting):
        server(**{setting: value})
