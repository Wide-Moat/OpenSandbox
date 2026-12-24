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

"""WM-39: the readiness probe of WM-30 shares one HTTP client and slows down.

Building an httpx client loads a TLS trust store, about 16 ms of CPU on the event loop, and
the probe built one every 50 ms for each starting sandbox. Time is virtual here: a sleep
advances the clock, so the pauses are read exactly and the machine's load does not matter.

The test_wm39_* tests use nothing upstream lacks. Upstream never asks execd, so there the
create answers without a probe and they fail on what was asked.
"""

import asyncio
from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

import httpx
import pytest
from fastapi import HTTPException

import opensandbox_server.services.k8s.kubernetes_service as k8s_service
from opensandbox_server.config import AppConfig

_ORIGINAL_CLIENT = httpx.AsyncClient
POD_IP = "10.42.1.7"


class _VirtualTime:
    """Stands in for the service module's ``time`` and ``asyncio``: sleeping moves the clock."""

    def __init__(self) -> None:
        self.now = 1000.0

    def monotonic(self) -> float:
        return self.now

    async def sleep(self, delay: float) -> None:
        self.now += delay
        await asyncio.sleep(0)

    def __getattr__(self, name):
        return getattr(asyncio, name)


class _Execd:
    """Pods that refuse connections until told to answer, and a count of the clients built."""

    def __init__(self, clock: _VirtualTime, refusals: float) -> None:
        self.clock = clock
        self.refusals = refusals
        self.asked_at: list[float] = []
        self.clients: list[httpx.AsyncClient] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.asked_at.append(self.clock.now)
        if len(self.asked_at) <= self.refusals:
            raise httpx.ConnectError("connection refused", request=request)
        return httpx.Response(200, text="pong")

    def client(self, *args, **kwargs) -> httpx.AsyncClient:
        kwargs["transport"] = httpx.MockTransport(self.handler)
        built = _ORIGINAL_CLIENT(*args, **kwargs)
        self.clients.append(built)
        return built


def _service():
    config = AppConfig.model_validate(
        {
            "server": {"host": "0.0.0.0", "port": 8080, "api_key": "test-api-key"},
            "runtime": {"type": "kubernetes", "execd_image": "ghcr.io/opensandbox/execd:test"},
            "kubernetes": {
                "kubeconfig_path": "/tmp/test-kubeconfig",
                "namespace": "ns",
                "workload_provider": "batchsandbox",
                "wait_for_execd": True,
            },
        }
    )
    provider = MagicMock()
    with patch.object(k8s_service, "K8sClient"), patch.object(
        k8s_service, "create_workload_provider", return_value=provider
    ):
        service = k8s_service.KubernetesSandboxService(config)
    provider.subscribe_workload.side_effect = Exception("no informer in this test")
    provider.get_workload.return_value = {"metadata": {"name": "sbx", "uid": "u", "annotations": {}}}
    provider._parse_pod_ip.return_value = POD_IP
    provider.get_status.return_value = {
        "state": "Allocated",
        "reason": "IP_ASSIGNED",
        "message": "Pod has IP assigned but not ready",
        "last_transition_at": datetime.now(timezone.utc),
    }
    service._resolve_namespace = lambda: "ns"
    return service


@pytest.fixture
def clock(monkeypatch):
    virtual = _VirtualTime()
    monkeypatch.setattr(k8s_service, "time", virtual)
    monkeypatch.setattr(k8s_service, "asyncio", virtual)
    return virtual


@pytest.mark.asyncio
async def test_wm39_one_client_serves_every_probe_of_every_sandbox(clock):
    execd = _Execd(clock, refusals=25)
    service = _service()
    with patch("httpx.AsyncClient", side_effect=execd.client):
        await service._wait_for_sandbox_ready("one", timeout_seconds=60, poll_interval_seconds=1.0)
        asked_for_one = len(execd.asked_at)
        await service._wait_for_sandbox_ready("two", timeout_seconds=60, poll_interval_seconds=1.0)

    assert asked_for_one == 26, "the create did not wait for execd's first answer"
    assert len(execd.asked_at) == 27
    assert len(execd.clients) == 1, f"{len(execd.clients)} clients built for 27 probes"


@pytest.mark.asyncio
async def test_wm39_probes_are_50ms_apart_for_a_second_then_slow_down_to_one_a_second(clock):
    execd = _Execd(clock, refusals=float("inf"))
    service = _service()
    with patch("httpx.AsyncClient", side_effect=execd.client):
        with pytest.raises(HTTPException) as refused:
            await service._wait_for_sandbox_ready("sbx", timeout_seconds=60, poll_interval_seconds=1.0)

    assert refused.value.status_code == 504
    began = execd.asked_at[0]
    # Every pause, the ones across a re-read of the workload included.
    pauses = [
        (before - began, after - before)
        for before, after in zip(execd.asked_at, execd.asked_at[1:])
    ]
    first_second = [pause for at, pause in pauses if at < 0.99]
    later = [pause for at, pause in pauses if at >= 1.0]
    assert first_second == pytest.approx([0.05] * 20), first_second
    # The last pause is cut to what is left of the budget.
    growing = later[:-1]
    assert all(after >= before - 1e-9 for before, after in zip(growing, growing[1:])), growing
    assert max(growing) == pytest.approx(1.0)
    assert growing[-1] == pytest.approx(1.0)
    # An execd that comes up late is still found soon: the pause is never more than a
    # tenth of the time already waited.
    assert all(pause <= 0.1 * at + 1e-6 for at, pause in pauses if at >= 1.0), pauses


@pytest.mark.asyncio
async def test_the_shared_client_carries_no_cookie_from_one_sandbox_to_another(clock):
    """A pod address is reused, and the sandbox writes the answer: a client kept between
    probes must not keep what one of them set."""
    seen: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers.get("cookie"))
        return httpx.Response(200, headers={"set-cookie": "mark=one; Path=/"})

    def client(*args, **kwargs):
        return _ORIGINAL_CLIENT(*args, **{**kwargs, "transport": httpx.MockTransport(handler)})

    service = _service()
    with patch("httpx.AsyncClient", side_effect=client):
        await service._wait_for_sandbox_ready("one", timeout_seconds=5, poll_interval_seconds=1.0)
        await service._wait_for_sandbox_ready("two", timeout_seconds=5, poll_interval_seconds=1.0)
    assert seen == [None, None]


@pytest.mark.asyncio
async def test_the_probe_client_is_closed_and_a_service_that_never_probed_closes_too(clock):
    from opensandbox_server.services.composite_service import CompositeSandboxService

    execd = _Execd(clock, refusals=0)
    service = _service()
    composite = CompositeSandboxService(service, MagicMock())
    await composite.aclose()

    with patch("httpx.AsyncClient", side_effect=execd.client):
        await service._wait_for_sandbox_ready("sbx", timeout_seconds=5, poll_interval_seconds=1.0)
    assert not execd.clients[0].is_closed
    await composite.aclose()
    assert execd.clients[0].is_closed
    await composite.aclose()


@pytest.mark.asyncio
async def test_the_server_closes_the_probe_client_on_shutdown(monkeypatch):
    import opensandbox_server.main as main

    closed: list[str] = []

    class _Service:
        def close(self) -> None:
            closed.append("close")

        async def aclose(self) -> None:
            closed.append("aclose")

    async def nothing(*args, **kwargs):
        return None

    monkeypatch.setattr(main, "sandbox_service", _Service())
    monkeypatch.setattr(main, "snapshot_service", MagicMock())
    monkeypatch.setattr(main, "tenant_provider", None)
    monkeypatch.setattr(main, "api_key_confirm", lambda **kwargs: None)
    monkeypatch.setattr(main, "validate_secure_runtime_on_startup", nothing)
    monkeypatch.setattr(main, "require_extension_service", lambda service: service)
    monkeypatch.setattr(main, "start_renew_intent_consumer", nothing)
    monkeypatch.setattr(main, "close_snapshot_repository", lambda: None)
    app = MagicMock()
    async with main.lifespan(app):
        assert closed == []
    assert sorted(closed) == ["aclose", "close"]
