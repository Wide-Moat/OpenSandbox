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
HTTP and WebSocket proxy routes for reaching services inside sandboxes via the lifecycle API.
"""

import hmac
import logging
import posixpath
from collections.abc import AsyncIterator, Iterator, Mapping
from enum import Enum, auto
from typing import Optional
from urllib.parse import quote, unquote, urlsplit

import anyio
from anyio.to_thread import run_sync
import httpx
import websockets
from fastapi import APIRouter, Request, WebSocket, status
from fastapi.exceptions import HTTPException
from fastapi.responses import StreamingResponse
from starlette.types import Receive, Scope, Send
from starlette.websockets import WebSocketDisconnect
from websockets.asyncio.client import ClientConnection
from websockets.frames import EXTERNAL_CLOSE_CODES, CloseCode
from websockets.typing import Origin

from opensandbox_server.api import lifecycle
from opensandbox_server.config import TenantsConfig, get_config
from opensandbox_server.api.schema import Endpoint
from opensandbox_server.middleware.auth import SANDBOX_API_KEY_HEADER
from opensandbox_server.services.constants import (
    EXECD_PORT,
    OPEN_SANDBOX_EGRESS_AUTH_HEADER,
    OPEN_SANDBOX_INGRESS_HEADER,
    OPEN_SANDBOX_SECURE_ACCESS_HEADER,
)
from opensandbox_server.tenants.context import get_current_tenant, set_current_tenant
from opensandbox_server.tenants.models import TenantEntry
from opensandbox_server.tenants.provider import TenantProviderOutage, TenantProviderUnavailable

logger = logging.getLogger(__name__)

# RFC 2616 Section 13.5.1
HOP_BY_HOP_HEADERS = {
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailer",
    "transfer-encoding",
    "upgrade",
}

# Uvicorn adds this to client-facing responses. Forwarding the backend value as
# well would produce a duplicate field on the wire.
SERVER_GENERATED_RESPONSE_HEADERS = {
    "server",
}

# OSEP-0009 per-request opt-out, mirroring ingress pkg/proxy/header.go.
# Exact sentinel only; unknown values are ignored (forward compatible).
ACCESS_RENEW_HEADER = "opensandbox-access-renew"  # "OpenSandbox-Access-Renew"
ACCESS_RENEW_SKIP_VALUE = "skip"

# Hop-control headers consumed by the proxy itself; never forwarded upstream.
PROXY_CONTROL_HEADERS = {
    ACCESS_RENEW_HEADER,
}

# ⚠ THE INGRESS GATEWAY ROUTES ON THESE, AND ONLY THIS SERVER MAY SET THEM. With
# [ingress] mode=gateway and route mode "header", the endpoint a port resolves to is the
# gateway plus "OpenSandbox-Ingress-To: <sandbox>-<port>". A caller's own copy, arriving
# lowercased from uvicorn, is a different dict key from the endpoint's, so both went out
# on the wire, the caller's first -- and the gateway reads the first. The caller then
# chose the sandbox and the port (execd's /internal/init on another tenant's sandbox)
# while every check here judged the port in the path. "OPEN-SANDBOX-INGRESS" is the
# gateway's deprecated spelling, still read when the current one is absent.
INGRESS_ROUTING_HEADERS = {
    OPEN_SANDBOX_INGRESS_HEADER.lower(),
    "open-sandbox-ingress",
}

SENSITIVE_HEADERS = {
    "authorization",
    "cookie",
    SANDBOX_API_KEY_HEADER.lower(),
    OPEN_SANDBOX_SECURE_ACCESS_HEADER.lower(),
}

FORWARDED_HEADERS = {
    "forwarded",
    "x-forwarded-for",
    "x-forwarded-host",
    "x-forwarded-port",
    "x-forwarded-proto",
    "x-real-ip",
}

# Handled by websockets on the outbound handshake; do not duplicate on additional_headers
WEBSOCKET_HANDSHAKE_HEADERS = {
    "origin",
    "sec-websocket-extensions",
    "sec-websocket-key",
    "sec-websocket-protocol",
    "sec-websocket-version",
}

router = APIRouter(tags=["Sandboxes"])

# The prefix of the control-plane routes execd serves on EXECD_PORT.
# POST /internal/init applies a RuntimeBinding -- the access-token hash, the environment,
# the lifecycle -- and execd answers it WITHOUT its access token, because the call has
# to work before a token exists. The control plane reaches it directly, never through
# this proxy, so nothing a proxy caller legitimately needs lives under that prefix.
_EXECD_INTERNAL_SEGMENT = "internal"
# More rounds of percent-decoding than execd ever applies. gin decodes the path once,
# and a hop through execd's own /proxy/ re-escapes what it forwards, so the execd behind
# it decodes that to the same path again. A path that would reveal /internal/ only after
# more rounds than this cannot reach it in execd, so it is forwarded, not refused: the
# cap is where looking stops, not a reason to say no.
_MAX_PATH_DECODE_ROUNDS = 4


def _decoded_forms(full_path: str) -> Iterator[str]:
    """Each form in which execd could route *full_path*, as execd would split it.

    The path as it is and after each round of percent-decoding, up to the cap, stopping
    once a round changes nothing. Each form is cut where the URL forwarded to execd is
    split and has ``\\`` read as ``/``.

    ⚠ A "?" OR "#" ENDS THE PATH. In a form it can only have come from a decoded %3F or
    %23, and the forwarded URL is split there: the rest is a query or a fragment, which
    execd does not route on. Resolving ".." across it would climb out of a path execd
    never sees -- internal/init?/../../x is /x to that arithmetic and /internal/init to
    execd. The decoding itself goes on over the uncut path.

    Both refusals below are judged over these forms and nothing else, so a spelling one
    of them sees the other sees too.
    """
    path = full_path
    for _ in range(_MAX_PATH_DECODE_ROUNDS + 1):
        yield path.split("?", 1)[0].split("#", 1)[0].replace("\\", "/")
        decoded = unquote(path)
        if decoded == path:
            return
        path = decoded


def _reaches_execd_internal(port: int, full_path: str) -> bool:
    """True when a proxied request would land on one of execd's /internal/ routes.

    Answered for the path as execd will route it, not as it arrived. execd (gin, with
    UseRawPath off) matches on the DECODED path, so ``internal%2Finit`` -- which this
    server decodes once and forwards as ``%2F`` -- is ``/internal/init`` by the time
    execd sees it. So every decoded form is checked. Dot segments and empty segments are
    resolved the same way, and a hop through execd's own reverse proxy
    (``/proxy/44772/...``, which it forwards to 127.0.0.1:44772, itself) is followed.
    """
    return port == EXECD_PORT and any(
        _routes_to_execd_internal(form) for form in _decoded_forms(full_path)
    )


def _routes_to_execd_internal(form: str) -> bool:
    """True when one of :func:`_decoded_forms` routes to an execd /internal/ route."""
    # Dot and empty segments resolved lexically; the leading "/" keeps ".." from
    # climbing above the root, and the filter drops the empty segments normpath keeps.
    segments = [segment for segment in posixpath.normpath("/" + form).split("/") if segment]

    while (
        len(segments) >= 2
        and segments[0].lower() == "proxy"
        and _names_execd_port(segments[1])
    ):
        segments = segments[2:]

    return bool(segments) and segments[0].lower() == _EXECD_INTERNAL_SEGMENT


def _names_execd_port(segment: str) -> bool:
    """True when Go's dialer would read *segment* as execd's port.

    ASCII digits only, as Go accepts, and compared without int(): any number of leading
    zeros is the same port to Go, while str.isdigit() also admits digits such as "²"
    that int() then rejects, and int() refuses a segment longer than 4300 digits.
    """
    return (
        segment.isascii()
        and segment.isdigit()
        and segment.lstrip("0") == str(EXECD_PORT)
    )


_EXECD_INTERNAL_REFUSAL = (
    "execd's /internal/ routes are the control plane's and are not reachable "
    "through the sandbox proxy."
)


def _leaves_the_proxied_port(full_path: str) -> bool:
    """True when dot segments in *full_path* climb above the root of the port it names.

    ⚠ THE PORT IN THE URL IS NOT ALWAYS WHERE THE REQUEST GOES. The endpoint a port
    resolves to can carry a path of its own: on Docker every port but 8080 is reached
    through execd itself, as ``<host>:<execd>/proxy/<port>``. The path is appended to
    that, and httpx resolves dot segments before sending -- so ``1234/../../internal/init``
    is ``/internal/init`` on execd, whatever the port check above concluded about 1234.
    Refusing any climb out of the port's root closes that for every runtime and every
    endpoint shape, rather than for the one shape the port check knows. Nothing a client
    legitimately sends climbs out of the root it named; the API-key check already refuses
    such a path from anonymous callers.

    Judged, like the execd check, over every one of :func:`_decoded_forms`.
    """
    return any(_climbs_above_root(form) for form in _decoded_forms(full_path))


def _climbs_above_root(form: str) -> bool:
    # Relative on purpose: normpath keeps a leading ".." only on a relative path.
    resolved = posixpath.normpath(form.lstrip("/") or ".")
    return resolved == ".." or resolved.startswith("../")


_PROXY_PATH_LEAVES_PORT_REFUSAL = (
    "the proxied path climbs out of the port it names; dot segments above its root "
    "are not forwarded."
)


def _build_proxy_target_url(
    endpoint: Endpoint,
    full_path: str,
    query_string: str,
    *,
    websocket: bool = False,
) -> str:
    """Build the backend URL from an endpoint plus optional path/query suffix.

    ``full_path`` must already be percent-encoded. The raw query is appended as-is
    for both HTTP and WebSocket. Passing it to httpx via ``params=`` would
    re-serialize it: repeated keys get regrouped, valueless keys gain ``=``,
    non-UTF-8 escapes become U+FFFD and ``%20`` turns into ``+``.
    """
    scheme = "ws" if websocket else "http"
    base = endpoint.endpoint.rstrip("/")
    normalized_path = full_path.lstrip("/")
    url = f"{scheme}://{base}"
    if normalized_path:
        url = f"{url}/{normalized_path}"
    if query_string:
        url = f"{url}?{query_string}"
    # uvicorn can pass a literal '#' through; httpx drops the fragment and the
    # websockets client rejects it. A '#' in the path also drops the query.
    return url.partition("#")[0]


def _raw_path_suffix(scope: Scope, full_path: str) -> str:
    """Return the client's still-encoded form of the decoded ``full_path`` match.

    Starlette binds ``{full_path:path}`` from the decoded path, where ``%2F``,
    ``%3F``, ``%23`` and ``%25`` are indistinguishable from ``/ ? # %``. The
    raw tail after as many ``/`` as precede the match is used only if it decodes
    back to ``full_path``; an encoded ``/`` earlier in the path shifts it and
    falls back to re-encoding the decoded value.
    """
    path: str = scope["path"]
    depth = path[: len(path) - len(full_path)].count("/")
    raw_path: bytes = scope.get("raw_path") or b""
    raw_suffix = raw_path.decode("latin-1").split("/", depth)[-1]
    return raw_suffix if unquote(raw_suffix) == full_path else quote(full_path)


def _filter_proxy_headers(
    headers: Mapping[str, str],
    endpoint_headers: Optional[dict[str, str]] = None,
    *,
    extra_excluded: Optional[set[str]] = None,
    connection_header: Optional[str] = None,
    internal: bool = False,
) -> dict[str, str]:
    """Drop transport/auth headers while preserving app-level headers.

    Endpoint-resolved headers are merged for routing, except secure-access
    credentials which callers must explicitly provide on server-proxy requests.

    When *internal* is True the call originates from a server-managed API route
    (e.g. ``/networkpolicy``) rather than from the external ``/proxy/{port}``
    path, so egress-auth credentials resolved from the endpoint are preserved.
    """
    excluded = (
        set(HOP_BY_HOP_HEADERS)
        | set(SENSITIVE_HEADERS)
        | set(FORWARDED_HEADERS)
        | PROXY_CONTROL_HEADERS
        | INGRESS_ROUTING_HEADERS
    )
    if extra_excluded:
        excluded.update(extra_excluded)
    if connection_header:
        excluded.update(
            h.strip().lower() for h in connection_header.split(",") if h.strip()
        )

    forwarded: dict[str, str] = {}
    for key, value in headers.items():
        key_lower = key.lower()
        if key_lower != "host" and key_lower not in excluded:
            forwarded[key] = value

    if endpoint_headers:
        endpoint_header_excluded = {
            OPEN_SANDBOX_SECURE_ACCESS_HEADER.lower(),
        } | FORWARDED_HEADERS
        if not internal:
            endpoint_header_excluded.add(OPEN_SANDBOX_EGRESS_AUTH_HEADER.lower())
        else:
            # Strip any inbound egress auth header so caller-supplied values cannot
            # shadow or duplicate the trusted endpoint token.
            forwarded = {
                k: v
                for k, v in forwarded.items()
                if k.lower() != OPEN_SANDBOX_EGRESS_AUTH_HEADER.lower()
            }
        resolved = {
            key: value
            for key, value in endpoint_headers.items()
            if key.lower() not in endpoint_header_excluded
        }
        # A header the endpoint sets replaces the caller's in any spelling. Keys here
        # are case-sensitive and HTTP names are not, so update() alone would send both.
        resolved_names = {key.lower() for key in resolved}
        forwarded = {k: v for k, v in forwarded.items() if k.lower() not in resolved_names}
        forwarded.update(resolved)
    return forwarded


def _set_forwarded_headers(
    headers: dict[str, str], request: Request | WebSocket
) -> None:
    """Rebuild proxy headers from the connection observed by this server."""
    scheme = request.url.scheme.lower()
    if scheme == "ws":
        scheme = "http"
    elif scheme == "wss":
        scheme = "https"
    headers["X-Forwarded-Proto"] = scheme

    inbound_host = request.headers.get("host", "")
    if inbound_host:
        headers["X-Forwarded-Host"] = inbound_host
    if request.client:
        headers["X-Forwarded-For"] = request.client.host


def _rewrite_proxy_location(
    location: str,
    request: Request,
    sandbox_id: str,
    port: int,
) -> str:
    """Keep root-relative redirects inside the current sandbox proxy route."""
    if not location.startswith("/") or location.startswith("//"):
        return location

    proxy_suffix = f"/sandboxes/{sandbox_id}/proxy/{port}"
    eip = (lifecycle.get_config().server.eip or "").strip().rstrip("/")
    if eip:
        external_url = eip if "://" in eip else f"//{eip}"
        external_prefix = urlsplit(external_url).path.rstrip("/")
        return f"{external_prefix}{proxy_suffix}{location}"

    proxy_start = request.url.path.find(proxy_suffix)
    if proxy_start < 0:
        return location
    proxy_path = request.url.path[: proxy_start + len(proxy_suffix)]
    return f"{proxy_path}{location}"


def _schedule_proxy_renew(request: Request | WebSocket, sandbox_id: str) -> None:
    if request.headers.get(ACCESS_RENEW_HEADER, "") == ACCESS_RENEW_SKIP_VALUE:
        return
    proxy_renew = getattr(request.app.state, "proxy_renew_coordinator", None)
    if proxy_renew is not None:
        proxy_renew.schedule(sandbox_id)


async def _authenticate_websocket_tenant(websocket: WebSocket) -> bool:
    """Authenticate WebSocket connections in multi-tenant mode.

    BaseHTTPMiddleware only intercepts HTTP requests, so WebSocket
    connections must be authenticated here to establish tenant context.
    Returns True if the request is authorized (or single-tenant mode).
    """
    import asyncio

    provider = getattr(websocket.app.state, "tenant_provider", None)
    if provider is None:
        return True

    api_key = websocket.headers.get(SANDBOX_API_KEY_HEADER)
    if not api_key:
        await _fail_client_websocket(
            websocket, status.WS_1008_POLICY_VIOLATION, "missing API key"
        )
        return False

    try:
        tenant = await asyncio.to_thread(provider.lookup, api_key)
    except TenantProviderUnavailable:
        tenants = getattr(get_config(), "tenants", None)
        if tenants is not None and tenants.enforce_ownership:
            # WM-40: the same outage, whichever of the two checks of the strict profile met it.
            await _fail_client_websocket(
                websocket, status.WS_1013_TRY_AGAIN_LATER, _KEY_CHECK_UNAVAILABLE
            )
        else:
            await _fail_client_websocket(
                websocket, status.WS_1011_INTERNAL_ERROR, "tenant provider unavailable"
            )
        return False

    if tenant is None:
        await _fail_client_websocket(
            websocket, status.WS_1008_POLICY_VIOLATION, "invalid API key"
        )
        return False

    set_current_tenant(tenant)
    return True


async def _close_backend_response(resp: httpx.Response) -> None:
    """Return a streamed backend response to httpx's pool, even during cancellation."""
    with anyio.CancelScope(shield=True):
        await resp.aclose()


async def _stream_backend_response(resp: httpx.Response) -> AsyncIterator[bytes]:
    """Yield raw backend chunks so content-encoding still matches the body bytes."""
    async for chunk in resp.aiter_raw():
        yield chunk


class _ProxyStreamingResponse(StreamingResponse):
    """Streaming response that owns and always releases its httpx response."""

    def __init__(
        self,
        resp: httpx.Response,
        *,
        status_code: int,
        raw_headers: list[tuple[bytes, bytes]],
        authorization: Optional["_ProxyAuthorization"] = None,
    ) -> None:
        self._authorization = authorization
        self._backend_response = resp
        super().__init__(
            content=_stream_backend_response(resp),
            status_code=status_code,
        )
        # A mapping would collapse repeated fields such as Set-Cookie.
        self.raw_headers = raw_headers

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            if self._authorization is None:
                await super().__call__(scope, receive, send)
            else:
                async with anyio.create_task_group() as group:
                    group.start_soon(self._authorization.watch, group.cancel_scope)
                    try:
                        await super().__call__(scope, receive, send)
                    finally:
                        group.cancel_scope.cancel()
        finally:
            # The body iterator may never start if the downstream disconnects
            # while Starlette sends response headers. Keep ownership here so
            # that connection is still returned to the shared httpx pool.
            await _close_backend_response(self._backend_response)


def _verify_secure_access(endpoint: Endpoint, caller_headers: Mapping[str, str]) -> None:
    """Enforce OpenSandbox-Secure-Access validation on server-proxy requests.

    When endpoint resolution returns a secure-access token, the caller must
    supply the same header value.  Raises 401 for missing or mismatched tokens.
    Uses constant-time comparison to avoid timing side-channels.
    """
    if not endpoint.headers:
        return
    expected_token = endpoint.headers.get(OPEN_SANDBOX_SECURE_ACCESS_HEADER)
    if not expected_token:
        return
    caller_token = None
    for key, value in caller_headers.items():
        if key.lower() == OPEN_SANDBOX_SECURE_ACCESS_HEADER.lower():
            caller_token = value
            break
    if not caller_token or not hmac.compare_digest(
        caller_token.encode(), expected_token.encode()
    ):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail={
                "code": "MISSING_OR_INVALID_SECURE_ACCESS",
                "message": (
                    "This sandbox requires the "
                    f"{OPEN_SANDBOX_SECURE_ACCESS_HEADER} header for access."
                ),
            },
        )


async def _proxy_http_request(
    request: Request,
    sandbox_id: str,
    port: int,
    full_path: str,
    *,
    internal: bool = False,
) -> StreamingResponse:
    # Before the endpoint is resolved: a refused request costs no lookup and does not
    # renew the sandbox. Server-managed routes (internal=True) never target execd.
    if not internal and _leaves_the_proxied_port(full_path):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "code": "PROXY_PATH_LEAVES_PORT",
                "message": _PROXY_PATH_LEAVES_PORT_REFUSAL,
            },
        )
    if not internal and _reaches_execd_internal(port, full_path):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "code": "EXECD_INTERNAL_PATH_FORBIDDEN",
                "message": _EXECD_INTERNAL_REFUSAL,
            },
        )
    authorization = await _strict_proxy_authorization(request)
    resolve_internal = get_config().proxy.resolve_internal
    endpoint = lifecycle.sandbox_service.get_endpoint(
        sandbox_id,
        port,
        resolve_internal=resolve_internal,
        use_proxy_host=not resolve_internal,
    )
    _verify_secure_access(endpoint, request.headers)
    _schedule_proxy_renew(request, sandbox_id)
    query_string = request.scope.get("query_string", b"").decode()
    target_url = _build_proxy_target_url(endpoint, full_path, query_string, websocket=False)
    client: httpx.AsyncClient = request.app.state.http_client

    try:
        upgrade_header = request.headers.get("Upgrade", "")
        if upgrade_header.lower() == "websocket":
            raise HTTPException(
                status_code=400,
                detail="Websocket upgrade is not supported yet",
            )

        headers = _filter_proxy_headers(
            request.headers,
            endpoint.headers,
            connection_header=request.headers.get("connection"),
            internal=internal,
        )
        # Forwarded headers are stripped above and rebuilt from the connection
        # observed by this trusted proxy, so clients cannot spoof transport state.
        _set_forwarded_headers(headers, request)

        stream_body = request.method in ("POST", "PUT", "PATCH", "DELETE")
        req = client.build_request(
            method=request.method,
            url=target_url,
            headers=headers,
            content=request.stream() if stream_body else None,
        )

        resp = await client.send(req, stream=True)

        try:
            hop_by_hop = set(HOP_BY_HOP_HEADERS)
            connection_header = resp.headers.get("connection")
            if connection_header:
                hop_by_hop.update(
                    header.strip().lower()
                    for header in connection_header.split(",")
                    if header.strip()
                )
            response_header_exclusions = hop_by_hop | SERVER_GENERATED_RESPONSE_HEADERS
            response_headers = [
                (
                    key.lower(),
                    _rewrite_proxy_location(
                        value.decode("latin-1"), request, sandbox_id, port
                    ).encode("latin-1")
                    if key.lower() == b"location"
                    else value,
                )
                for key, value in resp.headers.raw
                if key.decode("latin-1").lower() not in response_header_exclusions
            ]

            return _ProxyStreamingResponse(
                resp,
                status_code=resp.status_code,
                raw_headers=response_headers,
                authorization=authorization,
            )
        except BaseException:
            # Until ownership passes to _ProxyStreamingResponse, any failure
            # after client.send() must release the acquired pool connection.
            await _close_backend_response(resp)
            raise
    except (httpx.ConnectError, httpx.ConnectTimeout) as e:
        raise HTTPException(
            status_code=502,
            detail={
                "code": "BACKEND_CONNECTION_FAILED",
                "message": f"Could not connect to the backend sandbox {endpoint.endpoint}: {e}",
            },
        ) from e
    except (httpx.ReadTimeout, httpx.WriteTimeout) as e:
        raise HTTPException(
            status_code=504,
            detail={
                "code": "BACKEND_TIMEOUT",
                "message": f"The backend sandbox {endpoint.endpoint} did not respond in time: {e}",
            },
        ) from e
    except (httpx.ReadError, httpx.WriteError, httpx.RemoteProtocolError) as e:
        raise HTTPException(
            status_code=502,
            detail={
                "code": "BACKEND_RESPONSE_FAILED",
                "message": f"The backend sandbox {endpoint.endpoint} dropped the connection or sent an invalid response: {e}",
            },
        ) from e
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(
            status_code=500, detail=f"An internal error occurred in the proxy: {e}"
        ) from e


async def _fail_client_websocket(websocket: WebSocket, code: int, reason: str = "") -> None:
    """
    Accept then close so the client receives a WebSocket close frame (not only HTTP failure).

    Per ASGI/Starlette, closing before accept yields handshake-level errors instead of
    a proper close code on the WebSocket connection.
    """
    try:
        await websocket.accept()
    except RuntimeError:
        pass
    try:
        await websocket.close(code=code, reason=reason[:123])
    except RuntimeError:
        pass


def _client_websocket_close_code(code: int | None) -> int:
    """Map non-transmittable close codes to a legal client close code."""
    if code is None:
        return status.WS_1000_NORMAL_CLOSURE
    if code in EXTERNAL_CLOSE_CODES or 3000 <= code < 5000:
        return code
    return status.WS_1011_INTERNAL_ERROR


def _backend_websocket_close_code(code: int | None) -> int:
    """Map non-transmittable disconnect codes to a legal backend close code.

    ASGI reports ``1005`` when the client closed without a status code and
    ``1006`` when the connection dropped without a Close frame. RFC 6455 7.4.1
    reserves both for local use, so relaying either to the backend is rejected
    when the Close frame is serialized.
    """
    if code is None:
        return status.WS_1000_NORMAL_CLOSURE
    if code in EXTERNAL_CLOSE_CODES or 3000 <= code < 5000:
        return code
    if code == CloseCode.NO_STATUS_RCVD:
        # The client did send a Close frame, it just carried no status code.
        return status.WS_1000_NORMAL_CLOSURE
    return status.WS_1001_GOING_AWAY


async def _relay_client_messages(
    websocket: WebSocket,
    backend: ClientConnection,
    cancel_scope: anyio.CancelScope,
) -> None:
    try:
        while True:
            message = await websocket.receive()
            if message["type"] == "websocket.receive":
                if message.get("text") is not None:
                    await backend.send(message["text"])
                elif message.get("bytes") is not None:
                    await backend.send(message["bytes"])
            elif message["type"] == "websocket.disconnect":
                await backend.close(
                    code=_backend_websocket_close_code(message.get("code")),
                    reason=message.get("reason") or "",
                )
                return
    except WebSocketDisconnect as exc:
        await backend.close(
            code=_backend_websocket_close_code(exc.code),
            reason=getattr(exc, "reason", "") or "",
        )
    finally:
        cancel_scope.cancel()


async def _relay_backend_messages(
    websocket: WebSocket,
    backend: ClientConnection,
    cancel_scope: anyio.CancelScope,
) -> None:
    try:
        while True:
            payload = await backend.recv()
            if isinstance(payload, bytes):
                await websocket.send_bytes(payload)
            else:
                await websocket.send_text(payload)
    except websockets.ConnectionClosed as exc:
        try:
            await websocket.close(
                code=_client_websocket_close_code(exc.code),
                reason=exc.reason or "",
            )
        except RuntimeError:
            pass
    finally:
        cancel_scope.cancel()


# Strict streams refresh against the identity endpoint, not its TTL cache.
_PROXY_RECHECK_SECONDS = 30.0
# On top of [tenants] timeout_seconds, so that the provider's own timeout is what is reported.
_PROXY_AUTH_TIMEOUT_MARGIN_SECONDS = 1.0

_KEY_CHECK_UNAVAILABLE = "Tenant authentication service is temporarily unavailable."


class _KeyCheck(Enum):
    """What one check of an open connection's key came to (WM-40)."""

    CONFIRMED = auto()
    # The endpoint refused the key, or named someone else than the connection's owner.
    REFUSED = auto()
    # The endpoint could not be asked. Nothing is known against the key.
    OUTAGE = auto()
    # The endpoint answered, and the answer neither confirms the key nor refuses it.
    UNCONFIRMED = auto()


class _ProxyAuthorization:
    def __init__(self, connection: Request | WebSocket, tenants: TenantsConfig) -> None:
        self.provider = getattr(connection.app.state, "tenant_provider", None)
        self.key = connection.headers.get(SANDBOX_API_KEY_HEADER)
        tenant = get_current_tenant()
        self.identity = (tenant.subject, tenant.namespace) if tenant else None
        self.timeout = tenants.timeout_seconds + _PROXY_AUTH_TIMEOUT_MARGIN_SECONDS
        self.outage_grace = tenants.proxy_stream_outage_grace_seconds
        self.confirmed_at = float("-inf")

    async def check(self, max_age_seconds: float = 0.0) -> _KeyCheck:
        """Ask whose the key is; an identity checked less than *max_age_seconds* ago will do."""
        refresh = getattr(self.provider, "lookup_fresh", None)
        if not callable(refresh) or not self.key or not self.identity or not self.identity[0]:
            return _KeyCheck.REFUSED
        # A provider that cannot tell how old an identity is, is asked every time.
        recent = getattr(self.provider, "lookup_recent", None)
        if max_age_seconds > 0 and callable(recent):
            lookup, args = recent, (self.key, max_age_seconds)
        else:
            lookup, args, max_age_seconds = refresh, (self.key,), 0.0
        asked_at = anyio.current_time()
        # No identity, key, provider response or upstream error enters logs.
        try:
            with anyio.fail_after(self.timeout):
                tenant = await run_sync(lookup, *args, abandon_on_cancel=True)
        except (TenantProviderOutage, TimeoutError):
            return _KeyCheck.OUTAGE
        except Exception:
            return _KeyCheck.UNCONFIRMED
        if not isinstance(tenant, TenantEntry) or (tenant.subject, tenant.namespace) != self.identity:
            return _KeyCheck.REFUSED
        self.confirmed_at = asked_at - max_age_seconds
        return _KeyCheck.CONFIRMED

    async def watch(self, cancel_scope: anyio.CancelScope, websocket: Optional[WebSocket] = None) -> None:
        """End the stream once its key is refused, or has gone unconfirmed for too long.

        An outage of the identity endpoint says nothing about the key, so the stream is kept
        through one, up to the grace since the last check that confirmed the key. The checks
        go on meanwhile, and the first refusal ends the stream like any other.
        """
        outage = False
        while True:
            pause = _PROXY_RECHECK_SECONDS
            if outage:
                pause = min(pause, max(0.0, self.confirmed_at + self.outage_grace - anyio.current_time()))
            await anyio.sleep(pause)
            result = await self.check()
            if result is _KeyCheck.CONFIRMED:
                outage = False
                continue
            if (
                result is _KeyCheck.OUTAGE
                and anyio.current_time() < self.confirmed_at + self.outage_grace
            ):
                if not outage:
                    logger.warning(
                        "Key check unavailable; an open proxied stream is kept for up to "
                        f"{self.outage_grace:g}s since its last confirmed check"
                    )
                outage = True
                continue
            logger.warning(f"Closing an open proxied stream: key check {result.name.lower()}")
            if websocket is not None:
                with anyio.move_on_after(5, shield=True):
                    try:
                        if result is _KeyCheck.REFUSED:
                            await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
                        else:
                            await websocket.close(
                                code=status.WS_1013_TRY_AGAIN_LATER, reason=_KEY_CHECK_UNAVAILABLE
                            )
                    except Exception:
                        pass
            cancel_scope.cancel()
            return


async def _strict_proxy_authorization(connection: Request | WebSocket) -> Optional[_ProxyAuthorization]:
    """Check the key before a backend is resolved; None when ownership is not enforced.

    Raises 401 for a refused key and 503 when the check cannot be made. An ordinary HTTP call
    accepts an identity checked a few seconds ago; a WebSocket, which lives long, does not.
    """
    tenants = getattr(get_config(), "tenants", None)
    if tenants is None or not tenants.enforce_ownership:
        return None
    authorization = _ProxyAuthorization(connection, tenants)
    is_websocket = isinstance(connection, WebSocket)
    result = await authorization.check(0.0 if is_websocket else tenants.proxy_identity_max_age_seconds)
    if result is _KeyCheck.REFUSED:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail={
                "code": "INVALID_API_KEY",
                "message": "Authentication credentials are invalid. Check your API key and try again.",
            },
        )
    if result is not _KeyCheck.CONFIRMED:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={"code": "TENANT_PROVIDER_UNAVAILABLE", "message": _KEY_CHECK_UNAVAILABLE},
        )
    return authorization


async def _proxy_websocket_request(
    websocket: WebSocket,
    sandbox_id: str,
    port: int,
    full_path: str,
) -> None:
    if not await _authenticate_websocket_tenant(websocket):
        return
    try:
        authorization = await _strict_proxy_authorization(websocket)
    except HTTPException as exc:
        if exc.status_code == status.HTTP_503_SERVICE_UNAVAILABLE:
            await _fail_client_websocket(
                websocket, status.WS_1013_TRY_AGAIN_LATER, _KEY_CHECK_UNAVAILABLE
            )
        else:
            await _fail_client_websocket(websocket, status.WS_1008_POLICY_VIOLATION)
        return

    if _leaves_the_proxied_port(full_path):
        await _fail_client_websocket(
            websocket, status.WS_1008_POLICY_VIOLATION, _PROXY_PATH_LEAVES_PORT_REFUSAL
        )
        return
    if _reaches_execd_internal(port, full_path):
        await _fail_client_websocket(
            websocket, status.WS_1008_POLICY_VIOLATION, _EXECD_INTERNAL_REFUSAL
        )
        return

    try:
        resolve_internal = get_config().proxy.resolve_internal
        endpoint = lifecycle.sandbox_service.get_endpoint(
            sandbox_id,
            port,
            resolve_internal=resolve_internal,
            use_proxy_host=not resolve_internal,
        )
    except HTTPException as exc:
        logger.warning(
            f"Rejecting websocket proxy request for sandbox={sandbox_id} "
            f"port={port}: {exc.detail}"
        )
        await _fail_client_websocket(
            websocket,
            status.WS_1011_INTERNAL_ERROR,
            str(exc.detail) if exc.detail else "",
        )
        return

    try:
        _verify_secure_access(endpoint, dict(websocket.headers))
    except HTTPException:
        await _fail_client_websocket(
            websocket,
            status.WS_1008_POLICY_VIOLATION,
            "Missing or invalid secure-access token",
        )
        return

    _schedule_proxy_renew(websocket, sandbox_id)
    query_string = websocket.scope.get("query_string", b"").decode()
    target_url = _build_proxy_target_url(
        endpoint,
        full_path,
        query_string,
        websocket=True,
    )
    headers = _filter_proxy_headers(
        dict(websocket.headers),
        endpoint.headers,
        extra_excluded=WEBSOCKET_HANDSHAKE_HEADERS,
        connection_header=websocket.headers.get("connection"),
    )
    _set_forwarded_headers(headers, websocket)
    subprotocols = list(websocket.scope.get("subprotocols", []))
    raw_origin = websocket.headers.get("origin")
    origin: Origin | None = Origin(raw_origin) if raw_origin else None

    try:
        # Do not inherit websockets' default max_size (1 MiB); proxy should not cap payloads.
        async with websockets.connect(
            target_url,
            additional_headers=headers or None,
            subprotocols=subprotocols or None,
            origin=origin,
            max_size=None,
        ) as backend:
            await websocket.accept(subprotocol=backend.subprotocol)
            async with anyio.create_task_group() as task_group:
                if authorization is not None:
                    task_group.start_soon(authorization.watch, task_group.cancel_scope, websocket)
                task_group.start_soon(
                    _relay_client_messages,
                    websocket,
                    backend,
                    task_group.cancel_scope,
                )
                task_group.start_soon(
                    _relay_backend_messages,
                    websocket,
                    backend,
                    task_group.cancel_scope,
                )
    except websockets.InvalidStatus as exc:
        logger.warning(
            f"Backend websocket handshake failed for sandbox={sandbox_id} "
            f"port={port}: {exc}"
        )
        await _fail_client_websocket(websocket, status.WS_1008_POLICY_VIOLATION, "")
    except OSError as exc:
        logger.warning(
            f"Could not connect websocket proxy for sandbox={sandbox_id} "
            f"port={port}: {exc}"
        )
        await _fail_client_websocket(websocket, status.WS_1011_INTERNAL_ERROR, "")
    except Exception:
        logger.exception(
            f"Unexpected websocket proxy failure for sandbox={sandbox_id} port={port}"
        )
        await _fail_client_websocket(websocket, status.WS_1011_INTERNAL_ERROR, "")


async def proxy_sandbox_endpoint_root(
    request: Request,
    sandbox_id: str,
    port: int,
):
    """Proxy HTTP requests targeting the backend root path."""
    return await _proxy_http_request(request, sandbox_id, port, "")


async def proxy_sandbox_endpoint_request(
    request: Request,
    sandbox_id: str,
    port: int,
    full_path: str,
):
    """Proxy HTTP requests to sandbox-backed services."""
    return await _proxy_http_request(
        request, sandbox_id, port, _raw_path_suffix(request.scope, full_path)
    )


_PROXY_HTTP_METHODS = ("GET", "POST", "PUT", "DELETE", "PATCH")
_PROXY_OPENAPI_EXTRA = {
    "responses": {
        "200": {
            "description": "Response from the sandbox service; body and media type are backend-defined.",
            "content": {"*/*": {}},
        },
        "default": {
            "description": (
                "Response from the sandbox service with a backend-defined status, body, "
                "and media type. Server-generated errors may also be returned."
            ),
            "content": {"*/*": {}},
        },
    }
}

# Keep the multi-method route first for runtime dispatch so 405 responses retain
# the complete Allow header. The method-specific routes provide unique OpenAPI IDs.
# Merge response metadata via openapi_extra after FastAPI adds validation errors;
# responses={"default": ...} would suppress its automatic 422 response.
router.add_api_route(
    "/sandboxes/{sandbox_id}/proxy/{port}",
    proxy_sandbox_endpoint_root,
    methods=list(_PROXY_HTTP_METHODS),
    include_in_schema=False,
)

for _method in _PROXY_HTTP_METHODS:
    router.add_api_route(
        "/sandboxes/{sandbox_id}/proxy/{port}",
        proxy_sandbox_endpoint_root,
        methods=[_method],
        response_class=StreamingResponse,
        openapi_extra=_PROXY_OPENAPI_EXTRA,
    )

router.add_api_route(
    "/sandboxes/{sandbox_id}/proxy/{port}/{full_path:path}",
    proxy_sandbox_endpoint_request,
    methods=list(_PROXY_HTTP_METHODS),
    include_in_schema=False,
)

for _method in _PROXY_HTTP_METHODS:
    router.add_api_route(
        "/sandboxes/{sandbox_id}/proxy/{port}/{full_path:path}",
        proxy_sandbox_endpoint_request,
        methods=[_method],
        response_class=StreamingResponse,
        openapi_extra=_PROXY_OPENAPI_EXTRA,
    )


@router.websocket("/sandboxes/{sandbox_id}/proxy/{port}")
async def proxy_sandbox_endpoint_root_websocket(
    websocket: WebSocket,
    sandbox_id: str,
    port: int,
):
    """Proxy WebSocket connections targeting the backend root path."""
    await _proxy_websocket_request(websocket, sandbox_id, port, "")


@router.websocket("/sandboxes/{sandbox_id}/proxy/{port}/{full_path:path}")
async def proxy_sandbox_endpoint_request_websocket(
    websocket: WebSocket,
    sandbox_id: str,
    port: int,
    full_path: str,
):
    """Proxy WebSocket connections to sandbox-backed services."""
    await _proxy_websocket_request(
        websocket, sandbox_id, port, _raw_path_suffix(websocket.scope, full_path)
    )
