"""HTTP client for the review-runner and review-request endpoints.

Every call authenticates with the owner's user API key. Errors come back as
``RunnerAPIError`` carrying the HTTP status and the server's ``code`` (for
example ``lease_superseded`` or ``runner_limit``).
"""

from __future__ import annotations

from typing import Any
from urllib.parse import quote

import httpx

# Paths sent with the packet request (the server caps at 500 / 512 chars).
MAX_PACKET_PATHS = 500
MAX_PACKET_PATH = 512


class RunnerAPIError(Exception):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(f"{status} {code}: {message}")
        self.status = status
        self.code = code
        self.message = message


def _error_from(resp: httpx.Response) -> RunnerAPIError:
    code = "http_error"
    message = resp.reason_phrase or "request failed"
    try:
        body = resp.json()
    except ValueError:
        body = None
    if isinstance(body, dict):
        detail = body.get("detail", body)
        if isinstance(detail, dict):
            code = str(detail.get("code") or detail.get("error") or code)
            message = str(detail.get("message") or message)
        elif isinstance(detail, str):
            message = detail
        err = body.get("error")
        if isinstance(err, dict):
            code = str(err.get("code") or code)
            message = str(err.get("message") or message)
    if resp.status_code == 404 and code == "http_error":
        code = "not_found"
    return RunnerAPIError(resp.status_code, code, message[:300])


class RunnerClient:
    def __init__(
        self,
        api_url: str,
        api_key: str,
        *,
        timeout: float = 30.0,
        transport: httpx.BaseTransport | None = None,
    ):
        self.timeout = timeout
        self._client = httpx.Client(
            base_url=api_url.rstrip("/"),
            headers={"Authorization": f"Bearer {api_key}"},
            timeout=timeout,
            transport=transport,
            follow_redirects=False,
        )

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> RunnerClient:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def _request(self, method: str, path: str, **kw: Any) -> httpx.Response:
        try:
            return self._client.request(method, path, **kw)
        except httpx.RequestError as exc:
            raise RunnerAPIError(0, "network_error", type(exc).__name__) from exc

    def _json(self, method: str, path: str, **kw: Any) -> Any:
        resp = self._request(method, path, **kw)
        if resp.status_code >= 400:
            raise _error_from(resp)
        if resp.status_code == 204 or not resp.content:
            return None
        return resp.json()

    # ── Runners ───────────────────────────────────────────────────────────

    def enrol(self, name: str, project_ids: list[str], kind: str = "local") -> dict:
        return self._json(
            "POST",
            "/api/v1/me/review-runners",
            json={"name": name, "kind": kind, "project_ids": project_ids},
        )

    def list_runners(self) -> list[dict]:
        body = self._json("GET", "/api/v1/me/review-runners")
        return list((body or {}).get("runners") or [])

    def retire(self, runner_id: str) -> None:
        self._json("POST", f"/api/v1/me/review-runners/{quote(runner_id, safe='')}/retire")

    def next(self, runner_id: str, etag: str | None = None) -> tuple[int, dict | None, str | None]:
        """Returns (status, next item or None, etag). 304 → (304, None, etag)."""
        headers = {"If-None-Match": etag} if etag else {}
        resp = self._request(
            "GET",
            f"/api/v1/me/review-runners/{quote(runner_id, safe='')}/next",
            headers=headers,
        )
        new_etag = resp.headers.get("ETag") or etag
        if resp.status_code == 304:
            return 304, None, new_etag
        if resp.status_code >= 400:
            raise _error_from(resp)
        return resp.status_code, (resp.json() or {}).get("next"), new_etag

    # ── Review requests ───────────────────────────────────────────────────

    def claim(self, request_id: str, runner_id: str) -> dict:
        return self._json(
            "POST",
            f"/api/v1/review-requests/{quote(request_id, safe='')}/claim",
            json={"runner_id": runner_id},
        )

    def heartbeat(self, request_id: str, runner_id: str, lease_epoch: int) -> dict:
        return self._json(
            "POST",
            f"/api/v1/review-requests/{quote(request_id, safe='')}/heartbeat",
            json={"runner_id": runner_id, "lease_epoch": lease_epoch},
        )

    def packet(
        self, request_id: str, runner_id: str, lease_epoch: int, paths: list[str]
    ) -> dict:
        """POST the changed paths in the body (never the query string: long
        lists overflow proxy request lines and paths would land in access
        logs). Callers DLP-scan the paths first."""
        usable = [p for p in paths if p and len(p) <= MAX_PACKET_PATH][:MAX_PACKET_PATHS]
        return self._json(
            "POST",
            f"/api/v1/review-requests/{quote(request_id, safe='')}/packet",
            json={"runner_id": runner_id, "lease_epoch": lease_epoch, "paths": usable},
        )

    def finish(self, request_id: str, body: dict) -> dict:
        return self._json(
            "POST",
            f"/api/v1/review-requests/{quote(request_id, safe='')}/finish",
            json=body,
        )
