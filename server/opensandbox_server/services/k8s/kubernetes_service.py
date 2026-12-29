# Copyright 2025 The OpenSandbox Authors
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

"""
Kubernetes-based implementation of SandboxService.

This module provides a Kubernetes implementation of the sandbox service interface,
using Kubernetes resources for sandbox lifecycle management.
"""

import asyncio
import base64
import hashlib
import logging
import math
import time
from datetime import datetime, timezone
from typing import Any, Callable, Dict, Optional, Union

import httpx
from fastapi import HTTPException, status
from kubernetes.client import ApiException

from opensandbox_server.extensions import (
    apply_access_renew_extend_seconds_to_mapping,
    apply_extensions_to_mapping,
    extract_extensions_from_mapping,
)
from opensandbox_server.extensions.keys import ACCESS_RENEW_EXTEND_SECONDS_METADATA_KEY
from opensandbox_server.http_cookies import no_cookies
from opensandbox_server.api.schema import (
    CreateSandboxRequest,
    CreateSandboxResponse,
    Endpoint,
    ListSandboxesRequest,
    ListSandboxesResponse,
    PatchSandboxMetadataRequest,
    RenewSandboxExpirationRequest,
    RenewSandboxExpirationResponse,
    Sandbox,
    SandboxStatus,
)
from opensandbox_server.config import AppConfig, INGRESS_MODE_GATEWAY, SecureAccessConfig, get_config
from opensandbox_server.services.constants import (
    EXECD_PORT,
    SANDBOX_EGRESS_AUTH_TOKEN_METADATA_KEY,
    SANDBOX_EXECD_ACCESS_TOKEN_METADATA_KEY,
    SANDBOX_ID_LABEL,
    SANDBOX_MANAGED_VOLUMES_LABEL,
    SANDBOX_OWNER_SUBJECT_ANNOTATION,
    SANDBOX_PROVISIONAL_HOME_ANNOTATION,
    SANDBOX_TENANT_LABEL,
    SandboxErrorCodes,
)
from opensandbox_server.services.endpoint_auth import (
    generate_egress_token,
    generate_execd_access_token,
    generate_secure_access_token,
)
from opensandbox_server.services.extension_service import ExtensionService
from opensandbox_server.services.helpers import format_ingress_endpoint
from opensandbox_server.services.k8s.create_helpers import _build_create_workload_context
from opensandbox_server.services.k8s import warm_pool
from opensandbox_server.services.k8s.error_helpers import (
    _build_k8s_api_error,
    _build_quota_exceeded_error,
    _is_not_found_error,
    _quota_rejection_message,
)
from opensandbox_server.services.k8s.k8s_diagnostics import K8sDiagnosticsMixin
from opensandbox_server.services.k8s.endpoint_resolver import (
    _attach_egress_auth_headers,
    _attach_execd_access_headers,
    _attach_secure_access_headers,
)
from opensandbox_server.services.k8s.list_helpers import _build_list_sandboxes_response
from opensandbox_server.services.k8s.status_helpers import (
    _is_pool_capacity_exhausted_status,
    _is_quota_exhausted_status,
    _is_unschedulable_status,
    _normalize_create_status,
)
from opensandbox_server.services.k8s.workload_mapper import (
    _build_sandbox_from_workload,
    _extract_platform_from_workload,
)
from opensandbox_server.services.signing import (
    build_canonical_bytes,
    compute_signature,
    encode_expires_b36,
)
from opensandbox_server.services.k8s.workload_access import (
    _delete_workload_or_404,
    _enforce_tenant_ownership,
    _get_owned_workload_or_404,
    _visible_to_current_tenant,
)
from opensandbox_server.services.sandbox_service import SandboxService
from opensandbox_server.services.validators import (
    ensure_credential_proxy_configured,
    ensure_entrypoint,
    ensure_egress_configured,
    ensure_egress_runtime_compatible,
    ensure_future_expiration,
    ensure_metadata_labels,
    ensure_platform_valid,
    ensure_timeout_within_limit,
    ensure_volumes_valid,
)
from opensandbox_server.services.k8s.client import (
    K8sClient,
    OPENSANDBOX_API_GROUP,
    OPENSANDBOX_API_VERSION,
    POOL_AUTO_ASSIGN_REF,
    POOL_PLURAL,
)
from opensandbox_server.services.k8s.provider_factory import create_workload_provider
from opensandbox_server.services.snapshot_restore import resolve_sandbox_image_from_request
from opensandbox_server.tenants.context import (
    get_current_tenant,
    get_observed_namespace,
    get_resolved_sandbox_ns,
    remember_resolved_sandbox_ns,
)
from opensandbox_server.tenants.provider import TenantProvider

logger = logging.getLogger(__name__)

# A 403 on the cluster-wide LIST means the service account lacks RBAC list
# permission; that is a deployment property no retry fixes within a window
# this short, so back off flat (not exponential) and say so once per window.
_CLUSTER_LOOKUP_FORBIDDEN_BACKOFF_SECONDS = 600.0

# WM-36: how long a create waits for a claim it would mount to finish being deleted, and how
# often it looks. The claim goes once the last pod using it is gone, which for a sandbox whose
# create just failed is that pod's termination -- seconds.
_TERMINATING_PVC_WAIT_SECONDS = 30.0
_TERMINATING_PVC_POLL_SECONDS = 0.2


def _probe_delay(asked_for: float) -> float:
    """The pause before execd is asked again, *asked_for* seconds after the first time (WM-39).

    50 ms for the first second, which is when nearly every execd comes up; then a tenth of
    the time already waited, so a slow start is noticed at most 10% late, up to one second.
    """
    return 0.05 if asked_for < 1.0 else min(1.0, asked_for / 10)


def _is_terminating(obj: Any) -> bool:
    """True when the object carries a deletionTimestamp (the client gives a datetime)."""
    stamp = getattr(getattr(obj, "metadata", None), "deletion_timestamp", None)
    return isinstance(stamp, (datetime, str)) and bool(stamp)


def _is_namespace_not_found(exc: Exception) -> bool:
    """True when a K8s ApiException indicates the target namespace does not exist."""
    try:
        from kubernetes.client import ApiException

        if not isinstance(exc, ApiException):
            return False
        return exc.status == 404 and "namespace" in str(exc).lower()
    except Exception:
        return False


class KubernetesSandboxService(K8sDiagnosticsMixin, SandboxService, ExtensionService):
    def __init__(self, config: Optional[AppConfig] = None):
        self.app_config = config or get_config()
        runtime_config = self.app_config.runtime
        
        if runtime_config.type != "kubernetes":
            raise ValueError("KubernetesSandboxService requires runtime.type = 'kubernetes'")
        
        if not self.app_config.kubernetes:
            raise ValueError("Kubernetes configuration is required")

        self.ingress_config = self.app_config.ingress

        self.namespace = self.app_config.kubernetes.namespace
        self.execd_image = runtime_config.execd_image
        self._tenant_provider: Optional[TenantProvider] = None
        # Monotonic timestamp of the last RBAC-forbidden cluster-wide lookup;
        # lookups are skipped until the backoff window elapses. Thread-race
        # tolerant: a stale read costs at most one extra denied LIST.
        self._cluster_lookup_forbidden_monotonic: Optional[float] = None

        try:
            self.k8s_client = K8sClient(
                self.app_config.kubernetes,
                multi_tenant=self.app_config.tenants is not None,
            )
            logger.info("Kubernetes client initialized successfully")
        except Exception as e:
            logger.error(f"Failed to initialize Kubernetes client: {e}")
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail={
                    "code": SandboxErrorCodes.K8S_INITIALIZATION_ERROR,
                    "message": f"Failed to initialize Kubernetes client: {str(e)}",
                },
            ) from e

        provider_type = self.app_config.kubernetes.workload_provider
        try:
            self.workload_provider = create_workload_provider(
                provider_type=provider_type,
                k8s_client=self.k8s_client,
                app_config=self.app_config,
            )
            logger.info(
                f"Initialized workload provider: {self.workload_provider.__class__.__name__}"
            )
        except ValueError as e:
            logger.error(f"Failed to create workload provider: {e}")
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail={
                    "code": SandboxErrorCodes.K8S_INITIALIZATION_ERROR,
                    "message": f"Invalid workload provider configuration: {str(e)}",
                },
            ) from e

        logger.info(
            f"KubernetesSandboxService initialized: "
            f"namespace={self.namespace}, execd_image={self.execd_image}"
        )
        self._probe_client: Optional[httpx.AsyncClient] = None
        self._warm_pool: Optional[Union[warm_pool.WarmPoolReconciler, warm_pool.WarmPoolRetirer]] = None
        self._warm_revision_value: Optional[str] = None
        # WM-33: warm claims this server has started and that hold no pod yet, and how many
        # have been handed one since the server started.
        self._warm_claims_in_flight = 0
        self._warm_allocations = 0
        if self.app_config.warm_pool.enabled:
            self._warm_pool = warm_pool.WarmPoolReconciler(
                lambda: self.workload_provider, self.k8s_client, self.app_config, self.execd_image
            )
        elif self.app_config.warm_pool.retire:
            # WM-38: switched off, and told that the Pool left behind is this installation's.
            self._warm_pool = warm_pool.WarmPoolRetirer(self.k8s_client, self.app_config)

    def _warm_revision(self) -> str:
        if self._warm_revision_value is None:
            self._warm_revision_value = warm_pool.template_revision(
                self.app_config, self.workload_provider, self.execd_image
            )
        return self._warm_revision_value

    def close(self) -> None:
        if self._warm_pool is not None:
            self._warm_pool.stop()
        super().close()

    def start_warm_pool(self) -> None:
        """Begin keeping the warm pool (WM-29), or removing it when told to (`retire`, WM-38).
        Called once the app is serving."""
        if self._warm_pool is not None:
            self._warm_pool.start()

    def set_tenant_provider(self, provider: object) -> None:
        self._tenant_provider = provider  # type: ignore[assignment]

    @staticmethod
    def _owner_label(subject: str) -> str:
        try:
            ensure_metadata_labels({"owner": subject})
            return subject
        except HTTPException:
            digest = hashlib.sha256(subject.encode("utf-8")).digest()
            return "h-" + base64.b32encode(digest).decode("ascii").rstrip("=").lower()

    def _required_owner(self) -> Optional[str]:
        tenants = self.app_config.tenants
        if tenants is None or not tenants.enforce_ownership:
            return None
        tenant = get_current_tenant()
        if tenant is None or not isinstance(tenant.subject, str) or not tenant.subject.strip():
            raise HTTPException(status_code=401, detail="Authenticated subject required")
        return tenant.subject

    def _resolve_namespace(self) -> str:
        self._required_owner()
        tenant = get_current_tenant()
        return tenant.namespace if tenant else self.namespace

    def _find_sandbox_namespace(self, sandbox_id: str) -> Optional[str]:
        """Try to locate a sandbox across all known namespaces.

        Used as fallback when ContextVar has no tenant context (background
        renew workers, proxy path). Returns the namespace or None.
        """
        try:
            workload = self.workload_provider.get_workload(
                sandbox_id=sandbox_id, namespace=self.namespace
            )
        except Exception:
            # With a tenant provider the configured namespace is only a
            # fallback, and a deployment may grant the server no access to it
            # at all (RBAC scoped to the tenant namespaces, or a fallback that
            # deliberately does not exist) -- the read is then a 403. That
            # says nothing about where this sandbox is, so go on to the
            # namespaces that may hold it, exactly as a failed read of one of
            # them does below. If none resolves, the caller reads this
            # namespace again and that error is the one reported.
            if self._tenant_provider is None:
                raise
            logger.debug(
                "sandbox %s: cannot read the configured namespace %s; "
                "trying tenant namespaces",
                sandbox_id,
                self.namespace,
                exc_info=True,
            )
            workload = None
        if workload:
            return self.namespace

        if self._tenant_provider is not None:
            # Namespace observed by ingress at observed_at (renew-intent
            # payload). First-hand but possibly stale by processing time:
            # try it before the tenant scan, and only trust it when a
            # workload actually exists there — otherwise fall through.
            observed_ns = get_observed_namespace()
            if observed_ns and observed_ns != self.namespace:
                try:
                    workload = self.workload_provider.get_workload(
                        sandbox_id=sandbox_id, namespace=observed_ns
                    )
                    if workload:
                        return observed_ns
                except Exception:
                    pass
            for entry in self._tenant_provider.list_tenants():
                if entry.namespace == self.namespace:
                    continue
                try:
                    workload = self.workload_provider.get_workload(
                        sandbox_id=sandbox_id, namespace=entry.namespace
                    )
                    if workload:
                        return entry.namespace
                except Exception:
                    continue
            return self._find_sandbox_namespace_cluster_wide(sandbox_id)

        # No tenant provider (single-tenant mode): the server owns exactly
        # its configured namespace. Resolving beyond it could reach sandboxes
        # of other servers in the cluster, and single-tenant proxy routes
        # are unauthenticated, so the lookup stays namespace-scoped.
        return None

    def _find_sandbox_namespace_cluster_wide(self, sandbox_id: str) -> Optional[str]:
        """Locate a sandbox by its id label across all namespaces.

        Heals the window after a restart when no tenant information is
        cached (multi-tenant mode only). Requires cluster-wide list
        permission; a 403 opens a backoff window during which lookups
        degrade to "not found" (skipped, with one warning per window).
        """
        last_forbidden = self._cluster_lookup_forbidden_monotonic
        if (
            last_forbidden is not None
            and time.monotonic() - last_forbidden
            < _CLUSTER_LOOKUP_FORBIDDEN_BACKOFF_SECONDS
        ):
            return None
        try:
            selector = f"{SANDBOX_ID_LABEL}={sandbox_id}"
            workloads = self.workload_provider.list_workloads_all_namespaces(selector)
            namespaces = {
                (workload.get("metadata") or {}).get("namespace")
                for workload in workloads
            }
            namespaces.discard(None)
            if len(namespaces) == 1:
                return namespaces.pop()
            if namespaces:
                # Duplicate sandbox-id labels across namespaces: resolving by
                # picking one arbitrarily could act on the wrong sandbox.
                logger.warning(
                    "cluster-wide lookup for sandbox %s matched %d namespaces "
                    "(%s); treating as unresolved (duplicate sandbox labels?)",
                    sandbox_id,
                    len(namespaces),
                    ", ".join(sorted(namespaces)),
                )
        except ApiException as exc:
            if exc.status == 403:
                # Cluster-wide list permission is a deployment property;
                # re-asking per intent only re-denies.
                self._cluster_lookup_forbidden_monotonic = time.monotonic()
                logger.warning(
                    "cluster-wide sandbox lookup denied (missing RBAC list "
                    "permission for the service account?); backing off %.0fs; "
                    "renew intents for sandboxes outside namespace %s will be "
                    "skipped until access is granted",
                    _CLUSTER_LOOKUP_FORBIDDEN_BACKOFF_SECONDS,
                    self.namespace,
                )
            else:
                logger.debug(
                    "cluster-wide sandbox lookup failed for %s",
                    sandbox_id,
                    exc_info=True,
                )
            return None
        except Exception:
            logger.debug(
                "cluster-wide sandbox lookup failed for %s",
                sandbox_id,
                exc_info=True,
            )
            return None
        return None

    def _resolve_namespace_for_lookup(self, sandbox_id: str) -> str:
        """Resolve namespace with cross-namespace fallback for background tasks.

        When ContextVar has no tenant (renew workers, proxy path), try to
        locate the sandbox across all known namespaces. A namespace resolved
        earlier in the same execution flow (e.g. the earlier steps of one
        renew attempt) is memoized so each step pays for the lookup once.
        """
        self._required_owner()
        tenant = get_current_tenant()
        if tenant:
            return tenant.namespace
        memo = get_resolved_sandbox_ns(sandbox_id)
        if memo:
            return memo
        found = self._find_sandbox_namespace(sandbox_id)
        if found:
            remember_resolved_sandbox_ns(sandbox_id, found)
            return found
        return self.namespace

    async def _wait_for_sandbox_ready(
        self,
        sandbox_id: str,
        timeout_seconds: int = 60,
        poll_interval_seconds: float = 1.0,
        pool_acquisition_timeout_seconds: float | None = None,
    ) -> Dict[str, Any]:
        """
        Wait for Pod to be Running and have an IP address.

        Args:
            pool_acquisition_timeout_seconds: Maximum cumulative time to wait
                while the controller reports exhausted Pool capacity

        Raises:
            HTTPException: If timeout or Pod fails
        """
        logger.info(
            f"Waiting for sandbox {sandbox_id} to be Running with IP (timeout: {timeout_seconds}s)"
        )
        
        start_time = time.monotonic()
        last_state = None
        last_message = None
        pool_capacity_started_at: float | None = None
        pool_capacity_blocked_seconds = 0.0
        # When pod_admission_refusal was last asked; -inf so the first pending poll asks.
        last_refusal_check = float("-inf")
        probing_since: Optional[float] = None
        if pool_acquisition_timeout_seconds is None:
            pool_acquisition_timeout_seconds = float(timeout_seconds)
        effective_pool_acquisition_timeout_seconds = min(
            pool_acquisition_timeout_seconds,
            float(timeout_seconds),
        )
        
        loop = asyncio.get_running_loop()
        changed = asyncio.Event()
        active = True

        pending_workload: Dict[str, Any] | None = None
        reading_workload = True
        workload_identity: tuple[str, str] | None = None

        def accept_event(event_type: str, obj: Dict[str, Any], during_read: bool) -> None:
            nonlocal pending_workload
            if not active:
                return
            metadata = obj.get("metadata") or {}
            # Never let an event overlapping a GET replace that GET's result.
            # Deleted/replaced objects must also be resolved by a normal read.
            pending_workload = (
                obj
                if not during_read and not reading_workload
                and event_type in ("ADDED", "MODIFIED", "SYNC")
                and metadata.get("resourceVersion")
                and not metadata.get("deletionTimestamp")
                and workload_identity is not None
                and (metadata.get("name"), metadata.get("uid")) == workload_identity
                else None
            )
            changed.set()

        def notify(event_type: str, obj: Dict[str, Any]) -> None:
            if active:
                loop.call_soon_threadsafe(accept_event, event_type, obj, reading_workload)

        unsubscribe = None
        try:
            unsubscribe = self.workload_provider.subscribe_workload(
                sandbox_id, self._resolve_namespace(), notify
            )
        except Exception as exc:
            logger.warning(f"Cannot subscribe to sandbox {sandbox_id}; using polling: {exc}")

        async def wait_for_change() -> None:
            now = time.monotonic()
            remaining = timeout_seconds - (now - start_time)
            if pool_capacity_started_at is not None:
                remaining = min(
                    remaining,
                    effective_pool_acquisition_timeout_seconds
                    - pool_capacity_blocked_seconds
                    - (now - pool_capacity_started_at),
                )
            delay = max(0.0, min(poll_interval_seconds, remaining))
            if unsubscribe is None:
                await asyncio.sleep(delay)
            else:
                try:
                    await asyncio.wait_for(changed.wait(), timeout=delay)
                except asyncio.TimeoutError:
                    pass

        try:
            while time.monotonic() - start_time < timeout_seconds:
                if (
                    pool_capacity_started_at is not None
                    and pool_capacity_blocked_seconds
                    + time.monotonic() - pool_capacity_started_at
                    >= effective_pool_acquisition_timeout_seconds
                ):
                    raise self._pool_capacity_exhausted_error(pool_acquisition_timeout_seconds)
                # Clear before reading so changes during the read remain observable.
                changed.clear()
                try:
                    workload = pending_workload
                    pending_workload = None
                    if workload is None:
                        reading_workload = True
                        try:
                            workload = await asyncio.to_thread(
                                self.workload_provider.get_workload,
                                sandbox_id=sandbox_id,
                                namespace=self._resolve_namespace(),
                            )
                        finally:
                            reading_workload = False
                        metadata = workload.get("metadata") if isinstance(workload, dict) else None
                        workload_identity = (
                            (metadata["name"], metadata["uid"])
                            if isinstance(metadata, dict) and metadata.get("name") and metadata.get("uid") else None
                        )

                    if not workload:
                        logger.debug(f"Workload not found yet for sandbox {sandbox_id}")
                        await wait_for_change()
                        continue

                    status_info = _normalize_create_status(
                        self.workload_provider.get_status(workload)
                    )
                    current_state = status_info["state"]
                    current_reason = status_info["reason"]
                    current_message = status_info["message"]

                    if current_state != last_state or current_message != last_message:
                        logger.info(
                            f"Sandbox {sandbox_id} state: {current_state} - {current_message}"
                        )
                        last_state = current_state
                        last_message = current_message

                    wait_for_execd = self.app_config.kubernetes.wait_for_execd
                    if current_state in ("Running", "Allocated") or (
                        # WM-32: a BatchSandbox's controller-written phase stays Pending until
                        # the pod is Ready, and the phase wins over the pod's address in
                        # get_status -- so a cold create never reads Allocated, and asking
                        # execd from Allocated on alone would wait for Ready after all
                        # (measured on stage 2026-10-17: the address was published 5 s before
                        # the phase moved). An address is what the probe needs.
                        wait_for_execd and current_state == "Pending" and self._pod_ip_of(workload)
                    ):
                        if not wait_for_execd:
                            return workload
                        # WM-30: Running/Allocated is the pod's view, and Allocated is not
                        # even Ready. What the caller does next is talk to execd, so the
                        # answer waits for execd itself -- asked directly instead of
                        # through the kubelet's 1 s startup probe and the status write
                        # behind it, at the pace of _probe_delay (WM-39). WM-32: the
                        # workload is re-read once per poll interval, not on every probe --
                        # a burst of creates would otherwise be twenty GETs a second each
                        # against the API server.
                        now = time.monotonic()
                        if probing_since is None:
                            probing_since = now
                        reread_at = now + max(poll_interval_seconds, 0.05)
                        while True:
                            if await self._sandbox_answers(workload):
                                return workload
                            now = time.monotonic()
                            left = timeout_seconds - (now - start_time)
                            if left <= 0:
                                break
                            await asyncio.sleep(min(_probe_delay(now - probing_since), left))
                            if time.monotonic() >= reread_at:
                                break
                        continue
                    if _is_unschedulable_status(status_info):
                        raise HTTPException(
                            status_code=status.HTTP_400_BAD_REQUEST,
                            detail={
                                "code": SandboxErrorCodes.INVALID_PARAMETER,
                                "message": (
                                    f"Sandbox {sandbox_id} is unschedulable: "
                                    f"{current_message or current_reason or 'no scheduler details'}"
                                ),
                            },
                        )
                    if current_state == "Failed":
                        raise HTTPException(
                            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                            detail={
                                "code": SandboxErrorCodes.K8S_POD_FAILED,
                                "message": (
                                    f"Sandbox {sandbox_id} failed: "
                                    f"{current_message or current_reason or 'no failure details'}"
                                ),
                            },
                        )
                    if _is_quota_exhausted_status(status_info):
                        # Quota admission rejection is terminal (controller cannot
                        # create the Pod until quota is raised) — fail fast instead
                        # of blind-waiting until POD_READY_TIMEOUT.
                        raise _build_quota_exceeded_error(
                            current_message or current_reason or "no quota details"
                        )
                    # The same rejection, from a provider whose controller only emits an
                    # Event for it (BatchSandbox). Read off the event loop, at most every
                    # couple of seconds, and only while nothing has been allocated.
                    if (
                        current_state == "Pending"
                        and current_reason == "BATCHSANDBOX_PENDING"
                        and time.monotonic() - last_refusal_check >= 2.0
                    ):
                        last_refusal_check = time.monotonic()
                        refusal = await asyncio.to_thread(
                            self.workload_provider.pod_admission_refusal, workload
                        )
                        if isinstance(refusal, str) and refusal:
                            raise _build_quota_exceeded_error(refusal)

                    now = time.monotonic()
                    pool_capacity_exhausted = _is_pool_capacity_exhausted_status(
                        status_info
                    )
                    if pool_capacity_exhausted:
                        if pool_capacity_started_at is None:
                            pool_capacity_started_at = now
                    elif pool_capacity_started_at is not None:
                        pool_capacity_blocked_seconds += now - pool_capacity_started_at
                        pool_capacity_started_at = None

                    current_pool_capacity_blocked_seconds = pool_capacity_blocked_seconds
                    if pool_capacity_started_at is not None:
                        current_pool_capacity_blocked_seconds += (
                            now - pool_capacity_started_at
                        )
                    if (
                        current_pool_capacity_blocked_seconds
                        >= effective_pool_acquisition_timeout_seconds
                    ):
                        raise self._pool_capacity_exhausted_error(
                            pool_acquisition_timeout_seconds
                        )

                except HTTPException:
                    raise
                except Exception as e:
                    logger.warning(
                        f"Error checking sandbox {sandbox_id} status: {e}",
                        exc_info=True
                    )

                await wait_for_change()

            end_time = time.monotonic()
            elapsed = end_time - start_time
            if pool_capacity_started_at is not None:
                pool_capacity_blocked_seconds += end_time - pool_capacity_started_at
            if (
                pool_capacity_blocked_seconds
                >= effective_pool_acquisition_timeout_seconds
            ):
                raise self._pool_capacity_exhausted_error(
                    pool_acquisition_timeout_seconds
                )
            raise HTTPException(
                status_code=status.HTTP_504_GATEWAY_TIMEOUT,
                detail={
                    "code": SandboxErrorCodes.K8S_POD_READY_TIMEOUT,
                    "message": (
                        f"Timeout waiting for sandbox {sandbox_id} to be Running with IP. "
                        f"Elapsed: {elapsed:.1f}s, Last state: {last_state}"
                    ),
                },
            )

        finally:
            active = False
            if unsubscribe is not None:
                unsubscribe()

    def _pod_ip_of(self, workload: Dict[str, Any]) -> Optional[str]:
        parse = getattr(self.workload_provider, "_parse_pod_ip", None)
        pod_ip = parse(workload) if callable(parse) else None
        return pod_ip if isinstance(pod_ip, str) and pod_ip else None

    async def _sandbox_answers(self, workload: Dict[str, Any]) -> bool:
        """execd answers /ping on the pod's address, and the egress sidecar /healthz when the
        sandbox has one (WM-30). Both are unauthenticated by design, and the server is the
        one client the sandbox namespace admits on both ports."""
        pod_ip = self._pod_ip_of(workload)
        if not pod_ip:
            return False
        annotations = (workload.get("metadata") or {}).get("annotations") or {}
        # An IPv6 literal goes in brackets in a URL's authority.
        host = f"[{pod_ip}]" if ":" in pod_ip and not pod_ip.startswith("[") else pod_ip
        urls = [f"http://{host}:{EXECD_PORT}/ping"]
        if annotations.get(SANDBOX_EGRESS_AUTH_TOKEN_METADATA_KEY):
            urls.append(f"http://{host}:18080/healthz")
        client = self._shared_probe_client()
        try:
            for url in urls:
                response = await client.get(url)
                if response.status_code != 200:
                    return False
        except httpx.HTTPError:
            return False
        return True

    def _shared_probe_client(self) -> httpx.AsyncClient:
        """The one client every readiness probe goes through (WM-39).

        Building a client loads the TLS trust store: about 16 ms of CPU on the event loop,
        which one per probe made a third of a core for each starting sandbox. What is shared
        between sandboxes is the client, and nothing a sandbox said: no connection outlives
        its probe (a pod address is reused by the next pod) and no cookie is kept.
        """
        if self._probe_client is None:
            self._probe_client = httpx.AsyncClient(
                timeout=0.5,
                trust_env=False,
                limits=httpx.Limits(max_connections=None, max_keepalive_connections=0),
                cookies=no_cookies(),
            )
        return self._probe_client

    async def aclose(self) -> None:
        """Close the shared probe client (WM-39)."""
        client, self._probe_client = self._probe_client, None
        if client is not None:
            await client.aclose()

    @staticmethod
    def _pool_capacity_exhausted_error(
        pool_acquisition_timeout_seconds: float,
    ) -> HTTPException:
        retry_after_seconds = max(1, math.ceil(pool_acquisition_timeout_seconds))
        return HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail={
                "code": SandboxErrorCodes.K8S_POOL_CAPACITY_EXHAUSTED,
                "message": "No Pool capacity became available before the acquisition timeout.",
            },
            headers={"Retry-After": str(retry_after_seconds)},
        )

    def _ensure_network_policy_support(self, request: CreateSandboxRequest) -> None:
        """
        Validate that network policy can be honored under the current runtime config.

        This validates that egress.image is configured when network_policy is provided,
        and that the secure runtime supports the iptables nat table needed by the sidecar.
        """
        ensure_egress_configured(request.network_policy, self.app_config.egress)
        ensure_credential_proxy_configured(
            request.credential_proxy, request.network_policy, self.app_config.egress
        )
        ensure_egress_runtime_compatible(
            request.network_policy,
            self.app_config.secure_runtime,
            egress_config=self.app_config.egress,
        )

    def _ensure_pool_mode_compatible(
        self,
        request: CreateSandboxRequest,
        has_pool_ref: bool,
    ) -> None:
        """Reject request fields that pooled pods cannot honor."""
        if not has_pool_ref:
            return
        if request.network_policy is not None:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail={
                    "code": SandboxErrorCodes.INVALID_PARAMETER,
                    "message": (
                        "networkPolicy cannot be used together with extensions.poolRef "
                        "because pooled pods are pre-created. Remove 'networkPolicy' "
                        "from the request or use template mode."
                    ),
                },
            )
        if request.credential_proxy and request.credential_proxy.enabled:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail={
                    "code": SandboxErrorCodes.INVALID_PARAMETER,
                    "message": (
                        "credentialProxy.enabled cannot be used together with "
                        "extensions.poolRef because pooled pods are pre-created. "
                        "Disable credential proxy or use template mode."
                    ),
                },
            )

    def _ensure_image_auth_support(self, request: CreateSandboxRequest) -> None:
        """
        Validate image auth support for the current workload provider.

        Raises HTTP 400 if the provider does not support per-request image auth.
        """
        if request.image is None or request.image.auth is None:
            return
        if self.workload_provider.supports_image_auth():
            return
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "code": SandboxErrorCodes.INVALID_PARAMETER,
                "message": (
                    "image.auth is not supported by the current workload provider. "
                    "Use imagePullSecrets via Kubernetes ServiceAccount or sandbox template."
                ),
            },
        )

    def _ensure_secure_access_support(self, request: CreateSandboxRequest) -> None:
        """Validate that secure access can be enforced for the configured exposure mode."""
        if not request.secure_access:
            return
        if self.ingress_config and self.ingress_config.mode == INGRESS_MODE_GATEWAY:
            return
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "code": SandboxErrorCodes.INVALID_PARAMETER,
                "message": (
                    "secureAccess is currently supported only for Kubernetes sandboxes exposed "
                    "through ingress.mode='gateway'. Configure ingress gateway mode or disable secureAccess."
                ),
            },
        )

    def _ensure_pool_ref_exists(self, pool_ref: str) -> None:
        """Validate that the referenced Pool exists before creating a BatchSandbox."""
        try:
            pool = self.k8s_client.get_custom_object(
                group=OPENSANDBOX_API_GROUP,
                version=OPENSANDBOX_API_VERSION,
                namespace=self._resolve_namespace(),
                plural=POOL_PLURAL,
                name=pool_ref,
            )
        except Exception as e:
            logger.exception(f"Failed to validate poolRef {pool_ref}")
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail={
                    "code": SandboxErrorCodes.K8S_POOL_API_ERROR,
                    "message": f"Failed to validate pool '{pool_ref}': {str(e)}",
                },
            ) from e

        if pool is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail={
                    "code": SandboxErrorCodes.K8S_POOL_NOT_FOUND,
                    "message": f"Pool '{pool_ref}' not found.",
                },
            )

    def _ensure_pvc_volumes(
        self,
        volumes: list,
        sandbox_id: str,
        created_homes: Optional[list[tuple[str, str]]] = None,
    ) -> list[str]:
        """
        Ensure that PVC volumes exist before creating the workload.

        For each volume with a ``pvc`` backend, check whether the
        PersistentVolumeClaim already exists in the target namespace.
        If not, create it using the provisioning hints from the PVC model.
        Auto-created PVCs are labeled with ``opensandbox.io/volume-managed-by=server``
        and ``opensandbox.io/id=<sandbox_id>`` only when the caller opts into
        cleanup via ``deleteOnSandboxTermination=true`` — that label pair drives
        deletion in ``_cleanup_managed_pvcs``. Pre-existing PVCs and PVCs auto-
        created without the opt-in are never deleted by the server.

        Returns the list of claim names that were freshly created with the
        managed-by labels in this call. The caller uses this list to attach
        ``ownerReferences`` to the workload CR once it is created, so
        controller-driven CR deletion (TTL expiry, cascade delete) also
        garbage-collects the PVC. PVCs that were already present, opt-out
        PVCs, and PVCs we failed to create are excluded from the list.

        WM-36: ``created_homes``, when given, receives ``(name, uid)`` of every
        persistent (opt-out) PVC this call created. Such a claim is meant to
        outlive its sandboxes, so nothing deletes it with one -- but a claim the
        create itself made, for a sandbox that then never became ready, holds
        nothing of anyone, and the create returns no id it could later be found
        by. ``create_sandbox`` deletes exactly those, by uid, when it fails --
        while they still carry its ``provisional-for`` annotation, which any
        other create mounting the claim removes first (_adopt_provisional_claim). A
        ``createIfNotExists`` claim found still being deleted (the claim such a
        rollback just deleted, while its pod goes) is waited out and made again:
        no pod can start on a claim being deleted.

        Fails closed when the service account cannot read PVCs (403 on
        ``get``): the ownership pre-pass cannot run, and silently mounting a
        PVC labeled as managed by another sandbox would expose this sandbox
        to the owner's cleanup. Grant ``get`` on ``persistentvolumeclaims``
        — the stock Helm chart does so by default. A 403 on ``create`` that
        names an exceeded quota is raised as ``K8S_QUOTA_EXCEEDED`` (WM-42).
        Any other 403 there, a missing permission, is a 503 for an owned volume
        and without an owner still degrades to a warning (the kubelet will fail
        scheduling if the PVC truly doesn't exist).
        """
        from kubernetes.client import V1PersistentVolumeClaim, V1ObjectMeta
        from kubernetes.client import ApiException

        subject = self._required_owner()
        default_size = self.app_config.storage.volume_default_size

        # Multiple Volume entries may legitimately mount the same PVC at
        # different paths, but their provisioning flags must agree —
        # otherwise the first wins and a later opt-in leaks or a later
        # opt-out is unexpectedly deleted. Reject 400 up front before any
        # side effects.
        flags_by_claim: dict[str, tuple[bool, bool]] = {}
        for vol in volumes:
            if vol.pvc is None:
                continue
            key = (bool(vol.pvc.create_if_not_exists), bool(vol.pvc.delete_on_sandbox_termination))
            prior = flags_by_claim.setdefault(vol.pvc.claim_name, key)
            if prior != key:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail={
                        "code": SandboxErrorCodes.INVALID_PARAMETER,
                        "message": (
                            f"Conflicting provisioning flags for PVC '{vol.pvc.claim_name}': "
                            f"createIfNotExists/deleteOnSandboxTermination must match across all "
                            f"mounts of the same claim."
                        ),
                    },
                )

        # Pre-pass: check ownership on *every* PVC mount (not just the
        # create-if-not-exists subset). A request with
        # ``createIfNotExists=false`` that points at a PVC already labeled by
        # another sandbox would otherwise bypass the guard and risk having its
        # storage yanked when the owner's cleanup or ownerReference GC fires.
        # We cache the get_pvc result so the create loop below doesn't refetch.
        existing_cache: dict[str, Any] = {}
        resolved_aliases: set[str] = set()
        for vol in volumes:
            if vol.pvc is None:
                continue
            claim_name = vol.pvc.claim_name
            if claim_name in existing_cache:
                continue
            try:
                existing = self.k8s_client.get_pvc(self._resolve_namespace(), claim_name)
            except ApiException as e:
                if e.status == 403:
                    # Fail closed: without read access the ownership pre-pass
                    # cannot run, and silently mounting a PVC labeled as
                    # managed by another sandbox would expose this sandbox to
                    # the owner's cleanup or ownerReference GC. Refuse rather
                    # than degrade.
                    logger.error(
                        f"No RBAC permission to read PVC '{claim_name}'; "
                        f"cannot verify ownership and refusing to mount. "
                        f"Grant 'get' on 'persistentvolumeclaims' to enable."
                    )
                    raise HTTPException(
                        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                        detail={
                            "code": SandboxErrorCodes.K8S_API_ERROR,
                            "message": (
                                f"Cannot verify ownership of PVC '{claim_name}': "
                                f"server lacks 'get' on persistentvolumeclaims. "
                                f"Operator must grant the missing RBAC."
                            ),
                        },
                    ) from e
                raise
            # WM-29: a home a warm pod was claimed with answers to the name its owner's client
            # asked for through that name's anchor, not through its own name. The anchor wins
            # even over a claim that has the name itself: one can only exist beside a committed
            # anchor if a cold create raced the warm claim, and the warm home is the one the
            # name was reserved for. Also with the pool switched off, as long as
            # resolve_claimed_homes stays on.
            aliased = (
                self._resolve_home_alias(claim_name)
                if self.app_config.warm_pool.resolve_claimed_homes
                else None
            )
            if aliased is not None:
                claim_name = aliased.metadata.name
                vol.pvc.claim_name = claim_name
                existing = aliased
                resolved_aliases.add(claim_name)
            elif existing is not None and vol.pvc.create_if_not_exists and _is_terminating(existing):
                # WM-36: after the alias, which wins over a claim that has the name itself.
                existing = self._wait_for_pvc_gone(claim_name)
            if (
                existing is not None
                and ((getattr(existing.metadata, "labels", None) or {}).get(warm_pool.WARM_POOL_HOME_LABEL))
                and claim_name not in resolved_aliases
            ):
                # A warm pod's home is never mounted by naming it: unclaimed it belongs to
                # nobody yet, claimed it is reached only through its alias.
                raise HTTPException(status_code=404, detail="Volume not found")
            if subject is not None and existing is None and not vol.pvc.create_if_not_exists:
                raise HTTPException(status_code=404, detail="Volume not found")
            existing_cache[claim_name] = existing
            if existing is not None:
                self._reject_pvc_owned_by_other_sandbox(existing, claim_name, sandbox_id)
                self._adopt_provisional_claim(existing, claim_name, sandbox_id)

        managed_pvcs: list[str] = []
        seen_claims: set[str] = set()
        for vol in volumes:
            if vol.pvc is None or not vol.pvc.create_if_not_exists:
                continue
            claim_name = vol.pvc.claim_name
            if claim_name in seen_claims:
                continue
            seen_claims.add(claim_name)

            existing = existing_cache.get(claim_name)
            if existing is not None:
                # Ownership already validated by the pre-pass above.
                logger.debug(f"PVC '{claim_name}' already exists in namespace '{self._resolve_namespace()}'")
                continue

            storage = vol.pvc.storage or default_size
            access_modes = vol.pvc.access_modes or ["ReadWriteOnce"]
            storage_class = vol.pvc.storage_class  # None = cluster default

            is_managed = bool(vol.pvc.delete_on_sandbox_termination)
            pvc_labels: dict[str, str] = {}
            pvc_annotations: dict[str, str] = {}
            if subject is not None:
                pvc_annotations[SANDBOX_OWNER_SUBJECT_ANNOTATION] = subject
            if is_managed:
                pvc_labels[SANDBOX_MANAGED_VOLUMES_LABEL] = "server"
                pvc_labels[SANDBOX_ID_LABEL] = sandbox_id
            elif created_homes is not None:
                pvc_annotations[SANDBOX_PROVISIONAL_HOME_ANNOTATION] = sandbox_id

            pvc_body = V1PersistentVolumeClaim(
                metadata=V1ObjectMeta(
                    name=claim_name,
                    namespace=self._resolve_namespace(),
                    labels=pvc_labels or None,
                    annotations=pvc_annotations or None,
                ),
                spec={
                    "accessModes": access_modes,
                    "resources": {"requests": {"storage": storage}},
                },
            )
            if storage_class is not None:
                pvc_body.spec["storageClassName"] = storage_class

            try:
                created = self.k8s_client.create_pvc(self._resolve_namespace(), pvc_body)
                logger.info(
                    f"Auto-created PVC '{claim_name}' (size={storage}, class={storage_class or '<default>'}) "
                    f"in namespace '{self._resolve_namespace()}'"
                )
                if is_managed:
                    managed_pvcs.append(claim_name)
                elif created_homes is not None:
                    created_uid = getattr(getattr(created, "metadata", None), "uid", None)
                    if isinstance(created_uid, str) and created_uid:
                        # Without a uid the delete could not be held to this object; such a
                        # claim is left to the installation's reaper, as before.
                        created_homes.append((claim_name, created_uid))
            except ApiException as e:
                if e.status == 409:
                    # Race: another request created the PVC between our
                    # pre-pass and our create. The winner may have labeled it
                    # for a *different* sandbox; re-fetch and re-run the
                    # ownership guard before proceeding, otherwise we'd mount
                    # storage that another sandbox's cleanup can delete.
                    # Fail closed when the re-fetch itself fails — we cannot
                    # confirm ownership and silently proceeding risks the
                    # exact live-data-loss case the guard exists for.
                    try:
                        racer = self.k8s_client.get_pvc(self._resolve_namespace(), claim_name)
                    except Exception as fetch_ex:
                        logger.error(
                            f"PVC '{claim_name}' lost create race and the "
                            f"post-race ownership re-check failed: {fetch_ex}"
                        )
                        raise HTTPException(
                            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                            detail={
                                "code": SandboxErrorCodes.K8S_API_ERROR,
                                "message": (
                                    f"Could not verify ownership of concurrently-created PVC "
                                    f"'{claim_name}'; refusing to proceed. Retry the request."
                                ),
                            },
                        ) from fetch_ex
                    if racer is None:
                        # The race winner created the PVC and then deleted it
                        # again before our re-fetch (e.g. they hit their own
                        # provisioning failure and rolled back). Proceeding
                        # would let our workload reference a non-existent
                        # claim and fail readiness. Fail closed so the caller
                        # can retry; their retry's pre-pass will see the
                        # absent PVC and create it cleanly.
                        raise HTTPException(
                            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                            detail={
                                "code": SandboxErrorCodes.K8S_API_ERROR,
                                "message": (
                                    f"PVC '{claim_name}' was created concurrently and "
                                    f"then removed before we could verify it; refusing "
                                    f"to mount a missing claim. Retry the request."
                                ),
                            },
                        )
                    self._reject_pvc_owned_by_other_sandbox(racer, claim_name, sandbox_id)
                    # WM-36: the winner may yet fail and roll its claim back; take it first.
                    self._adopt_provisional_claim(racer, claim_name, sandbox_id)
                    # Don't add to managed_pvcs — whoever created it owns it.
                    logger.info(f"PVC '{claim_name}' was created concurrently, proceeding")
                elif e.status == 403:
                    # WM-42: no room for the volume is not a missing permission.
                    quota_error_message = _quota_rejection_message(e)
                    if quota_error_message:
                        raise _build_quota_exceeded_error(quota_error_message) from e
                    if subject is not None:
                        raise HTTPException(status_code=503, detail="Cannot provision an owned volume") from e
                    logger.warning(
                        f"No RBAC permission to create PVC '{claim_name}', skipping. "
                        "The PVC must be pre-created or RBAC must be updated."
                    )
                elif e.status in (400, 422):
                    # Invalid PVC spec from user-provided hints
                    # (e.g. accessModes, storage). These are client errors,
                    # not retryable server faults.
                    raise HTTPException(
                        status_code=status.HTTP_400_BAD_REQUEST,
                        detail={
                            "code": SandboxErrorCodes.INVALID_PARAMETER,
                            "message": f"Invalid PVC spec for '{claim_name}': {e.reason}",
                        },
                    ) from e
                else:
                    logger.error(f"Failed to create PVC '{claim_name}': {e}")
                    raise HTTPException(
                        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                        detail={
                            "code": SandboxErrorCodes.INTERNAL_ERROR,
                            "message": f"Failed to auto-create PVC '{claim_name}': {e.reason}",
                        },
                    ) from e
        return managed_pvcs

    def _resolve_home_alias(self, claim_name: str) -> Any:
        """The claimed warm home that answers to ``claim_name``, or None (WM-29), read from the
        name's anchor -- the one object a home name can have. A home still being claimed is not
        handed out: if that claim fails its home is deleted, and a sandbox mounting it then
        would lose its home underneath it."""
        namespace = self._resolve_namespace()
        home, state = warm_pool.resolve_anchor(self.k8s_client, namespace, claim_name)
        if home is None or state == "stale":
            return None
        if state != "committed":
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail={
                    "code": SandboxErrorCodes.K8S_API_ERROR,
                    "message": "This home is being prepared by another create; retry shortly.",
                },
            )
        return self.k8s_client.get_pvc(namespace, home)

    def _reject_pvc_owned_by_other_sandbox(
        self,
        pvc: Any,
        claim_name: str,
        sandbox_id: str,
    ) -> None:
        """Raise 409 if ``pvc`` is labeled as managed by a *different* sandbox.

        Letting a new sandbox mount a PVC owned by another would expose the
        new sandbox to the owner's cleanup (label sweep on delete, or
        ownerReference GC on TTL/cascade) yanking the storage out mid-run.
        Same-sandbox retries (matching id) and unlabeled user-managed PVCs
        are intentionally allowed.
        """
        meta = getattr(pvc, "metadata", None)
        subject = self._required_owner()
        if subject is not None:
            annotations = getattr(meta, "annotations", None) or {}
            if annotations.get(SANDBOX_OWNER_SUBJECT_ANNOTATION) != subject:
                raise HTTPException(status_code=404, detail="Volume not found")
        existing_labels = getattr(meta, "labels", None) or {}
        managed_by = existing_labels.get(SANDBOX_MANAGED_VOLUMES_LABEL)
        owner_id = existing_labels.get(SANDBOX_ID_LABEL)
        if managed_by == "server" and owner_id and owner_id != sandbox_id:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={
                    "code": SandboxErrorCodes.INVALID_PARAMETER,
                    "message": (
                        f"PVC '{claim_name}' is already managed by sandbox "
                        f"'{owner_id}' and cannot be auto-attached to a new "
                        f"sandbox; its owner's cleanup would delete the volume. "
                        f"Pre-create a user-managed PVC if you need to share storage."
                    ),
                },
            )

    def _attach_pvc_owner_references(
        self,
        claim_names: list[str],
        workload_info: dict,
    ) -> None:
        """
        Patch each PVC to set ``ownerReferences`` pointing at the just-created
        workload CR. K8s garbage collection then deletes the PVC whenever the
        CR is deleted — by ``delete_sandbox``, by TTL expiry handled in the
        controller, or by any other cascade.

        Best-effort: failures are logged but never propagate. The label-based
        ``_cleanup_managed_pvcs`` path remains as a fallback for the
        ``delete_sandbox`` API.
        """
        if not claim_names:
            return
        owner_uid = workload_info.get("uid")
        owner_name = workload_info.get("name")
        owner_api_version = workload_info.get("apiVersion")
        owner_kind = workload_info.get("kind")
        if not (owner_uid and owner_name and owner_api_version and owner_kind):
            logger.warning(
                "Workload provider did not return full owner reference info "
                "(name/uid/apiVersion/kind); skipping PVC ownerReference patch. "
                "PVC cleanup on controller-driven CR deletion may not run."
            )
            return

        owner_ref = {
            "apiVersion": owner_api_version,
            "kind": owner_kind,
            "name": owner_name,
            "uid": owner_uid,
            # blockOwnerDeletion=False so PVC delete failures don't stall the
            # CR delete; controller is the source of truth.
            "blockOwnerDeletion": False,
            # controller=False — we don't claim ownership semantics beyond GC.
            "controller": False,
        }
        patch_body = {"metadata": {"ownerReferences": [owner_ref]}}

        for name in claim_names:
            try:
                self.k8s_client.patch_pvc(self._resolve_namespace(), name, patch_body)
                logger.debug(
                    f"sandbox={owner_name} | attached ownerReference {owner_kind}/{owner_name} to PVC '{name}'"
                )
            except Exception as e:
                logger.warning(
                    f"sandbox={owner_name} | failed to attach ownerReference to PVC '{name}': {e}. "
                    f"Label-based cleanup on delete_sandbox will still run; "
                    f"controller-driven (TTL) cleanup may not."
                )

    async def _claim_warm(
        self, request: CreateSandboxRequest, subject: Optional[str]
    ) -> Optional[CreateSandboxResponse]:
        """Serve this create from the warm pool, or answer None and let it go cold (WM-29).

        None is every outcome but success: a create that does not match the pool, a home
        that already exists (a resumed chat mounts its own home, which only a cold pod can),
        an empty pool, or a claim that fails half-way -- whose pod is then deleted, never
        returned, and whose home is deleted with it.
        """
        cfg = self.app_config.warm_pool
        namespace = self._resolve_namespace()
        if cfg.namespace and namespace != cfg.namespace:
            return None
        reason = warm_pool.incompatibility(request, cfg)
        if reason is not None:
            logger.info(f"warm pool {cfg.name}: cold create, {reason}")
            return None
        claim_name = request.volumes[0].pvc.claim_name
        if await asyncio.to_thread(self.k8s_client.get_pvc, namespace, claim_name) is not None:
            return None
        home_of, _state = await asyncio.to_thread(warm_pool.resolve_anchor, self.k8s_client, namespace, claim_name)
        if home_of is not None:
            return None
        try:
            key = await asyncio.to_thread(warm_pool.egress_key, self.k8s_client, namespace, cfg)
        except warm_pool.ClaimFailed as exc:
            logger.warning(f"warm pool {cfg.name}: cold create, {exc}")
            return None

        # WM-33: a claim the pool cannot serve is not free. It waits the whole budget
        # (claim_timeout_seconds) for a pod that is not coming -- a refill takes seconds,
        # measured 6-8 s on stage -- and the pool controller starts extra pods for it, which
        # it deletes again once the claim is withdrawn. In a burst beyond the pool's size every
        # create after the first few paid that wait before even starting cold. So the Pool's
        # own count of ready, unallocated pods is read first, less this server's claims not
        # yet allocated (an allocated pod has already left that count); when nothing is left
        # the create goes cold at once. An unreadable Pool (None) asks the pool as before.
        # Another replica's claims are not counted: at worst they wait the budget, which is
        # where every claim was before.
        # A claim allocated while the read was in flight may or may not be in the count it
        # returns, so such a read is taken again once; if a second one overlaps an allocation
        # too, those are subtracted as if the count still held them.
        # Each read is bounded here as well as in the client: retries inside the client and a
        # busy thread pool are outside its request timeout. A read that runs out is unreadable.
        for _attempt in range(2):
            allocations_before = self._warm_allocations
            try:
                free = await asyncio.wait_for(
                    asyncio.to_thread(warm_pool.free_pods, self.k8s_client, namespace, cfg),
                    warm_pool.FREE_PODS_READ_TIMEOUT_SECONDS + 0.5,
                )
            except asyncio.TimeoutError:
                free = None
                break
            if self._warm_allocations == allocations_before:
                break
        taken = self._warm_claims_in_flight + (self._warm_allocations - allocations_before)
        if free is not None and free <= taken:
            logger.info(
                f"warm pool {cfg.name}: cold create, no free pod "
                f"(available={free}, claims in flight={taken})"
            )
            return None
        self._warm_claims_in_flight += 1
        reservation = {"held": True}

        def release() -> None:
            if reservation["held"]:
                reservation["held"] = False
                self._warm_claims_in_flight -= 1

        def allocated() -> None:
            if reservation["held"]:
                release()
                self._warm_allocations += 1

        try:
            return await self._claim_warm_pod(request, subject, cfg, namespace, claim_name, key, allocated)
        finally:
            # A claim that ends without a pod (failed, cancelled, out of budget) took none.
            release()

    async def _claim_warm_pod(
        self,
        request: CreateSandboxRequest,
        subject: Optional[str],
        cfg: Any,
        namespace: str,
        claim_name: str,
        key: str,
        allocated: Callable[[], None] = lambda: None,
    ) -> Optional[CreateSandboxResponse]:
        """The claim itself, once _claim_warm has decided the pool is worth asking (WM-29).
        ``allocated`` is called once a pod is handed to the claim (WM-33)."""
        began = time.monotonic()
        deadline = began + cfg.claim_timeout_seconds
        timeline: Dict[str, float] = {}

        def mark(step: str) -> None:
            timeline[step] = round((time.monotonic() - began) * 1000.0, 1)

        sandbox_id = self.generate_sandbox_id()
        created_at = datetime.now(timezone.utc)
        context = _build_create_workload_context(
            app_config=self.app_config,
            request=request,
            sandbox_id=sandbox_id,
            created_at=created_at,
            egress_token_factory=lambda: "",
            secure_access_token_factory=generate_secure_access_token,
            execd_access_token_factory=generate_execd_access_token,
        )
        tenant = get_current_tenant()
        if tenant is not None:
            context.labels[SANDBOX_TENANT_LABEL] = tenant.name
        apply_access_renew_extend_seconds_to_mapping(context.annotations, request.extensions)
        apply_extensions_to_mapping(context.annotations, request.extensions)
        if subject is not None:
            context.annotations[SANDBOX_OWNER_SUBJECT_ANNOTATION] = subject
        context.annotations.pop(SANDBOX_EGRESS_AUTH_TOKEN_METADATA_KEY, None)
        context.annotations[warm_pool.WARM_CLAIMED_ANNOTATION] = "true"
        execd_token = context.annotations[SANDBOX_EXECD_ACCESS_TOKEN_METADATA_KEY]
        provider = self.workload_provider
        # The claim is a BatchSandbox: warm_pool requires that provider (config validation).
        group, version, plural = "sandbox.opensandbox.io", "v1alpha1", "batchsandboxes"

        home_taken: Optional[str] = None
        pod_name = ""
        creating = asyncio.ensure_future(asyncio.to_thread(
            provider.create_warm_claim,
            batchsandbox_name=sandbox_id,
            namespace=namespace,
            labels=context.labels,
            annotations=context.annotations,
            pool_ref=cfg.name,
            expires_at=context.expires_at,
        ))
        try:
            await asyncio.shield(creating)
        except BaseException as exc:  # noqa: BLE001 - the cold path is the answer
            if not creating.done():
                # Cancelled while the create runs on in its thread: let it land first, or the
                # delete below finds nothing and the claim it then makes holds a pod for good.
                await asyncio.gather(creating, return_exceptions=True)
            # An error does not prove the object was not made: the API server can persist it
            # and lose the answer -- and a cancelled request leaves the create running in its
            # thread. Deleted by name either way (404 is the expected answer).
            logger.warning(f"warm pool {cfg.name}: cold create, the claim could not be made: {exc!r}")
            try:
                await asyncio.shield(asyncio.to_thread(
                    self.k8s_client.delete_custom_object,
                    group=group, version=version, namespace=namespace, plural=plural,
                    name=sandbox_id, grace_period_seconds=0,
                ))
            except Exception as cleanup:  # noqa: BLE001
                if getattr(cleanup, "status", None) != 404:
                    logger.error(f"warm pool: could not delete failed claim {sandbox_id}: {cleanup}")
            if not isinstance(exc, Exception):
                raise
            return None
        mark("created")
        try:
            pod_name, pod_ip = await warm_pool.wait_for_allocation(
                self.k8s_client, namespace, sandbox_id, deadline, group, version, plural
            )
            mark("allocated")
            allocated()
            pod = await asyncio.to_thread(self.k8s_client.read_pod, namespace, pod_name)
            labels = (pod.metadata.labels or {}) if pod is not None else {}
            if labels.get(warm_pool.WARM_POOL_POD_LABEL) != cfg.name:
                raise warm_pool.ClaimFailed(f"pod {pod_name} is not a pod of this pool")
            if labels.get(warm_pool.WARM_TEMPLATE_LABEL) != self._warm_revision():
                # Made from an older rendering: claiming it would give this create a pod it
                # did not ask for. It is deleted with the claim, which also rolls it out.
                raise warm_pool.ClaimFailed(f"pod {pod_name} predates the current pool template")
            pod_uid = pod.metadata.uid
            home = warm_pool.home_claim_name(pod, cfg)
            egress_token = warm_pool.derive_egress_token(key, pod_uid)
            seed = request.credential_proxy.seed.model_dump(mode="json") if request.credential_proxy.seed else None
            policy = request.network_policy.model_dump(by_alias=True, exclude_none=True)
            claimed_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")

            def remaining() -> float:
                left = deadline - time.monotonic()
                if left <= 0:
                    raise warm_pool.ClaimFailed("the claim ran out of its budget")
                return left

            async with httpx.AsyncClient(timeout=httpx.Timeout(remaining()), trust_env=False) as client:
                # Three independent writes at once -- and every one of them settled before
                # anything is judged: a failure must not be cleaned up while a sibling write
                # is still landing behind it.
                writes = asyncio.gather(
                    asyncio.to_thread(
                        self.k8s_client.patch_custom_object,
                        group, version, namespace, plural, sandbox_id,
                        {"metadata": {"annotations": {SANDBOX_EGRESS_AUTH_TOKEN_METADATA_KEY: egress_token}}},
                    ),
                    asyncio.to_thread(
                        warm_pool.take_home,
                        self.k8s_client, namespace, home, pod_uid, claim_name, subject, sandbox_id,
                        SANDBOX_OWNER_SUBJECT_ANNOTATION, claimed_at,
                    ),
                    # wait_for: httpx's timeout bounds each network phase, not a request, and
                    # this makes two requests -- the budget is a deadline, so it is enforced as one.
                    asyncio.wait_for(warm_pool.push_to_sidecar(client, pod_ip, egress_token, policy, seed), remaining()),
                    return_exceptions=True,
                )
                try:
                    results = await asyncio.shield(writes)
                except asyncio.CancelledError:
                    # Cancelling the wait does not stop the writes in their threads: let them
                    # land, so the cleanup below sees what they did, then go on being cancelled.
                    settled = await asyncio.gather(writes, return_exceptions=True)
                    if settled and not isinstance(settled[0], BaseException) and not isinstance(settled[0][1], BaseException):
                        home_taken = home
                    raise
                if not isinstance(results[1], BaseException):
                    home_taken = home
                for result in results:
                    if isinstance(result, BaseException):
                        raise result
                mark("pushed")
                remaining()
                await asyncio.wait_for(warm_pool.bind_execd(
                    client, pod_ip, sandbox_id, execd_token,
                    warm_pool.init_envs(context.sandbox_env), cfg,
                ), remaining())
                remaining()
                committing = asyncio.ensure_future(asyncio.to_thread(
                    warm_pool.commit_home, self.k8s_client, namespace, claim_name, sandbox_id
                ))
                try:
                    await asyncio.shield(committing)
                except asyncio.CancelledError:
                    # Let the commit land before the cleanup releases the name it commits.
                    await asyncio.gather(committing, return_exceptions=True)
                    raise
                mark("bound")
        except BaseException as exc:  # noqa: BLE001 - every failure goes cold, and leaves nothing
            # BaseException: a cancelled request (shutdown, a caller's timeout) holds a pod
            # and maybe a home just like a failed one, and nobody would ever learn their ids.
            if "sidecar refused" in str(exc):
                # Perhaps a rotated key: read it again for the next claim.
                warm_pool.forget_egress_key(namespace, cfg)
            logger.warning(
                f"warm pool {cfg.name}: claim of {pod_name or 'no pod'} for sandbox {sandbox_id} "
                f"failed after {timeline}: {str(exc) or type(exc).__name__}; deleting it and creating cold"
            )
            try:
                # By name, not through the provider's lookup: a claim made a moment ago may
                # not be in the informer yet, and a claim left behind holds a pod for good.
                await asyncio.to_thread(
                    self.k8s_client.delete_custom_object,
                    group=group, version=version, namespace=namespace, plural=plural,
                    name=sandbox_id, grace_period_seconds=0,
                )
            except Exception as cleanup:  # noqa: BLE001
                logger.error(f"warm pool: could not delete failed claim {sandbox_id}: {cleanup}")
            if home_taken is None and pod_name:
                # The patch may have landed even though another step failed; the label says.
                try:
                    pvc = await asyncio.to_thread(
                        self.k8s_client.get_pvc, namespace, f"{pod_name}-{cfg.home_volume_name}"
                    )
                    labels = (getattr(pvc, "metadata", None) and pvc.metadata.labels) or {}
                    if labels.get(warm_pool.HOME_ALIAS_LABEL):
                        home_taken = pvc.metadata.name
                except Exception:  # noqa: BLE001
                    pass
            if pod_name:
                try:
                    await asyncio.to_thread(
                        warm_pool.release_home_name, self.k8s_client, namespace, claim_name,
                        f"{pod_name}-{cfg.home_volume_name}",
                    )
                except Exception as cleanup:  # noqa: BLE001
                    logger.error(f"warm pool: could not release the home name of a failed claim: {cleanup}")
            if home_taken is not None:
                try:
                    await asyncio.to_thread(self.k8s_client.delete_pvc, namespace, home_taken)
                except Exception as cleanup:  # noqa: BLE001
                    logger.error(f"warm pool: could not delete the home {home_taken} of a failed claim: {cleanup}")
            if not isinstance(exc, Exception):
                raise
            return None

        logger.info(
            f"warm pool {cfg.name}: sandbox {sandbox_id} claimed pod {pod_name} "
            f"home={home_taken} timeline_ms={timeline}"
        )
        return CreateSandboxResponse(
            id=sandbox_id,
            status=SandboxStatus(
                state="Running",
                reason="WARM_POOL_CLAIMED",
                message=f"Claimed a warm pod in {timeline.get('bound', 0):.0f} ms",
                last_transition_at=created_at,
            ),
            created_at=created_at,
            expires_at=context.expires_at,
            metadata=request.metadata,
            extensions=extract_extensions_from_mapping(context.annotations),
            entrypoint=request.entrypoint,
            platform=request.platform,
        )

    async def create_sandbox(self, request: CreateSandboxRequest) -> CreateSandboxResponse:
        """
        Create a new sandbox using Kubernetes Pod.

        Wait for the Pod to be Running and have an IP address before returning.
        """
        subject = self._required_owner()
        if subject is not None:
            if request.template_id:
                raise HTTPException(status_code=400, detail="templateId is unavailable with owner enforcement")
            if any(volume.host is not None for volume in request.volumes or []):
                raise HTTPException(status_code=400, detail="Host-path volumes are not supported with owner enforcement")
            owner_label = self._owner_label(subject)
            metadata = dict(request.metadata or {})
            if "owner" in metadata and metadata["owner"] != owner_label:
                raise HTTPException(status_code=400, detail="Owner metadata must match authenticated subject")
            metadata["owner"] = owner_label
            request = request.model_copy(update={"metadata": metadata})
        pool_ref = (request.extensions or {}).get("poolRef", "").strip()
        has_pool_ref = bool(pool_ref)
        self._ensure_pool_mode_compatible(request, has_pool_ref)

        if not has_pool_ref:
            request = await resolve_sandbox_image_from_request(request, required_owner=subject)
            ensure_entrypoint(request.entrypoint or [])
        ensure_metadata_labels(request.metadata)
        ensure_platform_valid(request.platform)
        ensure_timeout_within_limit(
            request.timeout,
            self.app_config.server.max_sandbox_timeout_seconds,
        )
        self._ensure_secure_access_support(request)
        self._ensure_network_policy_support(request)
        self._ensure_image_auth_support(request)

        if request.extensions and warm_pool.WARM_CLAIMED_EXTENSION in request.extensions:
            # The server says whether a sandbox came from the pool; a caller cannot.
            extensions = dict(request.extensions)
            extensions.pop(warm_pool.WARM_CLAIMED_EXTENSION, None)
            request = request.model_copy(update={"extensions": extensions})
        if not has_pool_ref and warm_pool.wants_pool(request, self.app_config.warm_pool):
            claimed = await self._claim_warm(request, subject)
            if claimed is not None:
                return claimed

        sandbox_id = self.generate_sandbox_id()

        created_at = datetime.now(timezone.utc)

        # Tracks whether we have side effects (auto-created PVCs) that must
        # be swept by the finally clause if the request fails before returning.
        # Set eagerly *before* the call so a partial failure inside
        # _ensure_pvc_volumes (some PVCs created, others not) still triggers
        # cleanup of the ones we managed to label.
        managed_pvcs_may_exist = False
        # Set to True the moment ``create_workload`` returns; cleared only when
        # the workload is confirmed gone (success path, or rollback
        # ``delete_workload`` returns without raising). The ``finally`` clause
        # must not sweep PVCs while the CR is still alive — that would leave a
        # live workload referencing missing storage. Mirrors the semantics of
        # ``delete_sandbox`` which skips PVC cleanup unless the workload was
        # deleted (or already gone).
        workload_left_alive = False
        created_managed_pvcs: list[str] = []
        # WM-36: persistent claims this create made, deleted with it if it fails.
        created_homes: list[tuple[str, str]] = []
        try:
            context = _build_create_workload_context(
                app_config=self.app_config,
                request=request,
                sandbox_id=sandbox_id,
                created_at=created_at,
                egress_token_factory=generate_egress_token,
                secure_access_token_factory=generate_secure_access_token,
                execd_access_token_factory=(
                    generate_execd_access_token
                    # A pooled pod was started before this request and runs
                    # execd without a token; an annotation would claim one.
                    if self.app_config.runtime.execd_access_token and not has_pool_ref
                    else None
                ),
            )
            tenant = get_current_tenant()
            if tenant is not None:
                context.labels[SANDBOX_TENANT_LABEL] = tenant.name
            apply_access_renew_extend_seconds_to_mapping(context.annotations, request.extensions)
            apply_extensions_to_mapping(context.annotations, request.extensions)
            if subject is not None:
                context.annotations[SANDBOX_OWNER_SUBJECT_ANNOTATION] = subject

            ensure_volumes_valid(
                request.volumes,
                self.app_config.storage.allowed_host_paths,
            )

            # Reject poolRef + volumes here, before _ensure_pvc_volumes runs.
            # The provider also rejects this combination but raises
            # ``ValueError`` from create_workload after PVCs have been
            # auto-created and labeled — combined with the pessimistic
            # ``workload_left_alive`` flag the finally would then skip
            # cleanup, orphaning the labeled PVCs. Validating up-front means
            # no side effects happen before the 400 is raised.
            if request.volumes and has_pool_ref:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail={
                        "code": SandboxErrorCodes.INVALID_PARAMETER,
                        "message": (
                            "Pool mode (extensions.poolRef) does not support volumes. "
                            "Remove 'volumes' from the request or use template mode."
                        ),
                    },
                )

            if has_pool_ref and pool_ref != POOL_AUTO_ASSIGN_REF:
                await asyncio.to_thread(self._ensure_pool_ref_exists, pool_ref)

            if request.volumes:
                managed_pvcs_may_exist = True
                created_managed_pvcs = await asyncio.to_thread(
                    self._ensure_pvc_volumes, request.volumes, sandbox_id, created_homes
                )

            # Create the workload CR. Three failure modes drive PVC cleanup:
            #   1. ``ValueError`` — provider preflight rejection (poolRef+volumes,
            #      windows platform, etc.). By convention no CR has been
            #      touched, so the PVCs we just labeled are orphans we must
            #      sweep. Flag stays False; outer handler converts to 400.
            #   2. Other exception after partial CR creation — try rollback
            #      ``delete_workload``: on success the CR is gone, sweep PVCs;
            #      on failure the CR may still be alive with pods needing the
            #      PVCs, so flip the flag to skip the sweep.
            #   3. Success — flag becomes True so a subsequent
            #      ``_wait_for_sandbox_ready`` failure must rollback before
            #      sweeping (the existing inner try/except handles that).
            try:
                workload_info = await asyncio.to_thread(
                    self.workload_provider.create_workload,
                    sandbox_id=sandbox_id,
                    namespace=self._resolve_namespace(),
                    image_spec=request.image,
                    entrypoint=request.entrypoint,
                    env=context.sandbox_env,
                    resource_limits=context.resource_limits,
                    resource_requests=context.resource_requests or None,
                    labels=context.labels,
                    annotations=context.annotations or None,
                    expires_at=context.expires_at,
                    execd_image=self.execd_image,
                    extensions=request.extensions,
                    egress_settings=context.egress_settings,
                    volumes=request.volumes,
                    platform=request.platform,
                )
                workload_left_alive = True
            except ValueError:
                # Preflight failed; no CR. PVCs are safe to sweep.
                raise
            except Exception as create_ex:
                # A 403 quota admission rejection is terminal and deserves a
                # clean 4xx (not the generic 500 API_ERROR) — classify it up
                # front, roll back as below, then raise the mapped error.
                quota_error_message = _quota_rejection_message(create_ex)
                # CR may exist with partial state. Attempt rollback so the
                # ``finally`` can sweep PVCs cleanly. A 404 from the rollback
                # means the CR is already gone (e.g. the provider's own
                # internal rollback already deleted it before re-raising),
                # which is the same safe state as a successful delete —
                # treat it as success so PVCs are still swept.
                try:
                    await asyncio.to_thread(
                        self.workload_provider.delete_workload,
                        sandbox_id,
                        self._resolve_namespace(),
                    )
                    logger.info(
                        f"Rolled back partial workload for sandbox {sandbox_id} "
                        f"after create_workload failure: {create_ex}"
                    )
                except Exception as rb_ex:
                    if _is_not_found_error(rb_ex):
                        logger.info(
                            f"Rollback found no workload for sandbox {sandbox_id} "
                            f"(already gone); treating as deleted. create_ex={create_ex}"
                        )
                    else:
                        # Rollback failed; CR might still be alive. Be defensive:
                        # skip PVC sweep so we don't yank storage from a live
                        # workload. The user's eventual ``delete_sandbox`` will
                        # 404 or succeed, and *that* path will sweep PVCs.
                        workload_left_alive = True
                        logger.error(
                            f"sandbox={sandbox_id} | create_workload raised and rollback "
                            f"delete_workload also failed; managed PVCs will be left for "
                            f"the next delete_sandbox to sweep. create_ex={create_ex}, "
                            f"rollback_ex={rb_ex}"
                        )
                if quota_error_message:
                    raise _build_quota_exceeded_error(quota_error_message)
                raise

            logger.info(
                f"Created sandbox: id={sandbox_id}, workload={workload_info.get('name')}"
            )

            # Attach ownerReferences so K8s GC removes PVCs whenever the CR is
            # deleted — including TTL expiry handled by the controller, which
            # never invokes our delete_sandbox API and so bypasses
            # _cleanup_managed_pvcs.
            await asyncio.to_thread(
                self._attach_pvc_owner_references,
                created_managed_pvcs,
                workload_info,
            )

            try:
                kubernetes_config = self.app_config.kubernetes
                assert kubernetes_config is not None
                workload = await self._wait_for_sandbox_ready(
                    sandbox_id=sandbox_id,
                    timeout_seconds=kubernetes_config.sandbox_create_timeout_seconds,
                    poll_interval_seconds=kubernetes_config.sandbox_create_poll_interval_seconds,
                    pool_acquisition_timeout_seconds=kubernetes_config.pool_acquisition_timeout_seconds,
                )
                
                status_info = _normalize_create_status(
                    self.workload_provider.get_status(workload)
                )
                effective_platform = _extract_platform_from_workload(workload)
                if isinstance(workload, dict):
                    annotations = workload.get("metadata", {}).get("annotations") or {}
                else:
                    md = getattr(workload, "metadata", None)
                    raw_ann = getattr(md, "annotations", None) if md else None
                    annotations = raw_ann if isinstance(raw_ann, dict) else {}

                response = CreateSandboxResponse(
                    id=sandbox_id,
                    status=SandboxStatus(
                        state=status_info["state"],
                        reason=status_info["reason"],
                        message=status_info["message"],
                        last_transition_at=status_info["last_transition_at"],
                    ),
                    created_at=created_at,
                    expires_at=context.expires_at,
                    metadata=request.metadata,
                    extensions=extract_extensions_from_mapping(annotations),
                    entrypoint=request.entrypoint,
                    platform=effective_platform or request.platform,
                )
                # Reached success — the caller now owns the sandbox lifecycle
                # and any PVCs we created. delete_sandbox is responsible for
                # the eventual cleanup.
                managed_pvcs_may_exist = False
                await asyncio.to_thread(self._release_provisional_claims, created_homes, sandbox_id)
                workload_left_alive = False
                return response

            except HTTPException as e:
                try:
                    logger.error(f"Creation failed, cleaning up sandbox {sandbox_id}: {e}")
                    await asyncio.to_thread(
                        self.workload_provider.delete_workload,
                        sandbox_id,
                        self._resolve_namespace(),
                    )
                    workload_left_alive = False
                except Exception as cleanup_ex:
                    # 404 means the CR is already gone (e.g. controller deleted
                    # it on TTL expiry while we were waiting) — that's the same
                    # safe state as a successful rollback, so allow the PVC
                    # sweep to proceed.
                    if _is_not_found_error(cleanup_ex):
                        workload_left_alive = False
                        logger.info(
                            f"Cleanup found no workload for sandbox {sandbox_id} "
                            f"(already gone); treating as deleted"
                        )
                    else:
                        logger.error(f"Failed to cleanup sandbox {sandbox_id}", exc_info=cleanup_ex)
                raise

        except HTTPException:
            raise
        except ValueError as e:
            logger.error(f"Invalid parameters for sandbox creation: {e}")
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail={
                    "code": SandboxErrorCodes.INVALID_PARAMETER,
                    "message": str(e),
                },
            ) from e
        except Exception as e:
            if _is_namespace_not_found(e):
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail={
                        "code": SandboxErrorCodes.INVALID_PARAMETER,
                        "message": f"Namespace not found: {e}",
                    },
                ) from e
            logger.error(f"Error creating sandbox: {e}")
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail={
                    "code": SandboxErrorCodes.K8S_API_ERROR,
                    "message": f"Failed to create sandbox: {str(e)}",
                },
            ) from e
        finally:
            if managed_pvcs_may_exist:
                if workload_left_alive:
                    # The CR may still be in the cluster, possibly with pods
                    # that need the PVCs. Skip the sweep so we don't yank
                    # storage from a live workload. The user's subsequent
                    # ``delete_sandbox`` is the recovery path: if it succeeds
                    # or 404s, the label-sweep there reclaims the PVCs. We
                    # cannot assume ownerReference GC will help — when this
                    # path is hit on a ``create_workload`` failure the
                    # ownerReferences were never attached.
                    logger.warning(
                        f"sandbox={sandbox_id} | skipping managed-PVC cleanup: "
                        f"workload rollback did not confirm deletion; "
                        f"PVCs will be reclaimed by the next delete_sandbox call"
                    )
                else:
                    # Best-effort: the caller can't sweep these because the create
                    # API returned no sandbox id. _cleanup_managed_pvcs is scoped
                    # to PVCs labeled with this sandbox_id, so it can't touch
                    # anything else. Offload — the sync list+delete loop would
                    # otherwise stall the event loop when the API server is
                    # slow or several PVCs need sweeping.
                    await asyncio.to_thread(self._cleanup_managed_pvcs, sandbox_id)
                    await asyncio.to_thread(self._delete_created_homes, created_homes, sandbox_id)

    def get_sandbox(self, sandbox_id: str) -> Sandbox:
        try:
            ns = self._resolve_namespace_for_lookup(sandbox_id)
            workload = _get_owned_workload_or_404(
                self.workload_provider,
                ns,
                sandbox_id,
                required_subject=self._required_owner(),
            )
            return _build_sandbox_from_workload(workload, self.workload_provider)

        except HTTPException:
            raise
        except Exception as e:
            logger.error(f"Error getting sandbox {sandbox_id}: {e}")
            raise _build_k8s_api_error("get sandbox", e) from e

    def list_sandbox_objects(self) -> list[Sandbox]:
        workloads = self.workload_provider.list_workloads(
            namespace=self._resolve_namespace(),
            label_selector=SANDBOX_ID_LABEL,
        )
        tenant_subject = self._required_owner()
        return [
            _build_sandbox_from_workload(workload, self.workload_provider)
            for workload in workloads
            if _visible_to_current_tenant(workload, required_subject=tenant_subject)
        ]

    def list_sandboxes(self, request: ListSandboxesRequest) -> ListSandboxesResponse:
        try:
            return _build_list_sandboxes_response(self.list_sandbox_objects(), request)

        except HTTPException:
            raise
            
        except Exception as e:
            logger.error(f"Error listing sandboxes: {e}")
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail={
                    "code": SandboxErrorCodes.K8S_API_ERROR,
                    "message": f"Failed to list sandboxes: {str(e)}",
                },
            ) from e
    
    def delete_sandbox(self, sandbox_id: str) -> None:
        ns = self._resolve_namespace()
        if get_current_tenant() is not None:
            # Ownership 404 must not enter the handler below: that path treats
            # 404 as "workload gone" and sweeps still-live managed PVCs.
            _get_owned_workload_or_404(
                self.workload_provider, ns, sandbox_id,
                required_subject=self._required_owner(),
            )
        try:
            _delete_workload_or_404(
                self.workload_provider,
                ns,
                sandbox_id,
            )
            logger.info(f"Deleted sandbox: {sandbox_id}")
        except HTTPException as e:
            # Workload not found (404) still triggers managed-PVC cleanup so a
            # retry can sweep orphans; other errors leave the workload in place,
            # so we must not delete its PVCs.
            if e.status_code == status.HTTP_404_NOT_FOUND:
                self._cleanup_managed_pvcs(sandbox_id)
            raise
        except Exception as e:
            logger.error(f"Error deleting sandbox {sandbox_id}: {e}")
            raise _build_k8s_api_error("delete sandbox", e) from e

        self._cleanup_managed_pvcs(sandbox_id)

    def _cleanup_managed_pvcs(self, sandbox_id: str) -> None:
        """
        Delete PVCs that were auto-created for this sandbox.

        Only PVCs labeled with ``opensandbox.io/volume-managed-by=server`` and
        ``opensandbox.io/id=<sandbox_id>`` are removed; user-managed PVCs are
        never touched. Errors are logged but never propagate — workload
        deletion has already succeeded and PVC cleanup is best-effort.

        Runs after workload deletion so the kubelet has dropped the
        ``kubernetes.io/pvc-protection`` finalizer; otherwise the PVC would
        stay in the ``Terminating`` state until pod teardown completes
        (Kubernetes handles that case correctly, but immediate removal is
        cleaner when the pod is already gone).
        """
        from kubernetes.client import ApiException

        subject = self._required_owner()
        selector = (
            f"{SANDBOX_MANAGED_VOLUMES_LABEL}=server,"
            f"{SANDBOX_ID_LABEL}={sandbox_id}"
        )
        try:
            pvcs = self.k8s_client.list_pvcs(self._resolve_namespace(), label_selector=selector)
        except ApiException as e:
            if e.status == 403:
                logger.debug(
                    f"No RBAC permission to list PVCs, skipping managed-PVC cleanup for sandbox {sandbox_id}"
                )
                return
            logger.warning(
                f"Failed to list managed PVCs for sandbox {sandbox_id}: {e}"
            )
            return
        except Exception as e:
            logger.warning(
                f"Failed to list managed PVCs for sandbox {sandbox_id}: {e}"
            )
            return

        for pvc in pvcs:
            metadata = getattr(pvc, "metadata", None)
            if subject is not None:
                annotations = getattr(metadata, "annotations", None) or {}
                if annotations.get(SANDBOX_OWNER_SUBJECT_ANNOTATION) != subject:
                    continue
            name = getattr(metadata, "name", None) if metadata is not None else None
            if not name:
                continue
            try:
                self.k8s_client.delete_pvc(self._resolve_namespace(), name)
                logger.info(
                    f"sandbox={sandbox_id} | deleted managed PVC '{name}' in namespace '{self._resolve_namespace()}'"
                )
            except ApiException as e:
                if e.status == 403:
                    logger.warning(
                        f"sandbox={sandbox_id} | no RBAC permission to delete PVC '{name}', skipping"
                    )
                    return  # Same SA — no point trying the rest
                logger.warning(
                    f"sandbox={sandbox_id} | failed to delete managed PVC '{name}': {e}"
                )
            except Exception as e:
                logger.warning(
                    f"sandbox={sandbox_id} | failed to delete managed PVC '{name}': {e}"
                )

    def _wait_for_pvc_gone(self, claim_name: str) -> Any:
        """WM-36: wait for a claim being deleted to be gone, and answer None; or answer the
        claim that replaced it, if one was made meanwhile. Still there when the wait is over is
        a 503 to retry: mounting it would only time out, since no pod starts on such a claim."""
        namespace = self._resolve_namespace()
        deadline = time.monotonic() + _TERMINATING_PVC_WAIT_SECONDS
        logger.info(f"PVC '{claim_name}' is being deleted; waiting for it to go before making it again")
        while True:
            current = self.k8s_client.get_pvc(namespace, claim_name)
            if current is None or not _is_terminating(current):
                return current
            if time.monotonic() >= deadline:
                raise HTTPException(
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                    detail={
                        "code": SandboxErrorCodes.K8S_API_ERROR,
                        "message": (
                            f"PVC '{claim_name}' is still being deleted after "
                            f"{_TERMINATING_PVC_WAIT_SECONDS:.0f}s; retry the request."
                        ),
                    },
                )
            time.sleep(_TERMINATING_PVC_POLL_SECONDS)

    def _provisional_ops(self, sandbox_id: str, resource_version: Any = None) -> list[dict[str, Any]]:
        path = "/metadata/annotations/" + SANDBOX_PROVISIONAL_HOME_ANNOTATION.replace("~", "~0").replace("/", "~1")
        ops: list[dict[str, Any]] = []
        if isinstance(resource_version, str) and resource_version:
            # Unchanged since it was read -- above all, not since deleted: a claim a finalizer
            # holds after its DELETE is still patchable, and its annotation still there.
            ops.append({"op": "test", "path": "/metadata/resourceVersion", "value": resource_version})
        return ops + [{"op": "test", "path": path, "value": sandbox_id}, {"op": "remove", "path": path}]

    def _adopt_provisional_claim(self, existing: Any, claim_name: str, sandbox_id: str) -> None:
        """WM-36: a claim another create made and has not yet succeeded with is taken from it
        before this create mounts it, so that create's rollback no longer deletes it.

        The removal tests the value it removes, and the rollback deletes at the
        resourceVersion it read: whichever lands second is refused, so a claim is never both
        mounted here and deleted there. A claim already gone or being deleted (the rollback
        won) is a 503 to retry, which then makes it again.
        """
        annotations = getattr(getattr(existing, "metadata", None), "annotations", None) or {}
        creator = annotations.get(SANDBOX_PROVISIONAL_HOME_ANNOTATION)
        if not isinstance(creator, str) or not creator or creator == sandbox_id:
            return
        namespace = self._resolve_namespace()
        patch_error: Optional[Exception] = None
        if _is_terminating(existing):
            current = existing
        else:
            try:
                self.k8s_client.patch_pvc_json(
                    namespace,
                    claim_name,
                    self._provisional_ops(creator, getattr(existing.metadata, "resource_version", None)),
                )
                return
            except Exception as e:  # noqa: BLE001 - decided below from what the claim is now
                patch_error = e
            current = self.k8s_client.get_pvc(namespace, claim_name)
        current_annotations = getattr(getattr(current, "metadata", None), "annotations", None) or {}
        if (
            current is not None
            and not _is_terminating(current)
            and getattr(current.metadata, "uid", None) == getattr(existing.metadata, "uid", None)
            and SANDBOX_PROVISIONAL_HOME_ANNOTATION not in current_annotations
        ):
            return  # another create took it first, or its creator succeeded: no longer deletable
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={
                "code": SandboxErrorCodes.K8S_API_ERROR,
                "message": (
                    f"PVC '{claim_name}' is being provisioned or rolled back by another create; "
                    f"retry the request."
                ),
            },
        ) from patch_error

    def _release_provisional_claims(self, homes: list[tuple[str, str]], sandbox_id: str) -> None:
        """WM-36: the create succeeded; the claims it made are ordinary persistent claims now.
        Best-effort: a marker left behind is removed by the next create that mounts the claim,
        and only this sandbox's own failed create would ever act on it."""
        namespace = self._resolve_namespace()
        for name, _uid in homes:
            try:
                self.k8s_client.patch_pvc_json(namespace, name, self._provisional_ops(sandbox_id))
            except Exception as e:  # noqa: BLE001
                logger.warning(f"sandbox={sandbox_id} | could not clear the provisional mark on PVC '{name}': {e}")

    def _delete_created_homes(self, homes: list[tuple[str, str]], sandbox_id: str) -> None:
        """WM-36: delete the persistent claims a failed create made, once its workload is gone.

        Only what this create made and nobody has taken since: the claim must still have the
        uid it was created with and still carry this create's ``provisional-for`` annotation,
        which every other create mounting it removes first (_adopt_provisional_claim). The
        delete is held to the uid and resourceVersion just read, so a claim taken between the
        read and the delete is refused by the API server rather than deleted. A claim that
        cannot be read or deleted is left, as before this, to the installation's reaper.
        Best-effort; never raises.
        """
        namespace = self._resolve_namespace()
        for name, uid in homes:
            try:
                current = self.k8s_client.get_pvc(namespace, name)
                meta = getattr(current, "metadata", None)
                annotations = getattr(meta, "annotations", None) or {}
                if current is None or getattr(meta, "uid", None) != uid:
                    continue
                if annotations.get(SANDBOX_PROVISIONAL_HOME_ANNOTATION) != sandbox_id:
                    logger.info(
                        f"sandbox={sandbox_id} | not deleting PVC '{name}' this failed create made: "
                        f"another create has taken it"
                    )
                    continue
                version = getattr(meta, "resource_version", None)
                self.k8s_client.delete_pvc(
                    namespace, name, uid=uid, resource_version=version if isinstance(version, str) else None
                )
                logger.info(f"sandbox={sandbox_id} | deleted PVC '{name}' made by this failed create")
            except Exception as e:  # noqa: BLE001
                logger.warning(
                    f"sandbox={sandbox_id} | could not delete PVC '{name}' made by this failed create: {e}"
                )

    def pause_sandbox(self, sandbox_id: str) -> None:
        try:
            ns = self._resolve_namespace()
            if get_current_tenant() is not None:
                _get_owned_workload_or_404(
                    self.workload_provider, ns, sandbox_id,
                    required_subject=self._required_owner(),
                )
            self.workload_provider.pause_sandbox(sandbox_id, ns)
        except HTTPException:
            raise
        except NotImplementedError:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail={
                    "code": SandboxErrorCodes.INVALID_STATE,
                    "message": "Pause is not supported for this sandbox type",
                },
            )
        except ValueError as e:
            msg = str(e)
            if "not found" in msg:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail={
                        "code": SandboxErrorCodes.K8S_SANDBOX_NOT_FOUND,
                        "message": msg,
                    },
                )
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={
                    "code": SandboxErrorCodes.INVALID_STATE,
                    "message": msg,
                },
            )
        except Exception as e:
            logger.error(f"Failed to pause sandbox {sandbox_id}: {e}")
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail={
                    "code": SandboxErrorCodes.K8S_API_ERROR,
                    "message": f"Failed to pause sandbox: {e}",
                },
            )

    def resume_sandbox(self, sandbox_id: str) -> None:
        try:
            ns = self._resolve_namespace()
            if get_current_tenant() is not None:
                _get_owned_workload_or_404(
                    self.workload_provider, ns, sandbox_id,
                    required_subject=self._required_owner(),
                )
            self.workload_provider.resume_sandbox(sandbox_id, ns)
        except HTTPException:
            raise
        except NotImplementedError:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail={
                    "code": SandboxErrorCodes.INVALID_STATE,
                    "message": "Resume is not supported for this sandbox type",
                },
            )
        except ValueError as e:
            msg = str(e)
            if "not found" in msg:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail={
                        "code": SandboxErrorCodes.K8S_SANDBOX_NOT_FOUND,
                        "message": msg,
                    },
                )
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={
                    "code": SandboxErrorCodes.INVALID_STATE,
                    "message": msg,
                },
            )
        except Exception as e:
            logger.error(f"Failed to resume sandbox {sandbox_id}: {e}")
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail={
                    "code": SandboxErrorCodes.K8S_API_ERROR,
                    "message": f"Failed to resume sandbox: {e}",
                },
            )

    def get_access_renew_extend_seconds(self, sandbox_id: str) -> Optional[int]:
        ns = self._resolve_namespace_for_lookup(sandbox_id)
        workload = self.workload_provider.get_workload(
            sandbox_id=sandbox_id,
            namespace=ns,
        )
        if not workload:
            return None
        _enforce_tenant_ownership(
            workload, sandbox_id, required_subject=self._required_owner()
        )
        if isinstance(workload, dict):
            annotations = workload.get("metadata", {}).get("annotations") or {}
        else:
            md = getattr(workload, "metadata", None)
            raw_ann = getattr(md, "annotations", None) if md else None
            annotations = raw_ann if isinstance(raw_ann, dict) else {}
        raw = annotations.get(ACCESS_RENEW_EXTEND_SECONDS_METADATA_KEY)
        if raw is None or not str(raw).strip():
            return None
        try:
            return int(str(raw).strip())
        except ValueError:
            return None

    def renew_expiration(
        self,
        sandbox_id: str,
        request: RenewSandboxExpirationRequest,
    ) -> RenewSandboxExpirationResponse:
        """
        Renew sandbox expiration time.

        Updates both the BatchSandbox spec.expireTime and label for consistency.
        """
        new_expiration = ensure_future_expiration(request.expires_at)

        try:
            ns = self._resolve_namespace_for_lookup(sandbox_id)
            workload = _get_owned_workload_or_404(
                self.workload_provider,
                ns,
                sandbox_id,
                required_subject=self._required_owner(),
            )

            current_expiration = self.workload_provider.get_expiration(workload)
            if current_expiration is None:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail={
                        "code": SandboxErrorCodes.INVALID_EXPIRATION,
                        "message": f"Sandbox {sandbox_id} does not have automatic expiration enabled.",
                    },
                )

            self.workload_provider.update_expiration(
                sandbox_id=sandbox_id,
                namespace=ns,
                expires_at=new_expiration,
            )
            
            logger.info(
                f"Renewed sandbox {sandbox_id} expiration to {new_expiration}"
            )
            
            return RenewSandboxExpirationResponse(
                expires_at=new_expiration
            )
            
        except HTTPException:
            raise
        except Exception as e:
            logger.error(f"Error renewing expiration for {sandbox_id}: {e}")
            raise _build_k8s_api_error("renew expiration", e) from e

    def patch_sandbox_metadata(self, sandbox_id: str, patch: PatchSandboxMetadataRequest) -> Sandbox:
        """Patch sandbox metadata via JSON Merge Patch (RFC 7396). Does not restart the sandbox."""
        workload = _get_owned_workload_or_404(
            self.workload_provider,
            self._resolve_namespace(),
            sandbox_id,
            required_subject=self._required_owner(),
        )

        subject = self._required_owner()
        if subject is not None and "owner" in patch and patch["owner"] != self._owner_label(subject):
            raise HTTPException(status_code=400, detail="Owner metadata is immutable")

        if isinstance(workload, dict):
            labels = dict(workload.get("metadata", {}).get("labels") or {})
            name = workload["metadata"]["name"]
        else:
            labels = dict(getattr(workload.metadata, "labels", None) or {})
            name = workload.metadata.name

        new_labels = self._apply_metadata_patch(labels, patch)

        # JSON merge patch (RFC 7396) on metadata.labels treats keys absent
        # from the body as kept. To delete a label we must send the key with
        # an explicit null. Build the merge body from the desired final labels
        # plus null markers for keys removed by this patch.
        label_patch: Dict[str, Optional[str]] = dict(new_labels)
        for key, value in patch.items():
            if value is None:
                label_patch[key] = None

        try:
            updated = self.workload_provider.patch_labels(
                name=name,
                namespace=self._resolve_namespace(),
                labels=label_patch,
            )
        except Exception as e:
            logger.error(f"Error patching labels for sandbox {sandbox_id}: {e}")
            raise _build_k8s_api_error("patch sandbox labels", e) from e

        return _build_sandbox_from_workload(updated, self.workload_provider)

    def get_endpoint(
        self,
        sandbox_id: str,
        port: int,
        resolve_internal: bool = False,
        expires: Optional[int] = None,
        use_proxy_host: bool = False,
    ) -> Endpoint:
        """
        Get sandbox access endpoint.

        Args:
            resolve_internal: If True, bypass ingress and return the provider's
                internal workload endpoint for use by the server-side proxy.
            expires: Unix epoch seconds for a signed route token.
                Requires ingress gateway mode with secure_access keys configured.
            use_proxy_host: Accepted for interface consistency with the Docker
                runtime. The Kubernetes runtime currently ignores it.

        Raises:
            HTTPException: If endpoint not available or signed routes unsupported
        """
        self.validate_port(port)

        if expires is not None:
            if expires < 0:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail={
                        "code": SandboxErrorCodes.INVALID_PARAMETER,
                        "message": "expires must be a non-negative Unix timestamp (uint64).",
                    },
                )
            now = int(time.time())
            if expires <= now:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail={
                        "code": SandboxErrorCodes.INVALID_PARAMETER,
                        "message": f"expires ({expires}) must be greater than current time ({now}).",
                    },
                )
            if expires > 18446744073709551615:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail={
                        "code": SandboxErrorCodes.INVALID_PARAMETER,
                        "message": "expires exceeds uint64 maximum value.",
                    },
                )

        try:
            ns = self._resolve_namespace_for_lookup(sandbox_id)
            workload = _get_owned_workload_or_404(
                self.workload_provider,
                ns,
                sandbox_id,
                required_subject=self._required_owner(),
            )


            if expires is not None:
                endpoint = self._build_signed_endpoint(sandbox_id, port, expires)
            elif resolve_internal:
                endpoint = self.workload_provider.get_internal_endpoint(
                    workload, port, sandbox_id
                )
            else:
                endpoint = self.workload_provider.get_endpoint_info(workload, port, sandbox_id)

            if not endpoint:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail={
                        "code": SandboxErrorCodes.K8S_POD_IP_NOT_AVAILABLE,
                        "message": "Pod IP is not yet available. The Pod may still be starting.",
                    },
                )
            if expires is None:
                _attach_secure_access_headers(endpoint, workload)
            _attach_egress_auth_headers(endpoint, workload, port)
            _attach_execd_access_headers(endpoint, workload, port)
            return endpoint

        except HTTPException:
            raise
        except Exception as e:
            logger.error(f"Error getting endpoint for {sandbox_id}:{port}: {e}")
            raise _build_k8s_api_error("get endpoint", e) from e

    def _build_signed_endpoint(self, sandbox_id: str, port: int, expires: int) -> Endpoint:
        """Build a signed ingress endpoint per OSEP-0011."""
        secure_cfg = self._get_secure_access_config()

        expires_b36 = encode_expires_b36(expires)
        secret = secure_cfg.get_active_secret_bytes()
        active_key = secure_cfg.active_key
        canonical = build_canonical_bytes(sandbox_id, port, expires_b36)
        signature = compute_signature(secret, active_key, canonical)

        endpoint = format_ingress_endpoint(
            self.ingress_config, sandbox_id, port,
            expires_b36=expires_b36, signature=signature,
        )
        if endpoint is None:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail={
                    "code": SandboxErrorCodes.INVALID_PARAMETER,
                    "message": (
                        "Signed routes are only available when ingress is in gateway mode. "
                        "Configure ingress gateway or omit the expires parameter."
                    ),
                },
            )
        return endpoint

    def _get_secure_access_config(self) -> SecureAccessConfig:
        """Return the secure_access config or raise 400 if not configured."""
        if not self.ingress_config or self.ingress_config.mode != INGRESS_MODE_GATEWAY:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail={
                    "code": SandboxErrorCodes.INVALID_PARAMETER,
                    "message": (
                        "Signed routes require ingress.mode = 'gateway'. "
                        "Configure ingress gateway or omit the expires parameter."
                    ),
                },
            )
        secure = self.ingress_config.secure_access
        if secure is None:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail={
                    "code": SandboxErrorCodes.INVALID_PARAMETER,
                    "message": (
                        "Signed routes require ingress.secure_access to be configured "
                        "with signing keys. Configure secure_access or omit the expires parameter."
                    ),
                },
            )
        return secure
