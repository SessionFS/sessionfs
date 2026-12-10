"""The runner loop: next → claim → heartbeat → workspace → packet → review →
finish → cleanup.

Only paths, findings (anchored and DLP-scanned), coverage, token estimates
and a bounded error code are ever sent to SessionFS. Repository content goes
only to the model, inside the DLP-scanned prompt.
"""

from __future__ import annotations

import asyncio
import threading
import time
from collections.abc import Callable
from datetime import datetime, timezone
from typing import Any

from sessionfs.runner.client import RunnerAPIError, RunnerClient
from sessionfs.runner.packet import Caps, build_local_packet
from sessionfs.runner.review import (
    LLMCall,
    ReviewOutcome,
    ReviewSettings,
    normalize_policy,
    run_review,
    scrub_paths,
)
from sessionfs.runner.workspace import PREPARE_SECONDS, Workspace, WorkspaceError

_DEFAULT_BUDGET_TOKENS = 200_000
_DEFAULT_BUDGET_SECONDS = 1800
_LEASE_GRACE_SECONDS = 120
# The heartbeat keeps the lease for at most the workspace's preparation
# deadline + grace while the commits are fetched, then for at most
# budget + grace once the review starts.
_HEARTBEAT_GRACE_SECONDS = 120
_PREPARE_SECONDS = PREPARE_SECONDS

SERVER_TOO_OLD = (
    "The SessionFS server sent no DLP policy with the review packet, so nothing "
    "was sent to the model. The runner needs SessionFS server 0.34.0 or newer."
)
SERVER_TOO_OLD_PACKET = (
    "The SessionFS server does not accept the runner's packet request, so the "
    "review was not done. The runner needs SessionFS server 0.34.0 or newer."
)


def _route_missing(exc: RunnerAPIError) -> bool:
    """True when the server has no POST packet route (a server before
    0.34.0): 405, or the framework's bare 404 "Not Found". A 404 for a
    request or runner that is gone carries its own message."""
    if exc.status == 405:
        return True
    return exc.status == 404 and exc.message.strip() == "Not Found"
_MAX_BACKOFF = 300.0


class RunnerRetired(Exception):
    """The enrolled runner is no longer active on the server."""


class Heartbeat:
    """Extends the lease every ``period`` seconds; sets ``lost`` on a 404/409.

    It stops extending once its deadline passes (``set_deadline``): a run
    that is wedged past its budget loses the lease instead of holding the
    request forever."""

    def __init__(
        self,
        client: RunnerClient,
        request_id: str,
        runner_id: str,
        lease_epoch: int,
        period: float,
        *,
        max_seconds: float | None = None,
        log: Callable[[str], None] = lambda _msg: None,
    ):
        self.client = client
        self.request_id = request_id
        self.runner_id = runner_id
        self.lease_epoch = lease_epoch
        self.period = period
        self.log = log
        self.lost = threading.Event()
        self.expired = threading.Event()
        self._stop = threading.Event()
        self._deadline: float | None = None
        if max_seconds is not None:
            self.set_deadline(max_seconds)
        self._thread = threading.Thread(target=self._run, name="sfs-runner-heartbeat", daemon=True)

    def set_deadline(self, seconds: float) -> None:
        """Extend the lease for at most ``seconds`` more."""
        self._deadline = time.monotonic() + max(0.0, float(seconds))

    def start(self) -> Heartbeat:
        self._thread.start()
        return self

    def beat(self) -> None:
        if self._deadline is not None and time.monotonic() >= self._deadline:
            # Past budget + grace: let the lease lapse, and stop the run.
            self.expired.set()
            self.lost.set()
            self.log(f"{self.request_id}: run is past its time budget; lease no longer extended")
            return
        try:
            self.client.heartbeat(self.request_id, self.runner_id, self.lease_epoch)
        except RunnerAPIError as exc:
            if exc.status in (404, 409):
                self.lost.set()
        except Exception as exc:  # noqa: BLE001 - logged by type only, keep beating
            self.log(f"heartbeat failed ({type(exc).__name__})")

    def _run(self) -> None:
        while not self._stop.wait(self.period):
            self.beat()
            if self.lost.is_set():
                return

    def stop(self) -> None:
        self._stop.set()
        if self._thread.is_alive():
            # An in-flight heartbeat can take up to the client's HTTP timeout;
            # wait past it so the client is never closed under the thread.
            timeout = float(getattr(self.client, "timeout", None) or 30.0)
            self._thread.join(timeout=timeout + 5)


def _lease_seconds(claimed: dict) -> float:
    expires = claimed.get("lease_expires_at")
    if isinstance(expires, str):
        try:
            dt = datetime.fromisoformat(expires.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return max(1.0, (dt - datetime.now(timezone.utc)).total_seconds())
        except ValueError:
            pass
    return float((claimed.get("budget_seconds") or _DEFAULT_BUDGET_SECONDS) + _LEASE_GRACE_SECONDS)


def finish_body(
    runner_id: str, lease_epoch: int, head_sha: str, outcome: ReviewOutcome, policy: dict | None
) -> dict[str, Any]:
    body: dict[str, Any] = {
        "runner_id": runner_id,
        "lease_epoch": lease_epoch,
        "head_sha": head_sha,
        "verdict": outcome.verdict,
        "findings": outcome.findings if outcome.verdict == "findings" else [],
        "coverage": outcome.coverage(policy),
        "input_tokens": outcome.input_tokens,
        "output_tokens": outcome.output_tokens,
        # Token counts are estimates (chars / 4); the runner computes no cost.
        "cost_basis": "unknown",
    }
    if outcome.error:
        body["error"] = outcome.error[:200]
    return body


class ReviewRunner:
    def __init__(
        self,
        client: RunnerClient,
        runner_id: str,
        repos: dict[str, str],
        settings: ReviewSettings,
        *,
        caps: Caps | None = None,
        git_token: str | None = None,
        git_user: str | None = None,
        fetch_depth: int = 1,
        heartbeat_period: float | None = None,
        llm: LLMCall | None = None,
        log: Callable[[str], None] = lambda _msg: None,
        warn: Callable[[str], None] | None = None,
        on_finished: Callable[[str, dict[str, Any]], None] | None = None,
    ):
        self.client = client
        self.runner_id = runner_id
        self.repos = repos
        self.settings = settings
        self.caps = caps
        self.git_token = git_token
        self.git_user = git_user
        self.fetch_depth = fetch_depth
        self.heartbeat_period = heartbeat_period
        self.llm = llm
        self.log = log
        self.warn = warn or log
        # Called with (request id, the finish body the server accepted).
        self.on_finished = on_finished

    # ── one request ──────────────────────────────────────────────────────

    def run_once(self) -> str:
        """Process at most one request. Returns idle | claim_conflict |
        lease_lost | finished:<verdict> | finish_failed."""
        try:
            _status, item, _etag = self.client.next(self.runner_id)
        except RunnerAPIError as exc:
            if exc.status == 404:
                raise RunnerRetired() from exc
            raise
        if not item:
            return "idle"
        return self.process(item)

    def process(self, item: dict) -> str:
        rid = item["id"]
        try:
            claimed = self.client.claim(rid, self.runner_id)
        except RunnerAPIError as exc:
            if exc.status == 409:
                return "claim_conflict"
            raise
        epoch = int(claimed["lease_epoch"])
        head = claimed["head_sha"]
        self.log(f"claimed {rid} ({claimed.get('repo')}#{claimed.get('pr_number')} {head[:12]})")
        period = self.heartbeat_period or max(5.0, min(300.0, _lease_seconds(claimed) / 3))
        hb = Heartbeat(
            self.client,
            rid,
            self.runner_id,
            epoch,
            period,
            max_seconds=_PREPARE_SECONDS + _HEARTBEAT_GRACE_SECONDS,
            log=self.log,
        ).start()
        try:
            outcome, policy = self._review(claimed, hb)
            if outcome is None or hb.lost.is_set():
                self.log(f"lease lost for {rid}; not finishing")
                return "lease_lost"
            return self._finish(rid, epoch, head, outcome, policy, hb)
        finally:
            hb.stop()

    @staticmethod
    def _budget_seconds(claimed: dict) -> float:
        return float(claimed.get("budget_seconds") or _DEFAULT_BUDGET_SECONDS)

    def _review(
        self, claimed: dict, hb: Heartbeat
    ) -> tuple[ReviewOutcome | None, dict | None]:
        rid = claimed["id"]
        source = self.repos.get(claimed.get("project_id") or "")
        if not source:
            out = ReviewOutcome(verdict="incomplete", incomplete=True)
            out.reasons.append("no repository source is configured for this project on the runner")
            out.error = "repo_source_missing"
            return out, None
        try:
            with Workspace(
                source,
                claimed["head_sha"],
                claimed.get("base_sha"),
                base_ref=claimed.get("base_ref") or None,
                depth=self.fetch_depth,
                git_token=self.git_token,
                git_user=self.git_user,
                prepare_seconds=_PREPARE_SECONDS,
                # A lost lease kills any running git command.
                cancel=hb.lost,
            ) as ws:
                local = build_local_packet(
                    ws,
                    self.caps,
                    budget_tokens=int(claimed.get("budget_tokens") or _DEFAULT_BUDGET_TOKENS),
                )
                ws.end_preparation()
                if hb.lost.is_set():
                    return None, None
                try:
                    packet_resp = self.client.packet(
                        rid,
                        self.runner_id,
                        int(claimed["lease_epoch"]),
                        scrub_paths(local.changed_paths),
                    )
                except RunnerAPIError as exc:
                    if _route_missing(exc):
                        self.warn(SERVER_TOO_OLD_PACKET)
                        out = ReviewOutcome(
                            verdict="incomplete",
                            reviewed_files=[],
                            skipped_files=[],
                            incomplete=True,
                            reasons=["the SessionFS server is older than 0.34.0; nothing was sent to the model"],
                            error="server_too_old",
                        )
                        return out, None
                    if exc.status in (404, 409):
                        hb.lost.set()
                        return None, None
                    raise
                packet = (packet_resp or {}).get("packet") or {}
                dlp_block = packet.get("dlp")
                if not isinstance(dlp_block, dict) or not isinstance(dlp_block.get("content"), dict):
                    self.warn(SERVER_TOO_OLD)
                policy = normalize_policy(
                    dlp_block.get("content") if isinstance(dlp_block, dict) else None
                )
                # From here the model loop has budget_seconds; past that (plus
                # a grace) the lease is no longer extended.
                hb.set_deadline(self._budget_seconds(claimed) + _HEARTBEAT_GRACE_SECONDS)
                outcome = asyncio.run(
                    run_review(
                        packet=packet,
                        local=local,
                        ws=ws,
                        settings=self.settings,
                        budget_tokens=int(claimed.get("budget_tokens") or _DEFAULT_BUDGET_TOKENS),
                        budget_seconds=self._budget_seconds(claimed),
                        caps=self.caps,
                        should_stop=hb.lost.is_set,
                        llm=self.llm,
                    )
                )
                # The provider's reason, console only: shown before finishing
                # so it is seen even when the server refuses the findings.
                if outcome.local_detail:
                    self.log(f"model error: {outcome.local_detail}")
                if outcome.stopped:
                    return None, None
                return outcome, policy
        except WorkspaceError as exc:
            out = ReviewOutcome(verdict="incomplete", incomplete=True)
            out.reasons.append(f"the runner could not prepare the commits ({exc.code})")
            out.error = exc.code
            return out, None
        except RunnerAPIError:
            raise
        except Exception as exc:  # noqa: BLE001 - reported by type only
            out = ReviewOutcome(verdict="incomplete", incomplete=True)
            out.reasons.append("the runner hit an unexpected error")
            out.error = f"runner_error:{type(exc).__name__}"
            return out, None

    def _finish(
        self,
        rid: str,
        epoch: int,
        head: str,
        outcome: ReviewOutcome,
        policy: dict | None,
        hb: Heartbeat,
    ) -> str:
        body = finish_body(self.runner_id, epoch, head, outcome, policy)
        try:
            self.client.finish(rid, body)
        except RunnerAPIError as exc:
            if exc.status in (404, 409):
                hb.lost.set()
                return "lease_lost"
            if exc.status == 422 and outcome.verdict != "incomplete":
                # The server refused the findings (for example a stricter DLP
                # block): report an incomplete review instead of nothing.
                fallback = ReviewOutcome(
                    verdict="incomplete",
                    reviewed_files=outcome.reviewed_files,
                    skipped_files=outcome.skipped_files,
                    incomplete=True,
                    reasons=[*outcome.reasons, "the server refused the findings"],
                    input_tokens=outcome.input_tokens,
                    output_tokens=outcome.output_tokens,
                    error="finish_rejected",
                )
                fallback_body = finish_body(self.runner_id, epoch, head, fallback, policy)
                try:
                    self.client.finish(rid, fallback_body)
                except RunnerAPIError:
                    return "finish_failed"
                self._notify(rid, fallback_body)
                return "finished:incomplete"
            return "finish_failed"
        self.log(f"finished {rid}: {outcome.verdict} ({len(outcome.findings)} finding(s))")
        self._notify(rid, body)
        return f"finished:{outcome.verdict}"

    def _notify(self, rid: str, body: dict[str, Any]) -> None:
        if self.on_finished is not None:
            try:
                self.on_finished(rid, body)
            except Exception as exc:  # noqa: BLE001 - reporting never fails a review
                self.log(f"could not print the result ({type(exc).__name__})")

    # ── forever ──────────────────────────────────────────────────────────

    def run_forever(self, interval: float, stop: threading.Event | None = None) -> None:
        stop = stop or threading.Event()
        etag: str | None = None
        backoff = interval
        while not stop.is_set():
            try:
                _status, item, etag = self.client.next(self.runner_id, etag)
            except RunnerAPIError as exc:
                if exc.status == 404:
                    raise RunnerRetired() from exc
                self.log(f"poll failed ({exc.code}); retrying in {backoff:.0f}s")
                stop.wait(backoff)
                backoff = min(_MAX_BACKOFF, backoff * 2)
                continue
            backoff = interval
            if item:
                try:
                    result = self.process(item)
                except RunnerAPIError as exc:
                    self.log(f"request {item.get('id')} failed ({exc.code})")
                    stop.wait(backoff)
                    continue
                self.log(f"{item.get('id')}: {result}")
                etag = None
                continue
            stop.wait(interval)
