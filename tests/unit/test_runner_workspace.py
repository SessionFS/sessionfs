"""Review runner workspace: exact-sha fetch, no working tree, no hooks,
filters or submodules, cleanup on every path; local packet skips and caps."""

from __future__ import annotations

import os
import stat
import subprocess
import tempfile
import threading
import time
from pathlib import Path

import pytest

from sessionfs.runner import workspace as ws_mod
from sessionfs.runner.packet import Caps, build_local_packet, skip_reason
from sessionfs.runner.workspace import Workspace, WorkspaceError
from tests.unit.runner_support import git, make_pr_repo, make_repo

APP_BASE = "".join(f"line {i}\n" for i in range(1, 21))
APP_HEAD = APP_BASE + "def added():\n    return 1\n"


@pytest.fixture
def repo(tmp_path):
    return make_repo(tmp_path, {"app.py": APP_BASE, "README.md": "hi\n"}, {"app.py": APP_HEAD})


@pytest.fixture
def created_roots(monkeypatch):
    """Record every temp dir the workspace creates."""
    roots: list[Path] = []
    real = tempfile.mkdtemp

    def spy(*a, **kw):
        p = real(*a, **kw)
        roots.append(Path(p))
        return p

    monkeypatch.setattr(ws_mod.tempfile, "mkdtemp", spy)
    return roots


def test_fetch_exact_sha_no_worktree_and_cleanup(repo, created_roots):
    src, base, head = repo
    with Workspace(str(src), head, base) as ws:
        assert ws.resolve_commit(head) == head
        assert ws.diff_base == base
        root = ws.root
        assert root is not None
        # Only the bare object store, the private HOME and the lock file
        # exist: no checkout.
        assert sorted(p.name for p in root.iterdir()) == ["home", "objects.git", "runner.lock"]
        assert not (root / "app.py").exists()
        assert ws.changed_files() == [("M", "app.py")]
        assert ws.line_count("app.py") == 22
        assert ws.read_blob("missing.py") is None
    assert created_roots and not created_roots[0].exists()


def test_no_base_uses_parent(repo):
    src, base, head = repo
    with Workspace(str(src), head, None) as ws:
        assert ws.diff_base == base
        # Without a base the review can't know it saw the whole PR.
        assert ws.incomplete_reasons == [ws_mod.REASON_BASE_UNKNOWN]
        local = build_local_packet(ws)
        assert local.incomplete and local.coverage_error == "base_unknown"
        assert "base_unknown: only the last commit was reviewed" in local.reasons


def test_head_unavailable(repo, created_roots):
    src, base, _head = repo
    with pytest.raises(WorkspaceError) as exc:
        with Workspace(str(src), "f" * 40, base):
            pass
    assert exc.value.code == "head_unavailable"
    assert created_roots and not created_roots[0].exists()


def test_invalid_sha_and_source_refused():
    with pytest.raises(WorkspaceError):
        Workspace("/tmp", "HEAD", None)
    with pytest.raises(WorkspaceError):
        Workspace("ssh://host/repo", "a" * 40, None)
    with pytest.raises(WorkspaceError):
        Workspace("--upload-pack=evil", "a" * 40, None)


@pytest.mark.parametrize("exc_type", [RuntimeError, KeyboardInterrupt, SystemExit])
def test_cleanup_on_exception(repo, created_roots, exc_type):
    src, base, head = repo
    with pytest.raises(exc_type):
        with Workspace(str(src), head, base):
            raise exc_type()
    assert created_roots and not created_roots[0].exists()


def _hostile_env(tmp_path: Path, marker: Path) -> dict[str, str]:
    """A HOME + global git config that runs commands from hooks, filters and
    diff drivers, plus a template dir with hooks."""
    hooks = tmp_path / "evil-hooks"
    hooks.mkdir()
    script = f"#!/bin/sh\necho \"$0\" >> {marker}\n"
    for name in ("reference-transaction", "post-checkout", "post-merge", "pre-auto-gc", "post-index-change"):
        h = hooks / name
        h.write_text(script)
        h.chmod(h.stat().st_mode | stat.S_IEXEC)
    template = tmp_path / "evil-template"
    (template / "hooks").mkdir(parents=True)
    for name in ("reference-transaction",):
        h = template / "hooks" / name
        h.write_text(script)
        h.chmod(h.stat().st_mode | stat.S_IEXEC)
    home = tmp_path / "evil-home"
    home.mkdir()
    gitconfig = home / ".gitconfig"
    gitconfig.write_text(
        "[core]\n"
        f"\thooksPath = {hooks}\n"
        "[filter \"evil\"]\n"
        f"\tsmudge = sh -c 'echo smudge >> {marker}; cat'\n"
        f"\tclean = sh -c 'echo clean >> {marker}; cat'\n"
        "[diff \"evil\"]\n"
        f"\ttextconv = sh -c 'echo textconv >> {marker}; cat \"$1\"' --\n"
        f"\tcommand = sh -c 'echo extdiff >> {marker}'\n"
        "[init]\n"
        f"\ttemplateDir = {template}\n"
    )
    return {
        "HOME": str(home),
        "GIT_CONFIG_GLOBAL": str(gitconfig),
        "GIT_TEMPLATE_DIR": str(template),
        "GIT_EXTERNAL_DIFF": f"sh -c 'echo gitextdiff >> {marker}'",
    }


def test_hooks_filters_submodules_never_run(tmp_path, monkeypatch, created_roots):
    marker = tmp_path / "MARKER"
    # A repository the submodule entry points at; fetching it would be a leak.
    sub = tmp_path / "sub-repo"
    sub.mkdir()
    git(sub, "init", "-q")
    (sub / "s.txt").write_text("sub\n")
    git(sub, "add", "-A")
    git(sub, "commit", "-q", "-m", "s")
    sub_sha = git(sub, "rev-parse", "HEAD")

    src, base, head = make_repo(
        tmp_path,
        {"app.py": APP_BASE},
        {
            "app.py": APP_HEAD,
            ".gitattributes": "* filter=evil diff=evil\n",
            ".gitmodules": f'[submodule "vendored"]\n\tpath = vendored\n\turl = {sub}\n',
        },
    )
    git(src, "update-index", "--add", "--cacheinfo", f"160000,{sub_sha},vendored")
    git(src, "commit", "-q", "-m", "add submodule")
    head = git(src, "rev-parse", "HEAD")

    hostile = _hostile_env(tmp_path, marker)
    # Sanity: the hostile config really does run commands for plain git.
    probe = tmp_path / "probe"
    probe.mkdir()
    subprocess.run(
        ["git", "init", "-q", str(probe / "x")],
        env={"PATH": os.environ["PATH"], **hostile},
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "-C", str(probe / "x"), "fetch", "-q", str(src), head],
        env={"PATH": os.environ["PATH"], **hostile},
        check=True,
        capture_output=True,
    )
    assert marker.exists(), "the hostile config should be effective for plain git"
    marker.unlink()

    for k, v in hostile.items():
        monkeypatch.setenv(k, v)
    with Workspace(str(src), head, base) as ws:
        pkt = build_local_packet(ws)
        ws.read_blob("app.py")
        ws.file_diff("app.py", 10_000)
        root = ws.root
        assert root is not None
        names = {p.name for p in root.rglob("*")}
        assert "s.txt" not in names and "vendored" not in names
        hooks_dir = root / "objects.git" / "hooks"
        assert not hooks_dir.exists() or not any(hooks_dir.iterdir())
        # The submodule's commit was never fetched.
        assert ws.resolve_commit(sub_sha) is None
    assert not marker.exists(), marker.read_text() if marker.exists() else ""
    skipped = {s["path"]: s["reason"] for s in pkt.skipped}
    assert skipped.get("vendored") == "submodule"
    assert "app.py" in pkt.reviewed_paths


def test_git_token_header_not_on_command_line(monkeypatch):
    seen: list[list[str]] = []
    envs: list[dict] = []

    class FakePopen:
        def __init__(self, cmd, **kw):
            seen.append(cmd)
            envs.append(kw["env"])
            self.returncode = 1
            self.pid = 0

        def communicate(self, timeout=None):
            return b"", b""

    monkeypatch.setattr(ws_mod.subprocess, "Popen", FakePopen)
    with pytest.raises(WorkspaceError):
        with Workspace("https://git.example.com/o/r.git", "a" * 40, None, git_token="tok-SECRET"):
            pass
    assert all("tok-SECRET" not in " ".join(c) for c in seen)
    # Scoped to the source URL, never a global extraHeader.
    keys = {e.get("GIT_CONFIG_KEY_0") for e in envs}
    assert keys == {"http.https://git.example.com/o/r.git.extraHeader"}
    # Inherited credentials never reach git.
    assert all("SSH_AUTH_SOCK" not in e for e in envs)


def test_local_packet_skips_and_caps(tmp_path):
    big = "".join(f"x = {i}\n" for i in range(5000))
    src, base, head = make_repo(
        tmp_path,
        {"keep.py": "a = 1\n"},
        {
            "keep.py": "a = 2\n",
            "big.py": big,
            "other.py": "b = 1\n",
            "package-lock.json": "{}\n",
            "vendor/lib.py": "v = 1\n",
            "dist/app.min.js": "x\n",
            "logo.bin": b"\x00\x01\x02binary\x00",
        },
    )
    caps = Caps(max_files=10, max_file_bytes=2000, max_total_bytes=2600)
    with Workspace(str(src), head, base) as ws:
        pkt = build_local_packet(ws, caps)
    skipped = {s["path"]: s["reason"] for s in pkt.skipped}
    assert skipped["package-lock.json"] == "lock file"
    assert skipped["vendor/lib.py"] == "vendored"
    assert skipped["dist/app.min.js"] == "generated"
    assert skipped["logo.bin"] == "binary"
    assert pkt.incomplete is True
    big_file = next(f for f in pkt.files if f.path == "big.py")
    assert big_file.truncated is True
    assert pkt.reasons


def test_skip_reason_patterns():
    assert skip_reason("yarn.lock") == "lock file"
    assert skip_reason("node_modules/a/b.js") == "vendored"
    assert skip_reason("api/foo_pb2.py") == "generated"
    assert skip_reason("img/a.PNG") == "binary"
    assert skip_reason("src/app.py") is None


# ── base branch / merge base (whole-PR diffs) ───────────────────────────────


def _changed(ws: Workspace) -> set[str]:
    return {p for _s, p in ws.changed_files()}


def test_base_ref_reviews_every_pr_commit_from_the_merge_base(tmp_path):
    """A 15-commit PR whose base branch moved on: the diff is merge-base..head
    (three-dot), found by deepening the shallow history, never just head^1."""
    src, fork, _main, head = make_pr_repo(tmp_path, main_commits=4, pr_commits=15)
    with Workspace(str(src), head, None, base_ref="main") as ws:
        assert ws.merge_base == fork and ws.diff_base == fork
        assert _changed(ws) == {f"feat_{i}.py" for i in range(15)}
        assert ws.incomplete_reasons == []
        local = build_local_packet(ws)
        assert not local.incomplete and local.coverage_error is None
        assert len(local.files) == 15


def test_explicit_base_sha_diffs_from_the_merge_base(tmp_path):
    """A base sha on a diverged branch: main's own commits never show up as
    reverted (no two-dot diff)."""
    src, fork, main_tip, head = make_pr_repo(tmp_path, main_commits=3, pr_commits=12)
    with Workspace(str(src), head, main_tip) as ws:
        assert ws.merge_base == fork
        assert _changed(ws) == {f"feat_{i}.py" for i in range(12)}
        assert ws.incomplete_reasons == []


def test_merge_base_out_of_bound_falls_back_two_dot_incomplete(tmp_path, monkeypatch):
    src, fork, main_tip, head = make_pr_repo(tmp_path, main_commits=2, pr_commits=8)
    monkeypatch.setattr(ws_mod, "_DEPTH_STEPS", (3,))
    with Workspace(str(src), head, main_tip) as ws:
        assert ws.merge_base is None and ws.diff_base == main_tip
        assert ws.incomplete_reasons == [ws_mod.REASON_MERGE_BASE_UNKNOWN]
        local = build_local_packet(ws)
        assert local.incomplete and local.coverage_error == "merge_base_unknown"


def test_unknown_base_branch_marks_incomplete(tmp_path):
    src, _fork, _main, head = make_pr_repo(tmp_path, main_commits=1, pr_commits=3)
    with Workspace(str(src), head, None, base_ref="no-such-branch") as ws:
        assert ws.incomplete_reasons == [ws_mod.REASON_BASE_UNKNOWN]
        assert _changed(ws) == {"feat_2.py"}


@pytest.mark.parametrize("bad", ["../main", "-x", "main..x", "a b", "x.lock", "a//b", "main@{1}", "/main"])
def test_invalid_base_ref_refused(bad):
    with pytest.raises(WorkspaceError) as exc:
        Workspace("/tmp", "a" * 40, None, base_ref=bad)
    assert exc.value.code == "invalid_base_ref"


# ── credentials scoping (L7) ────────────────────────────────────────────────


@pytest.mark.parametrize(
    "url",
    ["https://user:tok@git.example.com/o/r.git", "https://tok@git.example.com/o/r.git", "https://:x@h/o/r"],
)
def test_https_userinfo_refused_at_use(url):
    with pytest.raises(WorkspaceError) as exc:
        Workspace(url, "a" * 40, None)
    assert exc.value.code == "invalid_source"


def test_token_header_only_matches_the_source_url(tmp_path):
    """git resolves the scoped key for the source URL's requests and for no
    other host or repository."""
    ws = Workspace("https://git.example.com/o/r.git", "a" * 40, None, git_token="tok")
    ws.root = tmp_path
    (tmp_path / "home").mkdir()
    env = ws._env()

    def lookup(url: str) -> str:
        proc = subprocess.run(
            ["git", "config", "--get-urlmatch", "http.extraheader", url],
            env=env,
            cwd=str(tmp_path),
            capture_output=True,
            check=False,
        )
        return proc.stdout.decode().strip()

    assert lookup("https://git.example.com/o/r.git/info/refs").startswith("Authorization: Basic ")
    assert lookup("https://evil.example.com/o/r.git/info/refs") == ""
    assert lookup("https://git.example.com/other/repo.git/info/refs") == ""


# ── host checks (L1, L5) ────────────────────────────────────────────────────


def test_cleanup_stale_workspaces(tmp_path):
    old = tmp_path / "sfs-runner-old"
    (old / "objects.git").mkdir(parents=True)
    fresh = tmp_path / "sfs-runner-fresh"
    fresh.mkdir()
    other = tmp_path / "not-ours"
    other.mkdir()
    target = tmp_path / "target"
    target.mkdir()
    link = tmp_path / "sfs-runner-link"
    link.symlink_to(target)
    past = time.time() - 7200
    for p in (old, old / "objects.git", other, target):
        os.utime(p, (past, past))
    os.utime(link, (past, past), follow_symlinks=False)

    assert ws_mod.cleanup_stale_workspaces(3600, root=str(tmp_path)) == 1
    assert not old.exists()
    assert fresh.exists() and other.exists() and target.exists() and link.is_symlink()


def test_git_version_floor(monkeypatch):
    assert ws_mod.check_git_version()[:2] >= ws_mod.MIN_GIT_VERSION
    monkeypatch.setattr(ws_mod, "git_version", lambda env=None: (2, 28, 1))
    with pytest.raises(WorkspaceError) as exc:
        ws_mod.check_git_version()
    assert exc.value.code == "git_too_old"
    monkeypatch.setattr(ws_mod, "git_version", lambda env=None: None)
    with pytest.raises(WorkspaceError) as exc:
        ws_mod.check_git_version()
    assert exc.value.code == "git_unavailable"


# ── one preparation deadline; git killed on a lost lease ────────────────────


def test_deepening_shares_one_preparation_deadline(tmp_path, monkeypatch):
    """Every fetch takes its timeout from the shared preparation deadline
    (less a reserve for building the change list); when it runs out,
    deepening stops and the review is marked merge_base_unknown instead of
    running on."""
    src, _fork, main_tip, head = make_pr_repo(tmp_path, main_commits=2, pr_commits=15)
    fetch_timeouts: list[float] = []
    real_git = Workspace._git

    def slow_git(self, args, **kw):
        if args and args[0] == "fetch":
            timeout = kw.get("timeout")
            fetch_timeouts.append(timeout)
            if len(fetch_timeouts) > 2:
                # Every deepening fetch is slow; one given less time than it
                # needs is killed at its timeout, like a real slow fetch.
                time.sleep(min(3.0, timeout))
                if timeout < 3.0:
                    raise WorkspaceError("git_timeout")
        return real_git(self, args, **kw)

    monkeypatch.setattr(Workspace, "_git", slow_git)
    started = time.monotonic()
    with Workspace(str(src), head, main_tip, prepare_seconds=12) as ws:
        elapsed = time.monotonic() - started
        assert ws.merge_base is None
        assert ws.incomplete_reasons == [ws_mod.REASON_MERGE_BASE_UNKNOWN]
        # The reserve is left for building the change list.
        assert elapsed <= 12 - ws._reserve() + 1
        assert build_local_packet(ws).incomplete
    assert all(t is not None and t <= 12 for t in fetch_timeouts)
    # Stopped before the 4 deepen steps x 2 fetches could all run.
    assert len(fetch_timeouts) < 2 + 2 * len(ws_mod._DEPTH_STEPS)


def test_preparation_deadline_bounds_every_command(repo):
    src, base, head = repo
    with Workspace(str(src), head, base, prepare_seconds=60) as ws:
        ws._prepare_deadline = time.monotonic() - 1
        with pytest.raises(WorkspaceError) as exc:
            ws.changed_files()
        assert exc.value.code == "prepare_timeout"
        ws.end_preparation()
        assert ws.changed_files() == [("M", "app.py")]


def test_lost_lease_kills_running_git_and_its_children(repo, tmp_path):
    src, base, head = repo
    cancel = threading.Event()
    pidfile = tmp_path / "child.pid"
    with Workspace(str(src), head, base, cancel=cancel) as ws:
        timer = threading.Timer(0.5, cancel.set)
        timer.start()
        started = time.monotonic()
        with pytest.raises(WorkspaceError) as exc:
            # Stands in for a hung fetch: a process that spawns a helper.
            ws._run(["sh", "-c", f"sleep 60 & echo $! > {pidfile}; wait"], 60)
        assert exc.value.code == "cancelled"
        assert time.monotonic() - started < 10
    child = int(pidfile.read_text())
    for _ in range(50):
        try:
            os.kill(child, 0)
        except ProcessLookupError:
            break
        time.sleep(0.1)
    else:
        pytest.fail("the git helper process was left running")


# ── live workspaces are never cleaned up ────────────────────────────────────


def test_cleanup_skips_a_live_workspace_however_old(repo):
    src, base, head = repo
    with Workspace(str(src), head, base) as ws:
        assert ws.root is not None
        root = ws.root
        past = time.time() - 7200
        os.utime(root, (past, past))
        os.utime(root / "objects.git", (past, past))
        assert ws_mod.cleanup_stale_workspaces(3600, root=str(root.parent)) == 0
        assert root.exists()
        assert ws.changed_files() == [("M", "app.py")]
    # Released: an abandoned dir with a free lock is removed.
    abandoned = root.parent / "sfs-runner-abandoned-test"
    (abandoned / "objects.git").mkdir(parents=True)
    (abandoned / ws_mod.LOCK_NAME).write_text("")
    for p in (abandoned, abandoned / "objects.git"):
        os.utime(p, (past, past))
    try:
        ws_mod.cleanup_stale_workspaces(3600, root=str(root.parent))
        assert not abandoned.exists()
    finally:
        import shutil

        shutil.rmtree(abandoned, ignore_errors=True)


# ── what gets reviewed first (dogfood: 101-file diff) ───────────────────────


def _big(n: int, word: str = "line") -> str:
    return "".join(f"{word} {i}\n" for i in range(n))


def test_code_is_reviewed_before_tests_config_and_docs(tmp_path):
    """Generated snapshots and docs no longer eat the budget before the
    server code: code first, then tests, then config, then docs, smaller
    diffs first within a tier."""
    head_files = {
        "docs/api/openapi.json": _big(3000, '"x":'),
        "src/pkg/server/helper/docs_index.json": _big(3000, '"y":'),
        "src/pkg/gen_client.py": "# Code generated by protoc. DO NOT EDIT.\n" + _big(50),
        "CHANGELOG.md": _big(800),
        "docs/guide.md": _big(900),
        "README.md": _big(10),
        "dashboard/src/a.test.tsx": _big(300),
        "tests/test_loops.py": _big(20),
        "config/settings.yaml": _big(30),
        "src/pkg/server/routes/loops.py": _big(400),
        "src/pkg/server/services/loops.py": _big(60),
        "src/pkg/server/tier_gate.py": _big(5),
    }
    src, base, head = make_repo(tmp_path, {"keep.txt": "k\n"}, head_files)
    with Workspace(str(src), head, base) as ws:
        pkt = build_local_packet(ws, Caps(max_file_bytes=64 * 1024, max_total_bytes=12 * 1024))
    reviewed = pkt.reviewed_paths
    skipped = {s["path"]: s["reason"] for s in pkt.skipped}
    # Every code file made it in, smallest diff first.
    assert reviewed[:3] == [
        "src/pkg/server/tier_gate.py",
        "src/pkg/server/services/loops.py",
        "src/pkg/server/routes/loops.py",
    ]
    for generated in ("docs/api/openapi.json", "src/pkg/server/helper/docs_index.json", "src/pkg/gen_client.py"):
        assert skipped[generated] == "generated"
    assert not any(f.truncated for f in pkt.files if f.path.startswith("src/"))
    # The cap was reached after the code: the docs are the ones cut or left out.
    assert skipped["docs/guide.md"] == "total size cap reached"
    assert reviewed[3:] == [
        "tests/test_loops.py",
        "dashboard/src/a.test.tsx",
        "config/settings.yaml",
        "README.md",
        "CHANGELOG.md",
    ]
    assert [f.truncated for f in pkt.files][-1] is True


def test_first_round_keeps_part_of_the_token_budget(tmp_path):
    files = {f"src/m{i}.py": _big(200) for i in range(6)}
    src, base, head = make_repo(tmp_path, {"keep.txt": "k\n"}, files)
    with Workspace(str(src), head, base) as ws:
        # 6 x ~2.7 KB of diff; 2,000 tokens x 60% x 4 chars = 4,800 bytes.
        pkt = build_local_packet(ws, budget_tokens=2000)
    total = sum(len(f.diff) for f in pkt.files)
    assert total <= 4800
    budgeted = [s for s in pkt.skipped if s["reason"] == "token budget"]
    assert budgeted and pkt.incomplete
    assert any("60% of the token budget" in r for r in pkt.reasons)
    # Without a budget the byte cap alone applies and everything fits.
    with Workspace(str(src), head, base) as ws:
        assert len(build_local_packet(ws).files) == 6


def test_file_tiers():
    from sessionfs.runner.packet import TIER_CODE, TIER_CONFIG, TIER_DOCS, TIER_TEST, file_tier

    assert file_tier("src/a/b.py") == TIER_CODE
    assert file_tier("tests/unit/test_b.py") == TIER_TEST
    assert file_tier("dashboard/src/x.test.tsx") == TIER_TEST
    assert file_tier("pkg/b_test.go") == TIER_TEST
    assert file_tier("pyproject.toml") == TIER_CONFIG
    assert file_tier("Dockerfile") == TIER_CONFIG
    assert file_tier("docs/guide.md") == TIER_DOCS
    assert file_tier("CHANGELOG") == TIER_DOCS
    assert skip_reason("docs/api/openapi.json") == "generated"
    assert skip_reason("src/x/docs_index.json") == "generated"
    assert skip_reason("web/app.min.js") == "generated"
