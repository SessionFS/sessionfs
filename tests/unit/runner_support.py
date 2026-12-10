"""Shared helpers for the review-runner tests: real git repos, a scripted
model and an in-memory SessionFS server (httpx.MockTransport)."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
from pathlib import Path
from typing import Any

import httpx

from sessionfs.runner.client import RunnerClient

GIT_ENV_BASE = {
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_AUTHOR_NAME": "Test",
    "GIT_AUTHOR_EMAIL": "test@example.com",
    "GIT_COMMITTER_NAME": "Test",
    "GIT_COMMITTER_EMAIL": "test@example.com",
    "GIT_TERMINAL_PROMPT": "0",
}


def git(repo: Path, *args: str, env: dict[str, str] | None = None) -> str:
    full_env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(repo.parent), **GIT_ENV_BASE}
    if env:
        full_env.update(env)
    proc = subprocess.run(
        ["git", "-c", "init.defaultBranch=main", *args],
        cwd=str(repo),
        env=full_env,
        capture_output=True,
        check=True,
    )
    return proc.stdout.decode().strip()


def make_pr_repo(root: Path, *, main_commits: int = 3, pr_commits: int = 15) -> tuple[Path, str, str, str]:
    """main moves on after the fork; a ``feat`` branch adds ``pr_commits``
    commits (one new file each). Returns (path, fork point, main tip, head)."""
    repo = root / "pr-repo"
    repo.mkdir(parents=True)
    git(repo, "init", "-q")
    _write(repo, {"app.py": "x = 1\n"})
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "base")
    fork = git(repo, "rev-parse", "HEAD")
    for i in range(main_commits):
        _write(repo, {f"main_{i}.py": f"m = {i}\n"})
        git(repo, "add", "-A")
        git(repo, "commit", "-q", "-m", f"main {i}")
    main_tip = git(repo, "rev-parse", "HEAD")
    git(repo, "checkout", "-q", "-b", "feat", fork)
    for i in range(pr_commits):
        _write(repo, {f"feat_{i}.py": f"f = {i}\n"})
        git(repo, "add", "-A")
        git(repo, "commit", "-q", "-m", f"feat {i}")
    head = git(repo, "rev-parse", "HEAD")
    git(repo, "checkout", "-q", "main")
    return repo, fork, main_tip, head


def make_repo(root: Path, base_files: dict[str, bytes | str], head_files: dict[str, bytes | str]) -> tuple[Path, str, str]:
    """A repo with a base commit and a head commit on top. Returns (path, base, head)."""
    repo = root / "src-repo"
    repo.mkdir(parents=True)
    git(repo, "init", "-q")
    _write(repo, base_files)
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "base")
    base = git(repo, "rev-parse", "HEAD")
    _write(repo, head_files)
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "head")
    head = git(repo, "rev-parse", "HEAD")
    return repo, base, head


def _write(repo: Path, files: dict[str, bytes | str]) -> None:
    for rel, content in files.items():
        p = repo / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(content, bytes):
            p.write_bytes(content)
        else:
            p.write_text(content)


class FakeModel:
    """Scripted replies; records every (system, prompt) it receives."""

    def __init__(self, replies: list[Any], delay: float = 0.0, usage: dict | None = None):
        self.replies = list(replies)
        self.calls: list[dict[str, Any]] = []
        self.delay = delay
        self.usage = usage

    async def __call__(
        self, model, system, prompt, api_key, provider=None, temperature=0, base_url=None, **kw
    ):
        self.calls.append({"system": system, "prompt": prompt, **kw})
        if self.usage is not None and isinstance(kw.get("usage"), dict):
            kw["usage"].update(self.usage)
        if self.delay:
            await asyncio.sleep(self.delay)
        reply = self.replies.pop(0) if self.replies else {"verdict": "clean", "findings": []}
        return reply if isinstance(reply, str) else json.dumps(reply)


def default_packet(dlp: dict | None = None) -> dict:
    return {
        "request": {"source": "request", "trust": "untrusted", "content": {"repo": "o/r", "pr_number": 1}},
        "ticket": {
            "source": "ticket",
            "trust": "untrusted",
            "content": {"id": "tk_1", "title": "Add feature", "description": "desc"},
        },
        "persona": {
            "source": "persona",
            "trust": "trusted",
            "content": {"name": "default", "content": "Review carefully.", "version": 1},
        },
        "dlp": {
            "source": "sessionfs",
            "trust": "trusted",
            "content": dlp
            or {"enabled": True, "mode": "redact", "categories": ["secrets"], "custom_patterns": [], "allowlist": [], "truncated": False},
        },
    }


class FakeServer:
    """Just enough of the review-request API for the runner loop."""

    def __init__(
        self,
        *,
        project_id: str,
        head_sha: str,
        base_sha: str | None,
        packet: dict | None = None,
        heartbeat_status: int = 200,
        finish_status: int = 200,
        budget_tokens: int = 200_000,
        budget_seconds: int = 600,
        base_ref: str | None = None,
    ):
        self.project_id = project_id
        self.base_ref = base_ref
        self.head_sha = head_sha
        self.base_sha = base_sha
        self.packet = packet or default_packet()
        self.heartbeat_status = heartbeat_status
        self.finish_status = finish_status
        self.budget_tokens = budget_tokens
        self.budget_seconds = budget_seconds
        self.requests: list[httpx.Request] = []
        self.bodies: list[str] = []
        self.finishes: list[dict] = []
        self.heartbeats = 0
        self.served = False

    def _req(self) -> dict:
        return {
            "id": "rvq_1",
            "project_id": self.project_id,
            "provider": "github",
            "repo": "o/r",
            "pr_number": 1,
            "head_sha": self.head_sha,
            "base_sha": self.base_sha,
            "base_ref": self.base_ref,
            "budget_tokens": self.budget_tokens,
            "budget_seconds": self.budget_seconds,
            "lease_epoch": 1,
            "lease_expires_at": "2999-01-01T00:00:00Z",
            "status": "claimed",
        }

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        body = request.content.decode() if request.content else ""
        self.bodies.append(str(request.url) + "\n" + body)
        path = request.url.path
        if path.endswith("/next"):
            if self.served:
                return httpx.Response(200, json={"next": None}, headers={"ETag": 'W/"empty"'})
            self.served = True
            return httpx.Response(200, json={"next": self._req()}, headers={"ETag": 'W/"x"'})
        if path.endswith("/claim"):
            return httpx.Response(200, json=self._req())
        if path.endswith("/heartbeat"):
            self.heartbeats += 1
            if self.heartbeat_status != 200:
                return httpx.Response(self.heartbeat_status, json={"detail": {"code": "lease_superseded", "message": "stale"}})
            return httpx.Response(200, json=self._req())
        if path.endswith("/packet"):
            return httpx.Response(200, json={"request_id": "rvq_1", "packet": self.packet, "manifest": {}})
        if path.endswith("/finish"):
            self.finishes.append(json.loads(body))
            if self.finish_status != 200:
                return httpx.Response(self.finish_status, json={"detail": {"code": "lease_superseded", "message": "stale"}})
            return httpx.Response(200, json={"id": "rvq_1", "status": "completed"})
        return httpx.Response(404, json={"detail": "not found"})

    def client(self) -> RunnerClient:
        return RunnerClient("https://api.test", "sk_sfs_test", transport=httpx.MockTransport(self.handler))
