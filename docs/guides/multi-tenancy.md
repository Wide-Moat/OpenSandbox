---
title: Multi-Tenancy
description: Isolate sandbox workloads across Kubernetes namespaces with per-tenant API keys and automatic namespace routing.
---

# Multi-Tenancy

Multi-tenancy enables a single OpenSandbox Server deployment to serve multiple independent consumers, each isolated in its own Kubernetes namespace. Each tenant gets dedicated API key(s), and all sandbox lifecycle operations (create, list, get, delete) are automatically scoped to the tenant's namespace.

## Requirements

- `opensandbox-server` >= 0.2.2
- Kubernetes runtime (`runtime.type = "kubernetes"` in `server.toml`)
- One Kubernetes namespace per tenant, **pre-created by a cluster admin**
- Default Helm chart RBAC (already includes ClusterRole with cross-namespace access)

::: tip Proxy routes in multi-tenant mode
Unlike single-tenant mode, proxy routes require `OPEN-SANDBOX-API-KEY` when multi-tenancy is enabled. Ensure clients include the header for proxy requests.
:::

::: warning Docker not supported
Multi-tenancy requires Kubernetes namespace isolation. If `runtime.type = "docker"` is configured and tenants are enabled, the server refuses to start with a fatal error.
:::

## How It Works

```
Request with OPEN-SANDBOX-API-KEY header
       │
       ├── Tenant provider configured?
       │       ├── YES → lookup key in tenant provider
       │       │       ├── found  → inject tenant context, route to tenant namespace
       │       │       └── not found → 401 Unauthorized
       │       └── NO  → validate against server.api_key (single-tenant legacy)
```

When multi-tenancy is active:

1. Auth middleware resolves the API key to a `TenantEntry` via the configured provider.
2. The tenant's namespace is injected into a request-scoped `ContextVar`.
3. Sandbox lifecycle operations (create/list/get/delete) use the resolved namespace.
4. List operations only return sandboxes within the authenticated tenant's namespace.
5. Proxy routes (`/sandboxes/{id}/proxy/...`) also require `OPEN-SANDBOX-API-KEY` in multi-tenant mode.
6. Create stamps `opensandbox.io/tenant=<name>` on the workload. When several tenants share one namespace, list/get/delete/proxy hide other tenants' labeled sandboxes (`404`). Unlabeled legacy sandboxes stay visible until they expire.

## Configuration

Multi-tenancy is enabled by adding a `[tenants]` section to `server.toml`. Two provider backends are available: **file** (local TOML) and **http** (remote endpoint).

### File Provider (default)

Add to `server.toml`:

```toml
[tenants]
provider = "file"
```

Then create `tenants.toml` at one of these paths (checked in order):

1. `$SANDBOX_TENANTS_CONFIG_PATH` environment variable
2. `~/.opensandbox/tenants.toml`

Example `tenants.toml`:

```toml
[[tenants]]
name = "team-alpha"
namespace = "sandbox-alpha"
api_keys = ["sk-alpha-key-1", "sk-alpha-key-2"]

[[tenants]]
name = "team-beta"
namespace = "sandbox-beta"
api_keys = ["sk-beta-key-1"]
```

Each tenant entry requires:

| Field | Description |
|-------|-------------|
| `name` | Unique human-readable tenant identifier |
| `namespace` | Target Kubernetes namespace (must exist at server startup) |
| `api_keys` | One or more API keys for this tenant (supports key rotation) |

Constraints:
- API keys must be unique across all tenants (duplicate → startup error).
- Every tenant must have at least one key.
- `server.api_key` in `server.toml` must be removed when using `[tenants]`.

### HTTP Provider

For environments where tenants are managed by an external IAM or tenant management system:

```toml
[tenants]
provider = "http"
endpoint = "https://iam.internal/opensandbox/tenant-lookup"
max_stale_seconds = 300.0
timeout_seconds = 5.0
auth_header = "X-Internal-Auth"
auth_token = "bearer-token-here"
```

| Field | Default | Description |
|-------|---------|-------------|
| `provider` | `"file"` | `"file"` or `"http"` |
| `endpoint` | — | Required for HTTP. URL the server GETs to resolve a key. |
| `max_stale_seconds` | `300.0` | Max seconds to serve stale cache when endpoint is unreachable. |
| `timeout_seconds` | `5.0` | HTTP request timeout. Also bounds the proxy's own key check in the [authenticated ownership profile](#ongoing-proxy-authorization). |
| `proxy_identity_max_age_seconds` | `5.0` | Authenticated ownership profile only. How old a confirmed identity a proxied HTTP call accepts instead of asking again; 0 to 30, 0 asks for every call. |
| `proxy_stream_outage_grace_seconds` | `180.0` | Authenticated ownership profile only. How long an open proxied stream is kept while the endpoint cannot be asked, counted from the last check that confirmed the key; 0 to 3600. Streams are checked every 30 seconds, so a value under about 30 acts as 0. See [when a stream ends](#ongoing-proxy-authorization). |
| `auth_header` | — | Optional header name for provider-level auth. |
| `auth_token` | — | Optional token value for that header. Prefer the environment variable below. |

`auth_token` can also be supplied as **`OPENSANDBOX_TENANTS_AUTH_TOKEN`**, which
overrides the TOML field when set, in the same way `OPENSANDBOX_SERVER_API_KEY`
overrides `server.api_key`. Prefer it: a secret written into the configuration file
forces the whole file to be handled as a secret. On Kubernetes that means mounting the
config from a `Secret` rather than a `ConfigMap`, which makes the chart's
`checksum/config` annotation watch an object that no longer holds the config — so a
configuration change stops rolling the pod.

Set without a `[tenants]` block, the variable has nothing to override, and the server
starts and says so:

```
OPENSANDBOX_TENANTS_AUTH_TOKEN is set but the configuration has no [tenants] block; the override applies to the HTTP tenant provider and is ignored here
```

**HTTP endpoint contract:**

Request:
```
GET {endpoint}
Header: OPEN-SANDBOX-API-KEY: <api_key>
```

Response (200):
```json
{
  "namespace": "sandbox-alpha",
  "ttl": 60
}
```

Response (401):
```json
{
  "code": "UNAUTHORIZED",
  "message": "Invalid API key"
}
```

The HTTP provider caches results per key using the server-suggested `ttl`. On TTL expiry it re-fetches synchronously. If the endpoint is unreachable, stale entries are served up to `max_stale_seconds`, after which requests fail with 503.

::: warning HTTP provider skips startup namespace validation
The HTTP provider resolves tenants per API key and cannot enumerate all tenants at startup, so the fail-fast namespace check is skipped for it (a warning is logged instead). The file provider, which loads the full `tenants.toml` at startup, still fails fast when any tenant namespace is missing or inaccessible. With the HTTP provider, ensure namespaces exist and are accessible before issuing tenant API keys.
:::

## Namespace Setup

Before onboarding a tenant, the cluster admin must prepare the target namespace.

### 1. Create namespace

```bash
kubectl create namespace sandbox-alpha
```

### 2. ResourceQuota (recommended)

```yaml
apiVersion: v1
kind: ResourceQuota
metadata:
  name: tenant-quota
  namespace: sandbox-alpha
spec:
  hard:
    requests.cpu: "8"
    requests.memory: 16Gi
    limits.cpu: "16"
    limits.memory: 32Gi
    pods: "20"
```

#### Quota exhaustion behavior

When the namespace quota is exhausted, `POST /v1/sandboxes` fails fast with `403 KUBERNETES::QUOTA_EXCEEDED` instead of waiting for the sandbox-creation timeout and returning `KUBERNETES::POD_READY_TIMEOUT`:

- **Count quotas** (`count/sandboxes.agents.x-k8s.io`): the Sandbox create is rejected by Kubernetes admission immediately.
- **Compute quotas** (`requests.cpu`, `requests.memory`, `pods`): the Sandbox is created, but its Pod cannot be admitted; the server surfaces the rejection from the workload status (`ReconcilerError`) as soon as the controller records it (typically within a second).
- **Storage quotas** (`persistentvolumeclaims`, `requests.storage`): a volume the create would make (`createIfNotExists`) is rejected immediately, and no Sandbox is created.

The response body uses the standard `ErrorResponse` shape, and `message` carries the Kubernetes admission details, e.g. `exceeded quota: tenant-quota, requested: requests.cpu=1, used: requests.cpu=8, limited: requests.cpu=8`. SDK clients surface this as a typed error with HTTP status 403. Raise the quota or free capacity, then retry — no server restart is needed.

Without a pool, the default `batchsandbox` provider answers compute and storage quotas the same way; a Pod's rejection it reads from the controller's `FailedCreate` event, within a few seconds. The count quota above is for the `agent-sandbox` provider's objects.

### 3. LimitRange (recommended)

```yaml
apiVersion: v1
kind: LimitRange
metadata:
  name: tenant-limits
  namespace: sandbox-alpha
spec:
  limits:
  - default:
      cpu: "1"
      memory: 2Gi
    defaultRequest:
      cpu: 250m
      memory: 512Mi
    type: Container
```

The `Container` defaults apply to every container that omits the corresponding resource setting, including the OpenSandbox egress sidecar. Configure smaller, sidecar-specific values in the lifecycle server so egress containers do not inherit defaults intended for sandbox workloads.

### 4. Egress sidecar resources (recommended)

Add Kubernetes resource settings to the server's `[egress]` configuration:

```toml
[egress]
image = "opensandbox/egress:v1.1.7"
requests = { cpu = "25m", memory = "64Mi" }
limits = { cpu = "250m", memory = "256Mi" }
```

Requests and limits can be configured independently. These values are a starting point for basic DNS/nft enforcement; benchmark your workload and allow more headroom when using Credential Vault or transparent mitmproxy. If your `LimitRange` defines minimum values, the egress settings must satisfy them.

### 5. Server RBAC

The default Helm chart (`opensandbox-server`) already deploys a ClusterRole + ClusterRoleBinding with cross-namespace access. No additional RBAC changes are needed for multi-tenancy — the server ServiceAccount can already operate in any namespace.

## Hot Reload

### File provider

The file provider watches `tenants.toml` for changes (polls every 2 seconds). Changes take effect without server restart:

- **New key added** → immediately valid on next request.
- **Key removed** → immediately invalid (401).
- **Parse error during reload** → previous config retained, warning logged.
- **File deleted** → all tenant keys invalidated.

The watcher monitors the parent directory to handle Kubernetes ConfigMap atomic symlink swaps.

### HTTP provider

No explicit reload needed — cache entries expire per their `ttl` and are re-fetched on next lookup.

## Key Rotation

Multi-tenancy supports multiple API keys per tenant specifically for zero-downtime key rotation:

1. Add the new key to `tenants.toml` (or issue it via HTTP provider).
2. Wait for hot-reload (file) or TTL expiry (HTTP).
3. Update clients to use the new key.
4. Remove the old key from config.

Both old and new keys are valid simultaneously during the transition window.

## Migration from Single-Tenant

1. Create target namespace(s) for your tenant(s).
2. Write `tenants.toml` with your existing API key as a tenant entry, pointing to the existing namespace:
   ```toml
   [[tenants]]
   name = "default"
   namespace = "your-existing-namespace"
   api_keys = ["your-existing-api-key"]
   ```
3. Add `[tenants]` section to `server.toml`:
   ```toml
   [tenants]
   provider = "file"
   ```
4. Remove `api_key` from `[server]` in `server.toml`.
5. Deploy. The existing key continues working, now as a tenant key.
6. Add more tenants as needed.

**Rollback:** Remove the `[tenants]` section from `server.toml`, restore `server.api_key`, restart.

## Isolation Model

The server itself does not enforce resource quotas or network policies. Isolation is delegated to Kubernetes:

| Dimension | Kubernetes Mechanism | Scope |
|-----------|---------------------|-------|
| Resource quota | `ResourceQuota` | Per-namespace CPU, memory, storage |
| Default limits | `LimitRange` | Per-namespace default container resources |
| Network isolation | Egress sidecar | Per-sandbox outbound policy via egress proxy |
| Sandbox count | `ResourceQuota` (pod count) | Per-namespace pod limit |
| RBAC | `RoleBinding` | Per-namespace API access |

::: info Pool APIs are not tenant-scoped
Pool management routes (`/pools`) currently operate in the server's configured default namespace, not the authenticated tenant's namespace. Pools are shared resources; the authenticated ownership profile below denies their administration through the tenant API. In the legacy profile, if you need per-tenant pool isolation, create separate server deployments or wait for future per-tenant pool support.
:::

## Troubleshooting

| Symptom | Cause | Fix |
|---------|-------|-----|
| Server exits at startup: "Multi-tenancy requires Kubernetes namespaces" | `runtime.type = "docker"` with `[tenants]` configured | Use Kubernetes runtime or remove `[tenants]` |
| Server exits: "Remove server.api_key from server.toml" | Both `server.api_key` and `[tenants]` present | Remove `api_key` from `[server]` section |
| Server exits: namespace not found | Tenant namespace doesn't exist | `kubectl create namespace <ns>` before starting server |
| 401 on valid key after config change | Hot-reload hasn't picked up change yet | Wait 2s (file) or TTL seconds (HTTP) |
| 503 TENANT_PROVIDER_UNAVAILABLE | HTTP endpoint unreachable and cache expired past `max_stale_seconds`. Authenticated ownership profile: the endpoint could not be asked, or it answered without confirming the key or refusing it (another status, not JSON, no subject) | Fix endpoint connectivity, or what the endpoint answers. Increase `max_stale_seconds` only without the ownership profile, which requires it to be 0 |
| WebSocket closed with 1013 | Authenticated ownership profile: the endpoint could not be asked when the socket was opened, or still could not once `proxy_stream_outage_grace_seconds` was over; or it answered, but neither confirmed the key nor refused it (another status, not JSON, no subject) | Fix endpoint connectivity, or what the endpoint answers; clients should reconnect |
| Duplicate api_key error at startup | Same key assigned to multiple tenants | Ensure each key is unique across all tenants |

## Authenticated ownership profile

::: warning Release validation pending
This opt-in profile has local regression coverage. Do not enable it on a shared deployment until paired-owner API tests, PostgreSQL migration checks (if applicable), pool credential and data cleanup, and revocation timing have passed against the deployed image. Enabling the flag is not evidence of isolation.
:::

```toml
[runtime]
type = "kubernetes"

[kubernetes]
workload_provider = "batchsandbox"

[tenants]
provider = "http"
endpoint = "http://identity-service/tenant/identity"
enforce_ownership = true
max_stale_seconds = 0

[renew_intent.redis]
enabled = false
```

Merge these settings into the existing configuration, including its runtime image, namespace and identity endpoint authentication settings. The endpoint must return a nonblank opaque `subject`, a namespace, and an explicit finite nonnegative numeric `ttl`. Identity caching is capped at 300 seconds; zero disables reuse. Expired identities are never served during endpoint failure. The subject is preserved exactly, independently of namespace and API key, so key rotation need not change ownership.

### Protected resources

The profile extends the tenant check described in step 6 above rather than replacing it. That check compares the `opensandbox.io/tenant` label with the tenant's name, and the HTTP provider names a tenant after its namespace, so two subjects the identity service places in one namespace are one tenant to it, and an unlabelled workload is visible to both. Under this profile the same check also requires the workload's `opensandbox.io/owner-subject` annotation to equal the caller's subject, and an ownerless workload is hidden instead of shown.

The server stamps `opensandbox.io/owner-subject` from authenticated identity. Caller metadata never grants ownership. The public `owner` label is immutable: label-safe subjects retain their representation; other subjects use the full SHA-256 digest encoded as lowercase base32 with an `h-` prefix. Authorization compares the original subject annotation, not this label.

| Surface | Strict-profile behavior |
|---|---|
| Create | Validate identity and caller owner metadata before effects; stamp the trusted owner for cold and pool claims |
| Read and list | Deny foreign and ownerless workloads; filter before pagination and counts |
| Pause, resume, renewal and metadata | Check owner before mutation; reject owner transfer or removal |
| Endpoints and diagnostics | Check owner before issuing access information or looking up pods for logs, inspect and events |
| Delete | Authorize before workload deletion or PVC cleanup; a hidden foreign resource cannot trigger orphan cleanup |
| PVCs | Stamp new claims; reject foreign or ownerless existing claims and conflicting create races; cleanup only matching owner annotations |
| Snapshots | Persist owner in SQLite/PostgreSQL and through lifecycle transitions; filter before pagination; reject foreign get, delete and restore |

Old workloads, PVCs and snapshots remain ownerless and inaccessible in strict mode. Database migrations add a nullable owner field and preserve it during SQLite-to-PostgreSQL transfer. Never adopt a resource based on editable metadata. Inventory existing resources and use independently attested operator migration or authorized draining before enabling the profile. Strict deletion cannot use an absent workload to authorize orphan cleanup.

### Supported runtime and administration

The strict profile supports the explicitly selected BatchSandbox backend. It does not compose the namespace-only FastSandbox backend and rejects `templateId` creation. Shared `/pools` and `/templates` administration returns 403, including when a template service was already cached. Operators manage shared pools through Kubernetes/GitOps; authenticated callers may claim existing pools through sandbox creation.

Caller-requested host-path mounts are rejected even if a global allowlist permits them: host paths have no authenticated owner binding. Use owned PVCs or caller-authenticated object storage. Operator-supplied template mounts and underlying pool reuse remain deployment policies requiring separate review and live verification.

### Renewal and rollout limits

Proxy-triggered renewal carries the authenticated tenant and subject through the in-process queue without copying API keys. Processing restores the previous context after each item and rechecks resource ownership. Work older than the existing 300-second intent limit is discarded. This queue-age bound does not by itself establish a revocation SLO; cache age, queued work and long-lived connections require end-to-end measurement.

Startup rejects strict ownership with enabled Redis renewal because the current Redis intent schema has no authenticated subject. Proxy-only renewal is supported. Do not infer identity from a sandbox ID or silently re-enable namespace-only authorization to support Redis.

The default legacy profile remains unchanged. Rollback must preserve the ownership boundary: stop strict-profile ingress if an enforcing component must be rolled back, rather than expose protected resources through the legacy profile.

### Ongoing proxy authorization

In the authenticated ownership profile, HTTP and WebSocket proxies check the
key identity before opening the backend connection and every 30 seconds while
streaming, including idle streams. These checks bypass the provider's stale
fallback and, with one exception, its TTL cache: an HTTP call accepts an
identity the endpoint confirmed less than `proxy_identity_max_age_seconds` ago
(or less than the endpoint's own `ttl`, when that is shorter). The age counts
from the check and is not renewed by use, so a revoked key is served for no
longer than that. Opening a WebSocket always asks.

A key that was refused and a check that could not be made are answered
differently:

| Check | HTTP call | Opening a WebSocket | Open stream |
|---|---|---|---|
| Refused: `401` from the endpoint, or another subject or namespace | `401 INVALID_API_KEY` | close `1008` | ended at once, WebSocket `1008` |
| Outage: unreachable, timed out, `5xx`, `408` or `429` | `503 TENANT_PROVIDER_UNAVAILABLE` | close `1013` | kept for `proxy_stream_outage_grace_seconds`, as described below, then ended, WebSocket `1013` |
| Any other answer: another status, not JSON, no subject | `503 TENANT_PROVIDER_UNAVAILABLE` | close `1013` | ended at once, WebSocket `1013` |

A check is given `timeout_seconds` and one second more. Checks of an open stream
go on during an outage, so a key revoked meanwhile ends the stream at the first
check the endpoint answers again.

`proxy_stream_outage_grace_seconds` counts from the last check that confirmed the
key, and the stream ends at the first failed check that finishes after it. That
check begins no later than the end of the grace or 30 seconds after the previous
check, whichever comes last. So a grace under about 30 seconds acts as 0: the
stream ends at the first check that cannot be made.

HTTP responses already in progress terminate; their already-sent status cannot
be replaced with an authentication error. Clients must treat a truncated stream
as incomplete rather than a successful command result.

This closes proxy connections; it does not kill an already-started sandbox
process, delete a sandbox, or invalidate an independent direct endpoint token.
Platform-wide revocation and kill-switch timing remain separate acceptance
checks on the deployed system. Legacy mode does not schedule these refreshes.
