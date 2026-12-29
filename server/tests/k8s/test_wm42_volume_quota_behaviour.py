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

"""WM-42 behaviour, written with nothing upstream lacks, so it FAILS there rather than not building.

A create whose volume the API server refuses for ResourceQuota is answered as any other quota
refusal, ``403 KUBERNETES::QUOTA_EXCEEDED`` with the API server's words. Upstream takes every 403
for a missing permission and goes on without the volume; under WM-18's strict profile it was a
bare 503 with no code, which a caller could only read as an outage. Seen 2026-12-29 on a live
installation with 200 of 200 homes: every new chat was told the service was unavailable. The owned
volume and the missing permission are tested in test_kubernetes_service.py.
"""

import json
from unittest.mock import patch

import pytest
from fastapi import HTTPException
from kubernetes.client import ApiException

from opensandbox_server.api.schema import PVC, CreateSandboxRequest, ImageSpec, ResourceLimits, Volume

HOME = "osb-home-0123456789abcdef"
FULL = (
    f'persistentvolumeclaims "{HOME}" is forbidden: exceeded quota: sandbox-ceiling, '
    "requested: persistentvolumeclaims=1, used: persistentvolumeclaims=200, "
    "limited: persistentvolumeclaims=200"
)


def _request() -> CreateSandboxRequest:
    return CreateSandboxRequest(
        image=ImageSpec(uri="python:3.11"),
        entrypoint=["/bin/bash", "-c", "sleep 3600"],
        timeout=3600,
        resourceLimits=ResourceLimits(root={"cpu": "1", "memory": "1Gi"}),
        volumes=[
            Volume(
                name="home",
                mountPath="/home/user",
                pvc=PVC(claimName=HOME, createIfNotExists=True, deleteOnSandboxTermination=False),
            )
        ],
    )


async def _never_ready(*_args, **_kwargs):
    raise HTTPException(
        status_code=504,
        detail={"code": "KUBERNETES::POD_READY_TIMEOUT", "message": "pod never ready"},
    )


@pytest.mark.asyncio
async def test_wm42_a_volume_over_quota_is_a_quota_refusal(k8s_service):
    refused = ApiException(status=403, reason="Forbidden")
    refused.body = json.dumps({"kind": "Status", "code": 403, "message": FULL})
    k8s_service.k8s_client.get_pvc.return_value = None
    k8s_service.k8s_client.create_pvc.side_effect = refused
    k8s_service.workload_provider.create_workload.return_value = {"name": "sbx", "uid": "cr-uid"}

    # Upstream goes on to a pod that waits for a volume nobody made.
    with patch.object(k8s_service, "_wait_for_sandbox_ready", side_effect=_never_ready):
        with pytest.raises(HTTPException) as raised:
            await k8s_service.create_sandbox(_request())

    assert raised.value.status_code == 403
    assert raised.value.detail["code"] == "KUBERNETES::QUOTA_EXCEEDED"
    assert "limited: persistentvolumeclaims=200" in raised.value.detail["message"]
    k8s_service.workload_provider.create_workload.assert_not_called()
