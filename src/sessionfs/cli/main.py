"""SessionFS CLI entry point.

Usage:
    sfs init
    sfs daemon start|stop|status|logs
    sfs list [--tool] [--since] [--tag] [--sort] [--json] [--quiet]
    sfs show <session_id> [--messages] [--cost]
    sfs resume <session_id> [--project PATH]
    sfs checkpoint <session_id> --name <name>
    sfs fork <session_id> --name <name> [--from-checkpoint <name>]
    sfs import [FILE] [--from TOOL] [--format FORMAT]
    sfs export <session_id> [--format markdown|claude-code|sfs]
    sfs storage [prune [--dry-run] [--force]]
    sfs config show|set
"""

from __future__ import annotations

import typer

from sessionfs.features import register_cli

app = typer.Typer(
    name="sfs",
    help="SessionFS — Portable AI coding sessions.",
    no_args_is_help=True,
)


def _version_line() -> str:
    import platform
    import sys

    from sessionfs import __version__

    py = ".".join(str(part) for part in sys.version_info[:3])
    return f"sessionfs {__version__} (python {py}, {sys.platform} {platform.machine()})"


def _print_version(value: bool) -> None:
    if value:
        typer.echo(_version_line())
        raise typer.Exit(0)


@app.callback()
def _root(
    version: bool = typer.Option(
        False,
        "--version",
        "-V",
        callback=_print_version,
        is_eager=True,
        expose_value=False,
        help="Show the installed sessionfs version and exit.",
    ),
) -> None:
    """SessionFS — Portable AI coding sessions."""


@app.command("version")
def version_cmd() -> None:
    """Show the installed sessionfs version."""
    typer.echo(_version_line())

# Register sub-command groups
from sessionfs.cli.cmd_daemon import daemon_app
from sessionfs.cli.cmd_config import config_app
from sessionfs.cli.cmd_cloud import auth_app, handoffs_app
from sessionfs.cli.cmd_admin import admin_app
from sessionfs.cli.cmd_mcp import mcp_app
from sessionfs.cli.cmd_watcher import watcher_app
from sessionfs.cli.cmd_storage import storage_app
from sessionfs.cli.cmd_project import project_app
from sessionfs.cli.cmd_sync import sync_app
from sessionfs.cli.cmd_summary import summary_app
from sessionfs.cli.cmd_org import org_app
from sessionfs.cli.cmd_security import security_app
from sessionfs.cli.cmd_dlp import dlp_app
from sessionfs.cli.cmd_rules import rules_app
from sessionfs.cli.cmd_hooks import hooks_app
from sessionfs.cli.cmd_persona import persona_app
from sessionfs.cli.cmd_chat import chat_app
from sessionfs.cli.cmd_meeting import meeting_app
from sessionfs.cli.cmd_remind import remind_app
from sessionfs.cli.cmd_approval import approval_app
from sessionfs.cli.cmd_contact import contact_app
from sessionfs.cli.cmd_ticket import ticket_app
from sessionfs.cli.cmd_agent import agent_app
from sessionfs.cli.cmd_skill import skill_app
from sessionfs.cli.cmd_catalog import catalog_app
from sessionfs.cli.cmd_policy import policy_app
from sessionfs.cli.cmd_resident import resident_app
from sessionfs.cli.cmd_helper import helper_app
from sessionfs.cli.cmd_loop import loop_app
from sessionfs.cli.cmd_review import review_app
from sessionfs.cli.cmd_runner import runner_app
from sessionfs.cli.cmd_workflow import workflow_app
from sessionfs.cli.cmd_eval import artifact_app, eval_app
from sessionfs.cli.cmd_release import release_app
from sessionfs.cli.cmd_keys import (
    auth_keys_app,
    service_keys_app,
    trusted_reviewers_app,
)

# v0.10.11 — service-key CLI lives under existing admin / auth typers:
#   sfs admin service-keys ...   sfs auth keys ...
admin_app.add_typer(service_keys_app, name="service-keys")
auth_app.add_typer(auth_keys_app, name="keys")
# tk_f503ce5c24c54040 — trusted-reviewer admin CLI:
#   sfs admin trusted-reviewers list|add|revoke
admin_app.add_typer(trusted_reviewers_app, name="trusted-reviewers")

app.add_typer(daemon_app, name="daemon")
app.add_typer(config_app, name="config")
app.add_typer(auth_app, name="auth")
app.add_typer(admin_app, name="admin")
app.add_typer(mcp_app, name="mcp")
app.add_typer(handoffs_app, name="handoffs")
app.add_typer(watcher_app, name="watcher")
app.add_typer(storage_app, name="storage")
app.add_typer(project_app, name="project")
app.add_typer(sync_app, name="sync")
app.add_typer(summary_app, name="summary")
app.add_typer(org_app, name="org")
app.add_typer(security_app, name="security")
app.add_typer(dlp_app, name="dlp")
app.add_typer(rules_app, name="rules")
app.add_typer(hooks_app, name="hooks")
app.add_typer(persona_app, name="persona")
app.add_typer(ticket_app, name="ticket")
app.add_typer(meeting_app, name="meeting")
app.add_typer(chat_app, name="chat")
app.add_typer(remind_app, name="remind")
app.add_typer(approval_app, name="approval")
app.add_typer(contact_app, name="contact")
app.add_typer(agent_app, name="agent")
app.add_typer(skill_app, name="skill")
app.add_typer(skill_app, name="plugin")
app.add_typer(catalog_app, name="catalog")
app.add_typer(policy_app, name="policy")

# Register the resident runner (R1: reviewer-runner skeleton)
app.add_typer(resident_app, name="resident")

# Register the session helper (Enterprise, BYOK)
app.add_typer(helper_app, name="helper")

# Register the review-loop watch + merge-readiness commands (Review Loop B2)
app.add_typer(loop_app, name="loop")

# Register the personal auto-reviewer commands (Auto-reviewer P1)
app.add_typer(review_app, name="review")

# Register the personal review runner (Auto-reviewer P1b)
app.add_typer(runner_app, name="runner")

# Register the record-only workflow template commands (GitHub #120)
app.add_typer(workflow_app, name="workflow")

# Register the record-only evaluation and lineage commands (GitHub #121/#122)
app.add_typer(eval_app, name="eval")
app.add_typer(artifact_app, name="artifact")

# Register the PR / release / deploy / Ship Report commands (Review Loop F1)
app.add_typer(release_app, name="release")

# Register top-level commands (wrapped with handle_errors for resilient error reporting)
from sessionfs.cli.common import handle_errors
from sessionfs.cli.cmd_sessions import list_sessions, show_session
from sessionfs.cli.cmd_ops import resume, checkpoint, fork, alias
from sessionfs.cli.cmd_io import import_sessions, export_session
from sessionfs.cli.cmd_cloud import push, pull, pull_handoff, list_remote, handoff
from sessionfs.cli.cmd_attention import attention as attention_cmd
from sessionfs.cli.cmd_delete import delete as delete_session_cmd, trash as trash_cmd, restore as restore_cmd
from sessionfs.cli.cmd_search import search
from sessionfs.cli.cmd_audit import audit
from sessionfs.cli.cmd_init import init_cmd
from sessionfs.cli.cmd_doctor import doctor
from sessionfs.cli.cmd_recapture import recapture

app.command("list")(handle_errors(list_sessions))
app.command("show")(handle_errors(show_session))
app.command("resume")(handle_errors(resume))
app.command("checkpoint")(handle_errors(checkpoint))
app.command("fork")(handle_errors(fork))
app.command("alias")(handle_errors(alias))
app.command("import")(handle_errors(import_sessions))
app.command("export")(handle_errors(export_session))
app.command("push")(handle_errors(push))
app.command("pull")(handle_errors(pull))
app.command("list-remote")(handle_errors(list_remote))
app.command("handoff")(handle_errors(handoff))
app.command("pull-handoff")(handle_errors(pull_handoff))
app.command("search")(handle_errors(search))
app.command("audit")(handle_errors(audit))
app.command("init")(handle_errors(init_cmd))
app.command("doctor")(handle_errors(doctor))
app.command("recapture")(handle_errors(recapture))
app.command("delete")(handle_errors(delete_session_cmd))
app.command("attention")(handle_errors(attention_cmd))
app.command("trash")(handle_errors(trash_cmd))
app.command("restore")(handle_errors(restore_cmd))

# Enterprise extension seam: no-op unless sessionfs_ee is installed.
register_cli(app)


def cli_main() -> None:
    """Entry point for the sfs CLI."""
    app()


if __name__ == "__main__":
    # Lets `python -m sessionfs.cli.main` work as a fallback when the
    # installed `sfs` binary is shadowed by an older copy on PATH.
    # `sfs doctor` surfaces this advice when stale-install drift is
    # detected — keep the entry point reachable.
    cli_main()
