"""Review Loop R3 — loop status rollup (Brief D1).

A loop is a parent issue ticket carrying a ``loop_config`` JSON column
(docs/design/review-loop-r3.md §4). Its children are the child tasks filed
under it; each child's live status is derived from three record kinds:

  - agent runs (``ticket_id``): latest branch/head, token and dollar totals;
  - trusted verdict comments (``ticket_comments``): review rounds, findings
    by harm, open-harmful count;
  - work-queue items: the implementer identity, so readiness can enforce the
    self-review prohibition.

Every kind is loaded with ONE query across all children (never a per-child
N+1), then reduced in Python. Dollar figures are serialized only when
``show_dollars`` is true (org owner/admin or personal-project owner; service
keys never see dollars — same rule as the spend rollups).
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Optional

from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from sessionfs.server.db.models import (
    AgentRun,
    MergeCheckPost,
    Project,
    PullRequest,
    Ticket,
    TicketComment,
    TicketPrLink,
    WorkQueueItem,
)
from sessionfs.server.services.loop_budget import (
    implementer_progress,
    no_progress_acknowledged,
    no_progress_threshold,
    usage_for_runs,
)
from sessionfs.server.services.review_loop import (
    build_budget_projection,
    build_trail,
)
from sessionfs.server.services.review_state import (
    ReviewFinding,
    compute_merge_readiness,
    load_implementer_identities,
    load_key_minters,
    load_same_owner_contexts,
    compute_review_state,
    finding_is_harmful,
)

# Loop config keys, kept private so the JSON stays shape-stable.
_QUEUE_ID = "queue_id"
_REVIEWER_PERSONA = "reviewer_persona"
_TOKEN_BUDGET = "token_budget"
_COST_BUDGET_USD = "cost_budget_usd"
_MAX_REVIEW_ROUNDS = "max_review_rounds"
_CHECKLIST_VERSION = "checklist_version"

# Explicit harm buckets (findings tagged ``harm: <bucket>`` with bucket != none).
_HARM_BUCKETS: tuple[str, ...] = (
    "data-exposed",
    "money-spent",
    "wrong-actor",
    "crash",
    "other",
)


def _loads_config(raw: str | None) -> dict:
    if not raw:
        return {}
    try:
        import json

        loaded = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    return loaded if isinstance(loaded, dict) else {}


def _rounds_by_harm(findings: list[ReviewFinding]) -> list[dict[str, int]]:
    """Per review round, the count of harmful findings raised in that round.

    Oldest first; drives the round rings. Counts ALL findings (open and
    closed) so a past round's ring reflects what that round actually caught.
    """
    by_round: dict[int, int] = {}
    for f in findings:
        if finding_is_harmful(f):
            by_round[f.round] = by_round.get(f.round, 0) + 1
    return [
        {"round": rnd, "harmful": count}
        for rnd, count in sorted(by_round.items())
    ]


def _open_harm_by_bucket(findings: list[ReviewFinding]) -> dict[str, int]:
    """Count OPEN harmful findings per explicit harm bucket (tag != none)."""
    counts: dict[str, int] = {}
    for f in findings:
        if f.closed_round is not None:
            continue
        if f.harm is None or f.harm == "none":
            continue
        counts[f.harm] = counts.get(f.harm, 0) + 1
    return counts


def _child_round(state: Any) -> int:
    return len(state.rounds) if state is not None else 0


def _pr_shape(pr: PullRequest) -> dict:
    """The ``pull_request`` field for one linked PR (Review Loop C2)."""
    url = pr.external_url
    if not (url and (url.startswith("https://") or url.startswith("http://"))):
        url = None
    return {
        "provider": pr.provider,
        "number": pr.number,
        "url": url,
        "state": "merged" if pr.merged_at is not None else pr.state,
    }


def _merge_check_shape(row: MergeCheckPost) -> dict | None:
    """The ``merge_check`` field, or None when no state has been posted yet."""
    if row.posted_state is None:
        return None
    return {"state": row.posted_state}


def _build_child(
    *,
    child: Ticket,
    runs: list[AgentRun],
    comments: list[dict],
    implementer_identities: list[tuple[str | None, str | None]],
    key_minters: dict[str, frozenset[str] | None],
    budget: dict,
    show_dollars: bool,
    same_owner: Any = None,
    item_status: str | None = None,
    stopped_at: datetime | None = None,
    reviewer_persona: str | None = None,
    pull_request: dict | None = None,
    merge_check: dict | None = None,
    stopped_by_you: bool = False,
    progress_ack_tokens: int | None = None,
    progress_ack_head_sha: str | None = None,
) -> dict:
    """Reduce one child's pre-fetched records into the LoopChild shape."""
    usage = usage_for_runs(runs)
    tokens = usage.tokens
    cost_usd = float(usage.cost_usd) if show_dollars else None

    # The head under review is the newest commit a WORKER recorded (as in
    # approvals._current_head_sha and the workflow plan): a reviewer run's
    # head_sha is the commit it read, which may be older than the branch.
    latest = runs[-1] if runs else None
    worker = next(
        (
            r for r in reversed(runs)
            if r.role in ("implementer", "ui-implementer") and r.head_sha
        ),
        None,
    )
    if worker is not None:
        latest = worker
    branch = latest.branch if latest is not None else None
    head_sha = latest.head_sha if latest is not None else None

    state = compute_review_state(comments)
    all_findings = (state.open_findings + state.closed_findings) if state else []
    open_findings = state.open_findings if state else []
    harmful_open = sum(1 for f in open_findings if finding_is_harmful(f))

    readiness = compute_merge_readiness(
        comments=comments,
        sha=head_sha or "",
        implementer_identities=implementer_identities,
        key_minters=key_minters,
        same_owner=same_owner,
    )

    # needs_human — budget/round caps (design §4). Cost cap is only evaluated
    # for dollar-visible callers so a non-admin never learns a dollar budget
    # exists; token and round caps are visible to everyone.
    needs_human: list[str] = []
    token_budget = budget.get("tokens")
    max_rounds = budget.get("max_rounds")
    if token_budget is not None and tokens >= int(token_budget):
        needs_human.append(f"token budget hit ({tokens:,} tokens spent)")
    if show_dollars and budget.get("cost_usd") is not None and cost_usd is not None:
        if cost_usd >= float(budget["cost_usd"]):
            needs_human.append("cost budget hit")
    if max_rounds is not None and _child_round(state) >= int(max_rounds):
        needs_human.append("round cap hit")

    out: dict[str, Any] = {
        "ticket_id": child.id,
        "title": child.title,
        "status": child.status,
        "item_status": item_status,
        "reviewer_persona": reviewer_persona,
        "pull_request": pull_request,
        "merge_check": merge_check,
        "stopped_by_you": stopped_by_you,
        "branch": branch,
        "head_sha": head_sha,
        "round": _child_round(state),
        "harmful_open": harmful_open,
        "findings_by_harm": _open_harm_by_bucket(open_findings),
        "rounds": _rounds_by_harm(all_findings),
        "tokens": tokens,
        "budget": budget,
        "needs_human": "; ".join(needs_human) if needs_human else None,
        "ready": readiness["ready"],
        "verdict": readiness["verdict"],
        "not_ready_reasons": readiness["reasons"],
    }
    if show_dollars and cost_usd is not None:
        out["cost_usd"] = round(cost_usd, 6)

    # No-progress warning (redesign item 8): a writer that keeps spending
    # without pushing a new commit. Only for children still being worked —
    # a stopped, done or failed item is parked/settled, not spinning.
    if item_status not in ("stopped", "done", "failed"):
        progress = implementer_progress(runs)
        threshold = no_progress_threshold(token_budget)
        acknowledged = no_progress_acknowledged(
            progress,
            progress_ack_tokens=progress_ack_tokens,
            progress_ack_head_sha=progress_ack_head_sha,
            threshold=threshold,
        )
        if progress.tokens_since_change >= threshold and not acknowledged:
            out["no_progress"] = {
                "tokens_since_change": progress.tokens_since_change,
                "threshold_tokens": threshold,
                "writer": progress.writer or "The agent",
            }
            if show_dollars and progress.cost_usd_since_change:
                out["no_progress"]["cost_usd_since_change"] = round(
                    float(progress.cost_usd_since_change), 6
                )

    trail = build_trail(
        runs=runs,
        state=state,
        comments=comments,
        item_status=item_status,
        stopped_at=stopped_at,
        show_dollars=show_dollars,
    )
    out["trail"] = trail["trail"]
    out["trail_truncated"] = trail["trail_truncated"]
    out["budget_projection"] = build_budget_projection(
        runs=runs, state=state, show_dollars=show_dollars
    )
    return out


async def _fold_approvals(
    db: AsyncSession,
    child: Ticket,
    out: dict,
    comments: list[dict],
    *,
    project: Optional[Project],
    policies: list,
    show_names: bool,
) -> None:
    """Approval policies (GitHub #123) on top of the pure readiness: a child is
    ready only when every matching blocking request for its head is approved.
    A pure read: requests are raised on write/trigger paths
    (``approvals.raise_ticket_approvals``), never here. Adds ``warnings`` and ``approvals``. ``project`` and
    ``policies`` (the org's active merge policies) are loaded once per call
    of ``load_loops``, so a policy-free org costs no query per child."""
    from sessionfs.server.services.approvals import evaluate_approvals

    head = out.get("head_sha")
    if not head or project is None or not policies:
        out["warnings"] = []
        out["approvals"] = []
        return
    approvals = await evaluate_approvals(
        db, child, head, create=False, comments=comments,
        show_names=show_names, project=project, policies=policies,
    )
    if approvals["blocking_pending"]:
        out["ready"] = False
        out["not_ready_reasons"] = list(out["not_ready_reasons"]) + approvals["blocking_pending"]
    out["warnings"] = approvals["warnings"]
    out["approvals"] = approvals["approvals"]


async def _approval_context(
    db: AsyncSession, children: list[Ticket]
) -> tuple[dict[str, Project], dict[str, list]]:
    """The children's projects (from the session's identity map, then at
    most one query for the rest) and each org's active merge policies (one
    query for the whole call)."""
    from sqlalchemy.orm.util import identity_key

    from sessionfs.server.db.models import ApprovalPolicy

    projects: dict[str, Project] = {}
    missing: list[str] = []
    for pid in sorted({c.project_id for c in children}):
        cached = db.sync_session.identity_map.get(identity_key(Project, pid))
        if cached is not None:
            projects[pid] = cached
        else:
            missing.append(pid)
    if missing:
        for p in (
            await db.execute(select(Project).where(Project.id.in_(missing)))
        ).scalars().all():
            projects[p.id] = p
    org_ids = {p.org_id for p in projects.values() if p.org_id}
    policies: dict[str, list] = {o: [] for o in org_ids}
    if org_ids:
        for pol in (
            await db.execute(
                select(ApprovalPolicy)
                .where(
                    ApprovalPolicy.org_id.in_(org_ids),
                    ApprovalPolicy.active.is_(True),
                    ApprovalPolicy.target_kind == "merge",
                )
                .order_by(ApprovalPolicy.created_at, ApprovalPolicy.id)
            )
        ).scalars().all():
            policies[pol.org_id].append(pol)
    return projects, policies


async def load_loops(
    db: AsyncSession,
    *,
    loop_tickets: list[Ticket],
    show_dollars: bool,
    show_policy_names: bool = False,
    viewer_user_id: str | None = None,
) -> list[dict]:
    """Return Loop dicts for the given parent issue tickets (no per-child N+1).

    ``loop_tickets`` are the loop parent issues (``loop_config`` set). Each
    returned dict is ``{"id", "title", "workflow", "children": [LoopChild, ...]}`` matching
    ``dashboard/src/api/reviewLoop.ts``.
    """
    loop_ids = [t.id for t in loop_tickets]
    if not loop_ids:
        return []

    children = (
        await db.execute(
            select(Ticket)
            .where(Ticket.parent_ticket_id.in_(loop_ids))
            .order_by(Ticket.created_at, Ticket.id)
        )
    ).scalars().all()
    child_ids = [c.id for c in children]

    children_by_parent: dict[str, list[Ticket]] = {}
    for c in children:
        children_by_parent.setdefault(c.parent_ticket_id, []).append(c)

    runs_by_ticket: dict[str, list[AgentRun]] = {}
    comments_by_ticket: dict[str, list[dict]] = {}
    implementers_by_ticket: dict[str, list[tuple[str | None, str | None]]] = {}
    key_minters: dict[str, frozenset[str] | None] = {}
    same_owner_by_ticket: dict[str, Any] = {}
    # The live work-queue cursor per child, keyed by (queue id, ticket id) so
    # a child adopted by another queue never leaks its item_status into the
    # wrong loop. Drives the ``stopped`` flag in the child shape (A1).
    queue_ids: set[str] = set()
    for t in loop_tickets:
        qid = _loads_config(t.loop_config).get(_QUEUE_ID)
        if qid:
            queue_ids.add(qid)
    items_by_ticket: dict[tuple[str, str], WorkQueueItem] = {}

    if child_ids:
        runs = (
            await db.execute(
                select(AgentRun)
                .where(AgentRun.ticket_id.in_(child_ids))
                .order_by(
                    func.coalesce(AgentRun.occurred_at, AgentRun.created_at),
                    AgentRun.id,
                )
            )
        ).scalars().all()
        for r in runs:
            runs_by_ticket.setdefault(r.ticket_id, []).append(r)

        comment_rows = (
            await db.execute(
                select(TicketComment)
                .where(
                    TicketComment.ticket_id.in_(child_ids),
                    TicketComment.verdict_trusted.is_(True),
                )
                .order_by(TicketComment.created_at, TicketComment.id)
            )
        ).scalars().all()
        for c in comment_rows:
            comments_by_ticket.setdefault(c.ticket_id, []).append(
                {
                    "id": c.id,
                    "author_persona": c.author_persona,
                    "content": c.content,
                    "created_at": c.created_at,
                    "verdict_trusted": c.verdict_trusted,
                    "service_key_id": c.service_key_id,
                    "author_user_id": c.author_user_id,
                    "reviewed_commit": c.reviewed_commit,
                }
            )

        implementers_by_ticket.update(
            await load_implementer_identities(db, children)
        )
        key_minters.update(
            await load_key_minters(
                db,
                [c for cs in comments_by_ticket.values() for c in cs],
                [i for ids in implementers_by_ticket.values() for i in ids],
            )
        )
        same_owner_by_ticket.update(await load_same_owner_contexts(db, children, implementers_by_ticket))

        if queue_ids:
            item_rows = (
                await db.execute(
                    select(WorkQueueItem).where(
                        WorkQueueItem.ticket_id.in_(child_ids),
                        WorkQueueItem.work_queue_id.in_(queue_ids),
                    )
                )
            ).scalars().all()
            for item in item_rows:
                items_by_ticket[(item.work_queue_id, item.ticket_id)] = item

        # Linked pull requests (one query across all children), then their
        # merge-check posts (one more query, keyed by provider/repo/head_sha).
        newest_pr_by_ticket: dict[str, PullRequest] = {}
        merge_check_by_key: dict[tuple[str, str, str, str], MergeCheckPost] = {}
        pr_link_rows = (
            await db.execute(
                select(PullRequest, TicketPrLink.ticket_id)
                .join(TicketPrLink, TicketPrLink.pr_id == PullRequest.id)
                .where(TicketPrLink.ticket_id.in_(child_ids))
            )
        ).all()
        prs_by_ticket: dict[str, list[PullRequest]] = {}
        child_project = {c.id: c.project_id for c in children}
        for pr, ticket_id in pr_link_rows:
            # A link only counts inside the child's own project.
            if pr.project_id != child_project.get(ticket_id):
                continue
            prs_by_ticket.setdefault(ticket_id, []).append(pr)
        for ticket_id, prs in prs_by_ticket.items():
            newest_pr_by_ticket[ticket_id] = max(
                prs, key=lambda p: p.updated_at or p.created_at
            )
        merge_keys = {
            (c.project_id, pr.provider, pr.repo, pr.head_sha)
            for c in children
            if (pr := newest_pr_by_ticket.get(c.id)) is not None and pr.head_sha
        }
        if merge_keys:
            merge_conds = [
                and_(
                    MergeCheckPost.project_id == project_id,
                    MergeCheckPost.provider == provider,
                    MergeCheckPost.repo == repo,
                    MergeCheckPost.head_sha == head_sha,
                )
                for project_id, provider, repo, head_sha in merge_keys
            ]
            merge_rows = (
                await db.execute(select(MergeCheckPost).where(or_(*merge_conds)))
            ).scalars().all()
            merge_check_by_key = {
                (r.project_id, r.provider, r.repo, r.head_sha): r
                for r in merge_rows
            }

    projects, merge_policies = await _approval_context(db, list(children))

    loops: list[dict] = []
    for loop in loop_tickets:
        config = _loads_config(loop.loop_config)
        budget: dict[str, Any] = {}
        if config.get(_TOKEN_BUDGET) is not None:
            budget["tokens"] = int(config[_TOKEN_BUDGET])
        if show_dollars and config.get(_COST_BUDGET_USD) is not None:
            budget["cost_usd"] = float(config[_COST_BUDGET_USD])
        if config.get(_MAX_REVIEW_ROUNDS) is not None:
            budget["max_rounds"] = int(config[_MAX_REVIEW_ROUNDS])

        loop_children = children_by_parent.get(loop.id, [])
        children_out = []
        for c in loop_children:
            item = items_by_ticket.get((config.get(_QUEUE_ID), c.id))
            newest_pr = newest_pr_by_ticket.get(c.id)
            merge_check: dict | None = None
            if newest_pr is not None and newest_pr.head_sha:
                row = merge_check_by_key.get(
                    (c.project_id, newest_pr.provider, newest_pr.repo, newest_pr.head_sha)
                )
                merge_check = _merge_check_shape(row) if row is not None else None
            child_out = _build_child(
                child=c,
                runs=runs_by_ticket.get(c.id, []),
                comments=comments_by_ticket.get(c.id, []),
                implementer_identities=implementers_by_ticket.get(c.id, []),
                key_minters=key_minters,
                budget=budget,
                show_dollars=show_dollars,
                same_owner=same_owner_by_ticket.get(c.id),
                item_status=item.item_status if item is not None else None,
                stopped_at=item.stopped_at if item is not None else None,
                reviewer_persona=config.get(_REVIEWER_PERSONA),
                pull_request=_pr_shape(newest_pr) if newest_pr is not None else None,
                merge_check=merge_check,
                stopped_by_you=(
                    item is not None
                    and item.item_status == "stopped"
                    and viewer_user_id is not None
                    and item.stopped_by_user_id == viewer_user_id
                ),
                progress_ack_tokens=(
                    item.progress_ack_tokens if item is not None else None
                ),
                progress_ack_head_sha=(
                    item.progress_ack_head_sha if item is not None else None
                ),
            )
            child_project = projects.get(c.project_id)
            await _fold_approvals(
                db, c, child_out, comments_by_ticket.get(c.id, []),
                project=child_project,
                policies=merge_policies.get(child_project.org_id or "", [])
                if child_project is not None else [],
                show_names=show_policy_names,
            )
            children_out.append(child_out)
        pin = config.get("workflow")
        workflow = (
            {
                "template_id": pin["template_id"],
                "lineage_id": pin.get("lineage_id"),
                "version": pin.get("version"),
            }
            if isinstance(pin, dict) and isinstance(pin.get("template_id"), str)
            else None
        )
        loops.append(
            {
                "id": loop.id,
                "title": loop.title,
                "workflow": workflow,
                "children": children_out,
            }
        )

    return loops
