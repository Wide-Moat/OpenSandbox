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

"""WM-38: a warm pool switched off is drained and removed by a server told to retire it.

The Pool is the server's to write (WM-29): nothing else -- no chart, no GitOps tool --
owns it, so nothing else removes it either. Before WM-38 a server with `[warm_pool]
enabled = false` simply never looked at it, and a Pool written while the pool was on kept
its warm pods and their homes for ever (measured 2026-12-21: three warm pods and three
10Gi homes in each of two namespaces, five days after the pool was switched off in git).

Written with nothing upstream lacks: the server is reached through its constructor and
`start_warm_pool`, the cluster is a dict behind the custom-objects API. Upstream keeps no
warm pool, so the switched-off server leaves the Pool in place and the assertions fail on
behaviour.

The fake cluster keeps the controller's order, which the removal depends on: a claim is
written on the BatchSandbox first and into the Pool's status only afterwards, or not at all
when the pass fails (pool_controller.go: doAllocate, then scalePool, then updatePoolStatus).
"""

import base64
import copy
import logging
import threading
from unittest.mock import MagicMock, patch

import pytest

from opensandbox_server.config import AppConfig
from opensandbox_server.services.k8s.batchsandbox_provider import BatchSandboxProvider

POOL = "osb-warm"
NS = "sandbox-ns"
# The chart's fallback namespace for a create with no tenant: it must not exist, so a Pool
# looked for there is never found.
FALLBACK_NS = "sandbox-fallback-does-not-exist"
IMAGE = "registry.example/sandbox@sha256:" + "a" * 64
KEY = "pool-egress-key-0123456789"
# Reads after which a server that was going to act has acted: far past the three intervals a
# Pool is watched for.
SETTLED = 40
HASH_ANNOTATION = "opensandbox.io/warm-pool-template-sha256"
KEPT_ANNOTATION = "opensandbox.io/warm-pool-kept"
GROUP, VERSION, PLURAL = "sandbox.opensandbox.io", "v1alpha1", "pools"


@pytest.fixture(autouse=True)
def namespace_file(monkeypatch, tmp_path):
    """Where a pod finds the namespace it runs in; absent, as outside a cluster, unless a test
    writes it. Not the machine's own, which would name the installation behind a test's back."""
    path = tmp_path / "namespace"
    monkeypatch.setattr("opensandbox_server.config.SERVICE_ACCOUNT_NAMESPACE_FILE", str(path), raising=False)
    return path


def _config(enabled, *, retire=None, interval=0.02, installation="opensandbox-here", **warm):
    pool = {"enabled": enabled, "name": POOL, "namespace": NS}
    if installation is not None:
        pool["installation"] = installation
    if retire if retire is not None else not enabled:
        pool["retire"] = True
    if enabled:
        pool.update(
            {
                "size": 3,
                "pool_max": 24,
                "image": IMAGE,
                "entrypoint": ["tail", "-f", "/dev/null"],
                "home_storage_class": "sandbox-thin",
            }
        )
    pool.update(warm)
    config = AppConfig.model_validate(
        {
            "server": {"host": "0.0.0.0", "port": 8080, "api_key": "test-api-key"},
            "runtime": {"type": "kubernetes", "execd_image": "ghcr.io/opensandbox/execd:test"},
            "kubernetes": {
                "kubeconfig_path": "/tmp/test-kubeconfig",
                "namespace": FALLBACK_NS,
                "workload_provider": "batchsandbox",
            },
            "egress": {"image": "opensandbox/egress:test", "mode": "dns", "enforcement": "external", "disable_ipv6": False},
            "warm_pool": pool,
        }
    )
    # Below what the configuration accepts, so that many intervals fit in a test. Upstream has
    # no such section.
    if hasattr(config, "warm_pool"):
        config.warm_pool.reconcile_interval_seconds = interval
    return config


def _status(code):
    error = Exception(f"status {code}")
    error.status = code
    return error


class _Cluster:
    """Pools and BatchSandboxes in dicts, behind the custom-object calls the server makes, and
    the pool controller's reaction to a write."""

    def __init__(self):
        self.lock = threading.RLock()
        self.pools = {}
        self.sandboxes = {}
        self.reads = []
        self.patches = []
        self.deletes = []
        self.renewed = []
        self.written = threading.Event()
        self.drained = threading.Event()
        self.refused = threading.Event()
        self.deleted = threading.Event()
        self.settled = threading.Event()
        # False: the controller is down or its passes fail, so status stays as it was.
        self.controller = True
        self.before_delete = None
        # The Role of a server that only keeps the pool: get, create, update.
        self.keeper_may_patch = True
        self._rv = 0
        self.client = MagicMock()
        self.custom = MagicMock()
        self.core = MagicMock()
        self.client.get_custom_objects_api.return_value = self.custom
        self.client.get_core_v1_api.return_value = self.core
        self.core.read_namespaced_secret.return_value = MagicMock(data={"key": base64.b64encode(KEY.encode()).decode()})
        self.custom.get_namespaced_custom_object.side_effect = self._get
        self.custom.list_namespaced_custom_object.side_effect = self._list
        self.custom.create_namespaced_custom_object.side_effect = self._create
        self.custom.replace_namespaced_custom_object.side_effect = self._replace
        self.custom.patch_namespaced_custom_object.side_effect = self._patch
        self.custom.delete_namespaced_custom_object.side_effect = self._delete

    def _next_rv(self):
        self._rv += 1
        return str(self._rv)

    def put(self, namespace, body, *, allocated=0, total=3):
        """A Pool as the controller reports it."""
        body = copy.deepcopy(body)
        body.setdefault("metadata", {})
        body["metadata"].update({"resourceVersion": self._next_rv(), "uid": "pool-uid", "generation": 1})
        body["status"] = {
            "observedGeneration": 1, "allocated": allocated, "total": total, "available": total - allocated,
        }
        self.pools[(namespace, body["metadata"]["name"])] = body

    def claim(self, name, pool=POOL, namespace=NS):
        """The first write of a claim: the BatchSandbox holds a pod, the Pool does not know."""
        self.sandboxes[(namespace, name)] = {
            "metadata": {
                "name": name,
                "annotations": {"sandbox.opensandbox.io/alloc-status": '{"pods":["osb-warm-aaaaa"]}'},
            },
            "spec": {"replicas": 1, "poolRef": pool},
        }

    def report(self, *, allocated, total):
        """The last write of a controller pass: the Pool's status."""
        live = self.pools[(NS, POOL)]
        live["status"] = {
            "observedGeneration": live["metadata"]["generation"],
            "allocated": allocated, "total": total, "available": total - allocated,
        }
        live["metadata"]["resourceVersion"] = self._next_rv()

    def capacity(self):
        return self.pools[(NS, POOL)]["spec"]["capacitySpec"]

    def _get(self, group, version, namespace, plural, name, **_kwargs):
        with self.lock:
            self.reads.append((namespace, name))
            if len(self.reads) >= SETTLED:
                self.settled.set()
            if plural != PLURAL or (namespace, name) not in self.pools:
                raise _status(404)
            return copy.deepcopy(self.pools[(namespace, name)])

    def _list(self, group, version, namespace, plural, **_kwargs):
        with self.lock:
            assert plural == "batchsandboxes"
            return {"items": [copy.deepcopy(v) for (ns, _), v in self.sandboxes.items() if ns == namespace]}

    def _create(self, group, version, namespace, plural, body, **_kwargs):
        with self.lock:
            self.put(namespace, body)
            self.written.set()
            return body

    def _replace(self, group, version, namespace, plural, name, body, **_kwargs):
        with self.lock:
            wanted = (body.get("metadata") or {}).get("resourceVersion")
            live = self.pools[(namespace, name)]
            if wanted is not None and wanted != live["metadata"]["resourceVersion"]:
                raise _status(409)
            if body["spec"] == live["spec"]:
                # Metadata only: the status and the generation stay as they are.
                live["metadata"]["annotations"] = copy.deepcopy(body["metadata"].get("annotations"))
                live["metadata"]["resourceVersion"] = self._next_rv()
                self.renewed.append(copy.deepcopy(live["metadata"]["annotations"]))
                return copy.deepcopy(live)
            self.put(namespace, body)
            self.written.set()
            return body

    def _patch(self, group, version, namespace, plural, name, body, **_kwargs):
        with self.lock:
            live = self.pools.get((namespace, name))
            if live is None:
                raise _status(404)
            metadata = body.get("metadata") or {}
            if not self.keeper_may_patch and "spec" not in body:
                raise _status(403)
            wanted = metadata.get("resourceVersion")
            if wanted is not None and wanted != live["metadata"]["resourceVersion"]:
                raise _status(409)
            live["metadata"].setdefault("annotations", {}).update(metadata.get("annotations") or {})
            live["metadata"]["resourceVersion"] = self._next_rv()
            capacity = (body.get("spec") or {}).get("capacitySpec")
            if capacity:
                self.patches.append((namespace, name, copy.deepcopy(body)))
                live["spec"]["capacitySpec"].update(capacity)
                live["metadata"]["generation"] += 1
                if self.controller:
                    allocated = live["status"]["allocated"]
                    self.report(allocated=allocated, total=allocated)
                self.drained.set()
            return copy.deepcopy(live)

    def _delete(self, group, version, namespace, plural, name, body=None, **_kwargs):
        with self.lock:
            self.deletes.append((namespace, name, copy.deepcopy(body)))
            if self.before_delete is not None:
                hook, self.before_delete = self.before_delete, None
                hook()
            live = self.pools.get((namespace, name))
            if live is None:
                raise _status(404)
            wanted = ((body or {}).get("preconditions") or {}).get("resourceVersion")
            if wanted is not None and wanted != live["metadata"]["resourceVersion"]:
                self.refused.set()
                raise _status(409)
            del self.pools[(namespace, name)]
            self.deleted.set()
            return {}


def _service(config, cluster):
    with patch("opensandbox_server.services.k8s.kubernetes_service.K8sClient") as client_cls, patch(
        "opensandbox_server.services.k8s.kubernetes_service.create_workload_provider"
    ) as factory:
        client_cls.return_value = cluster.client
        factory.return_value = MagicMock()
        from opensandbox_server.services.k8s.kubernetes_service import KubernetesSandboxService

        service = KubernetesSandboxService(config)
    service.k8s_client = cluster.client
    service.workload_provider = BatchSandboxProvider(cluster.client, config)
    return service


def _run(service, until, seconds=5):
    """Start the server's pool keeping, wait for `until`, stop it. True if it happened."""
    start = getattr(service, "start_warm_pool", None)
    if not callable(start):
        return False
    start()
    try:
        return until.wait(seconds)
    finally:
        service.close() if hasattr(service, "close") else None


def _written_pool():
    """A Pool exactly as a server with the pool on writes it."""
    cluster = _Cluster()
    assert _run(_service(_config(True), cluster), cluster.written), "the pool switched on wrote no Pool"
    return cluster.pools[(NS, POOL)]


def _older_server_pool():
    """The Pool of a server from before WM-38, which marks nothing as kept."""
    pool = _written_pool()
    pool["metadata"]["annotations"] = {HASH_ANNOTATION: pool["metadata"]["annotations"][HASH_ANNOTATION]}
    return pool


def test_wm38_switching_the_pool_off_removes_the_pool_switching_it_on_wrote():
    """The fixture both ways, on one cluster: on -> a Pool; off -> no Pool."""
    cluster = _Cluster()
    assert _run(_service(_config(True), cluster), cluster.written), "the pool switched on wrote no Pool"
    assert (NS, POOL) in cluster.pools
    assert HASH_ANNOTATION in cluster.pools[(NS, POOL)]["metadata"]["annotations"]

    _run(_service(_config(False), cluster), cluster.deleted)

    assert (NS, POOL) not in cluster.pools, "the pool switched off left its Pool, warm pods and homes"


def test_wm38_an_idle_pool_is_drained_before_it_is_deleted():
    """Also when nothing is allocated: the Ready pods of a Pool that is not drained can be
    claimed right up to its delete. Written by an older server, as the live ones were."""
    cluster = _Cluster()
    cluster.put(NS, _older_server_pool(), allocated=0, total=3)

    _run(_service(_config(False), cluster), cluster.deleted)

    assert (NS, POOL) not in cluster.pools
    assert len(cluster.patches) == 1, "deleted without a drain"
    assert len(cluster.deletes) == 1
    preconditions = cluster.deletes[0][2]["preconditions"]
    assert preconditions["uid"] == "pool-uid" and preconditions["resourceVersion"]


def test_wm38_a_claim_the_status_does_not_show_yet_keeps_the_pool():
    """The BatchSandbox holds a pod while the Pool still reads allocated 0 at an unmoved
    resourceVersion: deleting then would kill a running sandbox."""
    cluster = _Cluster()
    cluster.put(NS, _older_server_pool(), allocated=0, total=0)
    cluster.claim("sandbox-of-someone")

    service = _service(_config(False), cluster)
    _run(service, cluster.settled)

    assert (NS, POOL) in cluster.pools, "the Pool was deleted under a running sandbox"
    assert not cluster.deletes
    assert cluster.capacity()["bufferMin"] == 0, "the Pool was not drained meanwhile"

    # The sandbox ended; another pool's sandbox is nobody's reason to wait.
    cluster.sandboxes.clear()
    cluster.claim("sandbox-elsewhere", pool="another-pool")
    _run(_service(_config(False), cluster), cluster.deleted)
    assert (NS, POOL) not in cluster.pools


def test_wm38_a_pool_that_changed_since_it_was_read_is_kept_and_read_again():
    """Between the list and the delete a claim lands in the Pool's status: 409, and the next
    passes decide on what they then read."""
    cluster = _Cluster()
    cluster.put(NS, _older_server_pool(), allocated=0, total=3)

    buffer_at_delete = []

    def claimed_meanwhile():
        buffer_at_delete.append(cluster.capacity()["bufferMin"])
        cluster.claim("sandbox-of-someone")
        cluster.report(allocated=1, total=1)

    cluster.before_delete = claimed_meanwhile
    service = _service(_config(False), cluster)
    _run(service, cluster.settled)

    assert buffer_at_delete == [0], "deleted without a drain"
    assert cluster.refused.is_set(), "the delete was not conditional on the Pool read"
    assert (NS, POOL) in cluster.pools
    assert len(cluster.deletes) == 1, "deleted again although the Pool now reports a claim"

    cluster.sandboxes.clear()
    cluster.report(allocated=0, total=0)
    _run(_service(_config(False), cluster), cluster.deleted)
    assert (NS, POOL) not in cluster.pools


def test_wm38_a_status_older_than_the_drain_deletes_nothing():
    """Zeroes the controller reported before it saw the drained spec say nothing about now."""
    cluster = _Cluster()
    cluster.controller = False
    cluster.put(NS, _older_server_pool(), allocated=0, total=0)

    _run(_service(_config(False), cluster), cluster.settled)

    assert cluster.patches and not cluster.deletes
    assert (NS, POOL) in cluster.pools


def test_wm38_a_pool_still_serving_sandboxes_is_drained_and_kept():
    """Deleting a Pool deletes every pod it owns, the claimed ones too -- each a running
    sandbox someone is using. While any is allocated the Pool only stops keeping idle pods
    (buffer 0), so the idle pods and their empty homes go now and the claimed ones end with
    their sandboxes."""
    cluster = _Cluster()
    cluster.put(NS, _written_pool(), allocated=2, total=5)

    _run(_service(_config(False), cluster), cluster.settled)

    assert (NS, POOL) in cluster.pools
    assert not cluster.deletes
    capacity = cluster.capacity()
    assert capacity["bufferMin"] == 0 and capacity["bufferMax"] == 0 and capacity["poolMin"] == 0


def _retirer(cluster, monkeypatch):
    """The retiring half alone, one pass at a time, on a clock the test moves."""
    from opensandbox_server.services.k8s import warm_pool

    clock = [1000.0]
    monkeypatch.setattr(warm_pool.time, "monotonic", lambda: clock[0])
    return warm_pool.WarmPoolRetirer(cluster.client, _config(False, interval=60)), clock


def test_wm38_time_the_pool_could_not_be_read_is_not_time_it_was_watched(monkeypatch):
    """An API server that is down keeps the keeper from renewing its mark as well. The old mark
    in the first read afterwards says nothing about the keeper, so the watch starts again."""
    cluster = _Cluster()
    cluster.put(NS, _written_pool(), allocated=0, total=3)
    retirer, clock = _retirer(cluster, monkeypatch)
    assert retirer.retire_once() == "watching"

    down = cluster.custom.get_namespaced_custom_object
    working, down.side_effect = down.side_effect, _status(503)
    for _ in range(5):
        clock[0] += 60
        with pytest.raises(Exception, match="status 503"):
            retirer.retire_once()
    down.side_effect = working

    assert retirer.retire_once() == "watching"
    assert not cluster.patches and not cluster.deletes
    for _ in range(3):
        clock[0] += 60
        last = retirer.retire_once()
    assert last == "draining", "a mark that did stand still is still taken"


def test_wm38_a_gap_between_two_reads_is_not_time_the_pool_was_watched(monkeypatch):
    """The same for a process that stood still itself: nothing failed, and nothing was seen."""
    cluster = _Cluster()
    cluster.put(NS, _written_pool(), allocated=0, total=3)
    retirer, clock = _retirer(cluster, monkeypatch)
    assert retirer.retire_once() == "watching"

    clock[0] += 3600

    assert retirer.retire_once() == "watching"
    assert not cluster.patches and not cluster.deletes


def test_wm38_a_drained_pool_that_waits_says_what_for(monkeypatch, said):
    """After a restart the server that drained the Pool is another process: without this line it
    says it is watching for a keeper, and then nothing for as long as a sandbox runs."""
    cluster = _Cluster()
    pool = _written_pool()
    pool["spec"]["capacitySpec"].update(bufferMin=0, bufferMax=0, poolMin=0)
    cluster.put(NS, pool, allocated=2, total=2)
    retirer, clock = _retirer(cluster, monkeypatch)
    for _ in range(6):
        retirer.retire_once()
        clock[0] += 60

    assert not cluster.patches and not cluster.deletes
    waiting = [m for m in said if "drained, waiting" in m]
    assert len(waiting) == 1 and "total=2 allocated=2" in waiting[0]


def test_wm38_a_pool_another_server_keeps_is_left_to_it():
    """Two servers on one namespace and name, one with the pool on: an old replica during a
    switch-off, a new one during a switch-on, or two installations by mistake. The one told to
    retire the Pool waits for as long as the other keeps it, and removes it once it is gone."""
    cluster = _Cluster()
    keeper = _service(_config(True), cluster)
    start = getattr(keeper, "start_warm_pool", None)
    assert callable(start), "this server keeps no pool"
    start()
    try:
        assert cluster.written.wait(5)
        cluster.reads.clear()
        cluster.settled.clear()
        # Slower than the keeper by far, so a busy machine does not make the keeper look gone.
        retirer = _service(_config(False, interval=0.2), cluster)
        retirer.start_warm_pool()
        try:
            assert not cluster.drained.wait(2), "drained a pool another server keeps"
            assert not cluster.deletes
            assert cluster.capacity()["bufferMin"] == 3
            keeper.close()
            assert cluster.deleted.wait(10), "the Pool nobody keeps any more was not removed"
        finally:
            retirer.close()
    finally:
        keeper.close()


def test_wm38_keeping_a_pool_needs_no_permission_it_did_not_need_before():
    """A Role with get, create and update was enough for a server with the pool on. If marking
    the Pool as kept needed more, the mark would stop and a pool in use would be drained."""
    cluster = _Cluster()
    cluster.keeper_may_patch = False
    keeper = _service(_config(True), cluster)
    start = getattr(keeper, "start_warm_pool", None)
    assert callable(start), "this server keeps no pool"
    start()
    retirer = _service(_config(False, interval=0.2), cluster)
    retirer.start_warm_pool()
    try:
        assert not cluster.drained.wait(2), "drained a pool another server keeps"
        assert cluster.pools[(NS, POOL)]["metadata"]["generation"] == 1, "marking it wrote the spec"
        marks = [m[KEPT_ANNOTATION] for m in cluster.renewed]
        assert len(marks) > 2 and len(set(marks)) == len(marks)
        assert all(HASH_ANNOTATION in m for m in cluster.renewed)
    finally:
        retirer.close()
        keeper.close()


@pytest.fixture
def said():
    """The messages the pool keeping logs, read at its own logger: the server's logging
    configuration, once loaded, stops them from reaching the root logger."""
    messages = []

    class Keep(logging.Handler):
        def emit(self, record):
            messages.append(record.getMessage())

    log = logging.getLogger("opensandbox_server.services.k8s.warm_pool")
    handler, level = Keep(), log.level
    log.addHandler(handler)
    log.setLevel(logging.INFO)
    yield messages
    log.removeHandler(handler)
    log.setLevel(level)


def test_wm38_a_pool_another_installation_marked_is_never_taken_however_old_the_mark(said):
    """A keeper whose renewals fail looks exactly like one that is gone. For another
    installation's Pool nothing may depend on telling them apart."""
    cluster = _Cluster()
    pool = _written_pool()
    pool["metadata"]["annotations"][KEPT_ANNOTATION] = "opensandbox-other/2026-01-01T00:00:00.000000+00:00/0.06"
    cluster.put(NS, pool, allocated=0, total=0)

    _run(_service(_config(False), cluster), cluster.settled)

    assert (NS, POOL) in cluster.pools
    assert not cluster.deletes and not cluster.patches
    assert sum("kept by installation opensandbox-other" in m for m in said) == 1


@pytest.mark.parametrize("named_by", ["service account", "configuration"])
def test_wm38_another_pod_of_the_installation_retires_the_pool(named_by, monkeypatch, namespace_file):
    """Every rollout replaces the pods, so the one told to retire the Pool is never the one that
    marked it: whose Pool it is must not depend on the pod."""
    installation = "opensandbox-here"
    if named_by == "service account":
        namespace_file.write_text("opensandbox-prod\n")
        installation = None
    cluster = _Cluster()
    monkeypatch.setattr("socket.gethostname", lambda: "osb-server-7c9f-aaaaa")
    assert _run(_service(_config(True, installation=installation), cluster), cluster.written), (
        "the pool switched on wrote no Pool"
    )

    monkeypatch.setattr("socket.gethostname", lambda: "osb-server-5d41-bbbbb")
    _run(_service(_config(False, installation=installation), cluster), cluster.deleted)

    assert (NS, POOL) not in cluster.pools, "another pod's mark was taken for another installation's"


def test_wm38_retire_is_refused_where_nothing_names_the_installation():
    """It could never tell its own mark from another's. The pool itself still works there."""
    with pytest.raises(ValueError, match="warm_pool.retire requires warm_pool.installation"):
        _config(False, installation=None)
    _config(False, retire=False, installation=None)


def test_wm38_a_mark_that_names_no_installation_is_nobodys_to_take(said):
    """A server with the pool on starts without a name and still marks the Pool."""
    cluster = _Cluster()
    assert _run(_service(_config(True, installation=None), cluster), cluster.written), (
        "the pool switched on wrote no Pool"
    )
    assert cluster.pools[(NS, POOL)]["metadata"]["annotations"][KEPT_ANNOTATION].startswith("/")
    cluster.reads.clear()

    _run(_service(_config(False), cluster), cluster.settled)

    assert (NS, POOL) in cluster.pools
    assert not cluster.deletes and not cluster.patches
    assert sum("a server that does not name its installation" in m for m in said) == 1


def test_wm38_a_pool_that_is_not_there_is_said_once(said):
    """A wrong name or namespace otherwise looks like a finished removal."""
    cluster = _Cluster()

    _run(_service(_config(False), cluster), cluster.settled)

    absent = [m for m in said if "not found: nothing to remove" in m]
    assert len(absent) == 1 and f"{NS}/{POOL}" in absent[0]


@pytest.mark.parametrize("switch", ["enabled", "retire"])
def test_wm38_retiring_with_tenants_requires_the_pool_namespace(switch):
    """With a tenant provider kubernetes.namespace is only a fallback, so a Pool looked for
    there is never found."""
    config = _config(switch == "enabled", interval=60).model_dump()
    config["warm_pool"] = {**config.get("warm_pool", {}), switch: True, "namespace": None}
    config["tenants"] = {"provider": "http", "endpoint": "http://keyauth:8080/tenant"}
    with pytest.raises(ValueError, match="warm_pool.namespace is required with a tenant provider"):
        AppConfig.model_validate(config)
    config["warm_pool"]["namespace"] = NS
    AppConfig.model_validate(config)


def test_wm38_switched_off_without_retire_touches_no_pool():
    """A server with the default configuration may share the default name and a namespace with
    one whose pool is on; that a server wrote the Pool does not make it this one's."""
    cluster = _Cluster()
    cluster.put(NS, _written_pool(), allocated=0, total=0)

    _run(_service(_config(False, retire=False), cluster), cluster.settled, 1.5)

    assert (NS, POOL) in cluster.pools
    assert not cluster.deletes and not cluster.patches


def test_wm38_the_switched_off_pool_is_looked_for_where_it_was_written():
    """`warm_pool.namespace`, not the fallback namespace a create with no tenant lands in --
    that one is deliberately absent, and a Pool looked for there is never found."""
    cluster = _Cluster()
    cluster.put(NS, _written_pool(), allocated=0)

    _run(_service(_config(False), cluster), cluster.deleted)

    assert (NS, POOL) in cluster.reads
    assert (NS, POOL) not in cluster.pools


def test_wm38_a_pool_this_server_did_not_write_is_left_alone():
    """Even with `retire`: only a Pool carrying a server's template digest is removed, not one
    made by hand or by another tool under the same name."""
    cluster = _Cluster()
    foreign = {
        "apiVersion": f"{GROUP}/{VERSION}",
        "kind": "Pool",
        "metadata": {"name": POOL, "namespace": NS},
        "spec": {"capacitySpec": {"bufferMin": 1, "bufferMax": 1, "poolMin": 0, "poolMax": 4}},
    }
    cluster.put(NS, foreign, allocated=0, total=0)

    _run(_service(_config(False), cluster), cluster.settled)

    assert (NS, POOL) in cluster.pools
    assert not cluster.deletes and not cluster.patches


def test_wm38_with_no_pool_a_switched_off_server_writes_nothing():
    cluster = _Cluster()

    _run(_service(_config(False), cluster), cluster.settled)

    assert not cluster.pools
    cluster.custom.create_namespaced_custom_object.assert_not_called()
    assert not cluster.deletes and not cluster.patches
