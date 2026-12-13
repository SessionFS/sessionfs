"""CLI tests for `sfs project show` compile-staleness hint (kb-stale-visible).

After the Compile line, `project show` fetches the project's compile-status
and prints how long since the last compile plus how much work is waiting.
When the schedule is 'off' and work is waiting it also prints a dim hint to
turn auto-refresh on. If the status endpoint fails, it prints nothing extra
instead of crashing the command.

The HTTP boundary is patched on `sessionfs.cli.cmd_project._api_request`,
`_get_project_client`, `_get_git_remote` and `_normalize_remote` so the tests
are deterministic and never touch the network.
"""

from __future__ import annotations

import re
from unittest.mock import patch

from typer.testing import CliRunner

from sessionfs.cli.cmd_project import project_app

runner = CliRunner()

_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")


def _plain(s: str) -> str:
    return _ANSI_RE.sub("", s)


def _combined(result) -> str:
    parts = [
        getattr(result, "stdout", "") or "",
        getattr(result, "stderr", "") or "",
        getattr(result, "output", "") or "",
    ]
    return _plain("\n".join(parts))


PROJECT = {
    "id": "proj_abc",
    "name": "sessionfs",
    "git_remote_normalized": "sessionfs/sessionfs",
    "updated_at": "2026-12-10T00:00:00Z",
    "compile_schedule": "off",
    "compile_after_claims": None,
    "context_document": "# Context",
}


class _ShowRouter:
    """Async-callable replacement for `_api_request`.

    Returns the project body for the project path and the compile-status body
    for the compile-status path, recording every requested path.
    """

    def __init__(self, compile_status):
        self.compile_status = compile_status
        self.calls: list[str] = []

    async def __call__(self, method, path, api_url, api_key, json_data=None):
        self.calls.append(path)
        if "/compile-status" in path:
            return self.compile_status
        return PROJECT


class _FailingStatus:
    """Async-callable whose compile-status call raises (older server / outage)."""

    async def __call__(self, method, path, api_url, api_key, json_data=None):
        if "/compile-status" in path:
            raise RuntimeError("boom")
        return PROJECT


def _invoke(api_fake):
    with patch(
        "sessionfs.cli.cmd_project._get_project_client",
        return_value=("http://api", "key"),
    ), patch("sessionfs.cli.cmd_project._get_git_remote", return_value="git@github.com:sessionfs/sessionfs.git"), patch(
        "sessionfs.cli.cmd_project._normalize_remote",
        return_value="sessionfs/sessionfs",
    ), patch("sessionfs.cli.cmd_project._api_request", new=api_fake):
        return runner.invoke(project_app, ["show"])


def test_project_show_prints_staleness_and_auto_refresh_hint():
    """Schedule off + stale → prints the age/updates line and the dim hint."""
    fake = _ShowRouter(
        {
            "days_since_compile": 3,
            "pending_claims": 2,
            "eligible_notes": 1,
        }
    )
    result = _invoke(fake)

    assert result.exit_code == 0, _combined(result)
    out = _combined(result)
    assert "Last compile: 3 days ago" in out
    assert "3 updates waiting" in out
    assert "Turn on auto-refresh: sfs project compile-schedule nightly" in out
    # It hit both endpoints, using the project id for the status call.
    assert "/api/v1/projects/proj_abc/compile-status" in fake.calls


def test_project_show_never_compiled_wording():
    """No compile yet → 'never' instead of a day count."""
    fake = _ShowRouter(
        {
            "days_since_compile": None,
            "pending_claims": 1,
            "eligible_notes": 0,
        }
    )
    result = _invoke(fake)

    assert result.exit_code == 0, _combined(result)
    out = _combined(result)
    assert "Last compile: never" in out
    assert "1 update waiting" in out


def test_project_show_no_hint_when_schedule_on():
    """Schedule is already on → the auto-refresh hint is omitted."""
    project = {**PROJECT, "compile_schedule": "nightly"}
    fake = _ShowRouter(
        {
            "days_since_compile": 1,
            "pending_claims": 1,
            "eligible_notes": 0,
        }
    )

    async def router(method, path, api_url, api_key, json_data=None):
        if "/compile-status" in path:
            return fake.compile_status
        return project

    with patch(
        "sessionfs.cli.cmd_project._get_project_client",
        return_value=("http://api", "key"),
    ), patch("sessionfs.cli.cmd_project._get_git_remote", return_value="git@github.com:sessionfs/sessionfs.git"), patch(
        "sessionfs.cli.cmd_project._normalize_remote",
        return_value="sessionfs/sessionfs",
    ), patch("sessionfs.cli.cmd_project._api_request", new=router):
        result = runner.invoke(project_app, ["show"])

    assert result.exit_code == 0, _combined(result)
    out = _combined(result)
    assert "Last compile: 1 day ago" in out
    assert "Turn on auto-refresh" not in out


def test_project_show_status_failure_prints_nothing_extra():
    """A failing status endpoint must not break `project show`."""
    fake = _FailingStatus()
    result = _invoke(fake)

    assert result.exit_code == 0, _combined(result)
    out = _combined(result)
    assert "Last compile:" not in out
    assert "# Context" in out
