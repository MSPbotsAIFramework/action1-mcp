# Copyright 2026 MSPbots.ai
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
"""Async client for the Action1 REST API (OAuth 2.0 client credentials)."""

import asyncio
import logging
import time
from dataclasses import dataclass
from http.cookiejar import CookieJar, DefaultCookiePolicy
from typing import Any

import httpx

from ._json import error_envelope
from .config import DEFAULT_REGION, REGION_BASE_URLS

logger = logging.getLogger("action1_mcp.api")

_TIMEOUT = httpx.Timeout(connect=5.0, read=30.0, write=10.0, pool=5.0)
_RETRYABLE_STATUS = {429, 500, 502, 503, 504}
_MAX_RETRIES = 2
_MAX_BACKOFF_SECONDS = 20.0
# Whole-call budget including retries; the gateway times a tool call out at 120s.
_CALL_BUDGET_SECONDS = 100.0

# One connection pool for the process. It never holds credentials: the
# Authorization header is built per request from the caller's own
# credentials, so sharing the pool across tenants is safe.
_shared_http_client: httpx.AsyncClient | None = None


class _RejectAllCookies(DefaultCookiePolicy):
    """Never store or send a cookie: the HTTP client is shared by every tenant."""

    def set_ok(self, cookie, request) -> bool:  # noqa: ANN001 - stdlib signature
        return False

    def return_ok(self, cookie, request) -> bool:  # noqa: ANN001 - stdlib signature
        return False


def _no_cookies() -> CookieJar:
    # A plain CookieJar: httpx uses it as is (an httpx.Cookies would be copied into a default jar).
    return CookieJar(policy=_RejectAllCookies())


def _get_shared_http_client() -> httpx.AsyncClient:
    global _shared_http_client
    if _shared_http_client is None:
        _shared_http_client = httpx.AsyncClient(cookies=_no_cookies(), timeout=_TIMEOUT)
    return _shared_http_client


# status_code -> (error code, retryable). 0 means no HTTP response at all
# (connection error or timeout).
_STATUS_TO_CODE: dict[int, tuple[str, bool]] = {
    0: ("upstream_error", True),
    400: ("invalid_argument", False),
    401: ("unauthorized", False),
    403: ("unauthorized", False),
    404: ("not_found", False),
    422: ("invalid_argument", False),
    429: ("rate_limited", True),
}


def classify_status(status_code: int) -> tuple[str, bool]:
    if status_code in _STATUS_TO_CODE:
        return _STATUS_TO_CODE[status_code]
    if status_code >= 500:
        return "upstream_error", True
    if status_code >= 400:
        return "invalid_argument", False
    return "upstream_error", True


class Action1Error(Exception):
    def __init__(self, status_code: int, message: str, timed_out: bool = False):
        self.status_code = status_code
        self.message = message
        self.timed_out = timed_out
        super().__init__(f"Action1 API error {status_code}: {message}")

    def to_envelope(self) -> str:
        code, retryable = classify_status(self.status_code)
        return error_envelope(code, self.message, retryable)


@dataclass(frozen=True)
class Action1Credentials:
    api_key: str
    secret: str
    region: str = DEFAULT_REGION
    default_org_id: str | None = None
    # Set when a header value is malformed: tools then return invalid_argument
    # instead of calling Action1, while tools/list still works.
    header_error: str | None = None

    def __repr__(self) -> str:  # never leak secrets into logs or tracebacks
        return (
            "Action1Credentials(api_key=<redacted>, secret=<redacted>, "
            f"region={self.region!r}, default_org_id={self.default_org_id!r})"
        )


class Action1Client:
    """Action1 API wrapper for one caller's credentials.

    The OAuth access token is fetched lazily and kept only on this instance,
    which lives for a single MCP request; it is never cached across requests.
    """

    def __init__(self, credentials: Action1Credentials, http_client: httpx.AsyncClient | None = None):
        self._credentials = credentials
        self._http = http_client
        self.header_error = credentials.header_error
        self._access_token: str | None = None
        self.base_url = REGION_BASE_URLS[credentials.region]

    @property
    def region(self) -> str:
        return self._credentials.region

    @property
    def default_org_id(self) -> str | None:
        return self._credentials.default_org_id

    async def _token(self) -> str:
        if self._access_token is None:
            http = self._http or _get_shared_http_client()
            try:
                resp = await http.post(
                    f"{self.base_url}/oauth2/token",
                    json={"client_id": self._credentials.api_key, "client_secret": self._credentials.secret},
                    headers={"Accept": "application/json"},
                )
            except httpx.RequestError as e:
                raise Action1Error(0, f"Network error requesting an Action1 token: {type(e).__name__}") from e
            logger.info("action1_api method=POST path=/oauth2/token status=%s", resp.status_code)
            if resp.status_code in (400, 401, 403):
                raise Action1Error(401, "Action1 rejected the API key / secret (token request failed)")
            if resp.status_code >= 400:
                raise Action1Error(resp.status_code, _error_message(resp))
            token = (_parse_body(resp) or {}).get("access_token")
            if not token:
                raise Action1Error(502, "Action1 token response had no access_token")
            self._access_token = token
        return self._access_token

    async def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {await self._token()}", "Accept": "application/json"}

    async def get(self, path: str, params: dict[str, Any] | None = None, retry_timeouts: bool = True) -> Any:
        return await self.request("GET", path, params=params, retry_timeouts=retry_timeouts)

    async def post(self, path: str, params: dict[str, Any] | None = None, body: Any = None) -> Any:
        return await self.request("POST", path, params=params, body=body)

    async def request(
        self,
        method: str,
        path: str,
        params: dict[str, Any] | None = None,
        body: Any = None,
        retry_timeouts: bool = True,
        *,
        retry: bool = True,
        headers: dict[str, str] | None = None,
        strict_write: bool = False,
        text_limit: int = 2000,
    ) -> Any:
        """``retry_timeouts=False`` fails right after the first timeout (other errors still retry).

        ``strict_write`` (generated change tools): only a clear answer confirms the change. A redirect or an answer that
        is not JSON is an error; an empty 204 comes back as ``{"no_content": True}``.
        """
        http = self._http or _get_shared_http_client()
        url = f"{self.base_url}{path}"
        query = {k: _param_value(v) for k, v in (params or {}).items() if v is not None}
        headers = {**(headers or {}), **await self._headers()}
        if body is not None:
            headers["Content-Type"] = "application/json"

        started = time.monotonic()
        attempt = 0
        while True:
            t0 = time.monotonic()
            try:
                resp = await http.request(method, url, params=query, json=body, headers=headers)
            except httpx.TimeoutException as e:
                status, error = 0, Action1Error(0, f"Timed out calling Action1 ({method} {path})", timed_out=True)
                resp, exc = None, e
            except httpx.RequestError as e:
                status = 0
                error = Action1Error(0, f"Network error calling Action1 ({method} {path}): {type(e).__name__}")
                resp, exc = None, e
            else:
                status, error, exc = resp.status_code, None, None

            logger.info(
                "action1_api method=%s path=%s status=%s ms=%d attempt=%d",
                method,
                path,
                status,
                (time.monotonic() - t0) * 1000,
                attempt,
            )

            retryable = status == 0 or status in _RETRYABLE_STATUS
            if error is not None and error.timed_out and not retry_timeouts:
                retryable = False
            if retry and retryable and attempt < _MAX_RETRIES:
                delay = _retry_delay(resp, attempt)
                if time.monotonic() - started + delay < _CALL_BUDGET_SECONDS:
                    attempt += 1
                    await asyncio.sleep(delay)
                    continue

            if error is not None:
                raise error from exc
            assert resp is not None
            if resp.status_code >= 400:
                raise Action1Error(resp.status_code, _error_message(resp))
            if strict_write:
                if resp.status_code >= 300:  # a redirect is not followed and not a confirmation
                    raise Action1Error(resp.status_code, f"Action1 answered with a redirect (HTTP {resp.status_code})")
                if resp.status_code == 204:
                    return {"no_content": True}
                if resp.content:
                    try:
                        resp.json()
                    except ValueError:
                        raise Action1Error(resp.status_code, "Action1 answered with something that is not JSON") from None
            return _parse_body(resp, text_limit)


def _param_value(value: Any) -> Any:
    if isinstance(value, bool):
        return "true" if value else "false"
    return value


def _retry_delay(resp: httpx.Response | None, attempt: int) -> float:
    if resp is not None:
        retry_after = resp.headers.get("Retry-After")
        if retry_after:
            try:
                return max(0.0, min(float(retry_after), _MAX_BACKOFF_SECONDS))
            except ValueError:
                pass
    return min(float(2**attempt), _MAX_BACKOFF_SECONDS)


def _parse_body(resp: httpx.Response, text_limit: int = 2000) -> Any:
    if not resp.content:
        return None
    try:
        return resp.json()
    except ValueError:
        return {"raw_response": resp.text[:text_limit]}


def _error_message(resp: httpx.Response) -> str:
    """Short, credential-free description of an Action1 error response."""
    fallback = f"Action1 returned HTTP {resp.status_code}"
    try:
        payload = resp.json()
    except ValueError:
        return fallback
    if isinstance(payload, dict):
        errors = payload.get("errors")
        if isinstance(errors, list) and errors:
            parts = []
            for err in errors[:3]:
                if isinstance(err, dict):
                    text = err.get("detail") or err.get("title") or err.get("code")
                    if text:
                        parts.append(str(text))
            if parts:
                return f"{fallback}: " + "; ".join(parts)[:500]
        for key in ("message", "error", "detail"):
            if isinstance(payload.get(key), str):
                return f"{fallback}: {payload[key][:500]}"
    return fallback


class GeneratedClient:
    """Adapter for the spec-generated tools (tools/generated.py): one generic request.

    Only GET is retried (429/5xx/network). Any other method is sent exactly once so
    a write can never run twice.
    """

    def __init__(self, client: Action1Client) -> None:
        self._client = client

    async def request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: Any = None,
        headers: dict[str, str] | None = None,
        strict_write: bool = False,
        **_unused: Any,
    ) -> Any:
        if not path.startswith("/"):
            raise Action1Error(400, "Invalid path")
        if self._client.header_error:
            raise Action1Error(400, self._client.header_error)
        try:
            return await self._client.request(
                method, path, params=params, body=json_body, retry=method == "GET", headers=headers,
                strict_write=strict_write and method != "GET", text_limit=30000,
            )
        except Action1Error as exc:
            if exc.status_code == 0:  # timeout / connection failure: generated tools map this to upstream_error
                raise httpx.TransportError(exc.message) from exc
            raise
