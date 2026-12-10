"""A throwaway, read-only git object store for one review request.

Security model (every choice here is deliberate):

- A fresh temporary directory per request, deleted in ``__exit__`` on success,
  failure, exception and KeyboardInterrupt.
- ``git init --bare --template=`` : no working tree ever exists, so smudge /
  clean filters, checkout hooks and LFS never run, and no template hooks are
  copied in.
- Every git process gets a **constructed** environment, not the caller's:
  only ``PATH`` and ``LANG`` are carried over, ``HOME`` points into the temp
  dir, ``GIT_CONFIG_NOSYSTEM=1`` and ``GIT_CONFIG_GLOBAL=/dev/null`` so no
  system/user config (hooksPath, filters, diff drivers, credential helpers,
  url rewrites, includes) applies, ``GIT_TERMINAL_PROMPT=0``,
  ``GIT_LFS_SKIP_SMUDGE=1``, and no ``SSH_AUTH_SOCK`` / ``GIT_*`` leaks in.
- Config pinned on every command: ``core.hooksPath=/dev/null``,
  ``credential.helper=`` (cleared), ``core.fsmonitor=false``,
  ``submodule.recurse=false``, ``fetch.recurseSubmodules=false``,
  ``protocol.allow=never`` with only ``https`` (URLs) or ``file`` (local
  paths, ``user`` scope) re-enabled, ``http.followRedirects=false``.
- The only credential is an explicit ``SFS_RUNNER_GIT_TOKEN``, sent as an
  ``http.<source URL>.extraHeader`` through ``GIT_CONFIG_COUNT`` environment
  entries (never on the command line, never logged), only for https sources
  and scoped to the source URL. URLs carrying userinfo are refused.
- Fetch is ``--no-tags --no-recurse-submodules --depth=N`` of exactly the
  requested head (and base) sha, or the base branch tip. The fetched head is
  verified with ``rev-parse <sha>^{commit}`` against the full requested sha;
  a mismatch or a missing object fails the request with ``head_unavailable``.
- The diff is three-dot: from the merge base of base and head to head. The
  history is deepened step by step (up to ``MAX_HISTORY_DEPTH`` commits) until
  the merge base is found. Without a merge base the base commit is compared
  directly, and without any base only the last commit is compared; both mark
  the review incomplete (``incomplete_reasons``).
- Content is read only through ``cat-file`` (no ``--textconv`` / ``--filters``),
  ``ls-tree`` and ``diff --no-ext-diff --no-textconv``.
"""

from __future__ import annotations

import base64
import fcntl
import os
import re
import shutil
import signal
import stat
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from sessionfs.git_refs import valid_branch_name

_SHA_RE = re.compile(r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")
EMPTY_TREE_SHA1 = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"

_FETCH_TIMEOUT = 600
_CMD_TIMEOUT = 120

# Everything before the review (fetching, deepening, building the local
# packet) shares one deadline. Every git timeout is taken from it, and
# deepening stops while a reserve is left for building the packet. The
# runner's heartbeat extends the lease for exactly this long (plus a grace)
# while a workspace is being prepared.
PREPARE_SECONDS = 1800.0
_PREPARE_RESERVE_MAX = 300.0
# How often a running git command checks for a lost lease.
_POLL_SECONDS = 0.25

# History is deepened in these steps until base and head share a merge base.
MAX_HISTORY_DEPTH = 500
_DEPTH_STEPS = (10, 50, 200, MAX_HISTORY_DEPTH)

# --no-write-fetch-head needs git 2.29 (--end-of-options 2.24).
MIN_GIT_VERSION = (2, 29)

WORKSPACE_PREFIX = "sfs-runner-"
# A live workspace holds an exclusive flock on this file for its lifetime, so
# the stale-workspace cleanup never deletes one that is still in use.
LOCK_NAME = "runner.lock"
_BASE_REF = "refs/sfs/base"

REASON_BASE_UNKNOWN = "base_unknown: only the last commit was reviewed"
REASON_MERGE_BASE_UNKNOWN = (
    "merge_base_unknown: no shared history with the base within "
    f"{MAX_HISTORY_DEPTH} commits; compared directly with the base commit"
)


def https_has_userinfo(url: str) -> bool:
    """True when an https URL carries ``user[:password]@``."""
    try:
        parts = urlsplit(url)
    except ValueError:
        return True
    return bool(parts.username or parts.password or "@" in parts.netloc)


def git_version(env: dict[str, str] | None = None) -> tuple[int, ...] | None:
    """The installed git's version, or None when git can't be run."""
    try:
        proc = subprocess.run(
            ["git", "--version"],
            env=env or {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "LANG": "C"},
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    m = re.search(r"(\d+)\.(\d+)(?:\.(\d+))?", proc.stdout.decode(errors="replace"))
    if proc.returncode != 0 or not m:
        return None
    return tuple(int(x) for x in m.groups() if x is not None)


def check_git_version() -> tuple[int, ...]:
    """Fail fast unless git >= ``MIN_GIT_VERSION`` is installed."""
    found = git_version()
    if found is None:
        raise WorkspaceError("git_unavailable")
    if found[:2] < MIN_GIT_VERSION:
        raise WorkspaceError("git_too_old")
    return found


def cleanup_stale_workspaces(max_age: float = 3600.0, root: str | None = None) -> int:
    """Delete ``sfs-runner-*`` temp dirs owned by this user and untouched for
    ``max_age`` seconds (left behind by a killed runner). Returns the count."""
    base = Path(root or tempfile.gettempdir())
    uid = os.getuid() if hasattr(os, "getuid") else None
    now = time.time()
    removed = 0
    try:
        entries = list(base.iterdir())
    except OSError:
        return 0
    for entry in entries:
        if not entry.name.startswith(WORKSPACE_PREFIX):
            continue
        try:
            st = os.lstat(entry)
        except OSError:
            continue
        if not stat.S_ISDIR(st.st_mode):
            continue  # never follow a symlink
        if uid is not None and st.st_uid != uid:
            continue
        newest = st.st_mtime
        try:
            newest = max(newest, os.lstat(entry / "objects.git").st_mtime)
        except OSError:
            pass
        if now - newest < max_age:
            continue
        lock_fd = _try_lock(entry / LOCK_NAME)
        if lock_fd == -1:
            continue  # a runner still holds it: live, whatever its age
        try:
            shutil.rmtree(entry, ignore_errors=True)
        finally:
            if lock_fd is not None:
                os.close(lock_fd)
        removed += 1
    return removed


def _try_lock(path: Path) -> int | None:
    """Take the workspace lock without waiting. Returns the fd (caller
    closes), None when there is no lock file (an old workspace), or -1 when
    another process holds it."""
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except FileNotFoundError:
        return None
    except OSError:
        return -1
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        return -1
    return fd


def _kill_group(proc: subprocess.Popen[bytes]) -> None:
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (OSError, AttributeError):
        try:
            proc.kill()
        except OSError:
            pass
    try:
        proc.communicate(timeout=10)
    except Exception:  # noqa: BLE001 - best effort reap
        pass


class WorkspaceError(Exception):
    """A failure the runner reports to SessionFS by ``code`` only."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class TreeEntry:
    mode: str
    kind: str  # blob | tree | commit (submodule gitlink)
    path: str


class Workspace:
    """Context manager: ``with Workspace(src, head, base) as ws: ...``."""

    def __init__(
        self,
        source: str,
        head_sha: str,
        base_sha: str | None = None,
        *,
        base_ref: str | None = None,
        depth: int = 1,
        git_token: str | None = None,
        git_user: str | None = None,
        prepare_seconds: float = PREPARE_SECONDS,
        cancel: threading.Event | None = None,
    ):
        if not _SHA_RE.match(head_sha or ""):
            raise WorkspaceError("invalid_head_sha")
        if base_sha is not None and not _SHA_RE.match(base_sha):
            raise WorkspaceError("invalid_base_sha")
        if base_ref is not None and not valid_branch_name(base_ref):
            raise WorkspaceError("invalid_base_ref")
        if not source or source.startswith("-"):
            raise WorkspaceError("invalid_source")
        self.source = source
        self.is_https = source.startswith("https://")
        if not self.is_https and "://" in source:
            raise WorkspaceError("invalid_source")
        if self.is_https and (https_has_userinfo(source) or any(c in source for c in "\n\r\t ")):
            raise WorkspaceError("invalid_source")
        self.head_sha = head_sha
        self.base_sha = base_sha
        self.base_ref = base_ref
        self.depth = max(1, int(depth))
        self._git_token = git_token if self.is_https else None
        self._git_user = git_user or "x-access-token"
        self.root: Path | None = None
        self.git_dir: Path | None = None
        # Resolved diff base: the merge base of base and head, the base
        # commit itself, the head's parent, or the empty tree (a root commit
        # with no base).
        self.diff_base: str | None = None
        self.merge_base: str | None = None
        # Why the diff may not cover the whole change (see module docstring).
        self.incomplete_reasons: list[str] = []
        self.prepare_seconds = max(1.0, float(prepare_seconds))
        self._prepare_deadline: float | None = None
        # Set (for example by a lost lease) to kill any running git command.
        self.cancel = cancel
        self._lock_fd: int | None = None

    # ── lifecycle ─────────────────────────────────────────────────────────

    def __enter__(self) -> Workspace:
        self._prepare_deadline = time.monotonic() + self.prepare_seconds
        self.root = Path(tempfile.mkdtemp(prefix=WORKSPACE_PREFIX))
        try:
            self._lock_fd = os.open(self.root / LOCK_NAME, os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600)
            fcntl.flock(self._lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            (self.root / "home").mkdir(mode=0o700)
            self.git_dir = self.root / "objects.git"
            self._git(["init", "-q", "--bare", "--template=", str(self.git_dir)], bare_dir=False)
            self._fetch()
        except BaseException:
            self.cleanup()
            raise
        return self

    def __exit__(self, *exc: object) -> None:
        self.cleanup()

    def end_preparation(self) -> None:
        """The workspace is ready: later commands use their own timeouts."""
        self._prepare_deadline = None

    def _remaining(self) -> float | None:
        if self._prepare_deadline is None:
            return None
        return self._prepare_deadline - time.monotonic()

    def _reserve(self) -> float:
        return min(_PREPARE_RESERVE_MAX, self.prepare_seconds / 4)

    def cleanup(self) -> None:
        if self.root is not None:
            shutil.rmtree(self.root, ignore_errors=True)
            self.root = None
        if self._lock_fd is not None:
            try:
                os.close(self._lock_fd)
            except OSError:
                pass
            self._lock_fd = None

    # ── git plumbing ──────────────────────────────────────────────────────

    def _env(self) -> dict[str, str]:
        assert self.root is not None
        env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "LANG": "C",
            "LC_ALL": "C",
            "HOME": str(self.root / "home"),
            "XDG_CONFIG_HOME": str(self.root / "home"),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_LFS_SKIP_SMUDGE": "1",
            "GIT_ASKPASS": "",
            "SSH_ASKPASS": "",
            "GIT_PROTOCOL_FROM_USER": "1",
        }
        if self._git_token:
            raw = f"{self._git_user}:{self._git_token}".encode()
            header = "Authorization: Basic " + base64.b64encode(raw).decode()
            env["GIT_CONFIG_COUNT"] = "1"
            # Scoped to the source URL: the header is never sent anywhere else.
            env["GIT_CONFIG_KEY_0"] = f"http.{self.source}.extraHeader"
            env["GIT_CONFIG_VALUE_0"] = header
        return env

    def _pinned_config(self) -> list[str]:
        cfg = [
            "core.hooksPath=" + os.devnull,
            "credential.helper=",
            "core.fsmonitor=false",
            "core.askPass=",
            "submodule.recurse=false",
            "fetch.recurseSubmodules=false",
            "protocol.allow=never",
            "http.followRedirects=false",
            "diff.external=",
            "gc.auto=0",
            "maintenance.auto=false",
        ]
        if self.is_https:
            cfg.append("protocol.https.allow=always")
        else:
            cfg.append("protocol.file.allow=user")
        out: list[str] = []
        for c in cfg:
            out += ["-c", c]
        return out

    def _git(
        self,
        args: list[str],
        *,
        bare_dir: bool = True,
        timeout: int = _CMD_TIMEOUT,
        check: bool = True,
    ) -> subprocess.CompletedProcess[bytes]:
        cmd = ["git", *self._pinned_config()]
        if bare_dir:
            assert self.git_dir is not None
            cmd += ["--git-dir", str(self.git_dir)]
        cmd += args
        assert self.root is not None
        limit = float(timeout)
        remaining = self._remaining()
        if remaining is not None:
            if remaining <= 0:
                raise WorkspaceError("prepare_timeout")
            limit = min(limit, remaining)
        proc = self._run(cmd, limit)
        if check and proc.returncode != 0:
            raise WorkspaceError("git_failed")
        return proc

    def _run(self, cmd: list[str], timeout: float) -> subprocess.CompletedProcess[bytes]:
        """Run ``cmd`` in its own process group; kill the whole group (git
        spawns helpers such as git-remote-https) on timeout or cancel."""
        assert self.root is not None
        try:
            proc = subprocess.Popen(
                cmd,
                env=self._env(),
                cwd=str(self.root),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                start_new_session=True,
            )
        except OSError as exc:
            raise WorkspaceError("git_unavailable") from exc
        end = time.monotonic() + max(0.0, timeout)
        while True:
            left = end - time.monotonic()
            try:
                out, err = proc.communicate(timeout=max(0.01, min(_POLL_SECONDS, left)))
                break
            except subprocess.TimeoutExpired:
                if self.cancel is not None and self.cancel.is_set():
                    _kill_group(proc)
                    raise WorkspaceError("cancelled") from None
                if time.monotonic() >= end:
                    _kill_group(proc)
                    raise WorkspaceError("git_timeout") from None
            except BaseException:
                _kill_group(proc)
                raise
        return subprocess.CompletedProcess(cmd, proc.returncode, out, err)

    def _fetch_one(self, what: str, depth: int, reserve: float = 0.0) -> bool:
        """Fetch one sha (or a ``+src:dst`` refspec) at ``depth``, leaving
        ``reserve`` seconds of the preparation deadline unused."""
        timeout = float(_FETCH_TIMEOUT)
        remaining = self._remaining()
        if remaining is not None:
            if remaining - reserve <= 0:
                raise WorkspaceError("prepare_timeout")
            timeout = min(timeout, remaining - reserve)
        proc = self._git(
            [
                "fetch",
                "-q",
                "--no-tags",
                "--no-recurse-submodules",
                "--no-write-fetch-head",
                f"--depth={depth}",
                self.source,
                what,
            ],
            timeout=timeout,
            check=False,
        )
        return proc.returncode == 0

    def _fetch_base_ref(self, depth: int, reserve: float = 0.0) -> str | None:
        assert self.base_ref is not None
        if not self._fetch_one(f"+refs/heads/{self.base_ref}:{_BASE_REF}", depth, reserve):
            return None
        return self.resolve_commit(_BASE_REF)

    def _fetch(self) -> None:
        # One extra level so the head's parent is there for the fallback.
        depth = self.depth + 1
        if not self._fetch_one(self.head_sha, depth):
            raise WorkspaceError("head_unavailable")
        if self.resolve_commit(self.head_sha) != self.head_sha:
            raise WorkspaceError("head_unavailable")
        tip: str | None = None
        if self.base_sha:
            if self.base_sha != self.head_sha and not self._fetch_one(self.base_sha, depth):
                raise WorkspaceError("base_unavailable")
            if self.resolve_commit(self.base_sha) != self.base_sha:
                raise WorkspaceError("base_unavailable")
            tip = self.base_sha
        elif self.base_ref:
            tip = self._fetch_base_ref(depth)
        if tip is None:
            self.incomplete_reasons.append(REASON_BASE_UNKNOWN)
            parent = self.resolve_commit(self.head_sha + "^1")
            self.diff_base = parent or self._empty_tree()
            return
        found, tip = self._find_merge_base(tip, depth)
        if found is not None:
            self.merge_base = found
            self.diff_base = found
        else:
            self.incomplete_reasons.append(REASON_MERGE_BASE_UNKNOWN)
            self.diff_base = tip

    def _find_merge_base(self, tip: str, depth: int) -> tuple[str | None, str]:
        """Deepen head and base history until they share a merge base.
        Returns (merge base or None, the base tip used)."""
        steps = [depth, *(d for d in _DEPTH_STEPS if d > depth)]
        reserve = self._reserve()
        for i, step in enumerate(steps):
            try:
                if i:
                    # Deepening shares the preparation deadline; when only
                    # the reserve is left, stop (merge_base_unknown).
                    if not self._fetch_one(self.head_sha, step, reserve):
                        break
                    if self.base_sha:
                        if self.base_sha != self.head_sha and not self._fetch_one(
                            self.base_sha, step, reserve
                        ):
                            break
                    else:
                        new_tip = self._fetch_base_ref(step, reserve)
                        if new_tip is None:
                            break
                        tip = new_tip
                found = self._merge_base(tip)
            except WorkspaceError as exc:
                if exc.code in ("git_timeout", "prepare_timeout"):
                    break
                raise
            if found is not None:
                return found, tip
        return None, tip

    def _merge_base(self, tip: str) -> str | None:
        proc = self._git(["merge-base", tip, self.head_sha], check=False)
        if proc.returncode != 0:
            return None
        out = proc.stdout.decode().strip().split("\n")[0]
        return out if _SHA_RE.match(out) else None

    def _empty_tree(self) -> str:
        proc = self._git(["hash-object", "-t", "tree", "--stdin"], check=False)
        out = proc.stdout.decode().strip()
        return out if _SHA_RE.match(out) else EMPTY_TREE_SHA1

    def resolve_commit(self, rev: str) -> str | None:
        proc = self._git(
            ["rev-parse", "-q", "--verify", "--end-of-options", rev + "^{commit}"],
            check=False,
        )
        if proc.returncode != 0:
            return None
        out = proc.stdout.decode().strip()
        return out if _SHA_RE.match(out) else None

    # ── read-only views ───────────────────────────────────────────────────

    def changed_files(self) -> list[tuple[str, str]]:
        """(status letter, path) for each change base→head, renames off."""
        assert self.diff_base is not None
        proc = self._git(
            [
                "diff",
                "--no-ext-diff",
                "--no-textconv",
                "--no-renames",
                "--name-status",
                "-z",
                self.diff_base,
                self.head_sha,
            ]
        )
        parts = proc.stdout.split(b"\0")
        out: list[tuple[str, str]] = []
        i = 0
        while i + 1 < len(parts):
            status = parts[i].decode(errors="replace")
            path = parts[i + 1].decode(errors="replace")
            if status:
                out.append((status[:1], path))
            i += 2
        return out

    def numstat(self) -> dict[str, tuple[int | None, int | None]]:
        """path -> (added, deleted); (None, None) marks a binary file."""
        assert self.diff_base is not None
        proc = self._git(
            [
                "diff",
                "--no-ext-diff",
                "--no-textconv",
                "--no-renames",
                "--numstat",
                "-z",
                self.diff_base,
                self.head_sha,
            ]
        )
        out: dict[str, tuple[int | None, int | None]] = {}
        for rec in proc.stdout.split(b"\0"):
            if not rec:
                continue
            fields = rec.decode(errors="replace").split("\t", 2)
            if len(fields) != 3:
                continue
            added, deleted, path = fields
            out[path] = (
                int(added) if added.isdigit() else None,
                int(deleted) if deleted.isdigit() else None,
            )
        return out

    def file_diff(self, path: str, max_bytes: int) -> tuple[str, bool]:
        """Unified diff of one path; (text, truncated)."""
        assert self.diff_base is not None
        proc = self._git(
            [
                "diff",
                "--no-ext-diff",
                "--no-textconv",
                "--no-renames",
                "--no-color",
                "-U3",
                self.diff_base,
                self.head_sha,
                "--",
                ":(literal)" + path,
            ]
        )
        data = proc.stdout
        truncated = len(data) > max_bytes
        return data[:max_bytes].decode("utf-8", errors="replace"), truncated

    def entry(self, path: str) -> TreeEntry | None:
        """The head-tree entry for ``path`` (no globbing)."""
        if not path or path.startswith("/") or "\0" in path:
            return None
        proc = self._git(
            # ls-tree paths are literal prefixes (no glob, no pathspec magic).
            ["ls-tree", "-z", "--full-tree", self.head_sha, "--", path],
            check=False,
        )
        if proc.returncode != 0:
            return None
        for rec in proc.stdout.split(b"\0"):
            if not rec:
                continue
            meta, _, name = rec.decode(errors="replace").partition("\t")
            bits = meta.split()
            if len(bits) == 3 and name == path:
                return TreeEntry(mode=bits[0], kind=bits[1], path=name)
        return None

    def list_files(self) -> list[str]:
        proc = self._git(["ls-tree", "-r", "-z", "--name-only", "--full-tree", self.head_sha])
        return [p.decode(errors="replace") for p in proc.stdout.split(b"\0") if p]

    def read_blob(self, path: str, max_bytes: int | None = None) -> bytes | None:
        """File bytes at the head sha, or None when not a regular file."""
        ent = self.entry(path)
        if ent is None or ent.kind != "blob" or ent.mode == "120000":
            return None
        proc = self._git(["cat-file", "blob", f"{self.head_sha}:{path}"], check=False)
        if proc.returncode != 0:
            return None
        data = proc.stdout
        return data if max_bytes is None else data[:max_bytes]

    def line_count(self, path: str) -> int | None:
        data = self.read_blob(path)
        if data is None:
            return None
        if not data:
            return 0
        return data.count(b"\n") + (0 if data.endswith(b"\n") else 1)
