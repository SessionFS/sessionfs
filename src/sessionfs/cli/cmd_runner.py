"""`sfs runner …` — run your personal auto-reviewer on this machine.

Commands:
- sfs runner enrol [--project P ...] [--name N]
                       — enrol this machine's runner (no review).
- sfs runner start [--project P ...] [--name N] [--interval S]
                       — enrol if needed, then review requests as they arrive.
- sfs runner once [--project P ...] [--name N]
                       — enrol if needed, review at most one waiting request,
                         then exit.
- sfs runner status    — local configuration and the runner's server status.
- sfs runner list      — your runners on the server.
- sfs runner retire [RUNNER_ID]
- sfs runner repo set PROJECT SOURCE / sfs runner repo list

The runner fetches only the requested commits into a temporary bare
repository, sends the (DLP-scanned) review prompt to your model provider and
posts back findings. Code never goes to SessionFS.
"""

from __future__ import annotations

import os
import signal
import socket
import threading

import typer
from rich.table import Table
from rich.markup import escape

from sessionfs.cli.cmd_rules import _get_api_config
from sessionfs.cli.common import console, err_console, handle_errors
from sessionfs.runner.client import RunnerAPIError, RunnerClient
from sessionfs.runner.config import (
    RunnerConfig,
    RunnerConfigError,
    clamp_interval,
    config_path,
    load_config,
    resolve_model_settings,
    save_config,
    validate_project_id,
    validate_source,
)
from sessionfs.runner.loop import ReviewRunner, RunnerRetired
from sessionfs.runner.reasons import coverage_reason_text, reason_text
from sessionfs.runner.review import ReviewSettings
from sessionfs.runner.workspace import (
    MIN_GIT_VERSION,
    WorkspaceError,
    check_git_version,
    cleanup_stale_workspaces,
)

runner_app = typer.Typer(
    name="runner",
    help="Run your personal auto-reviewer on this machine.",
    no_args_is_help=True,
)
repo_app = typer.Typer(name="repo", help="Map projects to local repositories or git URLs.", no_args_is_help=True)
runner_app.add_typer(repo_app, name="repo")


def _fail(message: str) -> None:
    err_console.print(f"[red]{message}[/red]")
    raise typer.Exit(1)


def _load() -> RunnerConfig:
    try:
        return load_config()
    except RunnerConfigError as exc:
        _fail(str(exc))
        raise  # unreachable


def _client() -> RunnerClient:
    api_url, api_key = _get_api_config()
    return RunnerClient(api_url, api_key)


def _api_fail(exc: RunnerAPIError) -> None:
    _fail(f"API error ({exc.status} {exc.code}): {exc.message}")


def _active_runner(client: RunnerClient, runner_id: str | None) -> dict | None:
    if not runner_id:
        return None
    for r in client.list_runners():
        if r.get("id") == runner_id and r.get("status") == "active":
            return r
    return None


def _ensure_enrolled(
    client: RunnerClient, cfg: RunnerConfig, projects: list[str], name: str | None
) -> str:
    existing = _active_runner(client, cfg.runner_id)
    if existing is not None:
        missing = [p for p in projects if p not in (existing.get("project_ids") or [])]
        if missing:
            console.print(
                "[yellow]This runner is enrolled for "
                f"{', '.join(existing.get('project_ids') or [])}; retire it "
                "(`sfs runner retire`) to enrol for other projects.[/yellow]"
            )
        return existing["id"]
    project_ids = projects or cfg.project_ids or sorted(cfg.repos)
    if not project_ids:
        _fail(
            "No projects to review for. Pass --project, or map one first with "
            "`sfs runner repo set PROJECT SOURCE`."
        )
    runner_name = name or cfg.name or socket.gethostname()[:100] or "local"
    try:
        enrolled = client.enrol(runner_name, project_ids)
    except RunnerAPIError as exc:
        if exc.code == "runner_limit":
            _fail(
                "This edition allows one active runner at a time. Retire the "
                "other runner first (`sfs runner list`, `sfs runner retire ID`)."
            )
        _api_fail(exc)
        raise  # unreachable
    cfg.runner_id = enrolled["id"]
    cfg.name = enrolled.get("name") or runner_name
    cfg.project_ids = list(enrolled.get("project_ids") or project_ids)
    save_config(cfg)
    console.print(f"[green]Runner enrolled:[/green] {cfg.runner_id} ({cfg.name})")
    return cfg.runner_id


def _raise_exit_on_sigterm(signum: int, _frame: object) -> None:
    # SystemExit unwinds through every ``with Workspace(...)``, so the
    # temporary repository is deleted on a plain ``kill`` too.
    raise SystemExit(128 + signum)


def _prepare_host() -> None:
    """Fail fast on an old git, clean up workspaces a killed runner left
    behind, and turn SIGTERM into a clean exit."""
    try:
        check_git_version()
    except WorkspaceError as exc:
        need = ".".join(str(n) for n in MIN_GIT_VERSION)
        if exc.code == "git_too_old":
            _fail(f"The runner needs git {need} or newer. Upgrade git and try again.")
        _fail(f"git is not installed or can't be run. The runner needs git {need} or newer.")
    removed = cleanup_stale_workspaces()
    if removed:
        console.print(f"[dim]Removed {removed} leftover runner workspace(s).[/dim]")
    if threading.current_thread() is threading.main_thread():
        signal.signal(signal.SIGTERM, _raise_exit_on_sigterm)


def _sentence(text: str) -> str:
    text = text.strip()
    if not text:
        return text
    text = text[0].upper() + text[1:]
    return text if text.endswith((".", "!", "?")) else text + "."


def describe_result(request_id: str, body: dict) -> list[str]:
    """A finished review in plain sentences: the outcome, why it stopped
    (the error code as a sentence) and what the coverage left out. Uses the
    same wording as the dashboard."""
    verdict = body.get("verdict")
    findings = body.get("findings") or []
    if verdict == "clean":
        head = "no problems found"
    elif verdict == "findings":
        head = "1 finding" if len(findings) == 1 else f"{len(findings)} findings"
    else:
        head = "review incomplete"
    lines = [f"{request_id}: {head}"]
    said: set[str] = set()
    why = reason_text(body.get("error"))
    if why and verdict == "incomplete":
        sentence = _sentence(why)
        lines.append(f"Why: {sentence}")
        said.add(sentence.rstrip("."))
    coverage = body.get("coverage") or {}
    note = coverage_reason_text(coverage.get("reason")) if coverage.get("incomplete") else None
    if note:
        parts = [p for p in note.split("; ") if _sentence(p).rstrip(".") not in said]
        if parts:
            lines.append("Not covered: " + "; ".join(_sentence(p).rstrip(".") for p in parts) + ".")
    return lines


# run_once results other than finished:<verdict> (already printed by
# _print_result), in plain words.
_RESULT_TEXT = {
    "claim_conflict": "Another runner claimed the request first.",
    "lease_lost": "This runner lost its claim on the review, so nothing was posted.",
    "finish_failed": "SessionFS didn't accept the review result.",
}


def _print_result(request_id: str, body: dict) -> None:
    lines = describe_result(request_id, body)
    style = {"clean": "green", "findings": "yellow"}.get(str(body.get("verdict")), "red")
    console.print(f"[{style}]{lines[0]}[/{style}]")
    for line in lines[1:]:
        console.print(f"  {line}")


def _build_runner(client: RunnerClient, cfg: RunnerConfig, runner_id: str) -> ReviewRunner:
    try:
        ms = resolve_model_settings(cfg)
    except RunnerConfigError as exc:
        _fail(str(exc))
        raise  # unreachable
    missing = [p for p in cfg.project_ids if p not in cfg.repos]
    if missing:
        console.print(
            f"[yellow]No repository source for {', '.join(missing)}: requests "
            "for these projects will finish as incomplete. Use `sfs runner repo "
            "set`.[/yellow]"
        )
    return ReviewRunner(
        client,
        runner_id,
        dict(cfg.repos),
        ReviewSettings(model=ms.model, provider=ms.provider, base_url=ms.base_url, api_key=ms.api_key),
        git_token=os.environ.get("SFS_RUNNER_GIT_TOKEN") or None,
        git_user=os.environ.get("SFS_RUNNER_GIT_USER") or None,
        log=lambda msg: console.print(f"[dim]{escape(msg)}[/dim]"),
        warn=lambda msg: err_console.print(f"[yellow]{escape(msg)}[/yellow]"),
        on_finished=_print_result,
    )


@runner_app.command("start")
@handle_errors
def runner_start(
    project: list[str] = typer.Option([], "--project", "-p", help="Project id to review for (repeatable)."),
    name: str | None = typer.Option(None, "--name", help="Runner name (defaults to the host name)."),
    interval: float | None = typer.Option(None, "--interval", help="Seconds between polls (2–3600)."),
) -> None:
    """Enrol (if needed) and review requests as they arrive. Ctrl-C stops."""
    cfg = _load()
    try:
        projects = [validate_project_id(p) for p in project]
    except RunnerConfigError as exc:
        _fail(str(exc))
        return
    if interval is not None:
        cfg.interval = clamp_interval(interval)
    _prepare_host()
    with _client() as client:
        runner_id = _ensure_enrolled(client, cfg, projects, name)
        save_config(cfg)
        runner = _build_runner(client, cfg, runner_id)
        stop = threading.Event()
        console.print(
            f"[green]Runner {runner_id} polling every {cfg.interval:.0f}s.[/green] Ctrl-C to stop."
        )
        try:
            runner.run_forever(cfg.interval, stop)
        except KeyboardInterrupt:
            stop.set()
            console.print("\n[dim]Runner stopped.[/dim]")
        except RunnerRetired:
            cfg.runner_id = None
            save_config(cfg)
            _fail("This runner was retired. Run `sfs runner start` to enrol again.")


@runner_app.command("enrol")
@handle_errors
def runner_enrol(
    project: list[str] = typer.Option([], "--project", "-p", help="Project id to review for (repeatable)."),
    name: str | None = typer.Option(None, "--name", help="Runner name (defaults to the host name)."),
) -> None:
    """Enrol this machine's runner without reviewing anything."""
    cfg = _load()
    try:
        projects = [validate_project_id(p) for p in project]
    except RunnerConfigError as exc:
        _fail(str(exc))
        return
    with _client() as client:
        try:
            runner_id = _ensure_enrolled(client, cfg, projects, name)
        except RunnerAPIError as exc:
            _api_fail(exc)
            return
    save_config(cfg)
    console.print(
        f"Runner {runner_id} is enrolled for {', '.join(cfg.project_ids) or 'no projects'}. "
        "Run `sfs runner start` to review requests as they arrive."
    )


@runner_app.command("once")
@handle_errors
def runner_once(
    project: list[str] = typer.Option([], "--project", "-p", help="Project id to enrol for when not enrolled yet (repeatable)."),
    name: str | None = typer.Option(None, "--name", help="Runner name when enrolling (defaults to the host name)."),
) -> None:
    """Enrol if needed, review at most one waiting request, then exit (0 also when idle)."""
    cfg = _load()
    try:
        projects = [validate_project_id(p) for p in project]
    except RunnerConfigError as exc:
        _fail(str(exc))
        return
    _prepare_host()
    with _client() as client:
        try:
            runner_id = _ensure_enrolled(client, cfg, projects, name)
        except RunnerAPIError as exc:
            _api_fail(exc)
            return
        save_config(cfg)
        runner = _build_runner(client, cfg, runner_id)
        try:
            result = runner.run_once()
        except RunnerRetired:
            cfg.runner_id = None
            save_config(cfg)
            _fail("This runner was retired. Run `sfs runner start` to enrol again.")
            return
        except RunnerAPIError as exc:
            _api_fail(exc)
            return
    if result == "idle":
        console.print("[dim]No review requests waiting.[/dim]")
        return
    message = _RESULT_TEXT.get(result)
    if message:
        console.print(message)
    if result == "finish_failed":
        raise typer.Exit(1)


@runner_app.command("status")
@handle_errors
def runner_status() -> None:
    """Show the local runner configuration and its server status."""
    cfg = _load()
    console.print(f"[dim]Config:[/dim] {config_path()}")
    console.print(f"[dim]Runner:[/dim] {cfg.runner_id or '(not enrolled)'}  {cfg.name or ''}")
    console.print(f"[dim]Projects:[/dim] {', '.join(cfg.project_ids) or '(none)'}")
    console.print(f"[dim]Poll interval:[/dim] {cfg.interval:.0f}s")
    try:
        ms = resolve_model_settings(cfg)
        console.print(
            f"[dim]Model:[/dim] {ms.model}"
            + (f" via {ms.provider}" if ms.provider else "")
            + (f" at {ms.base_url}" if ms.base_url else "")
            + f"  key: {'set' if ms.api_key else 'none'}"
        )
    except RunnerConfigError as exc:
        console.print(f"[yellow]Model: {exc}[/yellow]")
    console.print(
        f"[dim]Git token:[/dim] {'set' if os.environ.get('SFS_RUNNER_GIT_TOKEN') else 'not set'}"
    )
    console.print(f"[dim]Repositories:[/dim] {len(cfg.repos)} mapped")
    if cfg.runner_id:
        with _client() as client:
            try:
                runner = next(
                    (r for r in client.list_runners() if r.get("id") == cfg.runner_id), None
                )
            except RunnerAPIError as exc:
                _api_fail(exc)
                return
        if runner is None:
            console.print("[yellow]Server: this runner is not known to the server.[/yellow]")
        else:
            console.print(
                f"[dim]Server:[/dim] {runner.get('status')}  last seen {runner.get('last_seen_at') or 'never'}"
            )


@runner_app.command("list")
@handle_errors
def runner_list() -> None:
    """List your runners on the server."""
    with _client() as client:
        try:
            runners = client.list_runners()
        except RunnerAPIError as exc:
            _api_fail(exc)
            return
    if not runners:
        console.print("[dim]No runners yet.[/dim]")
        return
    table = Table(title="Review runners")
    for col in ("id", "name", "kind", "status", "projects", "last seen"):
        table.add_column(col)
    for r in runners:
        table.add_row(
            r.get("id", ""),
            r.get("name", ""),
            r.get("kind", ""),
            r.get("status", ""),
            ", ".join(r.get("project_ids") or []),
            r.get("last_seen_at") or "",
        )
    console.print(table)


@runner_app.command("retire")
@handle_errors
def runner_retire(
    runner_id: str | None = typer.Argument(None, help="Runner id (defaults to this machine's runner)."),
) -> None:
    """Retire a runner: it stops getting work and its claims go back to the queue."""
    cfg = _load()
    target = runner_id or cfg.runner_id
    if not target:
        _fail("No runner id given and none enrolled on this machine.")
    assert target is not None
    with _client() as client:
        try:
            client.retire(target)
        except RunnerAPIError as exc:
            _api_fail(exc)
            return
    if target == cfg.runner_id:
        cfg.runner_id = None
        save_config(cfg)
    console.print(f"[green]Runner retired:[/green] {target}")


@repo_app.command("set")
@handle_errors
def repo_set(
    project: str = typer.Argument(..., help="Project id (proj_…)."),
    source: str = typer.Argument(..., help="Local repository path or https:// git URL."),
) -> None:
    """Map a project to the repository the runner fetches commits from."""
    cfg = _load()
    try:
        pid = validate_project_id(project)
        src = validate_source(source)
    except RunnerConfigError as exc:
        _fail(str(exc))
        return
    cfg.repos[pid] = src
    path = save_config(cfg)
    console.print(f"[green]{pid}[/green] → {src}  [dim]({path})[/dim]")


@repo_app.command("list")
@handle_errors
def repo_list() -> None:
    """List the project → repository map."""
    cfg = _load()
    if not cfg.repos:
        console.print("[dim]No repositories mapped. Use `sfs runner repo set PROJECT SOURCE`.[/dim]")
        return
    table = Table(title="Runner repositories")
    table.add_column("project")
    table.add_column("source")
    for pid in sorted(cfg.repos):
        table.add_row(pid, cfg.repos[pid])
    console.print(table)
