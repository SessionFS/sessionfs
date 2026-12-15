"""SessionFS daemon entry point.

Foreground process that watches AI tool session directories and captures
sessions into the local .sfs store.

Usage:
    sfsd                    # Start with default config
    sfsd --log-level DEBUG  # Start with debug logging
    sfsd -c /path/to/config.toml
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import signal
import stat
import sys
import time
from pathlib import Path
from typing import Any

from sessionfs.daemon.auto_audit import AUTO_AUDIT_MAX_MESSAGES, AuditTarget, AutoAuditWorker
from sessionfs.daemon.config import DaemonConfig, ensure_config, load_config, DEFAULT_CONFIG_PATH
from sessionfs.daemon.status import (
    DaemonStatus,
    clear_status,
    write_status,
)
from sessionfs.store.local import LocalStore
from sessionfs.watchers.base import Watcher
from sessionfs.watchers.claude_code import ClaudeCodeWatcher

logger = logging.getLogger("sfsd")




def _client_rate_limited(client: Any) -> bool:
    """True while the sync client is pausing for a server 429."""
    check = getattr(client, "rate_limit_active", None)
    if not callable(check):
        return False
    try:
        result = check()
    except Exception:
        return False
    close = getattr(result, "close", None)
    if not isinstance(result, bool) and callable(close):
        close()  # a mock's coroutine: not a real answer
    return result is True


def _client_note(client: Any, resp: Any) -> None:
    """Share a 429 from a side request with the sync client's pause."""
    note = getattr(client, "note_response", None)
    if callable(note):
        try:
            note(resp)
        except Exception:
            pass


class DaemonSyncer:
    """Handles background sync of captured sessions to the server."""

    # Per-session push failure threshold. After this many consecutive failed
    # push attempts on the same session (e.g. session is too large for the
    # server's per-file cap and returns 413), the daemon adds it to the local
    # exclusion list so it stops re-trying every cycle. Users can clear the
    # exclusion with `sfs restore <session_id>` once they've addressed the
    # underlying issue (typically /clear or /compact in their AI tool).
    SYNC_FAILURE_THRESHOLD = 3

    def __init__(self, config: DaemonConfig, store: LocalStore) -> None:
        self.config = config
        self.store = store
        self._sync_client = None
        self._consecutive_failures = 0
        self._last_sync_time = 0.0
        self._pending_sessions: set[str] = set()
        self._debounce_timestamps: dict[str, float] = {}
        self._watchlist: set[str] = set()
        # False after an autosync mode change until the watchlist is fetched
        # again: the cached list may predate unwatches made while the mode was
        # something else, so selective mode must not upload from it. The mode
        # can change through remote settings or a config reload, so changes
        # are detected here (_observe_mode) rather than at each source.
        self._watchlist_fresh = True
        self._observed_state: tuple[bool, str] = (
            bool(config.sync.enabled and config.sync.api_key),
            config.sync.auto,
        )
        self._last_settings_check = 0.0
        # Auto-audit runs off the main loop: one worker thread, one audit in
        # flight, a bounded queue with one entry per session.
        self.auto_audit = AutoAuditWorker()
        # Per-session push failure counter. Resets to 0 on successful push.
        self.sync_failures: dict[str, int] = {}
        # Backoff for repeated transient failures (tk_14864c41f6344820).
        from sessionfs.daemon.sync_backoff import SyncBackoff

        self.backoff = SyncBackoff()
        # session_id -> (stat fingerprint, content hash), so a failing
        # session's content is only re-hashed when its files changed on disk.
        self._content_fp_cache: dict[str, tuple[str, str]] = {}

    @property
    def is_enabled(self) -> bool:
        return self.config.sync.enabled and bool(self.config.sync.api_key)

    @property
    def auto_mode(self) -> str:
        return self.config.sync.auto

    @property
    def health(self) -> str:
        if not self.is_enabled:
            return "disabled"
        if self._consecutive_failures >= self.config.sync.retry_max:
            return "degraded"
        return "healthy"

    def _get_client(self):
        """Lazily create the sync client."""
        if self._sync_client is None:
            from sessionfs.sync.client import SyncClient, resolve_transfer_timeout
            self._sync_client = SyncClient(
                api_url=self.config.sync.api_url,
                api_key=self.config.sync.api_key,
                transfer_timeout=resolve_transfer_timeout(
                    configured=self.config.sync.upload_timeout
                ),
            )
            # Never block the daemon loop waiting out a 429: fail the
            # request and let the next cycle pick the work up.
            self._sync_client.wait_on_rate_limit = False
        return self._sync_client

    def _observe_mode(self) -> str:
        """Return the current mode, handling a change since it was last seen.

        This is the single place mode transitions are handled, whatever made
        them (remote settings, a config reload): the cached watchlist is
        invalidated, and entering ``all`` queues every session that still needs
        a push, since captures made under another mode weren't queued.
        Selective mode catches up once its watchlist has been refreshed.
        """
        mode = self.auto_mode
        # Enabling or disabling sync counts as a change too: while disabled
        # the watchlist isn't refreshed, so it can't be trusted afterwards.
        state = (bool(self.is_enabled), mode)
        if state != self._observed_state:
            self._observed_state = state
            self._watchlist_fresh = False
            if self.is_enabled and mode == "all":
                self.enqueue_dirty_sessions()
        return mode

    def mark_session_dirty(self, session_id: str) -> None:
        """Mark a session as needing sync, respecting autosync mode."""
        # The store saw a real content change: never trust a cached content
        # hash (a same-size rewrite can keep file times on coarse filesystems).
        self._content_fp_cache.pop(session_id, None)
        if not self.is_enabled:
            return
        self._observe_mode()

        mode = self.auto_mode
        if mode == "off":
            # Still allow explicit pushes via _pending_sessions
            return
        elif mode == "selective":
            if not self._watchlist_fresh or session_id not in self._watchlist:
                return
        # mode == "all" or watchlisted in selective — debounce and queue
        self._debounce_timestamps[session_id] = time.monotonic()

    def _is_allowed_by_mode(self, session_id: str) -> bool:
        mode = self._observe_mode()
        if mode == "all":
            return True
        if mode == "selective":
            return self._watchlist_fresh and session_id in self._watchlist
        return False

    def _drop_disallowed_queued_sessions(self) -> None:
        for session_id in list(self._debounce_timestamps):
            if not self._is_allowed_by_mode(session_id):
                del self._debounce_timestamps[session_id]
        self._pending_sessions = {
            sid for sid in self._pending_sessions if self._is_allowed_by_mode(sid)
        }

    def add_to_watchlist(self, session_id: str) -> None:
        """Add a session to the local autosync watchlist."""
        self._watchlist.add(session_id)

    def remove_from_watchlist(self, session_id: str) -> None:
        """Remove a session from the local autosync watchlist."""
        self._watchlist.discard(session_id)
        self._debounce_timestamps.pop(session_id, None)

    def maybe_sync(self) -> None:
        """Run sync if enough time has elapsed since last push. Non-blocking."""
        # Observe the mode every tick (even while disabled or with nothing
        # queued) so a change, and a change back, is never missed.
        self._observe_mode()
        if not self.is_enabled:
            return

        # Check for settings changes from API (every 60s)
        self._maybe_check_remote_settings()
        self._observe_mode()

        # Drop queued work the current autosync mode no longer allows: the
        # mode can change (from the dashboard or another device) after a
        # session was queued, and turning autosync off must stop its uploads.
        self._drop_disallowed_queued_sessions()

        # Promote debounced sessions to pending
        now = time.monotonic()
        debounce = self.config.sync.debounce
        ready = [
            sid for sid, ts in list(self._debounce_timestamps.items())
            if now - ts >= debounce
        ]
        for sid in ready:
            self._pending_sessions.add(sid)
            del self._debounce_timestamps[sid]

        self._apply_retry_request()

        if not self._pending_sessions:
            return

        if now - self._last_sync_time < self.config.sync.push_interval:
            return

        self._last_sync_time = now
        # Run sync in a one-shot event loop (daemon is synchronous)
        sessions_to_sync = set(self._pending_sessions)
        try:
            asyncio.run(self._sync_sessions(sessions_to_sync))
        except Exception:
            logger.exception("Sync cycle failed")

    def _content_fingerprint(self, session_id: str, session_dir) -> str:
        """Hash of the session's syncable content (as LocalStore computes it).

        Some tools rewrite unchanged sessions, which changes file times but
        not content; only a real content change should re-arm a paused
        session or start a fresh failure streak.
        """
        from sessionfs.daemon.sync_backoff import session_fingerprint
        from sessionfs.store.local import _content_hash

        if session_dir is None:
            return ""
        try:
            stat_fp = session_fingerprint(session_dir)
            cached = self._content_fp_cache.get(session_id)
            if cached is not None and cached[0] == stat_fp:
                return cached[1]
            content = _content_hash(session_dir) or ""
        except Exception:
            # One unreadable session must not abort the whole sync batch.
            logger.debug("Could not fingerprint session %s", session_id[:12], exc_info=True)
            cached = self._content_fp_cache.get(session_id)
            return cached[1] if cached else ""
        self._content_fp_cache[session_id] = (stat_fp, content)
        return content

    def sessions_awaiting_upload(self) -> set[str]:
        """Sessions with local changes the syncer still intends to upload."""
        return (
            set(self._pending_sessions)
            | set(self._debounce_timestamps)
            | set(self.backoff.entries)
        )

    def _forget_backoff(self, session_id: str) -> None:
        """Drop backoff state when a session leaves the transient path."""
        self.backoff.record_success(session_id)
        self._content_fp_cache.pop(session_id, None)

    def _apply_retry_request(self) -> None:
        """Honour `sfs daemon retry-sync`: forget backoff so sessions retry now."""
        from sessionfs.daemon.sync_backoff import take_retry_request

        request = take_retry_request(self.config.store_dir)
        if request is None:
            return
        retry_all, session_ids = request
        cleared = self.backoff.clear(None if retry_all else session_ids)
        for session_id in cleared:
            self._pending_sessions.add(session_id)
        if cleared:
            logger.info("Retrying sync now for %d session(s) on request", len(cleared))

    async def _sync_sessions(self, session_ids: set[str]) -> None:
        """Push pending sessions to the server."""
        from sessionfs.store.deleted import is_excluded
        from sessionfs.sync.client import (
            SyncClient,
            SyncConflictError,
            SyncDeletedError,
            SyncError,
            SyncOwnershipError,
            SyncTooLargeError,
        )

        from sessionfs.daemon.sync_backoff import backoff_delay, now_pair

        client = self._get_client()

        # Skip sessions still waiting out a backoff (or paused after a long
        # run of transient failures). They stay pending, but cost nothing —
        # no pack, no push, no watch-status call — until they are due again.
        fingerprints: dict[str, str] = {}
        now_mono, _now_wall = now_pair()
        due: list[str] = []
        for session_id in session_ids:
            # Excluded sessions are dropped before any lookup (see the
            # tk_714456298d424202 note in the loop below).
            if is_excluded(session_id, base_dir=self.config.store_dir):
                due.append(session_id)
                continue
            if session_id not in self.backoff.entries:
                due.append(session_id)
                continue
            backoff_dir = self.store.get_session_dir(session_id)
            if not backoff_dir:
                # Gone locally (e.g. pruned): let the loop below drop it and
                # its backoff state instead of leaving it paused forever.
                due.append(session_id)
                continue
            fingerprint = self._content_fingerprint(session_id, backoff_dir)
            fingerprints[session_id] = fingerprint
            if self.backoff.should_attempt(session_id, fingerprint, now_mono):
                due.append(session_id)

        # Mark due sessions as queued before starting
        for session_id in due:
            await self._update_watch_status(session_id, "queued", client)

        for session_id in due:
            # A server 429 pauses this key's requests; leave the rest of the
            # queue pending for the next cycle instead of pushing each one
            # into the same limit (their backoff counters stay untouched).
            if _client_rate_limited(client):
                logger.info(
                    "Server rate limit in force; leaving remaining uploads for "
                    "the next cycle"
                )
                break
            # tk_714456298d424202 — short-circuit excluded sessions before
            # pack/push. Without this, a single excluded large session
            # retries every cycle, starving the async event loop on
            # decompression + DLP scanning and tripping liveness probes.
            # base_dir scopes the exclusion file to the daemon's PINNED
            # profile store (tk_457d060822bc48c0 R1 #3) — the daemon never
            # flips identity mid-run, so this stays consistent across the
            # whole sync loop.
            if is_excluded(session_id, base_dir=self.config.store_dir):
                logger.debug(
                    "Skipping excluded session %s in sync loop "
                    "(in deleted.json) — use 'sfs restore' to clear",
                    session_id[:12],
                )
                self._pending_sessions.discard(session_id)
                self._forget_backoff(session_id)
                continue

            session_dir = self.store.get_session_dir(session_id)
            if not session_dir:
                self._pending_sessions.discard(session_id)
                self._forget_backoff(session_id)
                continue

            try:
                # Hash-then-pack under the per-session lock, so the ack below
                # can tell whether a capture landed mid-upload.
                from sessionfs.store.local import pack_and_hash

                archive_data = pack_and_hash(session_dir)
                # Read current etag from manifest sync state
                etag = self._get_local_etag(session_id)

                result = await client.push_session(
                    session_id, archive_data, etag=etag,
                    store_dir=self.config.store_dir,
                )

                # Store the new etag
                self._store_local_etag(session_id, result.etag)
                self._pending_sessions.discard(session_id)
                self._consecutive_failures = 0
                # Reset the per-session failure counter on success.
                self.sync_failures.pop(session_id, None)
                self._forget_backoff(session_id)

                logger.info(
                    "Synced session %s (etag=%s, size=%d)",
                    session_id[:12],
                    result.etag[:12],
                    result.blob_size_bytes,
                )

                # Update watchlist status on server
                await self._update_watch_status(session_id, "synced", client)

                # Auto-audit after sync if configured
                await self._maybe_auto_audit(session_id, client)

            except SyncDeletedError:
                # Server says session is deleted — clean up locally.
                # Recovery: sfs restore + sfs pull (30-day window).
                from sessionfs.sync.deleted_cleanup import cleanup_deleted_session
                cleanup_deleted_session(
                    session_id, session_dir, self.store,
                    base_dir=self.config.store_dir,
                )
                self._pending_sessions.discard(session_id)
                self._forget_backoff(session_id)
                logger.info(
                    "Session %s deleted on server — local copy cleaned up",
                    session_id[:12],
                )

            except SyncConflictError as exc:
                logger.warning(
                    "Sync conflict for %s: remote etag=%s. Will retry next cycle.",
                    session_id[:12],
                    exc.current_etag[:12],
                )
                # Update local etag to remote's so next push uses correct If-Match,
                # but keep dirty=true so _collect_dirty_sessions re-queues it.
                self._store_local_etag(session_id, exc.current_etag)
                self._mark_session_dirty_flag(session_id)
                # A conflict is not a transient server failure; retry next
                # cycle with the remote etag rather than waiting out backoff.
                self._forget_backoff(session_id)

            except SyncTooLargeError as exc:
                # Permanent error: session exceeds the 10MB per-file cap.
                # Count toward exclusion threshold — retrying will not help.
                self._consecutive_failures += 1
                await self._update_watch_status(session_id, "failed", client)
                logger.warning(
                    "Sync failed for %s (too large, failures=%d/%d): %s",
                    session_id[:12],
                    self._consecutive_failures,
                    self.config.sync.retry_max,
                    exc,
                )
                self._forget_backoff(session_id)
                self._record_session_failure(session_id, str(exc))

            except SyncOwnershipError as exc:
                # The id belongs to another account on the server: retrying
                # can never succeed, so pause now instead of after 12 tries.
                from sessionfs.daemon.sync_backoff import now_pair

                await self._update_watch_status(session_id, "failed", client)
                was_paused = (
                    session_id in self.backoff.entries
                    and self.backoff.entries[session_id].paused
                )
                self.backoff.pause_now(
                    session_id,
                    fingerprints.get(session_id)
                    or self._content_fingerprint(session_id, session_dir),
                    str(exc),
                    now_pair()[1],
                )
                if not was_paused:
                    logger.warning("Sync paused for %s: %s", session_id[:12], exc)

            except SyncError as exc:
                if SyncClient.is_rate_limited_error(exc):
                    # The server's per-key limit, not this session's fault:
                    # keep it pending without touching its backoff, and stop
                    # this cycle (the next one waits out Retry-After).
                    logger.info(
                        "Upload of %s deferred: server rate limit", session_id[:12]
                    )
                    break
                # Transient error (429, 5xx, network). Not counted toward the
                # per-session exclusion threshold (reserved for permanent
                # errors like 413), but backed off: retried after 1 min, 5 min,
                # 15 min, then hourly, and paused after a long failing streak.
                self._consecutive_failures += 1
                await self._update_watch_status(session_id, "failed", client)
                self._record_transient_failure(
                    session_id,
                    fingerprints.get(session_id)
                    or self._content_fingerprint(session_id, session_dir),
                    str(exc),
                    backoff_delay,
                )

            except Exception as exc:
                # Unknown/unexpected error path. Treat as transient by
                # default — better to retry a session that should have
                # been excluded than to permanently exclude a healthy one
                # because of a bug in our own error handling.
                self._consecutive_failures += 1
                await self._update_watch_status(session_id, "failed", client)
                logger.exception("Unexpected sync error for %s", session_id[:12])
                self._record_transient_failure(
                    session_id,
                    fingerprints.get(session_id)
                    or self._content_fingerprint(session_id, session_dir),
                    repr(exc),
                    backoff_delay,
                )

        try:
            await client.close()
        except Exception:
            pass

    def _record_transient_failure(
        self, session_id: str, fingerprint: str, error: str, backoff_delay
    ) -> None:
        from sessionfs.daemon.sync_backoff import now_pair

        was_paused = (
            session_id in self.backoff.entries and self.backoff.entries[session_id].paused
        )
        entry = self.backoff.record_failure(session_id, fingerprint, error, *now_pair())
        if entry.paused and not was_paused:
            logger.warning(
                "Sync paused for %s after %d transient failures: %s. It will retry "
                "when the session changes, the daemon restarts, or you run "
                "'sfs daemon retry-sync'.",
                session_id[:12],
                entry.failures,
                error,
            )
        else:
            logger.warning(
                "Sync failed for %s (transient, attempt %d, next retry in %ds): %s",
                session_id[:12],
                entry.failures,
                backoff_delay(entry.failures),
                error,
            )

    def _record_session_failure(self, session_id: str, error_msg: str) -> None:
        """Increment the per-session failure counter and exclude after threshold.

        Once a single session has failed SYNC_FAILURE_THRESHOLD times in a
        row, mark it as locally excluded (scope=cloud, reason=too_large) so
        the daemon stops re-trying every cycle. This is the last line of
        defence for sessions that exceed the server's per-file 10MB cap —
        without it the daemon would re-pack and re-upload the same 50MB
        archive every push interval until the user noticed.
        """
        count = self.sync_failures.get(session_id, 0) + 1
        self.sync_failures[session_id] = count
        if count >= self.SYNC_FAILURE_THRESHOLD:
            try:
                from sessionfs.store.deleted import is_excluded, mark_deleted

                if not is_excluded(session_id, base_dir=self.config.store_dir):
                    mark_deleted(
                        session_id, scope="cloud", reason="too_large",
                        base_dir=self.config.store_dir,
                    )
                    logger.warning(
                        "Session %s excluded from autosync after %d failures: %s",
                        session_id[:12],
                        count,
                        error_msg,
                    )
            except Exception:
                logger.exception("Failed to mark session %s as excluded", session_id[:12])
            # Stop pending re-tries even if mark_deleted failed.
            self._pending_sessions.discard(session_id)
            self._debounce_timestamps.pop(session_id, None)

    async def _update_watch_status(self, session_id: str, status: str, client) -> None:
        """Update watchlist status on the server (non-critical)."""
        # Cosmetic: never spend a rate-limited window on it.
        if _client_rate_limited(client):
            return
        try:
            import httpx
            async with httpx.AsyncClient(timeout=5) as http:
                resp = await http.put(
                    f"{client.api_url}/api/v1/sync/watch/{session_id}/{status}",
                    headers={"Authorization": f"Bearer {client.api_key}"},
                )
                _client_note(client, resp)
        except Exception:
            pass  # Non-critical — status is cosmetic

    def _session_message_count(self, session_id: str) -> int | None:
        """Message count from the local manifest, else the transcript's line
        count; None when neither can be read."""
        try:
            manifest = self.store.get_session_manifest(session_id)
        except Exception:
            manifest = None
        if isinstance(manifest, dict):
            stats = manifest.get("stats")
            count = stats.get("message_count") if isinstance(stats, dict) else None
            if isinstance(count, int) and not isinstance(count, bool):
                return count
        try:
            session_dir = self.store.get_session_dir(session_id)
            messages = Path(session_dir) / "messages.jsonl" if session_dir else None
            if messages is None or not messages.is_file():
                return None
            with messages.open("rb") as fh:
                return sum(1 for line in fh if line.strip())
        except Exception:
            return None

    async def _maybe_auto_audit(self, session_id: str, client) -> None:
        """Queue an audit after sync if the user has audit_trigger=on_sync.

        Never waits for the audit: the server runs it inside the request, so
        it goes to the auto-audit worker thread and capture, sync and the
        status heartbeat keep running. Large sessions (or ones whose size
        can't be read) are skipped with a log line.
        """
        if not hasattr(self, '_audit_trigger'):
            self._audit_trigger = "manual"
        if self._audit_trigger != "on_sync":
            return
        count = self._session_message_count(session_id)
        if count is None or count >= AUTO_AUDIT_MAX_MESSAGES:
            logger.info(
                "Auto-audit skipped for %s: %s messages (limit %d); run it from the "
                "dashboard or with `sfs audit`",
                session_id[:12],
                "unknown" if count is None else count,
                AUTO_AUDIT_MAX_MESSAGES,
            )
            return
        self.auto_audit.submit(
            session_id, AuditTarget(api_url=client.api_url, api_key=client.api_key)
        )

    def _maybe_check_remote_settings(self) -> None:
        """Poll API for settings changes every 60 seconds. Non-blocking."""
        now = time.monotonic()
        if now - self._last_settings_check < 60:
            return
        self._last_settings_check = now

        try:
            asyncio.run(self._fetch_remote_settings())
        except Exception:
            pass  # Offline — keep using local config

    async def _fetch_remote_settings(self) -> None:
        """Async fetch of remote settings."""
        import httpx

        client = self._get_client()
        # Settings change rarely; skip this poll rather than spend a
        # rate-limited window that pending uploads are waiting for.
        if _client_rate_limited(client):
            return
        async with httpx.AsyncClient(timeout=10) as http:
            resp = await http.get(
                f"{client.api_url}/api/v1/sync/settings",
                headers={"Authorization": f"Bearer {client.api_key}"},
            )
            _client_note(client, resp)
            if resp.status_code == 429:
                return
            if resp.status_code == 200:
                data = resp.json()
                new_mode = data.get("mode", "off")
                if new_mode != self.config.sync.auto:
                    logger.info("Autosync mode changed: %s -> %s", self.config.sync.auto, new_mode)
                    self.config.sync.auto = new_mode
                    self._observe_mode()
                self.config.sync.debounce = data.get("debounce_seconds", 30)

            # v0.15 P1 — upload per-watcher capture health so the
            # dashboard can surface degraded watchers.  Read daemon.json
            # (written by the main loop's _update_status) and PUT to the
            # server.  Fire-and-forget: failures are silent — the next
            # poll (60 s) will retry.
            try:
                from sessionfs.daemon.status import read_status

                status_path = self.config.store_dir / "daemon.json"
                daemon_status = read_status(status_path)
                if daemon_status and daemon_status.watchers:
                    payload = {
                        "watchers": [
                            {
                                "name": w.name,
                                "health": w.health,
                                "degraded_since": w.degraded_since,
                                "last_error": w.last_error,
                                "sessions_tracked": w.sessions_tracked,
                            }
                            for w in daemon_status.watchers
                        ]
                    }
                    health_resp = await http.put(
                        f"{client.api_url}/api/v1/sync/health",
                        headers={
                            "Authorization": f"Bearer {client.api_key}",
                            "Content-Type": "application/json",
                        },
                        json=payload,
                    )
                    _client_note(client, health_resp)
            except Exception:
                pass  # fire-and-forget — offline or daemon.json missing
            if _client_rate_limited(client):
                return

            # Fetch remote watchlist for selective autosync — replace local
            # set entirely so unwatches on other clients propagate.
            if self._observe_mode() == "selective":
                try:
                    wl_resp = await http.get(
                        f"{client.api_url}/api/v1/sync/watchlist",
                        headers={"Authorization": f"Bearer {client.api_key}"},
                    )
                    _client_note(client, wl_resp)
                    if wl_resp.status_code == 200:
                        wl_data = wl_resp.json()
                        # Server returns {"sessions": [{"session_id": ...}, ...]}
                        entries = wl_data.get("sessions", [])
                        remote_ids: set[str] = set()
                        for entry in entries:
                            sid = entry.get("session_id", "") if isinstance(entry, dict) else ""
                            if sid:
                                remote_ids.add(sid)
                        # Purge unwatched sessions from debounce and pending
                        removed = (self._watchlist - remote_ids)
                        for sid in removed:
                            self._debounce_timestamps.pop(sid, None)
                            self._pending_sessions.discard(sid)
                        # Detect newly added watches and queue dirty ones. After
                        # a mode change every watched session is re-checked,
                        # since nothing was queued while the list was stale.
                        added = remote_ids - self._watchlist
                        if not self._watchlist_fresh:
                            added = set(remote_ids)
                        self._watchlist = remote_ids
                        self._watchlist_fresh = True
                        if added:
                            self._enqueue_dirty_watched(added)
                except Exception:
                    # Keep using the local watchlist; if it is stale after a
                    # mode change, selective mode uploads nothing until a
                    # refresh succeeds.
                    pass

            if _client_rate_limited(client):
                return
            resp2 = await http.get(
                f"{client.api_url}/api/v1/settings/audit-trigger",
                headers={"Authorization": f"Bearer {client.api_key}"},
            )
            _client_note(client, resp2)
            if resp2.status_code == 200:
                self._audit_trigger = resp2.json().get("trigger", "manual")

    def _get_local_etag(self, session_id: str) -> str | None:
        """Read the locally stored etag for a session."""
        manifest = self.store.get_session_manifest(session_id)
        if not manifest:
            return None
        sync_state = manifest.get("sync", {})
        return sync_state.get("etag")

    def _store_local_etag(self, session_id: str, etag: str) -> None:
        """Record a successful upload's etag.

        Clears ``dirty`` only if the content on disk still matches what was
        packed for this upload — a capture that landed mid-upload leaves the
        session dirty so it is re-queued (see ``apply_sync_ack``).
        """
        from sessionfs.store.local import apply_sync_ack

        session_dir = self.store.get_session_dir(session_id)
        if not session_dir:
            return
        apply_sync_ack(session_dir, etag)

    def enqueue_dirty_sessions(self) -> None:
        """Queue every local session that has never been pushed or is dirty."""
        if not self.is_enabled:
            return
        for session in self.store.list_sessions():
            session_id = session["session_id"]
            if self._should_queue_backlog(session_id):
                self.mark_session_dirty(session_id)

    def _enqueue_dirty_watched(self, session_ids: set[str]) -> None:
        """Queue newly watchlisted sessions that are already dirty locally."""
        for session_id in session_ids:
            if self._should_queue_backlog(session_id):
                self._debounce_timestamps[session_id] = time.monotonic()

    def _should_queue_backlog(self, session_id: str) -> bool:
        """Whether a backlog scan should queue this session.

        Shared by every backlog scan. A session already waiting to be pushed
        is skipped: queuing it again would upload the same content twice.
        """
        if session_id in self._pending_sessions:
            return False
        return self._needs_push(session_id)

    def _needs_push(self, session_id: str) -> bool:
        """True if a local session has never been pushed or is marked dirty.

        A session whose manifest can't be read is skipped (False) so one bad
        session can't stop the others from being queued.
        """
        session_dir = self.store.get_session_dir(session_id)
        if not session_dir:
            return False
        try:
            manifest = json.loads((session_dir / "manifest.json").read_text())
        except (OSError, ValueError, RecursionError):
            return False
        sync_state = manifest.get("sync", {}) if isinstance(manifest, dict) else {}
        if not isinstance(sync_state, dict):
            sync_state = {}
        return not sync_state.get("etag") or bool(sync_state.get("dirty", True))

    def _mark_session_dirty_flag(self, session_id: str) -> None:
        """Set dirty=true in manifest so _collect_dirty_sessions re-queues it."""
        from sessionfs.store.local import lock_session_dir

        # Serialize with capture/delete: the manifest is a read-modify-write
        # and must not resurrect a session that a concurrent delete removed.
        with lock_session_dir(self.store.sessions_dir, session_id):
            self._mark_session_dirty_flag_unlocked(session_id)

    def _mark_session_dirty_flag_unlocked(self, session_id: str) -> None:
        """Inner variant of ``_mark_session_dirty_flag`` (caller holds the lock)."""
        from sessionfs.store.fsutil import atomic_write_text

        session_dir = self.store.get_session_dir(session_id)
        if not session_dir:
            return
        manifest_path = session_dir / "manifest.json"
        if not manifest_path.exists():
            return
        manifest = json.loads(manifest_path.read_text())
        if "sync" not in manifest:
            manifest["sync"] = {}
        manifest["sync"]["dirty"] = True
        atomic_write_text(
            manifest_path, json.dumps(manifest, indent=2), create_parent=False
        )

    async def close(self) -> None:
        """Clean up the sync client."""
        if self._sync_client:
            await self._sync_client.close()


class Daemon:
    """Main daemon controller."""

    _PRUNE_INTERVAL = 3600  # Check every hour

    def __init__(self, config: DaemonConfig) -> None:
        self.config = config
        self.store = LocalStore(config.store_dir)
        self.watchers: list[Watcher] = []
        self._running = False
        self._status_path = config.store_dir / "daemon.json"
        self._pid_path = config.store_dir / "sfsd.pid"
        self._syncer = DaemonSyncer(config, self.store)
        from sessionfs.daemon.skill_reconcile import SkillReconciler

        self._skill_reconciler = SkillReconciler()
        self._reload_requested = False
        self._last_prune_check = 0.0
        self._capture_paused = False
        # tk_457d060822bc48c0 R1 HIGH — pin the profile this daemon
        # started under. A SIGHUP reload must NOT adopt a different
        # profile's api_key while still holding this profile's
        # LocalStore / watchers / status path / pending sessions, which
        # would push profile-A sessions into profile-B's account. We
        # record the active profile name at startup and only reload the
        # SAME profile's config; a changed active profile is logged and
        # ignored until the daemon is restarted.
        try:
            from sessionfs.profiles import resolve_active_profile_name
            self._pinned_profile = resolve_active_profile_name()
        except Exception:
            self._pinned_profile = "default"

    def _setup_signals(self) -> None:
        """Register signal handlers for graceful shutdown and config reload."""
        signal.signal(signal.SIGTERM, self._handle_shutdown)
        signal.signal(signal.SIGINT, self._handle_shutdown)
        signal.signal(signal.SIGHUP, self._handle_reload)

    def _handle_shutdown(self, signum: int, frame: Any) -> None:
        sig_name = signal.Signals(signum).name
        logger.info("Received %s, shutting down...", sig_name)
        self._running = False

    def _handle_reload(self, signum: int, frame: Any) -> None:
        logger.info("Received SIGHUP, will reload config on next cycle")
        self._reload_requested = True

    def _reload_config(self) -> None:
        """Reload config from disk (for sync settings changes without restart).

        tk_457d060822bc48c0 R1 HIGH — reload is pinned to the profile the
        daemon STARTED under. If the active profile changed since startup
        (e.g. `sfs auth use other` between SIGHUPs), we do NOT adopt the
        new profile's sync block — that would mix profile B's api_key with
        profile A's store and push the wrong account's sessions. Instead we
        log a clear "restart to switch profile" message and keep running as
        the pinned profile.
        """
        # A config reload may change [telemetry] enabled — forget the cached
        # decision so the opt-out takes effect without a daemon restart.
        try:
            from sessionfs.telemetry import reset_telemetry_cache

            reset_telemetry_cache()
        except Exception:
            pass
        try:
            from sessionfs.profiles import (
                profile_config_path,
                resolve_active_profile_name,
            )

            current = resolve_active_profile_name()
            if current != self._pinned_profile:
                logger.warning(
                    "Active profile changed (%s → %s) but the daemon is "
                    "pinned to '%s'. NOT switching identity mid-run. "
                    "Restart the daemon to sync as profile '%s'.",
                    self._pinned_profile, current, self._pinned_profile,
                    current,
                )
                return
            # Reload only the pinned profile's config file (not whatever
            # the active pointer now resolves to).
            new_config = load_config(profile_config_path(self._pinned_profile))
            self.config.sync = new_config.sync
            self._syncer.config = self.config
            client = getattr(self._syncer, "_sync_client", None)
            if client is not None:
                # The cached client outlives a reload; apply a changed
                # [sync] upload_timeout to it (SFS_UPLOAD_TIMEOUT still wins).
                from sessionfs.sync.client import resolve_transfer_timeout

                client.transfer_timeout = resolve_transfer_timeout(
                    configured=new_config.sync.upload_timeout
                )
            self._syncer._observe_mode()
            logger.info("Config reloaded (sync.enabled=%s)", self.config.sync.enabled)
        except Exception:
            logger.exception("Failed to reload config")

    def _init_watchers(self) -> None:
        """Create watcher instances based on config."""
        if self.config.claude_code.enabled:
            watcher = ClaudeCodeWatcher(
                config=self.config.claude_code,
                store=self.store,
                scan_interval=self.config.scan_interval_s,
            )
            self.watchers.append(watcher)

        if self.config.codex.enabled:
            from sessionfs.watchers.codex import CodexWatcher
            codex_watcher = CodexWatcher(
                config=self.config.codex,
                store=self.store,
                scan_interval=self.config.scan_interval_s,
            )
            self.watchers.append(codex_watcher)

        if self.config.gemini.enabled:
            from sessionfs.watchers.gemini import GeminiWatcher
            gemini_watcher = GeminiWatcher(
                config=self.config.gemini,
                store=self.store,
                scan_interval=self.config.scan_interval_s,
            )
            self.watchers.append(gemini_watcher)

        if self.config.copilot.enabled:
            from sessionfs.watchers.copilot import CopilotWatcher
            copilot_watcher = CopilotWatcher(
                config=self.config.copilot,
                store=self.store,
                scan_interval=self.config.scan_interval_s,
            )
            self.watchers.append(copilot_watcher)

        if self.config.cursor.enabled:
            from sessionfs.watchers.cursor import CursorWatcher
            cursor_watcher = CursorWatcher(
                config=self.config.cursor,
                store=self.store,
                scan_interval=self.config.scan_interval_s,
            )
            self.watchers.append(cursor_watcher)

        if self.config.cline.enabled:
            from sessionfs.watchers.cline import ClineWatcher
            cline_watcher = ClineWatcher(
                config=self.config.cline,
                store=self.store,
                scan_interval=self.config.scan_interval_s,
                tool="cline",
            )
            self.watchers.append(cline_watcher)

        if self.config.roo_code.enabled:
            from sessionfs.watchers.roo import RooCodeWatcher
            roo_watcher = RooCodeWatcher(
                config=self.config.roo_code,
                store=self.store,
                scan_interval=self.config.scan_interval_s,
            )
            self.watchers.append(roo_watcher)

        if self.config.kilo_code.enabled:
            from sessionfs.watchers.kilocode import KiloCodeWatcher
            kilo_watcher = KiloCodeWatcher(
                config=self.config.kilo_code,
                store=self.store,
                scan_interval=self.config.scan_interval_s,
            )
            self.watchers.append(kilo_watcher)

        if self.config.antigravity.enabled:
            from sessionfs.watchers.antigravity import AntigravityWatcher
            antigravity_watcher = AntigravityWatcher(
                config=self.config.antigravity,
                store=self.store,
                scan_interval=self.config.scan_interval_s,
            )
            self.watchers.append(antigravity_watcher)

        if self.config.amp.enabled:
            from sessionfs.watchers.amp import AmpWatcher
            amp_watcher = AmpWatcher(
                config=self.config.amp,
                store=self.store,
                scan_interval=self.config.scan_interval_s,
            )
            self.watchers.append(amp_watcher)

    def _check_permissions(self) -> None:
        """M8: Check store directory permissions on startup."""
        warnings = self.store.check_permissions()
        for warning in warnings:
            logger.warning("Permission issue: %s", warning)

    def _write_pid(self) -> None:
        self._pid_path.write_text(str(os.getpid()))
        os.chmod(self._pid_path, stat.S_IRUSR | stat.S_IWUSR)  # 0o600

    def _clear_pid(self) -> None:
        self._pid_path.unlink(missing_ok=True)

    def _update_status(self) -> None:
        """Write current daemon status to daemon.json."""
        watcher_statuses = [w.get_status() for w in self.watchers]
        total = sum(ws.sessions_tracked for ws in watcher_statuses)
        syncer = getattr(self, "_syncer", None)
        status = DaemonStatus(
            store_dir=str(self.config.store_dir),
            watchers=watcher_statuses,
            sessions_total=total,
            sync_backoff=syncer.backoff.snapshot() if syncer is not None else [],
        )
        write_status(status, self._status_path)

    def _maybe_prune(self) -> None:
        """Run pruning check if enough time has elapsed."""
        now = time.monotonic()
        if now - self._last_prune_check < self._PRUNE_INTERVAL:
            return
        self._last_prune_check = now

        try:
            from sessionfs.store.pruner import (
                SessionPruner,
                StorageConfig,
                _human_bytes,
                parse_size,
            )

            sc = StorageConfig()
            storage_cfg = self.config.storage
            sc.max_local_bytes = parse_size(storage_cfg.max_local_storage)
            sc.local_retention_days = storage_cfg.local_retention_days
            sc.synced_retention_days = storage_cfg.synced_retention_days
            sc.preserve_bookmarked = storage_cfg.preserve_bookmarked
            sc.preserve_aliased = storage_cfg.preserve_aliased

            pruner = SessionPruner(self.store.sessions_dir, self.store.index.conn)
            usage = pruner.calculate_usage()

            # Disk space warnings
            pct = (
                usage.total_bytes / sc.max_local_bytes * 100
                if sc.max_local_bytes > 0
                else 0
            )

            if pct >= 95:
                logger.error(
                    "Local storage full (%s / %s). "
                    "Session capture paused. Run 'sfs storage prune' to free space.",
                    _human_bytes(usage.total_bytes),
                    _human_bytes(sc.max_local_bytes),
                )
                self._capture_paused = True
            elif pct >= 80:
                logger.warning(
                    "Local storage at %s / %s (%.0f%%). "
                    "Run 'sfs storage prune' or increase limit.",
                    _human_bytes(usage.total_bytes),
                    _human_bytes(sc.max_local_bytes),
                    pct,
                )
                self._capture_paused = False
            else:
                self._capture_paused = False

            # Auto-prune synced sessions past retention
            # Never prune a session the syncer still intends to upload
            # (queued, debouncing, or backing off after failed pushes).
            protect = self._syncer.sessions_awaiting_upload() if self._syncer else set()
            result = pruner.prune(sc, dry_run=False, force=False, protect=protect)
            if result.pruned_count > 0:
                logger.info(
                    "Pruned %d sessions, freed %s",
                    result.pruned_count,
                    result.freed_bytes_human,
                )
        except Exception:
            logger.exception("Prune check failed (non-critical)")

    def _collect_dirty_sessions(self) -> None:
        """Mark all sessions with local changes as needing sync."""
        self._syncer.enqueue_dirty_sessions()

    def run(self) -> None:
        """Main daemon loop."""
        self._setup_signals()
        self.store.initialize()
        # Queue every session the watchers capture for autosync (subject to
        # the autosync mode). Without this, sessions captured while the daemon
        # runs were only picked up by the startup scan on the next restart.
        self.store.add_write_listener(self._syncer.mark_session_dirty)
        self._check_permissions()
        self._init_watchers()
        self._write_pid()

        if self._syncer.is_enabled:
            logger.info("Cloud sync enabled → %s", self.config.sync.api_url)

        logger.info("sfsd starting with %d watcher(s)", len(self.watchers))

        # Fetch remote settings + watchlist FIRST so `auto_mode` is correct
        # before we scan and mark anything dirty. Watcher full_scan() can take
        # 90+ seconds on a large session store, and if it runs before this
        # fetch, all the newly-indexed sessions get marked dirty with mode=off
        # (the config.toml default) and then `mark_session_dirty` silently
        # drops them. Doing the fetch first adds one HTTP round-trip (~300ms)
        # but makes the first sync cycle fire immediately after full_scan
        # instead of waiting for the 60s periodic settings refresh.
        if self._syncer.is_enabled:
            try:
                asyncio.run(self._syncer._fetch_remote_settings())
            except Exception:
                pass  # Offline — proceed with local state

        # Initial full scan
        for watcher in self.watchers:
            watcher.full_scan()

        # Start filesystem observers
        for watcher in self.watchers:
            watcher.start_watching()

        # Collect sessions that need initial sync (now with correct auto_mode)
        self._collect_dirty_sessions()

        self._running = True
        self._update_status()
        # Telemetry disclosure for DIRECT starts (`sfsd` / python -m) that never
        # pass through `sfs init` or `sfs daemon start` — the log is this
        # process's only channel. First run only (install_id not yet created).
        try:
            from sessionfs.telemetry import disclosure_shown

            if not disclosure_shown():
                logger.info(
                    "Telemetry: anonymous usage events (random install id, "
                    "version, OS, event name — never paths or session content). "
                    "Disable: SFS_NO_TELEMETRY=1 or [telemetry] enabled=false. "
                    "When signed in, skill reconcile also reports SessionFS "
                    "Marketplace install checks per package and tool on your "
                    "account (SFS_SKILL_USAGE_REPORTING=0 stops only those). "
                    "See docs/telemetry.md"
                )
        except Exception:
            pass
        logger.info("sfsd running (PID %d)", os.getpid())

        try:
            while self._running:
                try:
                    # v0.15 daily heartbeat (at most once per 24h, marker-gated)
                    try:
                        from sessionfs.telemetry import emit_heartbeat
                        emit_heartbeat()
                    except Exception:
                        pass

                    # Handle config reload
                    if self._reload_requested:
                        self._reload_requested = False
                        self._reload_config()

                    # Prune check (hourly)
                    self._maybe_prune()

                    if not self._capture_paused:
                        for watcher in self.watchers:
                            watcher.process_events()
                        # v0.15 telemetry: first LOCAL capture (the daemon
                        # defaults to local-only — sync must not be the gate).
                        try:
                            from sessionfs.telemetry import emit_once
                            if any(
                                w.get_status().sessions_tracked > 0
                                for w in self.watchers
                            ):
                                emit_once("first_capture", "first_capture")
                        except BaseException:
                            pass
                    else:
                        # Still update status even when paused
                        pass

                    # Sync any pending sessions
                    self._syncer.maybe_sync()

                    # Hosted skills: revocations + required org assignments
                    # (own cadence + failure backoff; never prompts).
                    self._skill_reconciler.maybe_run(
                        enabled=self._syncer.is_enabled,
                        api_url=self.config.sync.api_url,
                        api_key=self.config.sync.api_key,
                    )

                    self._update_status()
                except Exception as exc:
                    logger.error("Error in daemon loop (continuing): %s", exc)
                time.sleep(1.0)
        finally:
            logger.info("sfsd shutting down...")
            # Ask a running skill reconcile to stop between steps.
            try:
                self._skill_reconciler.stop(timeout=5.0)
            except Exception:  # never block shutdown on it
                pass
            try:
                self._syncer.auto_audit.stop(timeout=2.0)
            except Exception:  # never block shutdown on it
                pass
            for watcher in self.watchers:
                watcher.stop_watching()
            self.store.close()
            clear_status(self._status_path)
            self._clear_pid()
            logger.info("sfsd stopped")


def cli_main() -> None:
    """CLI entry point for the daemon."""
    parser = argparse.ArgumentParser(description="SessionFS daemon")
    parser.add_argument(
        "--config", "-c",
        type=Path,
        default=DEFAULT_CONFIG_PATH,
        help="Path to config.toml",
    )
    parser.add_argument(
        "--log-level",
        choices=["DEBUG", "INFO", "WARNING", "ERROR"],
        default=None,
        help="Override log level from config",
    )
    args = parser.parse_args()

    ensure_config(args.config)
    config = load_config(args.config)
    # Pin telemetry's opt-out source to the SAME config file this daemon runs
    # under (custom --config paths included).
    try:
        from sessionfs.telemetry import set_config_path_override

        if args.config != DEFAULT_CONFIG_PATH:
            set_config_path_override(args.config)
    except Exception:
        pass
    if args.log_level:
        config.log_level = args.log_level

    logging.basicConfig(
        level=getattr(logging, config.log_level),
        format="%(asctime)s %(name)s %(levelname)s %(message)s",
        stream=sys.stderr,
    )

    daemon = Daemon(config)
    daemon.run()


if __name__ == "__main__":
    cli_main()
