"""Review runner loop against an in-memory server: the canary never leaves
for SessionFS, lease loss stops work without a finish, failures finish as
incomplete and every workspace is deleted."""

from __future__ import annotations

import json
import os
import signal
import stat
import tempfile
import time
from pathlib import Path

import pytest

from sessionfs.runner import workspace as ws_mod
from sessionfs.runner.config import (
    RunnerConfig,
    RunnerConfigError,
    load_config,
    resolve_model_settings,
    save_config,
    validate_source,
)
from sessionfs.runner.client import RunnerAPIError
from sessionfs.runner.loop import SERVER_TOO_OLD, SERVER_TOO_OLD_PACKET, Heartbeat, ReviewRunner
from sessionfs.runner.review import ReviewSettings
from sessionfs.runner.workspace import Workspace
from tests.unit.runner_support import FakeModel, FakeServer, default_packet, make_pr_repo, make_repo

CANARY = "CANARY-7f3a9c1e-do-not-leak"
SETTINGS = ReviewSettings(model="m", provider="openai", base_url=None, api_key="k")
PROJECT = "proj_test"


@pytest.fixture
def repo(tmp_path):
    base = "".join(f"line {i}\n" for i in range(1, 11))
    head = base + f"# {CANARY}\nvalue = compute()\n"
    return make_repo(tmp_path, {"app.py": base}, {"app.py": head})


@pytest.fixture
def created_roots(monkeypatch):
    roots: list[Path] = []
    real = tempfile.mkdtemp

    def spy(*a, **kw):
        p = real(*a, **kw)
        roots.append(Path(p))
        return p

    monkeypatch.setattr(ws_mod.tempfile, "mkdtemp", spy)
    return roots


def _runner(server: FakeServer, src: Path, model: FakeModel, **kw) -> ReviewRunner:
    return ReviewRunner(server.client(), "rnr_1", {PROJECT: str(src)}, SETTINGS, llm=model, **kw)


def test_canary_only_reaches_the_model(repo, created_roots):
    src, base, head = repo
    server = FakeServer(project_id=PROJECT, head_sha=head, base_sha=base)
    model = FakeModel(
        [
            {
                "verdict": "findings",
                "findings": [
                    {"path": "app.py", "line": 12, "severity": "medium", "class": "undefined-name", "message": "compute is not defined."}
                ],
            }
        ]
    )
    result = _runner(server, src, model).run_once()
    assert result == "finished:findings"
    assert any(CANARY in c["prompt"] for c in model.calls)
    assert server.bodies, "the runner talked to the server"
    for body in server.bodies:
        assert CANARY not in body
    fin = server.finishes[0]
    assert fin["verdict"] == "findings" and fin["head_sha"] == head and fin["lease_epoch"] == 1
    assert fin["findings"][0]["line"] == 12
    assert fin["coverage"]["reviewed_files"] == ["app.py"]
    assert fin["input_tokens"] > 0 and fin["cost_basis"] == "unknown"
    # The packet was fetched with the changed paths in a POST body, never in
    # the query string (request-line limits, access logs).
    packet_reqs = [r for r in server.requests if r.url.path.endswith("/packet")]
    assert packet_reqs and packet_reqs[0].method == "POST"
    assert "paths" not in packet_reqs[0].url.params
    assert json.loads(packet_reqs[0].content) == {"runner_id": "rnr_1", "lease_epoch": 1, "paths": ["app.py"]}
    assert created_roots and all(not r.exists() for r in created_roots)


def test_idle_returns_without_claim(repo):
    src, base, head = repo
    server = FakeServer(project_id=PROJECT, head_sha=head, base_sha=base)
    server.served = True
    assert _runner(server, src, FakeModel([])).run_once() == "idle"
    assert not any(r.url.path.endswith("/claim") for r in server.requests)


def test_heartbeat_409_stops_and_never_finishes(repo, created_roots):
    src, base, head = repo
    server = FakeServer(project_id=PROJECT, head_sha=head, base_sha=base, heartbeat_status=409)
    # Two model rounds: the lease is lost during the first, so the second
    # call is never made and no finish is sent.
    model = FakeModel(
        [{"verdict": "clean", "findings": [], "need_files": ["app.py"]}, {"verdict": "clean", "findings": []}],
        delay=0.5,
    )
    result = _runner(server, src, model, heartbeat_period=0.05).run_once()
    assert result == "lease_lost"
    assert server.heartbeats >= 1
    assert server.finishes == []
    # The lease may be lost before or during the first call; never after.
    assert len(model.calls) <= 1
    assert created_roots and all(not r.exists() for r in created_roots)


def test_finish_409_is_lease_lost(repo):
    src, base, head = repo
    server = FakeServer(project_id=PROJECT, head_sha=head, base_sha=base, finish_status=409)
    result = _runner(server, src, FakeModel([{"verdict": "clean", "findings": []}])).run_once()
    assert result == "lease_lost"
    assert len(server.finishes) == 1


def test_model_error_reason_is_printed_even_when_finish_fails(repo):
    """The provider's reason reaches the console before the server is asked to
    take the findings, so a refused finish still shows it."""
    src, base, head = repo
    server = FakeServer(project_id=PROJECT, head_sha=head, base_sha=base, finish_status=409)
    lines: list[str] = []

    async def failing(*a, **kw):
        raise RuntimeError("model is overloaded")

    runner = ReviewRunner(
        server.client(), "rnr_1", {PROJECT: str(src)}, SETTINGS, llm=failing, log=lines.append
    )
    assert runner.run_once() == "lease_lost"
    assert any("model error:" in line and "overloaded" in line for line in lines)
    # Never sent to the server.
    assert all("overloaded" not in str(body) for body in server.finishes)


def test_head_mismatch_finishes_incomplete(repo, created_roots):
    src, base, _head = repo
    server = FakeServer(project_id=PROJECT, head_sha="e" * 40, base_sha=base)
    model = FakeModel([])
    result = _runner(server, src, model).run_once()
    assert result == "finished:incomplete"
    assert model.calls == []
    fin = server.finishes[0]
    assert fin["verdict"] == "incomplete" and fin["error"] == "head_unavailable"
    assert fin["coverage"]["incomplete"] is True
    assert created_roots and all(not r.exists() for r in created_roots)


def test_missing_repo_source_finishes_incomplete(repo):
    _src, base, head = repo
    server = FakeServer(project_id="proj_other", head_sha=head, base_sha=base)
    result = ReviewRunner(server.client(), "rnr_1", {}, SETTINGS, llm=FakeModel([])).run_once()
    assert result == "finished:incomplete"
    assert server.finishes[0]["error"] == "repo_source_missing"


def test_model_exception_reported_by_type_only(repo, created_roots):
    src, base, head = repo
    server = FakeServer(project_id=PROJECT, head_sha=head, base_sha=base)

    async def boom(*a, **kw):
        raise RuntimeError(f"provider echoed {CANARY}")

    runner = ReviewRunner(server.client(), "rnr_1", {PROJECT: str(src)}, SETTINGS, llm=boom)
    assert runner.run_once() == "finished:incomplete"
    fin = server.finishes[0]
    assert fin["error"] == "model_error:RuntimeError"
    for body in server.bodies:
        assert CANARY not in body
    assert created_roots and all(not r.exists() for r in created_roots)


# ── config ─────────────────────────────────────────────────────────────────


def test_config_roundtrip_is_private(tmp_path, monkeypatch):
    path = tmp_path / "cfg" / "runner.toml"
    monkeypatch.setenv("SFS_RUNNER_CONFIG", str(path))
    cfg = RunnerConfig(
        runner_id="rnr_1",
        name='my "box"',
        project_ids=["proj_a"],
        interval=30,
        repos={"proj_a": "/src/a", "proj_b": "https://git.example.com/o/b.git"},
        model="gpt-x",
    )
    save_config(cfg)
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    loaded = load_config()
    assert loaded.runner_id == "rnr_1" and loaded.name == 'my "box"'
    assert loaded.repos == cfg.repos and loaded.project_ids == ["proj_a"]
    assert loaded.interval == 30 and loaded.model == "gpt-x"


def test_validate_source(tmp_path):
    assert validate_source("https://github.com/o/r.git").startswith("https://")
    for userinfo in ("https://user:tok@github.com/o/r.git", "https://tok@github.com/o/r.git"):
        with pytest.raises(RunnerConfigError, match="SFS_RUNNER_GIT_TOKEN"):
            validate_source(userinfo)
    assert validate_source(str(tmp_path)) == str(tmp_path.resolve())
    for bad in ("ssh://git@github.com/o/r", "git@github.com:o/r.git", "ext::sh -c x", "-oops", "/no/such/dir"):
        with pytest.raises(RunnerConfigError):
            validate_source(bad)


def test_model_settings_from_env(monkeypatch):
    for var in ("SFS_RUNNER_API_KEY", "SFS_RUNNER_BASE_URL", "SFS_RUNNER_PROVIDER", "SFS_RUNNER_MODEL"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("SFS_RUNNER_MODEL", "claude-sonnet-5-5")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "anthropic-key")
    ms = resolve_model_settings(RunnerConfig())
    assert ms.api_key == "anthropic-key" and ms.model == "claude-sonnet-5-5"
    monkeypatch.setenv("SFS_RUNNER_API_KEY", "runner-key")
    assert resolve_model_settings(RunnerConfig()).api_key == "runner-key"



# ── whole-PR reviews through the loop (H1) ──────────────────────────────────


def test_base_ref_reviews_the_whole_pr(tmp_path, created_roots):
    src, _fork, _main, head = make_pr_repo(tmp_path, main_commits=2, pr_commits=12)
    server = FakeServer(project_id=PROJECT, head_sha=head, base_sha=None, base_ref="main")
    result = _runner(server, src, FakeModel([{"verdict": "clean", "findings": []}])).run_once()
    assert result == "finished:clean"
    fin = server.finishes[0]
    assert sorted(fin["coverage"]["reviewed_files"]) == sorted(f"feat_{i}.py" for i in range(12))
    assert fin["coverage"]["incomplete"] is False and "error" not in fin


def test_unknown_base_finishes_incomplete_not_clean(tmp_path):
    src, _fork, _main, head = make_pr_repo(tmp_path, main_commits=1, pr_commits=5)
    server = FakeServer(project_id=PROJECT, head_sha=head, base_sha=None)
    result = _runner(server, src, FakeModel([{"verdict": "clean", "findings": []}])).run_once()
    assert result == "finished:incomplete"
    fin = server.finishes[0]
    assert fin["verdict"] == "incomplete" and fin["error"] == "base_unknown"
    assert fin["coverage"]["incomplete"] is True
    assert "base_unknown: only the last commit was reviewed" in fin["coverage"]["reason"]
    assert fin["coverage"]["reviewed_files"] == ["feat_4.py"]


# ── paths: POST body, DLP-scanned before sending (M2) ──────────────────────

GH_SECRET = "ghp_" + "Zz9Yy8Xx7Ww6Vv5Uu4Tt3Ss2Rr1Qq0Pp9Oo8"


def test_secret_in_a_changed_path_never_reaches_the_server(tmp_path):
    src, base, head = make_repo(tmp_path, {"a.py": "x = 1\n"}, {"a.py": "x = 2\n", f"keys/{GH_SECRET}.txt": "k\n"})
    server = FakeServer(project_id=PROJECT, head_sha=head, base_sha=base)
    _runner(server, src, FakeModel([{"verdict": "clean", "findings": []}])).run_once()
    packet_req = next(r for r in server.requests if r.url.path.endswith("/packet"))
    sent = json.loads(packet_req.content)["paths"]
    assert "a.py" in sent and any(p.startswith("keys/[REDACTED:") for p in sent)
    for body in server.bodies:
        assert GH_SECRET not in body


# ── a server without a DLP block (M3) ───────────────────────────────────────


def test_missing_dlp_block_refuses_and_says_server_too_old(repo):
    src, base, head = repo
    packet = default_packet()
    del packet["dlp"]
    server = FakeServer(project_id=PROJECT, head_sha=head, base_sha=base, packet=packet)
    warnings: list[str] = []
    model = FakeModel([])
    runner = _runner(server, src, model, warn=warnings.append)
    assert runner.run_once() == "finished:incomplete"
    assert model.calls == []
    assert server.finishes[0]["error"] == "dlp_policy_incomplete"
    assert warnings == [SERVER_TOO_OLD] and "0.34.0" in SERVER_TOO_OLD


# ── heartbeat (M4, L3) ──────────────────────────────────────────────────────


class _HBClient:
    def __init__(self, exc: Exception | None = None, delay: float = 0.0, timeout: float = 30.0):
        self.exc = exc
        self.delay = delay
        self.timeout = timeout
        self.calls = 0

    def heartbeat(self, *a):
        self.calls += 1
        if self.delay:
            time.sleep(self.delay)
        if self.exc:
            raise self.exc
        return {}


def test_heartbeat_stops_extending_past_its_deadline():
    client = _HBClient()
    hb = Heartbeat(client, "rvq_1", "rnr_1", 1, 60, max_seconds=0)
    hb.beat()
    assert client.calls == 0
    assert hb.lost.is_set() and hb.expired.is_set()
    hb2 = Heartbeat(client, "rvq_1", "rnr_1", 1, 60, max_seconds=60)
    hb2.beat()
    assert client.calls == 1 and not hb2.lost.is_set()


def test_wedged_run_loses_its_lease(repo, created_roots, monkeypatch):
    """A review stuck past budget + grace: the heartbeat stops extending, the
    run stops at the next check and nothing is finished."""
    from sessionfs.runner import loop as loop_mod

    monkeypatch.setattr(loop_mod, "_HEARTBEAT_GRACE_SECONDS", 0)
    src, base, head = repo
    server = FakeServer(project_id=PROJECT, head_sha=head, base_sha=base, budget_seconds=1)
    calls: list[int] = []

    async def wedged(*a, **kw):
        # Blocks the event loop, so no asyncio timeout can interrupt it.
        calls.append(1)
        time.sleep(2.0)
        return json.dumps({"verdict": "clean", "findings": [], "need_files": ["app.py"]})

    runner = ReviewRunner(
        server.client(), "rnr_1", {PROJECT: str(src)}, SETTINGS, llm=wedged, heartbeat_period=0.2
    )
    result = runner.run_once()
    assert result == "lease_lost"
    assert calls == [1]
    assert server.finishes == []
    assert created_roots and all(not r.exists() for r in created_roots)


def test_heartbeat_survives_unexpected_errors():
    logs: list[str] = []
    client = _HBClient(exc=ValueError(f"leaky {CANARY}"))
    hb = Heartbeat(client, "rvq_1", "rnr_1", 1, 60, log=logs.append)
    hb.beat()
    assert not hb.lost.is_set()
    assert logs == ["heartbeat failed (ValueError)"]
    hb_409 = Heartbeat(_HBClient(exc=RunnerAPIError(409, "lease_superseded", "x")), "r", "n", 1, 60)
    hb_409.beat()
    assert hb_409.lost.is_set()


def test_heartbeat_stop_outwaits_an_in_flight_call():
    client = _HBClient(delay=0.5, timeout=0.2)
    hb = Heartbeat(client, "rvq_1", "rnr_1", 1, 0.01).start()
    while client.calls == 0:
        time.sleep(0.005)
    seen: list[float] = []
    real_join = hb._thread.join

    def join(timeout=None):
        seen.append(timeout)
        real_join(timeout)

    hb._thread.join = join  # type: ignore[method-assign]
    hb.stop()
    assert seen and seen[0] > client.timeout
    assert not hb._thread.is_alive()


# ── SIGTERM cleans up (L1) ──────────────────────────────────────────────────


def test_sigterm_unwinds_and_deletes_the_workspace(repo, created_roots, monkeypatch):
    from sessionfs.cli import cmd_runner

    monkeypatch.setattr(cmd_runner, "check_git_version", lambda: (2, 40, 0))
    cleaned: list[bool] = []
    monkeypatch.setattr(cmd_runner, "cleanup_stale_workspaces", lambda: cleaned.append(True) or 0)
    previous = signal.getsignal(signal.SIGTERM)
    try:
        cmd_runner._prepare_host()
        assert cleaned == [True]
        assert signal.getsignal(signal.SIGTERM) is cmd_runner._raise_exit_on_sigterm
        src, base, head = repo
        with pytest.raises(SystemExit) as exc:
            with Workspace(str(src), head, base):
                os.kill(os.getpid(), signal.SIGTERM)
                time.sleep(5)
        assert exc.value.code == 128 + signal.SIGTERM
    finally:
        signal.signal(signal.SIGTERM, previous)
    assert created_roots and all(not r.exists() for r in created_roots)


def test_old_git_fails_fast(monkeypatch):
    import typer

    from sessionfs.cli import cmd_runner
    from sessionfs.runner.workspace import WorkspaceError

    def too_old():
        raise WorkspaceError("git_too_old")

    monkeypatch.setattr(cmd_runner, "check_git_version", too_old)
    with pytest.raises(typer.Exit):
        cmd_runner._prepare_host()


def test_review_request_sends_base_ref(monkeypatch):
    from typer.testing import CliRunner

    from sessionfs.cli import cmd_review

    sent: list[dict] = []

    async def fake_api(method, path, api_url, api_key, json_data=None, **kw):
        sent.append(json_data)
        return 201, {"id": "rvq_1", "status": "queued"}, {}

    monkeypatch.setattr(cmd_review, "_resolve_project", lambda p: ("https://api.test", "k", "proj_1"))
    monkeypatch.setattr(cmd_review, "_api_request", fake_api)
    monkeypatch.setattr(cmd_review, "_print_request", lambda req: None)
    result = CliRunner().invoke(cmd_review.review_app, ["request", "--ticket", "tk_1", "--base-ref", "main"])
    assert result.exit_code == 0, result.output
    assert len(sent) == 1
    assert sent[0]["ticket_id"] == "tk_1" and sent[0]["base_ref"] == "main"



# ── preparation allowance = the workspace's deadline (MEDIUM) ──────────────


def test_heartbeat_preparation_allowance_matches_the_workspace_deadline(repo, monkeypatch):
    from sessionfs.runner import loop as loop_mod

    src, base, head = repo
    server = FakeServer(project_id=PROJECT, head_sha=head, base_sha=base)
    hb_max: list[float] = []
    ws_kw: list[dict] = []
    real_hb_init = loop_mod.Heartbeat.__init__
    real_ws_init = loop_mod.Workspace.__init__

    def hb_init(self, *a, **kw):
        hb_max.append(kw.get("max_seconds"))
        real_hb_init(self, *a, **kw)

    def ws_init(self, *a, **kw):
        ws_kw.append(kw)
        real_ws_init(self, *a, **kw)

    monkeypatch.setattr(loop_mod.Heartbeat, "__init__", hb_init)
    monkeypatch.setattr(loop_mod.Workspace, "__init__", ws_init)
    assert _runner(server, src, FakeModel([{"verdict": "clean", "findings": []}])).run_once() == "finished:clean"
    prep = ws_kw[0]["prepare_seconds"]
    assert hb_max == [prep + loop_mod._HEARTBEAT_GRACE_SECONDS]
    # A lost lease is wired to kill git.
    assert ws_kw[0]["cancel"] is not None


# ── a server without the POST packet route (LOW 2) ─────────────────────────


class _OldServer(FakeServer):
    def __init__(self, *a, packet_status: int, packet_message: str, **kw):
        super().__init__(*a, **kw)
        self.packet_status = packet_status
        self.packet_message = packet_message
        self.packet_calls = 0

    def handler(self, request):
        import httpx

        if request.url.path.endswith("/packet"):
            self.requests.append(request)
            self.packet_calls += 1
            return httpx.Response(
                self.packet_status,
                json={"error": {"code": str(self.packet_status), "message": self.packet_message}},
            )
        return super().handler(request)


@pytest.mark.parametrize("status,message", [(405, "Method Not Allowed"), (404, "Not Found")])
def test_server_without_post_packet_route_finishes_incomplete(repo, status, message):
    src, base, head = repo
    server = _OldServer(
        project_id=PROJECT, head_sha=head, base_sha=base, packet_status=status, packet_message=message
    )
    warnings: list[str] = []
    model = FakeModel([])
    result = _runner(server, src, model, warn=warnings.append).run_once()
    assert result == "finished:incomplete"
    assert server.packet_calls == 1 and model.calls == []
    assert server.finishes[0]["error"] == "server_too_old"
    assert warnings == [SERVER_TOO_OLD_PACKET] and "0.34.0" in SERVER_TOO_OLD_PACKET


def test_request_gone_404_is_still_a_lost_lease(repo):
    src, base, head = repo
    server = _OldServer(
        project_id=PROJECT, head_sha=head, base_sha=base, packet_status=404, packet_message="Review request not found"
    )
    assert _runner(server, src, FakeModel([])).run_once() == "lease_lost"
    assert server.finishes == []


# ── CLI: enrol, once enrols, plain-sentence results (dogfood) ──────────────


class _EnrolClient:
    def __init__(self):
        self.enrolled: list[tuple[str, list[str]]] = []
        self.runners: list[dict] = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return None

    def list_runners(self):
        return self.runners

    def enrol(self, name, project_ids, kind="local"):
        self.enrolled.append((name, project_ids))
        runner = {"id": "rnr_new", "name": name, "project_ids": project_ids, "status": "active"}
        self.runners.append(runner)
        return runner


def test_runner_enrol_enrols_without_reviewing(tmp_path, monkeypatch):
    from typer.testing import CliRunner

    from sessionfs.cli import cmd_runner

    monkeypatch.setenv("SFS_RUNNER_CONFIG", str(tmp_path / "runner.toml"))
    client = _EnrolClient()
    monkeypatch.setattr(cmd_runner, "_client", lambda: client)
    monkeypatch.setattr(cmd_runner, "_build_runner", lambda *a: pytest.fail("enrol must not review"))
    result = CliRunner().invoke(cmd_runner.runner_app, ["enrol", "--project", "proj_a", "--name", "box"])
    assert result.exit_code == 0, result.output
    assert client.enrolled == [("box", ["proj_a"])]
    assert load_config().runner_id == "rnr_new"
    assert "rnr_new" in result.output and "proj_a" in result.output


def test_runner_once_enrols_when_not_enrolled(tmp_path, monkeypatch):
    from typer.testing import CliRunner

    from sessionfs.cli import cmd_runner

    monkeypatch.setenv("SFS_RUNNER_CONFIG", str(tmp_path / "runner.toml"))
    client = _EnrolClient()
    monkeypatch.setattr(cmd_runner, "_client", lambda: client)
    monkeypatch.setattr(cmd_runner, "_prepare_host", lambda: None)
    built: list[str] = []

    class _Idle:
        def run_once(self):
            return "idle"

    def build(_client, _cfg, runner_id):
        built.append(runner_id)
        return _Idle()

    monkeypatch.setattr(cmd_runner, "_build_runner", build)
    result = CliRunner().invoke(cmd_runner.runner_app, ["once", "--project", "proj_a"])
    assert result.exit_code == 0, result.output
    assert client.enrolled and built == ["rnr_new"]
    assert "No review requests waiting" in result.output
    # Enrolled already: no second enrolment.
    result = CliRunner().invoke(cmd_runner.runner_app, ["once"])
    assert result.exit_code == 0 and len(client.enrolled) == 1


def test_describe_result_speaks_plain_sentences():
    from sessionfs.cli.cmd_runner import describe_result

    lines = describe_result(
        "rvq_1",
        {
            "verdict": "incomplete",
            "error": "model_error:ConnectError",
            "coverage": {
                "incomplete": True,
                "reason": "base_unknown: only the last commit was reviewed; the model call failed",
            },
        },
    )
    assert lines[0] == "rvq_1: review incomplete"
    assert lines[1] == "Why: The model call failed."
    assert lines[2] == (
        "Not covered: The pull request's base branch isn't known, so only the last commit was reviewed."
    )
    assert not any("model_error" in line or "base_unknown:" in line for line in lines)
    assert describe_result("rvq_2", {"verdict": "findings", "findings": [{}, {}]}) == ["rvq_2: 2 findings"]
    assert describe_result("rvq_3", {"verdict": "clean", "error": None}) == ["rvq_3: no problems found"]


def test_runner_prints_each_finished_review(repo):
    src, base, head = repo
    server = FakeServer(project_id=PROJECT, head_sha=head, base_sha=None)
    seen: list[tuple[str, dict]] = []
    runner = _runner(
        server, src, FakeModel([{"verdict": "clean", "findings": []}]), on_finished=lambda r, b: seen.append((r, b))
    )
    assert runner.run_once() == "finished:incomplete"
    assert seen and seen[0][0] == "rvq_1" and seen[0][1]["error"] == "base_unknown"


def test_reason_sentences_match_the_dashboard():
    """The terminal and the dashboard use the same wording for every code."""
    import re
    from pathlib import Path

    from sessionfs.runner.reasons import REASON_TEXT, reason_text

    ts = (Path(__file__).resolve().parents[2] / "dashboard/src/reviews/reviewModel.ts").read_text()
    block = ts[ts.index("const REASON_TEXT") : ts.index("};", ts.index("const REASON_TEXT"))]
    entry = re.compile(r"^\s+(\w+): (?:'([^']*)'|\"([^\"]*)\"),?$", re.M)
    pairs = {key: single or double for key, single, double in entry.findall(block)}
    assert pairs == REASON_TEXT
    assert reason_text("constructor") == "something went wrong on your runner"
    assert "something went wrong on your runner" in ts


def test_review_show_summarises_the_manifest(monkeypatch):
    from typer.testing import CliRunner

    from sessionfs.cli import cmd_review

    req = {
        "id": "rvq_1",
        "status": "done",
        "verdict": "clean",
        "repo": "o/r",
        "pr_number": 1,
        "head_sha": "a" * 40,
        "findings": [],
        "packet_manifest": {
            "persona": "atlas",
            "persona_version": 3,
            "ticket": "tk_1",
            "open_findings": True,
            "static_rules": True,
            "checklist": ["no-secrets", "tests"],
            "context_sections": ["overview", "architecture"],
            "context_chars_used": 1200,
            "context_budget_chars": 24000,
            "knowledge_claims": ["a", "b", "c"],
            "changed_paths": ["x.py", "y.py"],
        },
    }

    async def fake_api(*a, **kw):
        return 200, req, {}

    monkeypatch.setattr(cmd_review, "_get_api_config", lambda: ("https://api.test", "k"))
    monkeypatch.setattr(cmd_review, "_api_request", fake_api)
    result = CliRunner().invoke(cmd_review.review_app, ["show", "rvq_1"])
    assert result.exit_code == 0, result.output
    out = result.output
    assert "Reviewer: atlas (version 3)" in out
    assert "Ticket: tk_1, with its open review findings" in out
    assert "Checklist: 2 items (no-secrets, tests)" in out
    assert "Project context: 2 sections (overview, architecture), 1,200 of 24,000 characters" in out
    assert "Knowledge base: 3 claims" in out and "Changed files listed: 2" in out
    assert '"context_budget_chars"' not in out
    raw = CliRunner().invoke(cmd_review.review_app, ["show", "rvq_1", "--json"])
    assert raw.exit_code == 0 and json.loads(raw.output)["packet_manifest"]["persona"] == "atlas"
