# OpenSandbox Server configuration reference

This document describes **all TOML configuration options** accepted by the OpenSandbox lifecycle server (`opensandbox-server`). The schema is defined in [`opensandbox_server/config.py`](opensandbox_server/config.py) (`AppConfig` and nested models).

- **Default config path:** `~/.sandbox.toml`
- **Override path:** set environment variable `SANDBOX_CONFIG_PATH` to an absolute or user-expandable path.
- **CLI:** `opensandbox-server --config /path/to/sandbox.toml` also sets `SANDBOX_CONFIG_PATH` for that process.

Example files in this repository:

| File | Purpose |
|------|---------|
| [`example.config.toml`](opensandbox_server/examples/example.config.toml) | Docker runtime (English) |
| [`example.config.zh.toml`](opensandbox_server/examples/example.config.zh.toml) | Docker runtime (中文) |
| [`example.config.k8s.toml`](opensandbox_server/examples/example.config.k8s.toml) | Kubernetes runtime (English) |
| [`example.config.k8s.zh.toml`](opensandbox_server/examples/example.config.k8s.zh.toml) | Kubernetes runtime (中文) |

---

## Table of contents

1. [Top-level sections](#top-level-sections)
2. [`[server]`](#server--lifecycle-api)
3. [`[proxy]`](#proxy)
4. [`[log]`](#log)
5. [`[runtime]`](#runtime--required)
6. [`[docker]`](#docker--only-when-runtime--docker)
7. [`[kubernetes]`](#kubernetes--only-when-runtime--kubernetes)
8. [`[agent_sandbox]`](#agent_sandbox--only-with-kubernetes--agent-sandbox)
9. [`[ingress]`](#ingress)
10. [`[egress]`](#egress)
11. [`[storage]`](#storage)
12. [`[store]`](#store)
13. [`[secure_runtime]`](#secure_runtime)
14. [`[renew_intent]`](#renew_intent)
15. [`[otel]`](#otel)
16. [Environment variables (outside TOML)](#environment-variables-outside-toml)
17. [Cross-field validation rules](#cross-field-validation-rules)

---

## Top-level sections

| Section | Required | When |
|---------|----------|------|
| `[server]` | No | Always (defaults apply if omitted) |
| `[proxy]` | No | Always (defaults apply if omitted); controls the server-side reverse-proxy target |
| `[log]` | No | Always (defaults apply if omitted) |
| `[runtime]` | **Yes** | Always |
| `[docker]` | No | `runtime.type = "docker"` |
| `[kubernetes]` | No | `runtime.type = "kubernetes"` (defaults are applied if missing) |
| `[agent_sandbox]` | No | Only when `kubernetes.workload_provider = "agent-sandbox"` |
| `[ingress]` | No | Optional; see [Ingress](#ingress) |
| `[egress]` | No | Required values when clients use `networkPolicy` on create |
| `[storage]` | No | Host bind mounts / OSSFS mount root |
| `[store]` | No | Server-managed persistent metadata backend |
| `[secure_runtime]` | No | gVisor / Kata / Firecracker |
| `[renew_intent]` | No | Auto-renew on access |
| `[otel]` | No | OTLP export for Server HTTP and ingested SDK metrics |

---

## `[server]` — Lifecycle API

| Key | Type | Default | Description |
|-----|------|---------|-------------|
| `host` | string | `"0.0.0.0"` | Bind address for the HTTP API. |
| `port` | integer | `8080` | Listen port (1–65535). |
| `api_key` | string \| omitted | `null` | If set to a non-empty string, requests must send header `OPEN-SANDBOX-API-KEY` with this value (except documented public routes such as `/health`, `/docs`, `/redoc`). If omitted or empty, API key checks are skipped, but startup now requires explicit risk acknowledgment: interactive TTY confirmation (`YES`) or `OPENSANDBOX_INSECURE_SERVER=YES`. |
| `eip` | string \| omitted | `null` | Public IP or hostname used as the **host part** when the server returns sandbox endpoint URLs (notably Docker runtime). |
| `max_sandbox_timeout_seconds` | integer \| omitted | `null` | Upper bound on sandbox TTL in seconds for **create** requests that specify `timeout`. Does not apply to `renew-expiration` or cap total sandbox lifetime. Must be ≥ **60** if set. Omit to disable the creation-time cap. |
| `timeout_keep_alive` | integer | `30` | Idle keep-alive timeout (seconds) passed to uvicorn. |
| `timeout_graceful_shutdown` | integer | `5` | Seconds uvicorn waits for in-flight requests to finish before forcing shutdown. Ensures Ctrl+C terminates promptly even when a long-running operation (e.g. image pull) is in progress. |
| `limit_concurrency` | integer | `1024` | Maximum concurrent connections before returning 503. Provides backpressure protection under burst load. Set to `0` to disable the cap (TOML cannot express `null`). |
| `backlog` | integer | `2048` | Socket listen backlog passed to uvicorn. |
| `thread_pool_size` | integer | `200` | Maximum size of the anyio default threadpool used by FastAPI to run sync route handlers. The anyio default of 40 throttles bursts of blocking sandbox list/get/delete operations under high concurrency. |
| `loop` | `"auto"` \| `"uvloop"` \| `"asyncio"` | `"auto"` | Event loop implementation. `auto` prefers uvloop and falls back to asyncio. |
| `http` | `"auto"` \| `"httptools"` \| `"h11"` | `"auto"` | HTTP protocol parser. `auto` prefers httptools and falls back to h11. |

---

## `[proxy]`

Configuration for the server-side reverse-proxy routes.

| Key | Type | Default | Description |
|-----|------|---------|-------------|
| `resolve_internal` | boolean | `true` | When `true` (default), the server-side reverse-proxy targets the sandbox's internal container IP (Docker bridge) or the provider's internal workload endpoint. When `false`, the proxy targets the **server-local host-mapped port** instead. Use `false` whenever the server process cannot route to sandbox bridge IPs, including a lifecycle server container attached to a Compose/user-defined network while its mounted Docker socket creates sandboxes on Docker's default bridge, or a launchd/systemd user session on macOS where bridge traffic is blocked. On Docker, `false` resolves host-mapped endpoints via the server-local proxy host so deployments that advertise a public `[server]` `eip` still route proxied traffic to a locally reachable host. Backward compatible: the default preserves the historical behavior. |

---

## `[log]`

| Key | Type | Default | Description |
|-----|------|---------|-------------|
| `level` | string | `"INFO"` | Python logging level for the server process (e.g. `"DEBUG"`, `"INFO"`, `"WARNING"`). |
| `file_enabled` | boolean | `false` | When `true`, logs are written to rotating files instead of stdout. |
| `file_path` | string \| omitted | `null` | Override path for the main log file. Defaults to `~/logs/opensandbox/server.log` when `file_enabled = true`. |
| `access_file_path` | string \| omitted | `null` | Override path for the HTTP access log file. Defaults to `~/logs/opensandbox/access.log` when `file_enabled = true`. |
| `file_max_bytes` | integer | `104857600` (100 MB) | Max bytes per log file before rotation. |
| `file_backup_count` | integer | `5` | Number of rotated log files to retain. |

---

## `[runtime]` — **required**

| Key | Type | Default | Description |
|-----|------|---------|-------------|
| `type` | string | — | **`docker`** or **`kubernetes`**. Selects which runtime implementation loads. |
| `execd_image` | string | — | OCI image containing the **execd** binary used to bootstrap command/file access inside the sandbox. Docker/Kubernetes run it in-sandbox; the fsb backend injects it into SandboxTemplate golden-image builds. |
| `execd_run_as_init` | boolean | `false` | Run **execd as the sandbox init** (OSEP-0018): sets `EXECD_INIT` in the sandbox environment so `bootstrap.sh` `exec`s into `execd --init` and execd becomes PID 1 — reaping children, owning the container lifecycle, and exposing the hardening floor. Defaults to `false` (classic background-and-wait topology); intended to be flipped on after validation in production. |

---

## `[docker]` — only when `runtime.type = "docker"`

| Key | Type | Default | Description |
|-----|------|---------|-------------|
| `network_mode` | string | `"host"` | Docker network attachment for sandbox containers: **`host`**, **`bridge`**, or a **custom user-defined network name**. Egress sidecar + `networkPolicy` require **`bridge`** (see [Egress](#egress)). |
| `api_timeout` | integer \| omitted | `null` | Docker API timeout in **seconds**. If unset, the code uses default **180** s where applicable. |
| `host_ip` | string \| omitted | `null` | Hostname or IP used when **rewriting** bridge-mode endpoint URLs (e.g. server runs in Docker and clients need a host-reachable address). Often `host.docker.internal` or the host LAN IP on Linux. |
| `drop_capabilities` | list of strings | See `config.py` | Linux capabilities **dropped** from sandbox containers (security hardening). |
| `apparmor_profile` | string \| omitted | `null` | Optional AppArmor profile name (e.g. `"docker-default"`). Empty/unset lets Docker use its default. |
| `no_new_privileges` | boolean | `true` | Sets `no-new-privileges` to block privilege escalation. |
| `seccomp_profile` | string \| omitted | `null` | Seccomp profile name or **absolute path**; empty uses Docker default seccomp. |
| `pids_limit` | integer \| null | `4096` | Max PIDs per sandbox container; set to **`null`** to disable the limit. |
| `sandbox_env` | table | `{}` | Environment variables injected into **every** sandbox container; keys from a creation request override same-named keys. Docker-runtime counterpart of the Kubernetes pod template (e.g. `NODE_EXTRA_CA_CERTS` to trust a private CA, together with `sandbox_binds`). |
| `sandbox_binds` | string[] | `[]` | Host bind mounts applied to **every** sandbox container, Docker `-v` syntax (`host:container[:mode]`); prepended to binds derived from a request's `volumes`. |
| `port_range_min` | integer | `40000` | Lower bound of the host port range used by bridge-mode sandbox port allocation. Must be less than `port_range_max`. Each sandbox needs 2–3 host ports (2 without egress, 3 with egress sidecar). Narrow this range to match your firewall policy — e.g., 100 concurrent sandboxes ≈ 300 ports. |
| `port_range_max` | integer | `60000` | Upper bound of the host port range. Range must span ≥ 100 ports for reliable allocation. |
| `publish_host` | string | `"0.0.0.0"` | The host **address** Docker publishes bridge-mode sandbox ports on (the `HostIp` of every port binding, the egress sidecar's included). `0.0.0.0` publishes on every interface of the host. Set an IP to keep sandbox ports (execd, the sandbox HTTP port, the egress API) off public interfaces: `127.0.0.1` when the server runs on the host, or the Docker bridge gateway (e.g. `172.17.0.1`) when the server runs in a container and reaches sandboxes through host-published ports (`host_ip` / `eip` then name that same address for clients). Must be an IPv4 address, not a name (the port probe is IPv4-only). |

---

## `[kubernetes]` — only when `runtime.type = "kubernetes"`

If `runtime.type = "kubernetes"` and the `[kubernetes]` table is absent, the server instantiates defaults from `KubernetesRuntimeConfig`.

| Key | Type | Default | Description |
|-----|------|---------|-------------|
| `kubeconfig_path` | string \| omitted | `null` | Path to kubeconfig (expandable, e.g. `~/.kube/config`). In-cluster configs often leave this unset and rely on in-cluster credentials. |
| `insecure_skip_tls_verify` | boolean | `false` | Skip TLS verification for the Kubernetes API server. Temporary workaround only when in-cluster ServiceAccount CA does not match the apiserver certificate; disable once cluster CA is fixed. |
| `namespace` | string \| omitted | `null` | Namespace for sandbox workloads. |
| `workload_provider` | string \| omitted | `null` | One of: **`batchsandbox`**, **`agent-sandbox`**. If omitted, the **first registered** provider is used (currently **`batchsandbox`**). |
| `batchsandbox_template_file` | string \| omitted | `null` | Path to **BatchSandbox** CR YAML template when `workload_provider = "batchsandbox"`. |
| `image_pull_policy` | string \| omitted | `"IfNotPresent"` | Image pull policy for the BatchSandbox main container. Values: **`Always`**, **`IfNotPresent`**, **`Never`**. |
| `sandbox_create_timeout_seconds` | integer | `60` | Max time to wait for a new sandbox to become ready (e.g. IP assigned), in seconds. |
| `pool_acquisition_timeout_seconds` | integer | `30` | Max cumulative time to wait while Pool capacity prevents allocation. This does not extend `sandbox_create_timeout_seconds`. |
| `sandbox_create_poll_interval_seconds` | float | `1.0` | Fallback status-check interval when no workload change notification arrives during creation. |
| `wait_for_execd` | bool | `false` | WM-30: a create answers only once execd answers `/ping` on the pod address (and the egress sidecar `/healthz` when there is one), asked every 50 ms for the first second and then after a tenth of the time already waited, up to once a second (WM-39), instead of at the first Running/Allocated status. WM-32: a BatchSandbox is asked from the moment its pod has an address, while its phase is still Pending (the controller keeps it Pending until the pod is Ready, so a cold create is never Allocated), and the workload is re-read once per `sandbox_create_poll_interval_seconds` while it is asked. The server must reach the sandbox namespace on 44772 and 18080. BatchSandbox provider only: with any other, loading refuses with `kubernetes.wait_for_execd requires workload_provider=batchsandbox.` |
| `informer_resync_seconds` | integer | `300` | **[Beta]** Full resync period for the informer cache. |
| `informer_watch_timeout_seconds` | integer | `60` | **[Beta]** Watch stream restart interval. |
| `read_qps` | float | `0` | K8s API **get/list** rate limit (QPS). **0** = unlimited. |
| `read_burst` | integer | `0` | Burst for read limiter; **0** means use `read_qps` as burst (minimum 1 internally). |
| `write_qps` | float | `0` | K8s API **write** rate limit (QPS). **0** = unlimited. |
| `write_burst` | integer | `0` | Burst for write limiter. |
| `execd_init_resources` | table \| omitted | `null` | Optional resource requests/limits for the **execd init** container. |

### BatchSandbox vs agent-sandbox

Kubernetes workloads are created by a **workload provider**. There is **no** `[batchsandbox]` section in TOML — BatchSandbox is configured entirely under **`[kubernetes]`**, plus shared sections like `[egress]`, `[ingress]`, `[storage]`, `[secure_runtime]`.

| | **BatchSandbox** (default provider) | **agent-sandbox** ([kubernetes-sigs/agent-sandbox](https://github.com/kubernetes-sigs/agent-sandbox)) |
|--|--------------------------------------|--------------------------------------------------------------------------------------------------------|
| `kubernetes.workload_provider` | `"batchsandbox"` or **omit** (factory default is `batchsandbox`) | `"agent-sandbox"` |
| Template file | **`kubernetes.batchsandbox_template_file`** — path to **BatchSandbox** CR YAML | **`agent_sandbox.template_file`** in [`[agent_sandbox]`](#agent_sandbox--only-with-kubernetes--agent-sandbox) |
| Image pull policy | **`kubernetes.image_pull_policy`** — writes `imagePullPolicy` into the BatchSandbox pod template main container | Not currently used |
| Per-request image auth | `image.auth` in the create request — creates a per-sandbox imagePullSecret owned by the BatchSandbox CR | Same — owned by the Sandbox CR |
| Extra TOML table | None | **`[agent_sandbox]`** is required (see below) |

**BatchSandbox-only config keys in `config.py`:** `batchsandbox_template_file` and `image_pull_policy` on `KubernetesRuntimeConfig`. Everything else in the `[kubernetes]` table (namespace, kubeconfig, informer, API QPS, `sandbox_create_*`, `execd_init_resources`, …) applies to **whichever** provider you select.

### `kubernetes.execd_init_resources`

| Key | Type | Description |
|-----|------|-------------|
| `limits` | map string → string | e.g. `{ cpu = "100m", memory = "128Mi" }` |
| `requests` | map string → string | e.g. `{ cpu = "50m", memory = "64Mi" }` |

---

### fsb (fast-sandbox) settings under `[kubernetes]`

The fsb backend shares the `[kubernetes]` block; the kubernetes runtime also serves fsb (`fsb-`) sandboxes side by side, so these fields are always available.

| Key | Type | Default | Description |
|-----|------|---------|-------------|
| `fastpath_endpoint` | string | `"fast-sandbox-fastpath.opensandbox.svc:9090"` | fast-sandbox Fast-Path Server gRPC endpoint. |
| `fastpath_timeout_seconds` | number | `30.0` | Per-RPC gRPC deadline for FastPath calls. |
| `fastpath_wait_ready_seconds` | number | `30.0` | Bounded readiness wait for DataPlaneReady after Create. |
| `fastpath_resource_pool` | string | `"default-pool"` | Default fast-sandbox SandboxPool when `extensions.poolRef` is unset. |
| `template_s3_publish_secret` | string | `"sandbox-oss-credentials"` | Secret (in the platform namespace) holding the object-store credentials referenced by server-created SandboxTemplates. |

The fsb backend is always composed under `runtime.type = "kubernetes"`; its sandboxes are created via `templateId` (or `fsb-` prefixed lifecycle operations) and use the `[kubernetes].namespace`.

---

## `[agent_sandbox]` — only with `kubernetes.workload_provider = "agent-sandbox"`

Used with the **kubernetes-sigs/agent-sandbox** Sandbox CRD provider.

| Key | Type | Default | Description |
|-----|------|---------|-------------|
| `template_file` | string \| omitted | `null` | Path to **Sandbox CR** YAML template. |
| `shutdown_policy` | string | `"Delete"` | **`Delete`** or **`Retain`** when the sandbox expires. |
| `ingress_enabled` | boolean | `true` | Whether ingress routing to agent-sandbox pods is expected. |

---

## `[ingress]`

Controls how **ingress exposure** is described for sandbox endpoints (especially behind gateways). **When `runtime.type = "docker"`, only `mode = "direct"` is allowed.**
`secureAccess` is currently supported only for **Kubernetes** sandboxes when **`ingress.mode = "gateway"`**.

| Key | Type | Default | Description |
|-----|------|---------|-------------|
| `mode` | string | `"direct"` | **`direct`** — clients reach sandboxes without an L7 gateway configured here. **`gateway`** — use `[ingress.gateway]` for address and routing mode (Kubernetes-oriented deployments). |

### When `mode = "gateway"`

You must set **`[ingress.gateway]`** and omit gateway when `mode = "direct"`.

| Key | Type | Description |
|-----|------|-------------|
| `address` | string | Gateway host (**no `http://` or `https://`**). For `route.mode = "wildcard"`, must be a **wildcard domain** (e.g. `*.example.com`). Otherwise a normal domain, IP, or `IP:port`. |
| `route.mode` | string | **`wildcard`** — host-based routing; **`uri`** — path-prefix routing; **`header`** — header-based routing. |

Response URL shapes depend on `route.mode` (see server README / ingress component docs).

---

## `[egress]`

Configures the **egress sidecar** image and enforcement mode. The server only attaches the sidecar when a sandbox is created **with** a `networkPolicy` in the API request.

| Key | Type | Default | Description |
|-----|------|---------|-------------|
| `image` | string \| omitted | `null` | OCI image for the egress sidecar. **Required in config** when clients send **`networkPolicy`** (create request). |
| `mode` | string | `"dns"` | Passed to the sidecar as `OPENSANDBOX_EGRESS_MODE`. Values: **`dns`** — DNS-proxy-based enforcement (CIDR/static IP rules **not** enforced); **`dns+nft`** — adds nftables where available so **CIDR/IP** rules can be enforced. |
| `enforcement` | string | `"sidecar"` | Where egress is enforced, passed to the sidecar as `OPENSANDBOX_EGRESS_ENFORCEMENT`. **`sidecar`** — the sidecar installs the DNS and HTTP redirects in the sandbox netns and gets `NET_ADMIN`; **`external`** — something outside the pod (a CNI-level policy) constrains the traffic, so the sidecar installs no netfilter rules, gets no capabilities, and **nothing in the pod enforces a sandbox's `networkPolicy`** any more. Kubernetes only: the Docker runtime never passes it to its sidecar. `external` requires `mode = "dns"` and `disable_ipv6 = false` and rules out `upstream_proxy`; each pairing is refused at load, with `egress.enforcement = "external" installs no netfilter rules in the pod, but egress.mode = "dns+nft" is an in-pod nftables policy; use egress.mode = "dns" with external enforcement`, `egress.enforcement = "external" gives the pod no privileged container, but egress.disable_ipv6 = true (the default) is carried out by one; set egress.disable_ipv6 = false with external enforcement` and `egress.upstream_proxy cannot be used with egress.enforcement = "external": it requires egress.mode = "dns+nft", which is an in-pod nftables policy`. See [Enforcement outside the pod](../docs/architecture/network/egress.md#enforcement-outside-the-pod). |
| `disable_ipv6` | bool | `true` | IPv6 egress is incomplete (especially on Kubernetes). **Default on**; set `false` only when you want IPv6 left up in the netns. Details in [IPv6 and egress](#ipv6-and-egress) below. |
| `otlp_endpoint` | string \| omitted | `null` | OTLP/HTTP endpoint (**`http://` or `https://` only**) where the egress sidecar exports its OpenTelemetry metrics, injected as `OTEL_EXPORTER_OTLP_ENDPOINT` on both Docker and Kubernetes. Server-side only — the collector address is infrastructure config and is deliberately **not** settable per request. When unset, sidecar metrics are not exported. |
| `readiness_timeout_seconds` | float | `30.0` | **Docker only.** Maximum time to wait for the egress sidecar health endpoint to become ready. Must be greater than `0`. |
| `requests` | map string → string \| omitted | `null` | **Kubernetes only.** Resource requests for the generated egress sidecar. |
| `limits` | map string → string \| omitted | `null` | **Kubernetes only.** Resource limits for the generated egress sidecar. |
| `upstream_proxy` | table \| omitted | `null` | `[egress.upstream_proxy]` sub-table (`url`, optional `authorization`, Docker-only `ca_cert_path`, Kubernetes-only `ca_secret_name`) chaining mitmproxy-handled egress through an upstream HTTP(S) CONNECT proxy. Requires `mode = "dns+nft"`. See [Chained upstream proxy](#chained-upstream-proxy). |

```toml
[egress]
image = "opensandbox/egress:v1.1.7"
requests = { cpu = "25m", memory = "64Mi" }
limits = { cpu = "250m", memory = "256Mi" }
# Optional: export the egress sidecar's OpenTelemetry metrics to an OTLP/HTTP collector.
# Use a fully qualified service name or an IP (see below).
# otlp_endpoint = "http://otel-collector.observability.svc.cluster.local:4318"
```

Requests and limits can be omitted independently. Invalid or negative Kubernetes resource quantities cause configuration loading to fail. When both settings are omitted, the egress container does not declare resources and namespace `LimitRange` defaults may apply.

### Egress sidecar metrics

When `otlp_endpoint` is configured, the server injects it into every egress sidecar as `OTEL_EXPORTER_OTLP_ENDPOINT` (both Docker and Kubernetes). Notes:

- The endpoint **must** use `http://` or `https://` with a collector host — the sidecar's telemetry client only supports OTLP over HTTP/protobuf; a gRPC endpoint (port 4317) or a host-less URL silently won't work.
- The value is infrastructure config: it is read only from the server config file and is not settable through the create API or per-request `env`.
- Use a **fully qualified service name or an IP** (e.g. `otel-collector.observability.svc.cluster.local` on Kubernetes). The sidecar's automatic egress allow rule matches the configured host exactly, while the resolver expands partial service names (e.g. `otel-collector.observability`) to FQDNs the rule does not match, so telemetry would be blocked under a default-deny policy.
- The sidecar exports **delta** temporality; a collector feeding Prometheus/GMP needs the `deltatocumulative` processor.

### Chained upstream proxy

```toml
[egress]
image = "opensandbox/egress:v1.1.7"
mode = "dns+nft"

[egress.upstream_proxy]
url = "http://proxy.example.com:3128"
# Optional: complete Proxy-Authorization header value for the upstream CONNECT.
# authorization = "Basic <base64>"
# Optional: extra CA bundle trusted in addition to the system roots.
# Docker: absolute PEM path on the Docker daemon host.
# ca_cert_path = "/etc/ssl/private-ca/upstream-proxy-ca.pem"
# Kubernetes: Secret holding the bundle under the fixed key "ca.crt".
# ca_secret_name = "corp-proxy-ca"
```

When configured, the server injects `OPENSANDBOX_EGRESS_UPSTREAM_PROXY` (and `OPENSANDBOX_EGRESS_UPSTREAM_PROXY_AUTH` when `authorization` is set) into every egress sidecar, chaining all mitmproxy-handled egress through the proxy. Notes:

- Requires `mode = "dns+nft"`; config loading fails otherwise (the egress sidecar refuses the upstream proxy under `dns`).
- Applies to Docker and Kubernetes sandboxes created **with** `networkPolicy`; sandboxes without a `networkPolicy` get no egress sidecar and are not chained.
- Each such create request must enable transparent MITM (`credentialProxy.enabled=true` or env `OPENSANDBOX_EGRESS_MITMPROXY_TRANSPARENT=true`), or creation is rejected with `400`.
- `OPENSANDBOX_EGRESS_MITMPROXY_SSL_INSECURE` set to a truthy value (`1`/`true`/`yes`/`y`/`on`) in the request env is rejected while `upstream_proxy` is configured.
- Fast sandboxes reject `networkPolicy` on create and on policy replace/patch while `upstream_proxy` is configured: the shared-Fastlet egress cannot chain through the proxy. Deleting rules stays available. Pool mode already rejects `networkPolicy`.
- The endpoint is admin config only — it cannot be set per request, and `OPENSANDBOX_EGRESS_UPSTREAM_PROXY`/`OPENSANDBOX_EGRESS_UPSTREAM_PROXY_AUTH` in request `env` are rejected.
- `url` must be `http://host[:port]` or `https://host[:port]` (IPv6 literals allowed); credentials in the URL, query, fragment, and non-root paths are rejected at config load, as are control characters and characters outside the URL host charset (e.g. `\`, space, `|`). `%` is allowed only inside a bracketed IPv6 zone ID. Use `authorization` for credentials.
- `authorization` is injected as a literal env var into the sidecar — visible via `docker inspect` and the Pod spec, same as `OPENSANDBOX_EGRESS_TOKEN`. Protect the config file.
- Config changes apply to **newly created** sandboxes only; existing sidecars are unaffected.
- `ca_cert_path` (**Docker only**) is an absolute POSIX path on the Docker daemon host (which may be remote — it is not checked locally) pointing to a PEM bundle with one or more CA certificates; the file is bind-mounted read-only into the egress sidecar only. `:` is rejected because it collides with bind syntax.
- `ca_secret_name` (**Kubernetes only**) names a Secret holding the PEM bundle under the fixed key `ca.crt`; the Secret is projected as a Pod volume and mounted read-only into the egress sidecar only (other containers never see it).
- The CA fields are runtime-specific: setting `ca_secret_name` with `runtime.type = "docker"`, or `ca_cert_path` with `runtime.type = "kubernetes"`, fails at config load rather than being silently ignored.
- A missing Secret/key, unreadable path, or invalid PEM fails closed through runtime/sidecar behavior (the Pod volume or Docker bind fails to set up, or mitmproxy rejects the file) — traffic is never silently chained with reduced verification.
- The extra CA **augments** the system trust store — it does not replace `/etc/ssl/certs` — and applies globally to **all** mitmproxy upstream TLS verification (the HTTPS proxy connection and intercepted origins), not only the proxy hop.
- Without a CA field, an `https://` proxy's certificate is verified against the egress image's system trust store, so a private CA needs one of the fields above (or a custom egress image).
- Data-plane behavior (fail-closed direct-dial guard, UID+IP+port-scoped nft reachability, infra DNS for hostname endpoints) is documented in [`components/egress/docs/mitmproxy-transparent.md`](../components/egress/docs/mitmproxy-transparent.md#6-chain-through-an-upstream-proxy-corporateforward-egress).
- For runtime compatibility, rotation, verification, and troubleshooting, see [Chained Upstream Proxy Operations](../docs/guides/egress-upstream-proxy.md).

### IPv6 and egress

OpenSandbox egress does **not** treat IPv6 as a first-class, fully covered path—gaps show up most often under **`runtime.type = "kubernetes"`** (pod networking, CNI). The default **`disable_ipv6 = true`** matches the usual need on **dual-stack** CNI: do not rely on incomplete IPv6 egress. Set **`false`** when the cluster is effectively **IPv4-only** and you deliberately want IPv6 enabled in the sandbox network namespace, or when you accept those gaps for experiments.

**Docker notes:**

- `egress.image` must be set when using `networkPolicy`.
- Outbound policy requires **`docker.network_mode = "bridge"`**; `networkPolicy` is rejected for incompatible network modes.
- Increase `egress.readiness_timeout_seconds` when the sidecar needs more than 30 seconds to become ready in the deployment environment.

**Kubernetes notes:**

- When `networkPolicy` is set, the workload includes an egress sidecar built from `egress.image`.
- Configure `egress.requests` and/or `egress.limits` when namespace-wide `LimitRange` defaults are too large for the sidecar.

See [`components/egress/README.md`](../components/egress/README.md) for sidecar behavior and limits.

---

## `[warm_pool]` — pre-started pods claimed per person (WM-29)

Off by default. When on, the server writes a `Pool` (named `name`, in `namespace`) whose pod
template is rendered by the same builder as a cold create, then made warm: execd runs with
`EXECD_RUNTIME_INIT=true` and `EXECD_RUNTIME_INIT_ONCE=true`, the egress sidecar starts with a
deny-all policy, no vault, and a token derived from `OPENSANDBOX_EGRESS_TOKEN_KEY` (the Secret
`egress_key_secret_name`, key `key`) and the pod's uid, and the home volume is an ephemeral
claim created with the pod. The server creates that Secret when it is absent and reads it
back (it needs `create`, and `get` on that one name, on Secrets in the pool namespace).

A create is claimed from the pool only when it names the pool in
`extensions["opensandbox.extensions.warm-pool"]` and matches it: same image, entrypoint,
resources and `EXECD_BOOTSTRAP_PRE_SCRIPT`, a `networkPolicy` with `credentialProxy.enabled`,
exactly one volume (a new home at `home_mount_path`), and no request lifecycle, platform,
secure access or other shaping extension. A home that already exists -- by name, or through the
`opensandbox.io/home-alias` label a claim leaves on its home -- is a resumed chat and goes cold,
mounting that home. At the claim the server POSTs the policy and the vault seed to the sidecar,
reserves the home name and takes the pod's home: an anchor ConfigMap named
`osb-warm-home-<digest of the home name>` is created (only one create can make it; it records
the home claim and is `claiming` until execd is bound, `committed` after), and becomes the home's
second owner while the pod stays its controller -- the kubelet requires that of an ephemeral
volume -- so the home outlives the pod and goes with its anchor when the reaper deletes it. The
home is labelled with the alias and stamped with the owner and the claim time. Then the server
binds execd with one `/internal/init` (token hash, the create's env, `claim_prestart` as
preStart), checks the token on an authenticated route, and commits the anchor. A create for a
home name whose anchor is still `claiming` is refused 503 ("This home is being prepared by another
create; retry shortly."). A `claiming` anchor older than 5 minutes (its server died mid-claim) holds the name no longer. A
committed anchor wins even over a claim that has the home name itself (only a cold create racing
the warm claim makes one). A warm home named directly is refused 404 ("Volume not found"): it is
reached only through its anchor. A pod made from an older rendering (label
`opensandbox.io/warm-pool-template`) is never claimed, nor is a create whose environment sets
anything execd or bootstrap.sh read at start (`EXECD_*`, `BOOTSTRAP_*`, `JUPYTER_*`,
`OPENSANDBOX_LIFECYCLE`) differently from the pool. On a failed claim the server deletes the claim
by name, releases the name and deletes the home it took, and creates cold; a cancelled request
(shutdown, a caller's timeout) gets the same cleanup and stays cancelled. Cleanup is best effort,
and what it misses is bounded: a claim BatchSandbox has the create's expireTime, the home is an
`osb-` claim the reaper removes by age, its anchor goes with it, and a `claiming` anchor stops
counting after 5 minutes. Failures are logged as `warm pool: could not delete failed claim ...`,
`... could not release the home name ...`, `... could not delete the home ...`.

The bound on a missed home depends on a reaper OUTSIDE this server: the warm homes are claims named
`<pool name>-<suffix>-<home volume>`, so name the pool with your reaper's volume prefix (the
Wide Moat platform chart's reaper deletes `osb-` claims unmounted for `reaper.volumeMaxAge`); with no
such reaper a home whose cleanup failed stays until deleted by hand. A warm claim requires a
`timeout`, so the claim itself always expires. Why a create went cold is logged as
`warm pool <name>: cold create, <reason>` (a mismatch) or `warm pool <name>: claim of <pod> for
sandbox <id> failed after {timeline}: <reason>` -- `the pool has no ready pod`, `no pod was
allocated in time`, `home name already reserved by another claim (...)`, `pod ... predates the
current pool template`, `sidecar refused the policy: ...`, `execd refused the binding: ...`,
`execd does not accept the issued token: ...`, `sidecar refused the vault seed: ...`, `cannot read
the warm pool key: ...`, `cannot create the warm pool key: ...`, `the warm pool key Secret has no
`key``, `the claim ran out of its budget`, or `TimeoutError` when the pod did not answer within it. The budget is
checked between steps and bounds every HTTP call to the pod; a Kubernetes call is not cut short.
A cold create racing a warm claim for the same new home name (two replicas of a client creating
one chat's sandbox at once) can leave both homes; the name then resolves to the warm one.
`runtime.execd_run_as_init` must be off: the entrypoint starts at boot with the pool's
environment.

Switched off, the Pool stays until it is removed: a server wrote it, and nothing else owns it.
With `enabled = false` and `retire = true` (WM-38) the server removes the Pool `name` in
`namespace` (falling back to `kubernetes.namespace`), so keep both set. One step per
`reconcile_interval_seconds`:

1. Watch. A server with the pool on renews the Pool's `opensandbox.io/warm-pool-kept` annotation
   every interval; while it keeps changing the Pool is left alone. It must stand still for three
   intervals (the longer of this server's and the writer's), 3 minutes by default, so replicas with
   the pool on and off do not undo each other during a rollout. The mark names the installation that
   wrote it: the namespace of the server's service account, mounted into its pod, or `installation`
   where that is not mounted. Another installation's mark is never waited out: its server may be
   there and only failing to renew. With neither name, `retire = true` is refused at load; a server
   with the pool on starts and writes a mark without a name, which no server takes. There, set
   `installation` while the pool is still on, then switch it off. A server older than WM-38 writes no
   mark: update the image first, then switch the pool off.
2. Drain. `bufferMin`, `bufferMax` and `poolMin` go to 0: idle pods and their empty homes go,
   claimed pods are running sandboxes and stay until those end.
3. Delete, on a later read, once the controller has observed the drained spec
   (`status.observedGeneration`), `status.total` and `status.allocated` are both 0, and no
   BatchSandbox in the namespace has `spec.poolRef` naming the Pool. A Pool whose controller reports
   no status is drained and kept. Deleting a Pool deletes its claimed pods too, and
   `status.allocated` alone lags behind a claim.

A Pool without the `opensandbox.io/warm-pool-template-sha256` annotation was not written by a server
and is left alone. Claimed homes are not touched. Set `retire` only for a Pool that belongs to this
installation: two installations must not share `namespace` and `name`. The server needs `get`,
`patch`, `delete` on `pools` and `list` on `batchsandboxes` there; with the pool on it needs `get`,
`create`, `update` on `pools`, and `update` also renews the mark.

| Log line | Meaning |
|---|---|
| `warm pool <ns>/<name> is switched off here: watching whether another server still keeps it` | Step 1. It takes three intervals of an unchanged mark, read without a gap: after a failed read the watch starts again. If nothing follows, a server with the pool on still runs. |
| `warm pool <ns>/<name> draining: the pool is switched off` | Step 2; it then waits for the pods to go. |
| `warm pool <ns>/<name> drained, waiting: total=<n> allocated=<m>, controller at generation <x> of <y>` | Nothing idle is kept any more. `allocated` sandboxes still run and end by themselves; if the numbers never move, or `<x>` stays below `<y>`, look at the pool controller. |
| `warm pool <ns>/<name> not removed yet: <n> BatchSandbox(es) still name it` | Sandboxes made from the pool still exist; it is deleted after them. |
| `warm pool <ns>/<name> deleted: the pool is switched off` | Done, but for the Secret (below). |
| `warm pool <ns>/<name> not found: nothing to remove` | There is no such Pool: already removed, or `name` or `namespace` is not what it was while the pool was on. |
| `warm pool <ns>/<name> not removed: kept by installation <installation>` | Another installation's Pool, named by its server's namespace or `installation`. Switch it off there. If that installation is gone, turn the pool on here, which takes the mark over, then off again. |
| `warm pool <ns>/<name> not removed: kept by a server that does not name its installation` | A server with the pool on has neither name. If it is yours, set `installation`, turn the pool on until it has marked the Pool again, then off. |
| `warm pool <ns>/<name> not removed: no opensandbox server wrote it` | The annotation is missing. Delete it by hand if it is yours. |
| `warm pool removal refused: the Pool changed since it was read; retrying` | A write came in between (409). Normal; the next interval starts from a new read. |
| `warm pool removal failed: <error>` | Every interval until fixed; a 403 means the server's Role lacks one of the verbs above. |

The Secret `egress_key_secret_name`, which a server made while the pool was on, stays: deleting it
would need a permission on Secrets the server has no other use for. Delete it by hand once the Pool is
deleted and nothing in the namespace refers to it. A sandbox paused after it came from the pool no
longer names the Pool, but its saved pod template still reads the Secret and needs it to resume, so
`kubectl -n <ns> get pods,batchsandboxes,sandboxsnapshots -o yaml | grep <secret name>` must print
nothing. Switching the pool on again makes a new Secret.

Refused at load: `warm_pool requires Kubernetes with workload_provider=batchsandbox.`,
`warm_pool requires [egress] with an image: every warm pod carries the sidecar.`,
`warm_pool.namespace is required with a tenant provider.` (also with `retire`), `warm_pool.image is required when
warm_pool.enabled`, `warm_pool.entrypoint must not be empty`, `warm_pool.name must be a short DNS
label`, `warm_pool.pool_max must be at least warm_pool.size`, `warm_pool requires
runtime.execd_run_as_init = false.`, `warm_pool.retire requires warm_pool.installation where the
server has no service account namespace (...)`. The response carries
`extensions["opensandbox.extensions.warm-claimed"] = "true"`.

| Key | Type | Default | Description |
|---|---|---|---|
| `enabled` | bool | `false` | Keep the pool and claim from it. |
| `resolve_claimed_homes` | bool | `false` (forced on with `enabled`) | Resolve a home name to the warm home claimed under it. Keep it on after switching the pool off. |
| `retire` | bool | `false` | With `enabled` off, drain and delete the Pool `name` in `namespace` (WM-38, above). No effect with `enabled` on. |
| `installation` | string | none | Names this installation in the Pool's kept mark where the server's pod has no service account namespace mounted, which is used otherwise (WM-38). A DNS label. |
| `name` | string | `osb-warm` | Pool name; pods are `<name>-<suffix>`, homes `<pod>-<home_volume_name>`. |
| `namespace` | string | none | The pool's namespace; required with a tenant provider, also with `retire`. With `retire`, where the Pool is removed from. |
| `size` | int | `3` | Warm pods kept ready. |
| `pool_max` | int | `24` | Controller ceiling for warm plus handed-out pods. |
| `image`, `entrypoint`, `resource_limits`, `resource_requests` | | | What a matching create must ask for. |
| `env` | map | `{}` | The sandbox container's environment while warm; nothing per person. |
| `home_volume_name`, `home_mount_path`, `home_storage`, `home_storage_class` | | `home`, `/home/user`, `10Gi`, none | The warm home claim. |
| `egress_key_secret_name` | string | `opensandbox-warm-pool-egress-key` | The Secret (key `key`) the sidecars derive their tokens from; made by the server. |
| `claim_prestart`, `claim_prestart_timeout_seconds` | list, int | `[]`, `5` | Hook execd runs at the claim, with the create's env. |
| `claim_timeout_seconds` | float | `3.0` | Budget for one claim before going cold. WM-33: no claim is made, and the create goes cold at once, when the Pool's `status.available` (ready, unallocated pods; each read has a 1 s request timeout and a 1.5 s overall bound, and a read that overlapped an allocation is taken once more, so this check adds at most about 3 s before the claim's own budget starts) less this server's claims not yet allocated is zero. It logs `warm pool <name>: cold create, no free pod (available=<n>, claims in flight=<m>)` -- no claim object exists for such a create, unlike `claim of no pod ... failed after ...: <cause>`, which is a claim that was made and failed before a pod was handed to it (out of budget, the pool reporting no ready pod, or an API error: the cause follows the colon). An unreadable Pool is asked as before. |
| `reconcile_interval_seconds` | float | `60` | How often the Pool is compared with the rendering and marked as kept; with `retire`, how often it is checked for draining and removal (WM-38). |
| `refill_max_starting` | int | unset | WM-35: at most this many pool pods starting (not yet Ready) at once, written as the Pool's `scaleStrategy.maxUnavailable`. A refill competes for CPU with the claims that emptied the pool: on a prod room of 16 against a pool of 16 (2026-10-18) the controller started its default 8 at once while the 16 claimed pods mounted their trees, and the node sat at 6-30 % idle. Unset keeps the controller's default, 25 % of the desired pods. A lower value refills more slowly: a burst right after a room finds fewer warm pods. |

## `[storage]`

Host-side storage related to **volume mounts** (host bind allowlist and OSSFS mount layout).

| Key | Type | Default | Description |
|-----|------|---------|-------------|
| `allowed_host_paths` | list of strings | `[]` | Absolute path **prefixes** allowed for **host** bind mounts. If **empty**, all host bind mounts are rejected (secure-by-default). |
| `ossfs_mount_root` | string | `"/mnt/ossfs"` | Host directory under which OSSFS-backed mounts are resolved (`<root>/<bucket>/...`). |
| `volume_default_size` | string | `"1Gi"` | Default storage size for auto-created Kubernetes PVCs when the caller does not specify a size in the PVC provisioning hints. |

Sandbox **volume** models (`host`, `pvc`, `ossfs`) in API requests are documented in the OpenAPI specs and OSEPs; this table only covers **server** storage settings.

---

## `[store]`

Configures the persistence backend for **server-managed resources**. This is a
server-wide store, not a snapshot-specific backend. Snapshot metadata is the
first resource persisted here; future persistent server resources should reuse
the same backend.

| Key | Type | Default | Description |
|-----|------|---------|-------------|
| `type` | string | `"sqlite"` | Server persistence backend type: `sqlite` or `postgresql`. |
| `path` | string | `"~/.opensandbox/opensandbox.db"` | Filesystem path to the SQLite database file used for server-managed metadata. Parent directories are created automatically when needed. |
| `postgresql.dsn` | string | unset | PostgreSQL connection string. Required when `type = "postgresql"`. In production, prefer the `OPENSANDBOX_STORE_POSTGRESQL_DSN` environment variable. |
| `postgresql.min_pool_size` | integer | `1` | Minimum number of PostgreSQL connections retained by each server process. |
| `postgresql.max_pool_size` | integer | `10` | Maximum number of PostgreSQL connections used by each server process. |
| `postgresql.connect_timeout_seconds` | integer | `5` | Maximum time to establish the initial PostgreSQL connections. |
| `postgresql.pool_timeout_seconds` | number | `5` | Maximum time to wait for a pooled PostgreSQL connection. |
| `postgresql.snapshot_recovery_interval_seconds` | number | `15` | Interval between unfinished snapshot recovery scans when PostgreSQL is paired with the Kubernetes runtime. This controls takeover latency, not correctness. |

**Notes**

- The default SQLite backend gives local and single-node deployments persistent
  metadata without requiring an external database service.
- PostgreSQL plus the Kubernetes runtime supports multiple active Server
  processes for public snapshot create, recovery, and delete. Servers coordinate
  through the deterministic `SandboxSnapshot` name and PostgreSQL state CAS;
  every replica may scan unfinished rows, but Kubernetes admits only one CR and
  only one terminal database transition wins.
- Kubernetes observation errors and create wait timeouts leave the PostgreSQL
  record in `Creating` for a later scan. The recovery interval controls how soon
  an already-active peer retries after a process crash; it is not a lease or an
  exactly-once guarantee.
- SQLite deployments and Docker snapshot execution retain their existing
  single-process recovery behavior. Do not use this setting as a general
  multi-active guarantee for those combinations.
- `OPENSANDBOX_STORE_POSTGRESQL_DSN` overrides `postgresql.dsn`, keeping database
  credentials out of configuration files and Kubernetes ConfigMaps.
- Switching backends does not copy existing snapshot metadata. Start with an
  empty PostgreSQL database or migrate existing records separately before cutover.
- `memory` is intentionally **not** the default because server-managed snapshot
  resources must survive process restarts.
- Higher-level components should depend on repository abstractions rather than
  importing `sqlite3` directly.

Example:

```toml
[store]
type = "postgresql"

[store.postgresql]
min_pool_size = 1
max_pool_size = 10
connect_timeout_seconds = 5
pool_timeout_seconds = 5
snapshot_recovery_interval_seconds = 15
```

```bash
export OPENSANDBOX_STORE_POSTGRESQL_DSN='postgresql://opensandbox:password@postgres:5432/opensandbox?sslmode=require'
```

For Kubernetes configuration, see [Kubernetes Deployment](../docs/deployment/index.md#use-postgresql-for-server-persistence).

---

## `[secure_runtime]`

Optional **strong isolation** runtimes (gVisor, Kata, Firecracker).

| Key | Type | Default | Description |
|-----|------|---------|-------------|
| `type` | string | `""` | **`""`** — default OCI runtime (runc). **`gvisor`**, **`kata`**, **`firecracker`**. **`firecracker`** is **Kubernetes-only**. |
| `docker_runtime` | string \| omitted | `null` | Docker **OCI runtime name** (e.g. `runsc` for gVisor, `kata-runtime` for Kata). |
| `k8s_runtime_class` | string \| omitted | `null` | Kubernetes **RuntimeClass** name (e.g. `gvisor`, `kata-qemu`, `kata-fc`). |

**Validation (summary):**

- If `type` is empty, **`docker_runtime`** and **`k8s_runtime_class`** must be omitted.
- If `type` is **`firecracker`**, **`k8s_runtime_class`** is **required** (`docker` runtime cannot use Firecracker).
- If `type` is **`gvisor`** or **`kata`**, at least one of **`docker_runtime`** or **`k8s_runtime_class`** must be set.

One Server process has one `[secure_runtime]` profile; API requests cannot select
a different runtime class. To offer multiple profiles in one Kubernetes cluster,
deploy separately addressed Server releases as described in
[Multiple Runtime Profiles on Kubernetes](../docs/guides/secure-container.md#multiple-runtime-profiles-on-kubernetes).

See [`docs/guides/secure-container.md`](../docs/guides/secure-container.md) for installation and node requirements.

---

## `[renew_intent]`

Auto-renew sandbox expiration when access is observed (lifecycle proxy and/or Redis queue). Off by default. Full design: [OSEP-0009](../oseps/0009-auto-renew-sandbox-on-ingress-access.md).

Use **dotted keys** under the same table for Redis (valid in TOML):

| Key | Type | Default | Description |
|-----|------|---------|-------------|
| `enabled` | boolean | `false` | Master switch for renew-on-access. |
| `min_interval_seconds` | integer | `60` | Minimum seconds between renewals for the same sandbox (cooldown). ≥ 1. |
| `redis.enabled` | boolean | `false` | Enable Redis list consumer for ingress-gateway renew intents. |
| `redis.dsn` | string \| omitted | `null` | Redis URL, e.g. `redis://127.0.0.1:6379/0`. **Required** when `redis.enabled = true`. |
| `redis.queue_key` | string | `"opensandbox:renew:intent"` | Redis list key for renew-intent payloads. |
| `redis.consumer_concurrency` | integer | `8` | Concurrent BRPOP workers (≥ 1). |

Per-sandbox enablement uses create request extensions (see OSEP-0009 and `example.config.toml` comments).

---

## `[otel]`

Optional OpenTelemetry metrics export for Server HTTP requests and SDK-reported sandbox creation latency (`POST /v1/metrics/events`). Off by default; the HTTP middleware and ingestion endpoint remain active but record as noops.

| Key | Type | Default | Description |
|-----|------|---------|-------------|
| `enabled` | boolean | `false` | Enable OTLP metrics export. |
| `endpoint` | string \| omitted | `null` | OTLP HTTP metrics endpoint. When omitted, uses `OTEL_EXPORTER_OTLP_ENDPOINT` / `OTEL_EXPORTER_OTLP_METRICS_ENDPOINT`. |
| `service_name` | string | `"opensandbox-server"` | `service.name` resource attribute. |
| `export_interval_millis` | integer | `60000` | Periodic export interval (≥ 1000). |

Exported metrics:

| Metric | Type | Unit | Attributes | Description |
|-----|------|------|------------|-------------|
| `server.http.request.duration` | Histogram | `ms` | `http_method`, `http_route`, `http_status_code` | Server HTTP request latency. Histogram count provides request volume. |
| `opensandbox.sandbox.create.duration` | Histogram | `ms` | `sdk.language`, `sdk.version`, `success` | SDK-reported creation latency from create start until ready or failure. |

The HTTP metric uses the matched route template rather than the raw request path. Requests that do not reach a matched route, including early authentication failures and unmatched URLs, use `http_route=unknown`. Standard HTTP methods are recorded in uppercase, while extension methods use `http_method=OTHER` to keep attribute cardinality bounded. The metric never includes sandbox IDs, tenant IDs, API keys, request or response bodies, query strings, or other unbounded request data.

---

## Environment variables (outside TOML)

These are read by the server or runtime code in addition to the TOML file:

| Variable | Where used | Description |
|----------|------------|-------------|
| `SANDBOX_CONFIG_PATH` | `config.py`, CLI | Path to the TOML file. Overrides the default `~/.sandbox.toml` when set. |
| `OPENSANDBOX_SERVER_API_KEY` | `config.py` | Overrides the API key from the TOML file. |
| `OPENSANDBOX_TENANTS_AUTH_TOKEN` | `config.py` | Overrides `[tenants] auth_token`, the secret shared with an HTTP tenant provider, so the TOML file need not be a secret. Ignored when there is no `[tenants]` block. See [Multi-tenancy](../docs/guides/multi-tenancy.md). |
| `DOCKER_HOST` | Docker service | Standard Docker daemon address (e.g. `unix:///var/run/docker.sock`). |
| `OTEL_EXPORTER_OTLP_ENDPOINT` | OTEL exporter | Default OTLP endpoint when `[otel].endpoint` is omitted. |
| `OTEL_EXPORTER_OTLP_METRICS_ENDPOINT` | OTEL exporter | Metrics-specific OTLP endpoint override. |

---

## Cross-field validation rules

Rules enforced when the full `AppConfig` is parsed (see `AppConfig.validate_runtime_blocks` in `config.py`):

1. **`runtime.type = "docker"`**  
   - Must **not** include `[kubernetes]` or `[agent_sandbox]`.  
   - If `[ingress]` is present, **`ingress.mode` must be `"direct"`**.  
   - **`secure_runtime.type = "firecracker"`** is not allowed.

2. **`runtime.type = "kubernetes"`**  
   - `[kubernetes]` is created with defaults if missing.  
   - `[agent_sandbox]` is **only** allowed when **`kubernetes.workload_provider`** (case-insensitive) is **`agent-sandbox`**.

3. **`ingress.mode = "gateway"`**  
   - `[ingress.gateway]` is **required**; address and `route.mode` must satisfy the validators (wildcard domain for `wildcard` route mode, no URL scheme in `address`, etc.).

4. **`secure_runtime`**  
   - See [Secure runtime](#secure_runtime) above.

---

## Source of truth

If this document and the running server disagree, prefer:

1. **`opensandbox_server/config.py`** — authoritative Pydantic schema and defaults.  
2. **Example TOML files** in the `server/` directory — reviewed snapshots for Docker/K8s.  
3. **Release notes** — for experimental flags and breaking changes.

For API request fields (create sandbox, `networkPolicy`, volumes, etc.), see the OpenAPI specs under [`specs/`](../specs/) and the main [Server README](README.md).
