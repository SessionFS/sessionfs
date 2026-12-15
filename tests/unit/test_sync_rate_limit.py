"""Sync behaviour under a server rate limit, sessions owned by another
account, and excluded sessions skipped before their files are read."""

from __future__ import annotations

import logging
import time
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest

from sessionfs.daemon.sync_backoff import SyncBackoff
from sessionfs.server.auth.rate_limit import SlidingWindowRateLimiter
from sessionfs.sync import client as sync_client
from sessionfs.sync.client import (
    SyncClient,
    SyncError,
    SyncOwnershipError,
    _raise_push_error,
)


class _Transport(httpx.AsyncBaseTransport):
    def __init__(self, handler):
        self._handler = handler
        self.calls = 0

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        await request.aread()
        self.calls += 1
        return self._handler(request, self.calls)


def _client_with(handler) -> tuple[SyncClient, _Transport]:
    transport = _Transport(handler)
    client = SyncClient("http://localhost:8000", "test-key")
    client._client = httpx.AsyncClient(transport=transport)
    return client, transport


# ---------------------------------------------------------------------------
# Server: Retry-After
# ---------------------------------------------------------------------------


def test_retry_after_counts_down_to_the_oldest_request_leaving_the_window():
    limiter = SlidingWindowRateLimiter(max_requests=2, window_seconds=60)
    base = time.monotonic()
    with patch("sessionfs.server.auth.rate_limit.time") as mock_time:
        mock_time.monotonic.return_value = base
        assert limiter.is_allowed("k")
        mock_time.monotonic.return_value = base + 10
        assert limiter.is_allowed("k")
        assert not limiter.is_allowed("k")
        mock_time.monotonic.return_value = base + 15
        # The first request leaves the window at base + 60.
        assert limiter.retry_after("k") == 45


def test_retry_after_is_at_least_one_second():
    limiter = SlidingWindowRateLimiter(max_requests=1, window_seconds=60)
    assert limiter.retry_after("unused") == 1


@pytest.mark.asyncio
async def test_server_429_carries_retry_after(tmp_path, monkeypatch):
    from sessionfs.server.auth import dependencies

    limiter = SlidingWindowRateLimiter(max_requests=1, window_seconds=60)
    limiter.is_allowed(dependencies.hash_api_key("sk_sfs_test"))
    monkeypatch.setattr(dependencies, "_rate_limit_disabled", False)

    from starlette.requests import Request
    from fastapi import HTTPException

    scope = {
        "type": "http",
        "method": "GET",
        "path": "/",
        "headers": [(b"authorization", b"Bearer sk_sfs_test")],
        "client": ("127.0.0.1", 1),
    }
    with pytest.raises(HTTPException) as caught:
        await dependencies._authenticate_and_build_context(
            Request(scope), db=None, limiter=limiter  # type: ignore[arg-type]
        )
    assert caught.value.status_code == 429
    retry_after = int(caught.value.headers["Retry-After"])
    assert 1 <= retry_after <= 60


# ---------------------------------------------------------------------------
# Client: shared pause
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_429_pauses_for_retry_after_then_succeeds():
    def handler(request, n):
        if n == 1:
            return httpx.Response(
                429, headers={"Retry-After": "7"}, json={"detail": "Rate limit exceeded"}
            )
        return httpx.Response(200, json={"status": "ok"})

    client, transport = _client_with(handler)
    sleeps: list[float] = []

    async def fake_sleep(seconds):
        sleeps.append(seconds)

    with patch("asyncio.sleep", fake_sleep):
        resp = await client._request_with_retry("GET", "http://localhost:8000/x")
    assert resp.status_code == 200
    assert transport.calls == 2
    assert sleeps and 6.0 <= sleeps[0] <= 7.0


@pytest.mark.asyncio
async def test_a_429_makes_other_requests_with_the_same_key_wait():
    def handler(request, n):
        return httpx.Response(429, headers={"Retry-After": "30"})

    client, _ = _client_with(handler)
    with patch("asyncio.sleep") as _:
        client.note_response(httpx.Response(429, headers={"Retry-After": "30"}))
    assert client.rate_limit_active()

    other = SyncClient("http://localhost:8000", "test-key")
    assert other.rate_limit_active()
    different_key = SyncClient("http://localhost:8000", "other-key")
    assert not different_key.rate_limit_active()


@pytest.mark.asyncio
async def test_429_without_retry_after_falls_back_to_a_long_pause():
    calls = []

    def handler(request, n):
        calls.append(n)
        return httpx.Response(429)

    client, _ = _client_with(handler)
    sleeps: list[float] = []

    async def fake_sleep(seconds):
        sleeps.append(seconds)

    with patch("asyncio.sleep", fake_sleep):
        with pytest.raises(SyncError) as caught:
            await client._request_with_retry("GET", "http://localhost:8000/x")
    assert SyncClient.is_rate_limited_error(caught.value)
    assert len(calls) == 3
    # 10 s, then 20 s: well past the old 1 s / 2 s retries.
    assert sleeps[0] >= 9.0 and sleeps[1] >= 19.0


@pytest.mark.asyncio
async def test_burst_of_429s_logs_once(caplog):
    client, _ = _client_with(lambda r, n: httpx.Response(200))
    with caplog.at_level(logging.WARNING, logger="sessionfs.sync"):
        for _ in range(5):
            client.note_response(httpx.Response(429, headers={"Retry-After": "20"}))
    assert sum("rate limit reached" in r.message for r in caplog.records) == 1


def test_retry_after_is_capped():
    client = SyncClient("http://localhost:8000", "test-key")
    waited = client._open_rate_gate("100000", 0)
    assert waited <= sync_client._RATE_LIMIT_MAX_WAIT_SECONDS + 0.01


# ---------------------------------------------------------------------------
# Session owned by another account
# ---------------------------------------------------------------------------


def test_409_claimed_by_another_user_is_an_ownership_error():
    resp = httpx.Response(
        409,
        json={"error": {"code": "conflict", "message": "Session ID already claimed by another user"}},
    )
    with pytest.raises(SyncOwnershipError) as caught:
        _raise_push_error(resp, "ses_01a0882b973773c0")
    assert caught.value.session_id == "ses_01a0882b973773c0"
    assert "another" in str(caught.value)


def test_other_409s_stay_plain_sync_errors():
    resp = httpx.Response(
        409, json={"error": {"code": "upload_expired", "message": "Upload expired"}}
    )
    with pytest.raises(SyncError) as caught:
        _raise_push_error(resp, "ses_x")
    assert not isinstance(caught.value, SyncOwnershipError)


def test_pause_now_pauses_until_content_changes():
    backoff = SyncBackoff()
    backoff.pause_now("ses_a", "fp1", "owned elsewhere", time.time())
    assert backoff.entries["ses_a"].paused
    assert not backoff.should_attempt("ses_a", "fp1", time.monotonic())
    assert backoff.should_attempt("ses_a", "fp2", time.monotonic())


# ---------------------------------------------------------------------------
# Excluded sessions are skipped before parsing
# ---------------------------------------------------------------------------


@pytest.fixture()
def store(tmp_path: Path):
    from sessionfs.store.local import LocalStore

    s = LocalStore(tmp_path / "sfs_store")
    s.initialize()
    yield s
    s.close()


def test_excluded_session_is_skipped_before_parse_and_tracked_without_link(store):
    from sessionfs.session_id import session_id_from_native
    from sessionfs.store import deleted as deleted_mod
    from sessionfs.watchers.capture_guard import skip_excluded_before_parse

    native_id = "01a0882b-9737-73c0-b4ad-18c75bc1685a"
    sfs_id = session_id_from_native(native_id)
    deleted_mod.mark_deleted(sfs_id, "cloud", base_dir=store.store_dir)

    tracked: dict = {}
    skipped = skip_excluded_before_parse(
        store,
        tracked,
        tool="codex",
        native_id=native_id,
        native_path="/nowhere/rollout.jsonl",
        mtime=123.0,
        size=456,
    )
    assert skipped
    ref = store.get_tracked_session(native_id)
    assert ref is not None
    assert ref.sfs_session_id is None
    assert (ref.last_mtime, ref.last_size) == (123.0, 456)
    assert tracked[native_id].sfs_session_id is None


def test_not_excluded_session_is_not_skipped(store):
    from sessionfs.watchers.capture_guard import skip_excluded_before_parse

    assert not skip_excluded_before_parse(
        store,
        {},
        tool="codex",
        native_id="11111111-2222-3333-4444-555555555555",
        native_path="/nowhere",
        mtime=1.0,
        size=1,
    )


def test_codex_watcher_does_not_parse_an_excluded_session(store, tmp_path):
    from sessionfs.session_id import session_id_from_native
    from sessionfs.store import deleted as deleted_mod
    from sessionfs.watchers import codex as codex_mod

    native_id = "019f351d-247d-7fc0-0000-000000000000"
    deleted_mod.mark_deleted(
        session_id_from_native(native_id), "cloud", base_dir=store.store_dir
    )
    watcher = codex_mod.CodexWatcher.__new__(codex_mod.CodexWatcher)
    watcher._store = store
    watcher._tracked = {}
    watcher._capture_health = codex_mod.CaptureHealthTracker(tool_name="codex")

    with patch.object(codex_mod, "parse_codex_session") as parse:
        watcher._capture_session(native_id, tmp_path / "rollout.jsonl", 5.0, 10)
    parse.assert_not_called()
    assert store.get_tracked_session(native_id) is not None


def test_tracked_upsert_with_unindexed_session_stores_null_link(store):
    from sessionfs.watchers.base import NativeSessionRef

    store.upsert_tracked_session(
        NativeSessionRef(
            tool="codex",
            native_session_id="native-1",
            native_path="/p",
            sfs_session_id="ses_not_in_index",
            last_mtime=1.0,
            last_size=2,
        )
    )
    ref = store.get_tracked_session("native-1")
    assert ref is not None and ref.sfs_session_id is None


# ---------------------------------------------------------------------------
# CLI size-limit message
# ---------------------------------------------------------------------------


def test_size_limit_message_names_the_rate_limit_not_an_old_server(monkeypatch, caplog):
    from sessionfs.cli import cmd_cloud

    cmd_cloud._reset_max_member_size_cache()
    monkeypatch.delenv("SFS_MAX_SYNC_MEMBER_BYTES_PAID", raising=False)
    monkeypatch.setattr(
        "httpx.get", lambda *a, **k: httpx.Response(429, headers={"Retry-After": "5"})
    )
    with caplog.at_level(logging.WARNING, logger="sessionfs.cli"):
        size = cmd_cloud._resolve_max_member_size("https://api.example.test", "k")
    cmd_cloud._reset_max_member_size_cache()
    assert size == 50 * 1024 * 1024
    text = " ".join(r.getMessage() for r in caplog.records)
    assert "rate limiting" in text
    assert "upgrade the server" not in text


# ---------------------------------------------------------------------------
# Daemon push loop
# ---------------------------------------------------------------------------


def _daemon_syncer(tmp_path, monkeypatch):
    from unittest.mock import MagicMock

    from sessionfs.daemon.config import DaemonConfig
    from sessionfs.daemon.main import DaemonSyncer

    monkeypatch.setenv("HOME", str(tmp_path))
    import sessionfs.store.deleted as _deleted

    monkeypatch.setattr(_deleted, "_DEFAULT_DIR", tmp_path / ".sessionfs")
    monkeypatch.setattr(
        _deleted, "_DEFAULT_PATH", tmp_path / ".sessionfs" / "deleted.json"
    )
    config = DaemonConfig(
        sync={"enabled": True, "api_key": "test", "auto": "all", "debounce": 1}
    )
    config.store_dir = tmp_path / ".sessionfs"
    store = MagicMock()
    session_dir = tmp_path / "s.sfs"
    session_dir.mkdir()
    store.get_session_dir.return_value = session_dir
    store.get_session_manifest.return_value = {}
    return DaemonSyncer(config, store)


class _FakeClient:
    """Push client double: real rate-limit state, scripted push outcomes."""

    def __init__(self, outcome):
        self._real = SyncClient("http://localhost:8000", "test-key")
        self.api_url = self._real.api_url
        self.api_key = self._real.api_key
        self.outcome = outcome
        self.pushed: list[str] = []

    def rate_limit_active(self):
        return self._real.rate_limit_active()

    def note_response(self, resp):
        self._real.note_response(resp)

    async def push_session(self, session_id, *a, **k):
        self.pushed.append(session_id)
        raise self.outcome(self, session_id)

    async def close(self):
        pass


def _run_cycle(syncer, client, ids):
    import asyncio

    with patch.object(syncer, "_get_client", return_value=client), patch(
        "sessionfs.store.local.pack_and_hash", return_value=b"x"
    ), patch.object(syncer, "_update_watch_status"):
        asyncio.run(syncer._sync_sessions(set(ids)))


def test_rate_limited_cycle_stops_and_leaves_backoff_untouched(tmp_path, monkeypatch):
    syncer = _daemon_syncer(tmp_path, monkeypatch)

    def outcome(client, sid):
        client.note_response(httpx.Response(429, headers={"Retry-After": "30"}))
        return SyncError("Request failed after 3 attempts: SyncError: Server returned 429")

    client = _FakeClient(outcome)
    ids = ["ses_aaaaaaaaaaaa", "ses_bbbbbbbbbbbb", "ses_cccccccccccc"]
    syncer._pending_sessions.update(ids)
    _run_cycle(syncer, client, ids)

    assert len(client.pushed) == 1, "the cycle must stop after the first 429"
    assert syncer.backoff.entries == {}, "a rate limit is not the session's failure"
    assert set(ids) <= syncer._pending_sessions


def test_ownership_error_pauses_the_session_at_once(tmp_path, monkeypatch):
    syncer = _daemon_syncer(tmp_path, monkeypatch)

    def outcome(client, sid):
        return SyncOwnershipError(sid, "stored under another account")

    client = _FakeClient(outcome)
    sid = "ses_01a0882b973773c0"
    syncer._pending_sessions.add(sid)
    _run_cycle(syncer, client, [sid])

    entry = syncer.backoff.entries[sid]
    assert entry.paused and entry.failures == 1


@pytest.mark.asyncio
async def test_no_wait_mode_fails_fast_on_429_and_while_paused():
    def handler(request, n):
        return httpx.Response(429, headers={"Retry-After": "60"})

    client, transport = _client_with(handler)
    client.wait_on_rate_limit = False
    sleeps: list[float] = []

    async def fake_sleep(seconds):
        sleeps.append(seconds)

    with patch("asyncio.sleep", fake_sleep):
        with pytest.raises(SyncError) as first:
            await client._request_with_retry("GET", "http://localhost:8000/x")
        assert SyncClient.is_rate_limited_error(first.value)
        assert transport.calls == 1
        # While the pause holds, nothing is sent at all.
        with pytest.raises(SyncError) as second:
            await client._request_with_retry("GET", "http://localhost:8000/y")
        assert SyncClient.is_rate_limited_error(second.value)
    assert transport.calls == 1
    assert sleeps == []


def test_daemon_client_does_not_wait_on_rate_limits(tmp_path, monkeypatch):
    syncer = _daemon_syncer(tmp_path, monkeypatch)
    syncer.config.sync.api_url = "http://localhost:8000"
    assert syncer._get_client().wait_on_rate_limit is False
