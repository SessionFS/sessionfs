"""Agent work-queue services.

tk_529a64620db846f5 (WQ-P1) — the correctness primitive for autonomous
agent work queues (design tk_c2ed6093acde4d55,
docs/design/agent-work-queues.md §5/§11 R1). WQ-P1 shipped ONLY the
atomic-claim helper.

tk_3de50bf7bb73418b (WQ-P3) — the generic STEP ENGINE + the load-bearing
safety envelope live here too, so routes stay thin: `run_work_queue_step`
(the stateless heartbeat — cadence gate → open-lease re-emit → fresh claim
→ bounded directive) and `complete_work_queue_step` (the single commit
point — idempotent settle, validate-writeback-landed, advance the ACKED
cursor, backoff/attempts/failed). `implement_until_done` + `triage` modes
ship.

tk_323e8de1a00c4b9e (WQ-P4) — the `review_until_clean` STOP ORACLE: the
security-sensitive autonomous auto-CLOSE path (design §5.0 + §5). The
oracle RE-DERIVES review state SERVER-SIDE over TRUSTED comments only
(`verdict_trusted=true` — built on tk_d42170b4670f4448 +
services/review_state.py) and STOPS only on a STRICT literal
`VERIFIED-CLEAN` with no open findings. A forged `author_persona` with
`verdict_trusted=false` can NEVER trigger an auto-stop. The three turn
states are STOP (done), REVIEWER'S TURN (emit a post_review directive over
the bounded comment delta), and WAITING (passive wait — attempts NOT
incremented). See `_review_until_clean_step`.
"""

from __future__ import annotations

import json
import re
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import and_, false, func, not_, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from sessionfs.server.db.models import (
    ApiKey,
    Project,
    Ticket,
    TicketComment,
    TicketEdit,
    WorkQueue,
    WorkQueueItem,
    WorkQueueRun,
)
from sessionfs.server.services.review_state import (
    ReviewState,
    compute_review_state,
    load_review_comments,
    verdict_from_header,
)

# ── Step-engine constants (design §9.1 safety envelope) ──

# Cadence floor / default (a queue may set a higher cadence; never lower).
_CADENCE_FLOOR_SECONDS = 120
_CADENCE_DEFAULT_SECONDS = 300

# Backoff curve on no-progress / reported failure: 2m → 5m → 15m → 60m (cap).
# Indexed by the item's attempt count AFTER the increment (1-based clamps to
# the last entry).
_BACKOFF_SECONDS: tuple[int, ...] = (120, 300, 900, 3600)

# How many comments the bounded comment_delta carries at most (token control,
# design §9 — small delta, NOT the whole thread). expand_hints point the agent
# at list_ticket_comments for the full thread when the delta is insufficient.
_COMMENT_DELTA_LIMIT = 20

# The stop oracle scans at most review_state.REVIEW_HISTORY_CAP comments when
# RE-DERIVING review state (WQ-P4). The whole thread is needed (not a delta)
# because the verdict/closure derivation spans every round. A thread longer
# than the cap is reported as truncated and NEVER closes an item (a newer
# trusted CHANGES-REQUESTED could be past the cap).

# Item statuses that the engine treats as a settled-and-parked wait.
_WAITING_STATUS = "waiting"
_DONE_STATUS = "done"
_FAILED_STATUS = "failed"
# Review Loop D2 — a budget/round-cap hit parks the item for a human; it is
# resumable (raising the limit flips it back to claimable on the next wake).
_NEEDS_HUMAN_STATUS = "needs_human"
# Review Loop A1 — a human stopped the child; never claimable, resumable via
# the stop/resume route. Counted as open so a stopped queue is not "empty".
_STOPPED_STATUS = "stopped"

# Review Loop B2 — reviewed_commit is a FULL commit id (40- or 64-char
# lowercase hex, i.e. SHA-1 or SHA-256). Readiness compares the verdict's
# reviewed_commit to the current head exactly (no prefix match).
_REVIEWED_COMMIT_RE = re.compile(r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")

# expand_hints — the on-demand context menu (NOT a payload). The agent pulls
# full context only when the bounded directive is insufficient.
_EXPAND_HINTS: list[str] = [
    "get_ticket",
    "get_context_section",
    "get_session_summary",
    "list_ticket_comments",
]


def _new_directive_id() -> str:
    return f"dir_{uuid.uuid4().hex[:16]}"


def _new_run_id() -> str:
    return f"wqr_{uuid.uuid4().hex[:16]}"


def _backoff_for_attempt(attempts: int) -> int:
    """Backoff seconds for the given (post-increment) attempt count.

    attempts==1 → 120s, ==2 → 300s, ==3 → 900s, >=4 → 3600s (cap). Always
    returns the cap for anything past the curve so a long-lived item never
    re-fires faster than every 60m.
    """
    idx = max(0, min(attempts, len(_BACKOFF_SECONDS)) - 1)
    return _BACKOFF_SECONDS[idx]


@dataclass
class StepResult:
    """Outcome of one run_work_queue_step wake."""

    status: str  # "ok" | "idle" | "stopped" | "not_available"
    work_queue_run_id: str | None = None
    reason: str | None = None
    directives: list[dict] = field(default_factory=list)
    next_eligible_at: datetime | None = None

    def to_dict(self) -> dict:
        out: dict[str, Any] = {
            "status": self.status,
            "work_queue_run_id": self.work_queue_run_id,
            "directives": self.directives,
        }
        if self.reason is not None:
            out["reason"] = self.reason
        if self.next_eligible_at is not None:
            out["next_eligible_at"] = self.next_eligible_at.isoformat()
        return out


@dataclass
class CompleteResult:
    """Outcome of one complete_work_queue_step settle."""

    status: str  # "settled" | "idempotent_replay" | "rejected"
    item_status: str | None = None
    item_terminal: bool = False
    reason: str | None = None
    attempts: int | None = None
    next_eligible_at: datetime | None = None
    # Outbound Jira outbox rows queued by this settle (a forwarded trusted
    # VERIFIED-CLEAN verdict); the route drains them after commit. Not part
    # of the API response.
    jira_event_ids: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        out: dict[str, Any] = {
            "status": self.status,
            "item_status": self.item_status,
            "item_terminal": self.item_terminal,
        }
        if self.reason is not None:
            out["reason"] = self.reason
        if self.attempts is not None:
            out["attempts"] = self.attempts
        if self.next_eligible_at is not None:
            out["next_eligible_at"] = self.next_eligible_at.isoformat()
        return out


class StepEngineError(Exception):
    """Raised for caller-correctable step-engine failures.

    The route maps `code` to an HTTP status (422 for not_available /
    bad directive references, 409 for lease conflicts).
    """

    def __init__(self, code: str, message: str, *, http_status: int = 422):
        super().__init__(message)
        self.code = code
        self.message = message
        self.http_status = http_status


async def claim_work_queue_item(
    db: AsyncSession,
    *,
    item_id: str,
    run_id: str,
) -> bool:
    """Atomically claim one work-queue item for a wake.

    Runs:

        UPDATE work_queue_items
           SET item_status='active',
               open_directive_run_id=:run_id,
               updated_at=now
         WHERE id=:item_id
           AND item_status IN ('pending', 'waiting')
           AND open_directive_id IS NULL
           AND open_directive_run_id IS NULL
           AND (next_eligible_at IS NULL OR next_eligible_at <= now)

    and returns ``True`` iff exactly one row was updated (``rowcount == 1``).

    An item with an OPEN directive lease (``open_directive_id`` /
    ``open_directive_run_id`` set) is NEVER fresh-claimed here, even if its
    backoff has expired: while a directive is open, the crash-replay contract
    (design §4.4/§4.5, R2) requires the step engine to RE-EMIT that same
    directive (preserving ``open_directive_run_id``), not mint a new claim that
    would overwrite the lease. Re-emit is a separate step-engine path (WQ-P2);
    this helper only takes FRESH claims of un-leased items. (Codex R1 on
    tk_529a64620db846f5.)

    The ``rowcount == 1`` status flip is THE correctness guard against double
    workers, and it works identically on PostgreSQL and SQLite: a second
    concurrent wake racing for the same item fails the ``item_status IN
    (...)`` predicate (the first wake already flipped it to ``active``) and
    gets ``rowcount == 0``. On SQLite, single-writer serialization makes this
    fully correct; on PostgreSQL, the row-level write lock on the UPDATE
    serializes the two transactions.

    NOTE: ``SELECT ... FOR UPDATE SKIP LOCKED`` is ONLY a PostgreSQL
    throughput optimization (it avoids lock waits when many wakes contend on
    a large eligible set) — it is NOT relied on for correctness. The atomic
    ``UPDATE ... WHERE`` rowcount==1 status flip is the correctness primitive.

    An item with ``next_eligible_at`` in the future (backoff) or already in a
    non-claimable status (``active`` / ``done`` / ``failed``) is not claimed.

    The caller is responsible for committing the transaction so a concurrent
    wake in a separate session observes the flipped status (mirrors the
    agent-run / ticket atomic-transition pattern in the routes layer).
    """
    now = datetime.now(timezone.utc)
    result = await db.execute(
        update(WorkQueueItem)
        .where(
            WorkQueueItem.id == item_id,
            WorkQueueItem.item_status.in_(("pending", "waiting")),
            # Never fresh-claim an item whose directive lease is still open —
            # that belongs to the step engine's re-emit path (Codex R1).
            WorkQueueItem.open_directive_id.is_(None),
            WorkQueueItem.open_directive_run_id.is_(None),
            (WorkQueueItem.next_eligible_at.is_(None))
            | (WorkQueueItem.next_eligible_at <= now),
        )
        .values(
            item_status="active",
            open_directive_run_id=run_id,
            updated_at=now,
        )
    )
    return result.rowcount == 1


# ─────────────────────────────────────────────────────────────────────────
# WQ-P3 (tk_3de50bf7bb73418b) — the STEP ENGINE.
# ─────────────────────────────────────────────────────────────────────────


async def _queue_project(db: AsyncSession, queue: WorkQueue) -> Project:
    project = await db.get(Project, queue.project_id)
    if project is None:  # FK CASCADE removes the queue with its project
        raise LookupError(f"work queue {queue.id} has no project")
    return project


# Holds (tk_25872885e3274a7d): the engine dispatches no work for a ticket
# that is cancelled (its item settles once as terminal, outcome
# ticket_cancelled) or suggested (parked out of the candidate window until an
# editor approves it, outcome ticket_unapproved) — except that a triage queue
# may take a suggested ticket an editor stands behind. See _not_held_clause /
# _ticket_hold_reason.


def _held_item_status(ticket_status: str, current: str) -> str:
    """Item status for a held ticket: terminal for cancelled, else claimable."""
    if ticket_status == "cancelled":
        return _FAILED_STATUS
    return current if current in ("pending", _WAITING_STATUS) else "pending"


async def _settle_cancelled_items(
    db: AsyncSession, queue: WorkQueue, *, now: datetime
) -> None:
    """Settle idle items whose ticket reached a terminal state, once.

    A ticket that is cancelled or closed stops its queue work: pending and
    waiting items are settled so they never re-enter the candidate window,
    and a parked ``needs_human`` item is settled too so the loop queue can
    stop instead of hanging on a park.

    Writes one run row per item at the transition (the item is 'failed'
    afterwards, so it is never considered — or recorded — again).
    """
    rows = (
        await db.execute(
            select(WorkQueueItem, Ticket.status)
            .join(Ticket, Ticket.id == WorkQueueItem.ticket_id)
            .where(
                WorkQueueItem.work_queue_id == queue.id,
                WorkQueueItem.item_status.in_(
                    ("pending", _WAITING_STATUS, _NEEDS_HUMAN_STATUS, _STOPPED_STATUS)
                ),
                WorkQueueItem.open_directive_id.is_(None),
                WorkQueueItem.open_directive_run_id.is_(None),
                Ticket.status.in_(("cancelled", "closed")),
            )
        )
    ).all()
    settled = 0
    for item, ticket_status in rows:
        # Guarded status flip (checklist #11): settle only if the item is
        # STILL claimable/parked. A concurrent wake that already settled or
        # resumed it fails the predicate (rowcount 0) and must not mint a
        # second terminal run row.
        result = await db.execute(
            update(WorkQueueItem)
            .where(
                WorkQueueItem.id == item.id,
                WorkQueueItem.item_status.in_(
                    ("pending", _WAITING_STATUS, _NEEDS_HUMAN_STATUS, _STOPPED_STATUS)
                ),
            )
            .values(
                item_status=_FAILED_STATUS,
                next_eligible_at=None,
                updated_at=now,
            )
        )
        if result.rowcount != 1:
            continue
        db.add(
            WorkQueueRun(
                id=_new_run_id(),
                work_queue_id=queue.id,
                work_queue_item_id=item.id,
                directive_id=None,
                outcome=(
                    "ticket_cancelled"
                    if ticket_status == "cancelled"
                    else "ticket_closed"
                ),
                created_at=now,
            )
        )
        settled += 1
    if settled:
        await db.flush()


def _comment_to_delta(c: TicketComment) -> dict:
    return {
        "id": c.id,
        "author_persona": c.author_persona,
        "content": c.content,
        "created_at": c.created_at.isoformat() if c.created_at else None,
        "verdict_trusted": bool(c.verdict_trusted),
    }


def _agent_visible_comment_clause(project: Project, *, restricted: bool):
    """Comments an autonomous agent may be fed (tk_25872885e3274a7d).

    Written by an editor of the project (owner / org member — or, when the
    org restricts visibility, org admin/owner or a group editor/admin), by a
    service key (org-bound by its own boundary), or a server-trusted reviewer
    verdict. Comments from captured-session readers stay visible to people
    (UI, API, get_ticket / list_ticket_comments) but never reach agents
    through work-queue directives or trigger a reviewer turn.
    """
    from sessionfs.server.auth.project_access import editor_authored_clause

    return or_(
        editor_authored_clause(
            TicketComment.author_user_id,
            project,
            TicketComment.actor_type,
            restricted=restricted,
        ),
        TicketComment.verdict_trusted.is_(True),
    )


async def _comment_delta(
    db: AsyncSession,
    *,
    ticket_id: str,
    since: datetime | None,
    since_id: str | None,
    project: Project,
) -> list[TicketComment]:
    """Bounded comment delta since the ACKED cursor.

    Mirrors routes/tickets.py:list_ticket_comments — explicit
    (created_at, id) > (since, since_id) tuple comparison so SQLite + PG both
    honor the tiebreaker without row-value support. Capped at
    _COMMENT_DELTA_LIMIT (token control, design §9 — small delta, NOT the
    whole thread).
    """
    from sessionfs.server.auth.project_access import project_restricts_visibility

    restricted = await project_restricts_visibility(db, project)
    query = (
        select(TicketComment)
        .where(
            TicketComment.ticket_id == ticket_id,
            _agent_visible_comment_clause(project, restricted=restricted),
        )
        .order_by(TicketComment.created_at, TicketComment.id)
        .limit(_COMMENT_DELTA_LIMIT)
    )
    if since is not None:
        if since.tzinfo is None:
            since = since.replace(tzinfo=timezone.utc)
        if since_id:
            query = query.where(
                or_(
                    TicketComment.created_at > since,
                    and_(
                        TicketComment.created_at == since,
                        TicketComment.id > since_id,
                    ),
                )
            )
        else:
            query = query.where(TicketComment.created_at > since)
    return list((await db.execute(query)).scalars().all())


async def _review_comments_for_oracle(
    db: AsyncSession, *, ticket_id: str
) -> tuple[list[dict], bool]:
    """Load the full comment thread (capped) shaped for compute_review_state.

    Returns ``(comments, truncated)`` via ``review_state.load_review_comments``.
    Every close decision MUST treat ``truncated`` as not clean.

    WQ-P4 stop oracle (design §5.0). Returns ALL comments — trusted AND
    untrusted — as dicts carrying the SERVER-STAMPED `verdict_trusted` flag.
    compute_review_state then counts ONLY `verdict_trusted=true` comments as
    verdicts/findings (a forged `author_persona='codex-reviewer'` with
    `verdict_trusted=false` renders but contributes NOTHING). We never derive
    trust from the caller-supplied `author_persona` string here. Ordered
    oldest-first so an overflow drops the newest, never the foundational
    rounds — and the overflow is reported so no close is made on it.
    """
    return await load_review_comments(db, ticket_id)


async def _implementer_comment_since(
    db: AsyncSession,
    *,
    ticket_id: str,
    since: datetime | None,
    since_id: str | None,
    project: Project,
) -> TicketComment | None:
    """The newest comment past the ACKED cursor that is NOT a trusted verdict.

    WQ-P4 reviewer-turn check (design §5 step 2): it is the reviewer's turn
    iff a new IMPLEMENTER comment landed since what was last durably reviewed.
    An "implementer comment" is any comment that is not itself a trusted
    reviewer verdict — i.e. `verdict_trusted=false`. (A forged
    'codex-reviewer' post is `verdict_trusted=false` so it correctly counts as
    "the implementer's turn produced new content for review", never as a
    verdict that ends the loop.) Compared against the ACKED cursor, never SEEN.
    """
    from sessionfs.server.auth.project_access import project_restricts_visibility

    restricted = await project_restricts_visibility(db, project)
    query = (
        select(TicketComment)
        .where(
            TicketComment.ticket_id == ticket_id,
            TicketComment.verdict_trusted.is_(False),
            # A reader's comment never makes it the reviewer's turn.
            _agent_visible_comment_clause(project, restricted=restricted),
        )
        .order_by(TicketComment.created_at.desc(), TicketComment.id.desc())
        .limit(1)
    )
    if since is not None:
        if since.tzinfo is None:
            since = since.replace(tzinfo=timezone.utc)
        if since_id:
            query = query.where(
                or_(
                    TicketComment.created_at > since,
                    and_(
                        TicketComment.created_at == since,
                        TicketComment.id > since_id,
                    ),
                )
            )
        else:
            query = query.where(TicketComment.created_at > since)
    return (await db.execute(query)).scalars().first()


def editor_backed_ticket_clause(project: Project, *, restricted: bool):
    """SQL predicate over ``Ticket``: an editor stands behind this ticket.

    True when the ticket was filed by an editor of the project (owner / org
    member — or, when the org restricts visibility, org admin/owner or a group
    editor/admin) acting as themselves, by a service key of the project's org,
    or approved by an editor (the approve route writes a status TicketEdit)
    after the last change any non-editor made to it. The one rule shared by
    auto-adoption, the candidate filter and the step engine's holds
    (tk_25872885e3274a7d).
    """
    from sessionfs.server.auth.project_access import editor_authored_clause

    service_key_ok = (
        Ticket.service_key_id.in_(
            select(ApiKey.id).where(ApiKey.org_id == project.org_id)
        )
        if project.org_id is not None
        else false()
    )
    non_editor_edit = aliased(TicketEdit)
    latest_non_editor_edit = (
        select(func.max(non_editor_edit.edited_at))
        .where(
            non_editor_edit.ticket_id == Ticket.id,
            not_(
                editor_authored_clause(
                    non_editor_edit.edited_by_user_id,
                    project,
                    restricted=restricted,
                )
            ),
        )
        .scalar_subquery()
    )
    editor_approved = select(TicketEdit.id).where(
        TicketEdit.ticket_id == Ticket.id,
        TicketEdit.field_name == "status",
        TicketEdit.new_value == json.dumps("open"),
        editor_authored_clause(
            TicketEdit.edited_by_user_id, project, restricted=restricted
        ),
        or_(
            latest_non_editor_edit.is_(None),
            TicketEdit.edited_at > latest_non_editor_edit,
        ),
    )
    return or_(
        and_(
            Ticket.actor_type.is_distinct_from("service_key"),
            editor_authored_clause(
                Ticket.created_by_user_id, project, restricted=restricted
            ),
        ),
        and_(Ticket.actor_type == "service_key", service_key_ok),
        editor_approved.exists(),
    )


def _not_held_clause(queue: WorkQueue, project: Project, *, restricted: bool):
    """SQL predicate over ``Ticket``: the engine may dispatch work for it.

    Cancelled tickets are held in every mode. Suggested tickets are held,
    except that a triage queue (design §6.1 triages suggested/open tickets)
    may take a suggested ticket an editor stands behind.
    """
    if queue.mode == "triage":
        suggested_ok = editor_backed_ticket_clause(project, restricted=restricted)
    else:
        suggested_ok = false()
    return and_(
        Ticket.status != "cancelled",
        or_(Ticket.status != "suggested", suggested_ok),
    )


async def _ticket_hold_reason(
    db: AsyncSession, queue: WorkQueue, ticket: Ticket
) -> str | None:
    """The hold reason for one ticket, or None when work may be dispatched."""
    if ticket.status == "cancelled":
        return "ticket_cancelled"
    if ticket.status != "suggested":
        return None
    if queue.mode == "triage":
        from sessionfs.server.auth.project_access import project_restricts_visibility

        project = await _queue_project(db, queue)
        restricted = await project_restricts_visibility(db, project)
        backed = (
            await db.execute(
                select(Ticket.id).where(
                    Ticket.id == ticket.id,
                    editor_backed_ticket_clause(project, restricted=restricted),
                )
            )
        ).first()
        if backed is not None:
            return None
    return "ticket_unapproved"


async def _materialize_auto_adopt(
    db: AsyncSession,
    queue: WorkQueue,
    selector: dict,
    *,
    now: datetime,
) -> int:
    """For filter-selector queues with auto_adopt=true, materialize newly
    matching tickets as work_queue_items BEFORE any action (design §7).

    Capped at queue.max_adopt_per_wake per wake. Idempotent: an upsert-by-
    presence against uq_work_queue_item — a ticket already materialized is
    skipped. Every query is scoped to queue.project_id (design §11 R10) so a
    cross-project ticket can never enter the queue. Returns the count
    materialized this wake.
    """
    if not queue.auto_adopt:
        return 0

    stmt = select(Ticket.id).where(Ticket.project_id == queue.project_id)
    # tk_25872885e3274a7d — only adopt work an editor stands behind: tickets
    # filed by an editor of the project (owner / org member), by a service
    # key of the project's org, or approved by an editor (the approve route
    # writes a status TicketEdit). A ticket a captured-session reader filed
    # is never picked up by an autonomous queue on its own.
    project = (
        await db.execute(select(Project).where(Project.id == queue.project_id))
    ).scalar_one_or_none()
    if project is None:
        return 0
    from sessionfs.server.auth.project_access import project_restricts_visibility

    restricted = await project_restricts_visibility(db, project)
    stmt = stmt.where(editor_backed_ticket_clause(project, restricted=restricted))
    status = selector.get("status")
    if isinstance(status, str) and status:
        stmt = stmt.where(Ticket.status == status)
    kind = selector.get("kind")
    if isinstance(kind, str) and kind:
        stmt = stmt.where(Ticket.kind == kind)
    assigned_to = selector.get("assigned_to")
    if isinstance(assigned_to, str) and assigned_to:
        stmt = stmt.where(Ticket.assigned_to == assigned_to)
    priority = selector.get("priority")
    if isinstance(priority, str) and priority:
        stmt = stmt.where(Ticket.priority == priority)
    # Fetch a bounded candidate set (cap + existing-headroom). Deterministic
    # ordering so the cap selects the oldest unadopted tickets first.
    stmt = stmt.order_by(Ticket.created_at.asc()).limit(
        queue.max_adopt_per_wake + 200
    )
    candidate_ids = [
        tid for tid in (await db.execute(stmt)).scalars().all()
    ]
    if not candidate_ids:
        return 0

    existing = set(
        (
            await db.execute(
                select(WorkQueueItem.ticket_id).where(
                    WorkQueueItem.work_queue_id == queue.id,
                    WorkQueueItem.ticket_id.in_(candidate_ids),
                )
            )
        ).scalars().all()
    )
    materialized = 0
    for tid in candidate_ids:
        if materialized >= queue.max_adopt_per_wake:
            break
        if tid in existing:
            continue
        db.add(
            WorkQueueItem(
                id=f"wqi_{uuid.uuid4().hex[:16]}",
                work_queue_id=queue.id,
                ticket_id=tid,
                item_status="pending",
                attempts=0,
                created_at=now,
                updated_at=now,
            )
        )
        materialized += 1
    if materialized:
        await db.flush()
    return materialized


async def _build_directive(
    db: AsyncSession,
    queue: WorkQueue,
    item: WorkQueueItem,
    ticket: Ticket,
    directive_id: str,
    work_queue_run_id: str,
) -> dict:
    """Assemble the BOUNDED directive returned to the agent (design §4.4).

    Carries only: intent, ticket_id, ticket_lease_epoch, a small comment_delta
    (since the ACKED cursor), expand_hints, directive_id, work_queue_run_id.
    The comment_delta is the small delta, NOT the whole thread (token control).
    """
    project = await _queue_project(db, queue)
    delta_rows = await _comment_delta(
        db,
        ticket_id=item.ticket_id,
        since=item.last_acked_comment_at,
        since_id=item.last_acked_comment_id,
        project=project,
    )
    review_round: int | None = None
    review_state: dict | None = None
    if queue.mode == "implement_until_done":
        # Pick/continue a ticket toward done: implement a fresh ticket, or fix
        # open review findings if any have come back.
        intent = "implement"
    elif queue.mode == "triage":
        intent = "triage"
    elif queue.mode == "review_until_clean":
        # WQ-P4 — the reviewer's turn: inspect the implementer's fix and post
        # `<Reviewer> R{N} review on tk_X: <verdict>`. The server stamps the
        # author identity from queue config (§5.0) — the agent NEVER sends
        # author_persona — and only a STRICT VERIFIED-CLEAN ends the loop.
        intent = "post_review"
        # The client's comment_delta is bounded (since the ACKED cursor) and
        # usually does NOT contain prior review rounds, so the client cannot
        # derive the round itself. The oracle only closes a finding when a
        # LATER clean round has a strictly greater round number, so we compute
        # the next round here over the FULL thread and hand it to the client.
        _full, _truncated = await _review_comments_for_oracle(
            db, ticket_id=item.ticket_id
        )
        _rs = compute_review_state(_full)
        _max_round = max((r.round for r in _rs.rounds), default=0) if _rs else 0
        review_round = _max_round + 1
        # Hand the reviewer the current review STATE (open findings + last
        # verdict) so it can VERIFY what prior rounds flagged. The bounded
        # comment_delta usually omits earlier rounds, so without this a reviewer
        # could emit VERIFIED-CLEAN after a CHANGES round without ever seeing
        # the open findings — the trusted verdict would then wrongly close the
        # loop. Bounded (findings capped + text truncated) for token control.
        review_state = {
            "open_findings": [
                {
                    "severity": f.severity,
                    "text": (f.text or "")[:500],
                    "round": f.round,
                }
                for f in (_rs.open_findings[:100] if _rs else [])
            ],
            "last_verdict": _rs.last_verdict if _rs else None,
            "severity_counts": dict(_rs.severity_counts) if _rs else {},
            # The thread exceeded the cap: rounds/findings above cover only
            # the oldest comments and the item cannot auto-close.
            "history_truncated": _truncated,
        }
    else:  # pragma: no cover - defensive
        intent = "review"
    return {
        "directive_id": directive_id,
        "work_queue_run_id": work_queue_run_id,
        "item_id": item.id,
        "intent": intent,
        "ticket_id": item.ticket_id,
        "ticket_lease_epoch": ticket.lease_epoch,
        # Next review round (review_until_clean only) — the client stamps this
        # into the `<Reviewer> R{N} review on tk_X:` verdict header so its
        # verdict sorts as the latest round in the server oracle.
        "review_round": review_round,
        # Current review state (review_until_clean only) — the reviewer sees the
        # open findings it must verify, not just the bounded comment_delta.
        "review_state": review_state,
        "ticket": {
            "id": ticket.id,
            "title": ticket.title,
            "status": ticket.status,
            "kind": ticket.kind,
            "priority": ticket.priority,
            "assigned_to": ticket.assigned_to,
        },
        "comment_delta": [_comment_to_delta(c) for c in delta_rows],
        "persona_ref": queue.assigned_persona,
        "expand_hints": list(_EXPAND_HINTS),
        "writeback_contract": _writeback_contract_for(
            queue, ticket, directive_id
        ),
    }


def _writeback_contract_for(
    queue: WorkQueue, ticket: Ticket, directive_id: str
) -> dict:
    """The writeback contract carried in a directive (design §4.4 / §5.0).

    For review_until_clean (post_review) the reviewer's VERDICT is delivered
    THROUGH complete_work_queue_step (NOT bare add_ticket_comment) —
    tk_3539f7761e554ed5. add_ticket_comment is a generic comment tool with no
    queue/directive context, so a verdict posted through it lands
    author_persona=null → verdict_trusted=false and can never stop the loop. The
    settle call carries directive_id, so the server knows the queue, its reviewer
    persona, and the authenticated actor — it CREATES the verdict comment itself
    with fully server-derived provenance (author_persona from queue config;
    verdict_trusted from the authenticated actor against trusted_reviewers).

    For implement_until_done / triage, implementer progress/closure notes are
    still posted via add_ticket_comment (no trust change) and then settled.
    """
    if queue.mode == "review_until_clean":
        return {
            "directive_id": directive_id,
            # The verdict is delivered through the settle call, server-created.
            "post_via": "complete_work_queue_step",
            "required_lease_epoch": ticket.lease_epoch,
            # The queue never supplies author_persona; trusted provenance is
            # server-derived (design §5.0 / tk_d42170b4670f4448 verdict_trusted).
            "author_persona_is_server_derived": True,
            "settle_via": (
                "complete_work_queue_step("
                f"directive_id={directive_id}, "
                "verdict_content='<Reviewer> R<N> review on "
                f"{ticket.id}: <VERDICT>')"
            ),
            "note": (
                "Do NOT post the verdict via add_ticket_comment — that lands "
                "verdict_trusted=false and can never stop the loop. Pass the "
                "verdict text as verdict_content on complete_work_queue_step; "
                "the server creates the trusted verdict comment itself. Only a "
                "STRICT literal 'VERIFIED-CLEAN' with no open findings stops "
                "the loop."
            ),
        }
    return {
        "directive_id": directive_id,
        # Implementer progress/closure notes — generic comments, no trust.
        "post_via": "add_ticket_comment",
        "required_lease_epoch": ticket.lease_epoch,
        "author_persona_is_server_derived": False,
        "settle_via": (
            "complete_work_queue_step("
            f"directive_id={directive_id})"
        ),
    }


async def _review_turn(
    db: AsyncSession,
    queue: WorkQueue,
    item: WorkQueueItem,
    ticket: Ticket,
    *,
    now: datetime,
) -> str:
    """The WQ-P4 review_until_clean STOP ORACLE for one freshly-claimed item.

    Re-derives review state SERVER-SIDE over TRUSTED comments only (design
    §5.0) and decides the turn. Returns one of:

      - "done"           — STOP: last TRUSTED verdict is a STRICT literal
                           VERIFIED-CLEAN with NO open findings. The loop is
                           finished for this item; item_status='done', lease
                           released, NO directive emitted, NO attempts bump.
                           A noop run row records the stop outcome.
      - "reviewer_turn"  — a new TRUSTED-FALSE (implementer / non-verdict)
                           comment landed past the ACKED cursor → the caller
                           emits a post_review directive. NOTHING is mutated
                           here (the generic emission path owns the SEEN
                           cursor advance + attempts bump + lease open).
      - "waiting"        — otherwise (waiting on the implementer / nothing
                           new): passive wait. item_status='waiting',
                           next_eligible_at set by cadence, lease released,
                           attempts NOT incremented (§9.1). A waited run row
                           records it.

    SECURITY: the verdict that can STOP the loop counts ONLY when its
    provenance is server-trusted (`verdict_trusted=true`). compute_review_state
    drops untrusted comments from verdict/closure derivation, so a forged
    `author_persona='codex-reviewer'` + `verdict_trusted=false` +
    'VERIFIED-CLEAN' is never a verdict and can NEVER trigger an auto-stop —
    instead it reads as fresh implementer content (reviewer's turn). The
    STRICT seam (last_verdict_is_strict_verified_clean) additionally rejects
    alias-folded APPROVED / NO CHANGES NEEDED verdicts for unattended close.
    """
    comments, truncated = await _review_comments_for_oracle(
        db, ticket_id=item.ticket_id
    )
    rs: ReviewState | None = compute_review_state(comments)

    # 1. STOP CHECK — strict literal VERIFIED-CLEAN + no open findings, over
    #    TRUSTED comments only. Aliases (APPROVED / NO CHANGES NEEDED) do NOT
    #    qualify for an autonomous close (§5.0 strict-only, Sentinel #5). A
    #    truncated history never stops the loop (fail closed).
    if (
        not truncated
        and rs is not None
        and rs.last_verdict_is_strict_verified_clean
        and not rs.open_findings
    ):
        run_id_for_stop = item.open_directive_run_id
        item.item_status = _DONE_STATUS
        item.open_directive_id = None
        item.open_directive_run_id = None  # release the claim's run-id
        item.next_eligible_at = None
        item.updated_at = now
        db.add(
            WorkQueueRun(
                id=run_id_for_stop or _new_run_id(),
                work_queue_id=queue.id,
                work_queue_item_id=item.id,
                directive_id=None,
                outcome="stopped",
                created_at=now,
            )
        )
        return _DONE_STATUS

    # 2. REVIEWER'S TURN — is there a new IMPLEMENTER (non-trusted-verdict)
    #    comment past the ACKED cursor? Compared against ACKED, never SEEN.
    implementer = await _implementer_comment_since(
        db,
        ticket_id=item.ticket_id,
        since=item.last_acked_comment_at,
        since_id=item.last_acked_comment_id,
        project=await _queue_project(db, queue),
    )
    if implementer is not None:
        # Fall through to the generic emission path (post_review directive).
        # We mutate NOTHING here — the caller advances SEEN, bumps attempts,
        # opens the lease, and emits, exactly like implement_until_done.
        return "reviewer_turn"

    # 3. WAITING — nothing new for the reviewer. Passive wait: release the
    #    claim, park as 'waiting', set next_eligible_at by cadence. attempts
    #    NOT incremented (a wait is not an EMITTED directive, §9.1).
    cadence = max(
        int(queue.cadence_seconds or _CADENCE_DEFAULT_SECONDS),
        _CADENCE_FLOOR_SECONDS,
    )
    item.item_status = _WAITING_STATUS
    item.open_directive_id = None
    run_id_for_wait = item.open_directive_run_id
    item.open_directive_run_id = None  # release the claim's run-id
    item.next_eligible_at = now + timedelta(seconds=cadence)
    item.updated_at = now
    db.add(
        WorkQueueRun(
            id=run_id_for_wait or _new_run_id(),
            work_queue_id=queue.id,
            work_queue_item_id=item.id,
            directive_id=None,
            outcome="waited",
            created_at=now,
        )
    )
    return _WAITING_STATUS


async def _notify_budget_hit(
    db: AsyncSession,
    queue: WorkQueue,
    ticket: Ticket,
    budget: Any,
    *,
    actor_type: str | None,
    service_key_name: str | None,
) -> None:
    """Notify the ticket assignee + queue creator that a limit was hit.

    Review Loop D2 — the ``your_turn`` kind (not a status event) hands the
    work to a human; the summary names the limit. Both recipients are
    auto-subscribed first so the hand-off survives even when they were not
    already watching. Emission is best-effort (SAVEPOINT + swallow inside
    ``emit_notifications``), so a watcher/access failure never rolls back the
    item transition that parked the loop.
    """
    from sessionfs.server.services import ticket_watchers

    project = await _queue_project(db, queue)
    summary = f"Review loop needs a human: {budget.limit_summary()} reached"
    subscribe: list[tuple[str, str, str | None]] = []
    seen: set[str] = set()
    assignee = await ticket_watchers.resolve_assigned_user(
        db, project_id=project.id, ticket=ticket, org_id=project.org_id
    )
    if assignee is not None:
        subscribe.append((assignee[0], "assignee", assignee[1]))
        seen.add(assignee[0])
    creator = queue.created_by_user_id
    if creator and creator not in seen:
        subscribe.append((creator, "queue_creator", None))
    await ticket_watchers.emit_notifications(
        db,
        ticket=ticket,
        kind="your_turn",
        summary=summary,
        actor_user_id=None,
        actor_type=actor_type or "user",
        service_key_name=service_key_name,
        subscribe_users=subscribe or None,
    )


async def _resume_needs_human_items(
    db: AsyncSession, queue: WorkQueue, *, now: datetime
) -> int:
    """Resume ``needs_human`` items whose limit has since been raised.

    Review Loop D2 — ``needs_human`` is a park, not a terminal state. On each
    non-gated wake we re-read the ticket's budget and flip a parked item back
    to ``pending`` when it is no longer exceeded, so raising a limit resumes
    the loop without a dedicated endpoint. Returns the number resumed.
    """
    from sessionfs.server.services.loop_budget import budget_status

    items = (
        (
            await db.execute(
                select(WorkQueueItem).where(
                    WorkQueueItem.work_queue_id == queue.id,
                    WorkQueueItem.item_status == _NEEDS_HUMAN_STATUS,
                )
            )
        )
        .scalars()
        .all()
    )
    if not items:
        return 0

    # Batch the ticket reads (one query across all parked items, no per-item
    # N+1); keyed by id so a hard-deleted ticket simply falls out.
    ticket_ids = [item.ticket_id for item in items]
    tickets = (
        (
            await db.execute(select(Ticket).where(Ticket.id.in_(ticket_ids)))
        )
        .scalars()
        .all()
    )
    tickets_by_id = {t.id: t for t in tickets}

    resumed = 0
    for item in items:
        ticket = tickets_by_id.get(item.ticket_id)
        if ticket is None:
            continue
        budget = await budget_status(db, ticket)
        if budget.exceeded:
            continue
        # Guarded status flip (checklist #11): only flip if the item is STILL
        # parked. A concurrent wake that already resumed it fails the
        # ``item_status = 'needs_human'`` predicate and gets rowcount 0 — in
        # that case we must NOT mint a second ``resumed`` run row.
        result = await db.execute(
            update(WorkQueueItem)
            .where(
                WorkQueueItem.id == item.id,
                WorkQueueItem.item_status == _NEEDS_HUMAN_STATUS,
            )
            .values(
                item_status="pending",
                next_eligible_at=None,
                updated_at=now,
            )
        )
        if result.rowcount != 1:
            continue
        db.add(
            WorkQueueRun(
                id=_new_run_id(),
                work_queue_id=queue.id,
                work_queue_item_id=item.id,
                directive_id=None,
                outcome="resumed",
                created_at=now,
            )
        )
        resumed += 1
    if resumed:
        await db.flush()
    return resumed


async def run_work_queue_step(
    db: AsyncSession,
    *,
    queue: WorkQueue,
    wake_source: str,
    wake_ref: str | None,
    max_tickets: int | None,
    actor_type: str | None = None,
    service_key_id: str | None = None,
    service_key_name: str | None = None,
) -> StepResult:
    """The stateless heartbeat (design §4.4, §5, §6, §9.1).

    Order of operations (each gate short-circuits):
      a. CADENCE GATE — if now < last-wake + max(cadence_seconds, floor 120),
         return {status:"idle", reason:"cadence"} and do NO work.
      b. PAUSED/TERMINAL — a non-active queue does no work.
      c. review_until_clean STOP ORACLE — a claimed item whose verdict is
         STOP/WAITING is settled here without emitting a directive; a
         reviewer's-turn falls through to the generic emission below.
      d. OPEN-LEASE RE-EMIT — any item with open_directive_id set re-emits the
         SAME directive (same directive_id + work_queue_run_id); NO new claim,
         NO cursor advance. The crash-replay path.
      e. FRESH CLAIM — (auto_adopt materialization first, capped) claim up to
         max_tickets_per_run items via claim_work_queue_item; for each, mint a
         directive_id, INSERT a work_queue_runs row, set the lease, advance the
         SEEN cursor only, increment attempts (EMITTED directive).

    The ACKED cursor is NEVER advanced here — only complete_work_queue_step
    advances it. The whole safety envelope (§9.1) is enforced at runtime here +
    in complete_work_queue_step.

    Caller commits the transaction.
    """
    now = datetime.now(timezone.utc)

    # (b) Non-active queue: no work.
    if queue.status == "paused":
        return StepResult(status="stopped", reason="paused")
    if queue.status in ("completed", "cancelled"):
        return StepResult(status="stopped", reason=queue.status)

    work_queue_run_id = _new_run_id()

    # (d) OPEN-LEASE RE-EMIT — checked BEFORE the cadence gate. A re-emit is a
    # crash-replay of an ALREADY-emitted directive, not new work, so the cadence
    # floor (which bounds how often FRESH work is dispatched) must not strand an
    # agent that retried within the window. No new claim, no cursor advance, no
    # attempts bump — it re-emits the SAME directive_id + originating run id.
    open_items = list(
        (
            await db.execute(
                select(WorkQueueItem).where(
                    WorkQueueItem.work_queue_id == queue.id,
                    WorkQueueItem.open_directive_id.is_not(None),
                )
            )
        ).scalars().all()
    )
    if open_items:
        directives: list[dict] = []
        held_reasons: list[str] = []
        for item in open_items:
            ticket = (
                await db.execute(
                    select(Ticket).where(
                        Ticket.id == item.ticket_id,
                        Ticket.project_id == queue.project_id,
                    )
                )
            ).scalar_one_or_none()
            if ticket is None:
                # Ticket hard-deleted under an open lease — settle as failed so
                # the loop never wedges on a missing ticket.
                item.item_status = _FAILED_STATUS
                item.open_directive_id = None
                item.open_directive_run_id = None
                item.updated_at = now
                continue
            held_reason = await _ticket_hold_reason(db, queue, ticket)
            if held_reason is not None:
                # tk_25872885e3274a7d — the ticket is no longer approved (or
                # was cancelled) under an open lease: re-emitting would hand
                # the agent text no editor stands behind. Settle the run that
                # emitted the directive with the hold reason (a late complete
                # from the agent is then an idempotent replay that applies
                # nothing), refund the attempt the emit counted, and drop the
                # lease. A suggested ticket's item stays claimable for when an
                # editor re-approves; a cancelled one's is terminal.
                emit_run = await db.get(WorkQueueRun, item.open_directive_run_id) if (
                    item.open_directive_run_id
                ) else None
                if emit_run is not None and emit_run.outcome is None:
                    emit_run.outcome = held_reason
                item.attempts = max(int(item.attempts or 0) - 1, 0)
                item.item_status = _held_item_status(ticket.status, "pending")
                item.open_directive_id = None
                item.open_directive_run_id = None
                item.next_eligible_at = None
                item.updated_at = now
                held_reasons.append(held_reason)
                continue
            directives.append(
                await _build_directive(
                    db,
                    queue,
                    item,
                    ticket,
                    # Re-emit the SAME directive id + the run that opened it.
                    directive_id=item.open_directive_id or _new_directive_id(),
                    work_queue_run_id=item.open_directive_run_id
                    or work_queue_run_id,
                )
            )
        if held_reasons and not directives:
            return StepResult(status="idle", reason=held_reasons[0])
        # A pure re-emit does NOT mint a new work_queue_runs row (the original
        # one already records the directive). Return the FIRST open run id as
        # the handle so the agent can settle.
        handle = next(
            (i.open_directive_run_id for i in open_items if i.open_directive_run_id),
            work_queue_run_id,
        )
        return StepResult(
            status="ok",
            work_queue_run_id=handle,
            directives=directives,
        )

    # (a) CADENCE GATE — gates FRESH claims only (re-emit above already
    # returned). cadence_seconds is floored at 120 at runtime even if a legacy
    # row stored a lower value. If the most recent wake is younger than the
    # cadence interval, dispatch no NEW work.
    cadence = max(int(queue.cadence_seconds or _CADENCE_DEFAULT_SECONDS),
                  _CADENCE_FLOOR_SECONDS)
    last_wake = (
        await db.execute(
            select(func.max(WorkQueueRun.created_at)).where(
                WorkQueueRun.work_queue_id == queue.id
            )
        )
    ).scalar_one_or_none()
    if last_wake is not None:
        if last_wake.tzinfo is None:
            last_wake = last_wake.replace(tzinfo=timezone.utc)
        if now < last_wake + timedelta(seconds=cadence):
            return StepResult(
                status="idle",
                reason="cadence",
                next_eligible_at=last_wake + timedelta(seconds=cadence),
            )

    # (e) FRESH CLAIM. auto_adopt materialization first (capped), then claim up
    # to max_tickets_per_run eligible items.
    import json as _json

    try:
        selector = _json.loads(queue.selector or "{}")
        if not isinstance(selector, dict):
            selector = {}
    except (TypeError, ValueError):
        selector = {}
    await _materialize_auto_adopt(db, queue, selector, now=now)

    budget = int(queue.max_tickets_per_run or 1)
    if max_tickets is not None:
        budget = min(budget, max(1, int(max_tickets)))

    # Candidate eligible items (the atomic claim is the real guard — this
    # SELECT only narrows the set the claim races over).
    await _settle_cancelled_items(db, queue, now=now)
    # Review Loop D2 — resume needs_human items whose limit was raised since
    # they were parked, so they re-enter the candidate window this wake.
    await _resume_needs_human_items(db, queue, now=now)
    from sessionfs.server.auth.project_access import project_restricts_visibility

    queue_project = await _queue_project(db, queue)
    queue_restricted = await project_restricts_visibility(db, queue_project)
    candidates = list(
        (
            await db.execute(
                select(WorkQueueItem)
                # Held tickets (suggested / cancelled) never occupy the
                # candidate window, so approved items behind them are reached.
                # Outer join: a missing ticket still reaches the claim below,
                # which settles it as failed.
                .outerjoin(Ticket, Ticket.id == WorkQueueItem.ticket_id)
                .where(
                    or_(
                        Ticket.id.is_(None),
                        _not_held_clause(
                            queue, queue_project, restricted=queue_restricted
                        ),
                    ),
                    WorkQueueItem.work_queue_id == queue.id,
                    WorkQueueItem.item_status.in_(("pending", _WAITING_STATUS)),
                    WorkQueueItem.open_directive_id.is_(None),
                    or_(
                        WorkQueueItem.next_eligible_at.is_(None),
                        WorkQueueItem.next_eligible_at <= now,
                    ),
                )
                .order_by(WorkQueueItem.created_at.asc())
                .limit(budget * 4 + 8)
            )
        ).scalars().all()
    )

    directives = []
    claimed = 0
    # WQ-P4 — track review STOP/WAITING settles so the no-op tail below does
    # not double-record a noop run row (the verb already wrote stopped/waited).
    review_settled: list[str] = []
    held_settled: list[str] = []
    needs_human_settled: list[str] = []
    for item in candidates:
        if claimed >= budget:
            break
        run_id_for_claim = _new_run_id()
        prior_status = item.item_status
        won = await claim_work_queue_item(
            db, item_id=item.id, run_id=run_id_for_claim
        )
        if not won:
            continue  # another wake won the race (rowcount 0)
        ticket = (
            await db.execute(
                select(Ticket).where(
                    Ticket.id == item.ticket_id,
                    Ticket.project_id == queue.project_id,
                )
            )
        ).scalar_one_or_none()
        if ticket is None:
            # Cross-project / deleted ticket: never act on it. Mark failed.
            await db.execute(
                update(WorkQueueItem)
                .where(WorkQueueItem.id == item.id)
                .values(
                    item_status=_FAILED_STATUS,
                    open_directive_run_id=None,
                    updated_at=now,
                )
            )
            continue

        held_reason = await _ticket_hold_reason(db, queue, ticket)
        if held_reason is not None:
            # tk_25872885e3274a7d — unapproved / cancelled ticket: no
            # directive. Release the claim (item claimable again later) and
            # record the noop with its reason.
            # Only reachable when the ticket changed between the candidate
            # query and the claim; recorded once (afterwards the item is
            # outside the candidate window or terminal).
            await db.execute(
                update(WorkQueueItem)
                .where(WorkQueueItem.id == item.id)
                .values(
                    item_status=_held_item_status(ticket.status, prior_status),
                    open_directive_run_id=None,
                    updated_at=now,
                )
            )
            db.add(
                WorkQueueRun(
                    id=run_id_for_claim,
                    work_queue_id=queue.id,
                    work_queue_item_id=item.id,
                    directive_id=None,
                    outcome=held_reason,
                    created_at=now,
                )
            )
            held_settled.append(held_reason)
            continue

        # ── WQ-P4 review_until_clean STOP ORACLE (design §5.0 + §5) ──
        # The claim above flipped this item to 'active' and set
        # open_directive_run_id but NOT open_directive_id (no lease is open
        # yet). For STOP / WAITING we settle the item WITHOUT emitting a
        # directive (release the run-id, no attempts bump). For REVIEWER'S
        # TURN we fall through to the generic emission below (post_review).
        if queue.mode == "review_until_clean":
            verb = await _review_turn(db, queue, item, ticket, now=now)
            if verb != "reviewer_turn":
                # STOP (done) or WAITING — recorded inside _review_turn. No
                # directive emitted this wake for this item.
                review_settled.append(verb)
                continue
            # else: reviewer's turn — emit a post_review directive (the
            # generic path below stamps open_directive_id + builds the
            # directive with intent='post_review').

        # ── Review Loop D2 — budgets / round cap gate NEW work ──
        # Before emitting a fresh directive (a new worker start or review
        # round), read the ticket's budget. On a hit, park the item for a
        # human and notify; no directive, no attempts bump, lease released.
        from sessionfs.server.services.loop_budget import budget_status

        budget_status_result = await budget_status(db, ticket)
        if budget_status_result.exceeded:
            await db.execute(
                update(WorkQueueItem)
                .where(WorkQueueItem.id == item.id)
                .values(
                    item_status=_NEEDS_HUMAN_STATUS,
                    open_directive_run_id=None,
                    next_eligible_at=None,
                    updated_at=now,
                )
            )
            db.add(
                WorkQueueRun(
                    id=run_id_for_claim,
                    work_queue_id=queue.id,
                    work_queue_item_id=item.id,
                    directive_id=None,
                    outcome="needs_human",
                    created_at=now,
                )
            )
            await _notify_budget_hit(
                db,
                queue,
                ticket,
                budget_status_result,
                actor_type=actor_type,
                service_key_name=service_key_name,
            )
            needs_human_settled.append(item.id)
            continue

        directive_id = _new_directive_id()
        # SEEN cursor advances to the newest comment we are about to SHOW —
        # never the ACKED cursor (that moves only at settle).
        delta_rows = await _comment_delta(
            db,
            ticket_id=item.ticket_id,
            since=item.last_acked_comment_at,
            since_id=item.last_acked_comment_id,
            project=await _queue_project(db, queue),
        )
        newest = delta_rows[-1] if delta_rows else None
        await db.execute(
            update(WorkQueueItem)
            .where(WorkQueueItem.id == item.id)
            .values(
                open_directive_id=directive_id,
                open_directive_run_id=run_id_for_claim,
                last_seen_comment_at=(
                    newest.created_at if newest else item.last_seen_comment_at
                ),
                last_seen_comment_id=(
                    newest.id if newest else item.last_seen_comment_id
                ),
                # EMITTED directive — counts toward max_attempts (§9.1).
                attempts=WorkQueueItem.attempts + 1,
                updated_at=now,
            )
        )
        db.add(
            WorkQueueRun(
                id=run_id_for_claim,
                work_queue_id=queue.id,
                work_queue_item_id=item.id,
                directive_id=directive_id,
                outcome=None,  # settled by complete_work_queue_step
                created_at=now,
            )
        )
        # Refresh the in-memory item so _build_directive sees the new cursor.
        item.open_directive_id = directive_id
        item.open_directive_run_id = run_id_for_claim
        directives.append(
            await _build_directive(
                db, queue, item, ticket, directive_id, run_id_for_claim
            )
        )
        claimed += 1

    if not directives:
        # WQ-P4 — if review mode already settled item(s) this wake (STOP /
        # WAITING), those verbs each recorded their own run row, so do NOT
        # add a redundant noop. Report the outcome from the work done.
        if review_settled:
            # Recompute the open set AFTER the in-memory mutations flush.
            await db.flush()
            total_open = (
                await db.execute(
                    select(func.count(WorkQueueItem.id)).where(
                        WorkQueueItem.work_queue_id == queue.id,
                        WorkQueueItem.item_status.in_(
                            (
                                "pending",
                                "active",
                                _WAITING_STATUS,
                                _NEEDS_HUMAN_STATUS,
                                _STOPPED_STATUS,
                            )
                        ),
                    )
                )
            ).scalar_one()
            if int(total_open) == 0:
                # Every item reached strict VERIFIED-CLEAN → loop done.
                return StepResult(
                    status="stopped",
                    reason="queue_empty",
                )
            # At least one item is parked waiting on the implementer.
            return StepResult(
                status="idle",
                reason="waiting_implementation",
            )
        if held_settled:
            # Each held item already recorded its own noop run (with reason).
            return StepResult(status="idle", reason=held_settled[0])
        if needs_human_settled:
            # Each budget/round-cap hit already recorded its own run row
            # (outcome=needs_human) + notification; report the park.
            return StepResult(status="idle", reason="needs_human")

        # Nothing eligible. Record a no-op wake so cadence advances + the loop
        # is observable; report stop when the queue is genuinely empty.
        db.add(
            WorkQueueRun(
                id=work_queue_run_id,
                work_queue_id=queue.id,
                work_queue_item_id=None,
                directive_id=None,
                outcome="noop",
                created_at=now,
            )
        )
        total_open = (
            await db.execute(
                select(func.count(WorkQueueItem.id)).where(
                    WorkQueueItem.work_queue_id == queue.id,
                    WorkQueueItem.item_status.in_(
                        (
                            "pending",
                            "active",
                            _WAITING_STATUS,
                            _NEEDS_HUMAN_STATUS,
                            _STOPPED_STATUS,
                        )
                    ),
                )
            )
        ).scalar_one()
        if int(total_open) == 0:
            return StepResult(
                status="stopped",
                work_queue_run_id=work_queue_run_id,
                reason="queue_empty",
            )
        return StepResult(
            status="idle",
            work_queue_run_id=work_queue_run_id,
            reason="no_eligible_items",
        )

    return StepResult(
        status="ok",
        work_queue_run_id=work_queue_run_id,
        directives=directives,
    )


async def post_server_verdict(
    db: AsyncSession,
    *,
    queue: WorkQueue,
    ticket_id: str,
    verdict_content: str,
    reviewed_commit: str | None,
    actor_user_id: str | None,
    actor_org_id: str | None,
    actor_service_key_id: str | None,
    actor_type: str | None,
    service_key_name: str | None,
    now: datetime,
    reviewer_persona: str | None = None,
) -> tuple[TicketComment, list[str]]:
    """Create the server-derived reviewer verdict comment for a queue.

    ``reviewer_persona`` overrides the queue's persona for a workflow
    review step (server-derived from the template pin, never a body field).

    Shared by the directive settle path and the loop round endpoint so trust
    NEVER comes from a request body: ``author_persona`` is the queue's
    reviewer persona and ``verdict_trusted`` is computed from the
    authenticated actor against the trusted_reviewers registry.
    """
    # Fail LOUD and BEFORE any write: a review outcome's verdict_content
    # must carry a header the review-state oracle parses, or the trusted
    # comment we create would be silently ignored by compute_review_state
    # and the review_until_clean loop could never stop. Reject an
    # unparseable header instead of persisting a dead verdict.
    if verdict_from_header(verdict_content) is None:
        raise StepEngineError(
            "verdict_header_unparseable",
            "verdict_content must carry a review verdict header of the "
            "form '<Reviewer> R<N> review on <ticket_id>: "
            "VERIFIED-CLEAN|CHANGES REQUESTED|NO CHANGES NEEDED|APPROVED'. "
            "The header is what the review-state oracle parses to close "
            "the loop.",
            http_status=422,
        )
    # Review Loop B2 — the verdict may be bound to the exact commit the
    # reviewer read. Reject a malformed commit loudly before any write;
    # readiness later compares this string to the current head exactly.
    if reviewed_commit is not None and not _REVIEWED_COMMIT_RE.fullmatch(
        reviewed_commit
    ):
        raise StepEngineError(
            "reviewed_commit_invalid",
            "reviewed_commit must be a full commit id (40 or 64 lowercase "
            "hex chars) of the commit the reviewer reviewed.",
            http_status=422,
        )
    # The verdict's author identity is server-derived from queue config.
    reviewer_persona = reviewer_persona or queue.assigned_persona or "codex-reviewer"
    # Trust is derived from the AUTHENTICATED actor — never the body.
    from sessionfs.server.routes.tickets import (
        is_registered_trusted_reviewer,
    )

    verdict_trusted = False
    if actor_user_id is not None:
        verdict_trusted = await is_registered_trusted_reviewer(
            db,
            project_id=queue.project_id,
            org_id=actor_org_id,
            user_id=actor_user_id,
            service_key_id=actor_service_key_id,
            claimed_persona=reviewer_persona,
        )
    created_comment = TicketComment(
        id=f"tc_{uuid.uuid4().hex[:16]}",
        ticket_id=ticket_id,
        author_user_id=actor_user_id or "",
        author_persona=reviewer_persona,
        content=verdict_content,
        session_id=None,
        created_at=now,
        actor_type=actor_type or "user",
        service_key_id=actor_service_key_id,
        service_key_name=service_key_name,
        verdict_trusted=verdict_trusted,
        reviewed_commit=reviewed_commit,
    )
    db.add(created_comment)
    # Flush so the new row is visible to the re-derive query below and so
    # its id can become the acked-cursor target. The caller still owns the
    # final commit.
    await db.flush()
    # Two-way Jira sync: a trusted VERIFIED-CLEAN verdict is forwarded to
    # the linked Jira issue exactly like one posted through the comment
    # route (outbox row in this transaction; best-effort, never raises).
    jira_event_ids = await _queue_verdict_for_jira(
        db,
        ticket_id=ticket_id,
        comment=created_comment,
        project_id=queue.project_id,
        actor_user_id=actor_user_id,
        actor_service_key_id=actor_service_key_id,
    )
    return created_comment, jira_event_ids


async def complete_work_queue_step(
    db: AsyncSession,
    *,
    queue: WorkQueue,
    item_id: str,
    directive_id: str,
    ticket_id: str,
    outcome: str,
    comment_id: str | None,
    agent_run_id: str | None,
    failed: bool,
    ticket_lease_epoch: int | None = None,
    agent_summary: str | None = None,
    verdict_content: str | None = None,
    reviewed_commit: str | None = None,
    actor_user_id: str | None = None,
    actor_org_id: str | None = None,
    actor_service_key_id: str | None = None,
    actor_type: str | None = None,
    service_key_name: str | None = None,
) -> CompleteResult:
    """Settle one directive — the SINGLE commit point of the loop (design §4.5).

    Order:
      1. IDEMPOTENCY — if the directive is already settled (the
         work_queue_runs row's outcome is set), return the prior outcome and do
         NOT re-apply (no double cursor advance, no double attempts).
      2. LEASE MATCH — directive_id must equal the item's open_directive_id; a
         stale/forged directive is rejected (lease stays open, re-emits next
         wake).
      3. On reported FAILURE / no-progress: increment attempts (the EMITTED
         directive was already counted at emit, so here we only apply
         backoff/failed transition), set next_eligible_at via the 2m→60m
         backoff, flip to 'failed' when attempts >= max_attempts_per_item
         (human reset required). The lease is still settled so the next wake can
         re-claim after backoff.
      4. On SUCCESS: VALIDATE the writeback landed (the claimed comment_id
         exists on the ticket; lease-epoch fenced if supplied) BEFORE advancing.
         Then advance the ACKED cursor (THE ONLY place it advances), settle the
         lease, set item_status (waiting | done), link agent_run_id, stamp the
         work_queue_runs.outcome.

    REVIEWER-VERDICT PROVENANCE (tk_3539f7761e554ed5 / design §5.0):
    `add_ticket_comment` is a generic tool with no directive/queue context, so a
    reviewer posting a verdict through it lands `author_persona=null →
    verdict_trusted=false` and can never stop a review_until_clean loop. The
    SECURE settle path closes the gap: when this is a review_until_clean directive
    (intent=post_review) and the caller supplies `verdict_content`, the SERVER
    creates the verdict comment ITSELF with fully server-derived provenance —
    `author_persona` is taken from the queue's reviewer persona
    (`queue.assigned_persona`, default 'codex-reviewer') and `verdict_trusted` is
    computed from the AUTHENTICATED actor against the trusted_reviewers registry
    (`is_registered_trusted_reviewer`). NEVER from a caller-supplied persona
    string or an assume_persona bundle. The server-created comment then feeds the
    existing server-side re-derive below (compute_review_state over
    verdict_trusted comments). Idempotency on directive_id (step 1) ensures a
    re-sent complete never double-posts the verdict.

    Caller commits the transaction.
    """
    now = datetime.now(timezone.utc)

    # Row lock (PostgreSQL) before the idempotency read: two concurrent
    # settles of one directive serialize here, and the second one then sees
    # the first one's settled run and replays instead of settling (and
    # posting the verdict) again.
    item = (
        await db.execute(
            select(WorkQueueItem)
            .where(
                WorkQueueItem.id == item_id,
                WorkQueueItem.work_queue_id == queue.id,
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if item is None:
        raise StepEngineError(
            "item_not_found",
            f"Work-queue item {item_id!r} not found in this queue.",
            http_status=404,
        )

    # (1) IDEMPOTENCY — a duplicate settle of the same directive returns the
    # prior outcome. The work_queue_runs row whose directive_id matches and
    # whose outcome is already set IS the settled record.
    settled_run = (
        await db.execute(
            select(WorkQueueRun).where(
                WorkQueueRun.work_queue_id == queue.id,
                WorkQueueRun.directive_id == directive_id,
                WorkQueueRun.outcome.is_not(None),
            )
        )
    ).scalar_one_or_none()
    if settled_run is not None:
        return CompleteResult(
            status="idempotent_replay",
            item_status=item.item_status,
            item_terminal=item.item_status in (_DONE_STATUS, _FAILED_STATUS),
            reason="directive already settled",
            attempts=item.attempts,
            next_eligible_at=item.next_eligible_at,
        )

    # (2) LEASE MATCH — the directive being settled must be the open one.
    if item.open_directive_id != directive_id:
        raise StepEngineError(
            "directive_mismatch",
            "directive_id does not match this item's open directive lease "
            "(stale or forged). The open directive re-emits on the next wake.",
            http_status=409,
        )

    # The run row that emitted this directive (to stamp its outcome).
    emit_run = (
        await db.execute(
            select(WorkQueueRun).where(
                WorkQueueRun.work_queue_id == queue.id,
                WorkQueueRun.directive_id == directive_id,
            )
        )
    ).scalar_one_or_none()

    # ── (3) FAILURE / no-progress branch ──
    if failed:
        # attempts was already incremented at emit (EMITTED directive). Apply
        # the backoff curve keyed on the post-emit attempt count, and park as
        # 'failed' when the budget is exhausted.
        max_attempts = int(queue.max_attempts_per_item or 3)
        exhausted = item.attempts >= max_attempts
        next_eligible = (
            None
            if exhausted
            else now + timedelta(seconds=_backoff_for_attempt(item.attempts))
        )
        new_status = _FAILED_STATUS if exhausted else _WAITING_STATUS
        item.item_status = new_status
        item.open_directive_id = None
        item.open_directive_run_id = None
        item.last_agent_run_id = agent_run_id or item.last_agent_run_id
        item.next_eligible_at = next_eligible
        item.updated_at = now
        if emit_run is not None:
            emit_run.outcome = "errored" if exhausted else "failed"
            if agent_run_id:
                emit_run.agent_run_id = agent_run_id
        return CompleteResult(
            status="settled",
            item_status=new_status,
            item_terminal=exhausted,
            reason="exhausted" if exhausted else "backoff",
            attempts=item.attempts,
            next_eligible_at=next_eligible,
        )

    # ── (4) SUCCESS branch ──
    jira_event_ids: list[str] = []

    # (4a) SERVER-CREATED REVIEWER VERDICT (tk_3539f7761e554ed5 / design §5.0).
    # When a review_until_clean directive (intent=post_review) settles with a
    # caller-supplied verdict_content, the SERVER creates the verdict comment
    # ITSELF so its provenance is fully server-derived: author_persona comes from
    # the queue's reviewer persona (NOT caller input), and verdict_trusted is
    # computed from the AUTHENTICATED actor against the trusted_reviewers
    # registry (NEVER from any caller-supplied persona / assume_persona bundle).
    # This is the ONLY path that can mint a trusted verdict for the loop. The
    # created comment then feeds the existing re-derive below. Idempotency on
    # directive_id (step 1) means a re-sent complete never double-posts it.
    if (
        queue.mode == "review_until_clean"
        and verdict_content is not None
        and verdict_content.strip()
    ):
        created_comment, jira_event_ids = await post_server_verdict(
            db,
            queue=queue,
            ticket_id=ticket_id,
            verdict_content=verdict_content,
            reviewed_commit=reviewed_commit,
            actor_user_id=actor_user_id,
            actor_org_id=actor_org_id,
            actor_service_key_id=actor_service_key_id,
            actor_type=actor_type,
            service_key_name=service_key_name,
            now=now,
        )
        # The server-created verdict IS the writeback for this settle.
        comment_id = created_comment.id

    # ── (4b) Validate the writeback landed ──
    acked_comment: TicketComment | None = None
    if comment_id:
        cstmt = select(TicketComment).where(
            TicketComment.id == comment_id,
            TicketComment.ticket_id == ticket_id,
        )
        acked_comment = (await db.execute(cstmt)).scalar_one_or_none()
        if acked_comment is None:
            # The claimed writeback does not exist on this ticket → reject.
            # Lease stays OPEN so the directive re-emits next wake.
            raise StepEngineError(
                "writeback_not_found",
                "The claimed comment_id does not exist on this ticket — the "
                "writeback did not land. The directive re-emits next wake.",
                http_status=422,
            )

    # Lease fence (defense in depth — the comment write itself was already
    # lease-fenced at routes/tickets.py). When supplied, the ticket epoch must
    # still match.
    if ticket_lease_epoch is not None:
        cur_epoch = (
            await db.execute(
                select(Ticket.lease_epoch).where(
                    Ticket.id == ticket_id,
                    Ticket.project_id == queue.project_id,
                )
            )
        ).scalar_one_or_none()
        if cur_epoch is not None and cur_epoch != ticket_lease_epoch:
            raise StepEngineError(
                "stale_lease_epoch",
                "Ticket lease_epoch advanced since the directive was emitted. "
                "Re-run the step.",
                http_status=409,
            )

    # Advance the ACKED cursor — THE ONLY place it advances. Move it to the
    # newest comment the directive showed (the validated writeback, or the
    # already-known SEEN floor when no comment was claimed).
    if acked_comment is not None:
        item.last_acked_comment_at = acked_comment.created_at
        item.last_acked_comment_id = acked_comment.id
    elif item.last_seen_comment_id is not None:
        item.last_acked_comment_at = item.last_seen_comment_at
        item.last_acked_comment_id = item.last_seen_comment_id

    # Settle the lease + set the queue-view status.
    #
    # WQ-P4 (design §4.5 / §5.0): for review_until_clean the AGENT'S outcome is
    # only a HINT — never the authority for closure. The server RE-DERIVES
    # review state over TRUSTED comments only and marks the item `done` ONLY on
    # a STRICT literal VERIFIED-CLEAN with no open findings. The agent cannot
    # declare the item done by asserting outcome='done'; a forged trusted-false
    # verdict can never close it.
    #
    # Review Loop B2 / G9 (docs/design/review-loop-r3.md §4, §7):
    # implement_until_done also re-derives review_state server-side. The
    # implementer's own "done" is NEVER a close. The server records implementer
    # identity at settle, then checks whether a trusted VERIFIED-CLEAN exists
    # from a DIFFERENT identity. Self-review is rejected (identity match);
    # unknown implementer → fail-closed. auto_close_review_kind stamps the CEO
    # condition-(a) marker.
    auto_close_kind: str | None = None
    if queue.mode == "review_until_clean":
        review_comments, truncated = await _review_comments_for_oracle(
            db, ticket_id=ticket_id
        )
        rs_settle = compute_review_state(review_comments)
        terminal = (
            not truncated
            and rs_settle is not None
            and rs_settle.last_verdict_is_strict_verified_clean
            and not rs_settle.open_findings
        )
    elif queue.mode == "implement_until_done":
        # Review Loop B2 / G9 (docs/design/review-loop-r3.md §4, §7): EVERY
        # implement_until_done item closes ONLY on a trusted strict
        # VERIFIED-CLEAN from a DIFFERENT identity — resident or not. The
        # implementer's claimed outcome is never the authority for closure; the
        # server re-derives review state over TRUSTED comments only and records
        # the implementer identity at first settle, then enforces self-review /
        # unknown-implementer / stale-verdict checks. This closes the pre-B2
        # bypass where a non-resident implement item settled 'done' on the
        # agent's own asserted outcome.
        # F1: record implementer identity at first settle — but never
        # overwrite a recorded identity on a later settle. A later actor
        # settling the same item is not the implementer; replacing the
        # identity here would let that later actor's clean verdict close the
        # item despite the original implementer being a different identity.
        if (
            item.implementer_service_key_id is None
            and item.implementer_user_id is None
        ):
            item.implementer_service_key_id = actor_service_key_id
            if actor_user_id:
                item.implementer_user_id = actor_user_id

        # Re-derive review_state over trusted comments (same as review mode).
        review_comments, truncated = await _review_comments_for_oracle(
            db, ticket_id=ticket_id
        )
        rs_settle = compute_review_state(review_comments)
        review_clean = (
            not truncated
            and rs_settle is not None
            and rs_settle.last_verdict_is_strict_verified_clean
            and not rs_settle.open_findings
        )

        if review_clean:
            # Look up the closing verdict's identity from the comment that
            # produced the STRICT clean verdict — NOT last_review_comment_id.
            # last_review_comment_id is the most-recent review comment, which
            # can be a later trusted NON-verdict note; using it lets an
            # implementer post its own VERIFIED-CLEAN and then have any other
            # trusted key post a note, defeating the self-review check
            # (self-review bypass). Bind identity to the actual clean round.
            closing_svc_key: str | None = None
            closing_usr: str | None = None
            clean_comment_id: str | None = None
            if rs_settle is not None:
                for _rnd in reversed(rs_settle.rounds):
                    if _rnd.is_strict_verified_clean:
                        clean_comment_id = _rnd.comment_id
                        break
            if clean_comment_id is not None:
                closing_comment = (
                    await db.execute(
                        select(TicketComment).where(
                            TicketComment.id == clean_comment_id,
                            TicketComment.ticket_id == ticket_id,
                        )
                    )
                ).scalar_one_or_none()
                if closing_comment is not None:
                    closing_svc_key = closing_comment.service_key_id or None
                    closing_usr = (
                        closing_comment.author_user_id or None
                        if closing_comment.author_user_id
                        else None
                    )

            # F1(c): reject auto-close on identity match (self-review).
            impl_svc = item.implementer_service_key_id
            impl_usr = item.implementer_user_id
            # Identity comparison mirrors compute_merge_readiness: when BOTH
            # identities are service keys, they are the same identity if their
            # ids match OR the same user minted both keys; an unresolvable
            # minter fails closed (self-review). A key/human pair is the same
            # identity when the human is in the key's identity set.
            if closing_svc_key and closing_svc_key == impl_svc:
                self_close = True
            elif closing_svc_key or impl_svc:
                from sessionfs.server.services.review_state import (
                    load_key_minters,
                )

                key_ids = [k for k in (closing_svc_key, impl_svc) if k]
                minters = await load_key_minters(
                    db,
                    [
                        {"verdict_trusted": True, "service_key_id": k}
                        for k in key_ids
                    ],
                    [],
                )
                closing_minter = (
                    minters.get(closing_svc_key) if closing_svc_key else None
                )
                impl_minter = minters.get(impl_svc) if impl_svc else None
                if closing_svc_key and impl_svc:
                    self_close = (
                        closing_minter is None
                        or impl_minter is None
                        or bool(closing_minter & impl_minter)
                    )
                elif closing_svc_key:
                    # Key reviewer vs human implementer: the human may be
                    # anyone in the key's identity set.
                    self_close = closing_minter is None or bool(
                        impl_usr and impl_usr in closing_minter
                    )
                else:
                    # Human reviewer vs key implementer.
                    self_close = impl_minter is None or bool(
                        closing_usr
                        and (
                            closing_usr in impl_minter
                            or closing_usr == impl_usr
                        )
                    )
            else:
                self_close = bool(
                    closing_usr and impl_usr and closing_usr == impl_usr
                )

            # A resident key rebind moves the recorded implementer key to the
            # new key; the keys it moved away from stay part of the identity
            # (tk_5d2a48eed3ab4446 #1). Same pairing rules as above; an
            # unresolvable prior key fails closed.
            if not self_close:
                from sessionfs.server.services.review_state import (
                    load_key_minters,
                    prior_implementer_keys,
                )

                prior_keys = [
                    k
                    for k in prior_implementer_keys(
                        item.prior_implementer_service_key_ids
                    )
                    if k != impl_svc
                ]
                if prior_keys:
                    if closing_svc_key and closing_svc_key in prior_keys:
                        self_close = True
                    else:
                        lookup = [
                            {"verdict_trusted": True, "service_key_id": k}
                            for k in [*prior_keys, closing_svc_key]
                            if k
                        ]
                        prior_minters = await load_key_minters(db, lookup, [])
                        closing_set = (
                            prior_minters.get(closing_svc_key)
                            if closing_svc_key
                            else None
                        )
                        for k in prior_keys:
                            minter = prior_minters.get(k)
                            if minter is None:
                                self_close = True
                            elif closing_svc_key:
                                if closing_set is None or minter & closing_set:
                                    self_close = True
                            elif closing_usr is None or closing_usr in minter:
                                self_close = True
                            if self_close:
                                break

            # F1(d): fail-closed — no auto-close when implementer unknown.
            impl_unknown = not impl_svc and not impl_usr

            # P1: the closing clean verdict must POSTDATE the implementer's work
            # on this ticket — a stale VERIFIED-CLEAN from a PRIOR review cycle
            # must not auto-close the resident's NEW work on first settle. Use
            # the implementer's latest comment (its writeback) as the work
            # marker; fail closed if the implementer has written nothing yet, or
            # the clean verdict predates that writeback.
            stale_verdict = True
            if closing_comment is not None and not impl_unknown:
                if impl_svc:
                    impl_latest_at = await db.scalar(
                        select(func.max(TicketComment.created_at)).where(
                            TicketComment.ticket_id == ticket_id,
                            TicketComment.service_key_id == impl_svc,
                        )
                    )
                else:
                    impl_latest_at = await db.scalar(
                        select(func.max(TicketComment.created_at)).where(
                            TicketComment.ticket_id == ticket_id,
                            TicketComment.author_user_id == impl_usr,
                        )
                    )
                # SQLite returns `func.max(created_at)` naive while the
                # closing comment may be the identity-mapped instance still
                # carrying tzinfo — normalize both to aware before comparing.
                if impl_latest_at is not None and impl_latest_at.tzinfo is None:
                    impl_latest_at = impl_latest_at.replace(tzinfo=timezone.utc)
                closing_at = closing_comment.created_at
                if closing_at.tzinfo is None:
                    closing_at = closing_at.replace(tzinfo=timezone.utc)
                stale_verdict = impl_latest_at is None or closing_at <= impl_latest_at

            if self_close or impl_unknown or stale_verdict:
                terminal = False
            else:
                terminal = True
                # Record closing identity.
                item.closed_by_service_key_id = closing_svc_key
                item.closed_by_user_id = closing_usr
                # CEO condition-(a) marker.
                if closing_svc_key:
                    auto_close_kind = "resident_trusted"
                else:
                    auto_close_kind = "human"
        else:
            terminal = False
    else:
        terminal = outcome in ("completed_ticket", "done", "resolved")
    new_status = _DONE_STATUS if terminal else _WAITING_STATUS
    item.item_status = new_status
    item.open_directive_id = None
    item.open_directive_run_id = None
    item.last_agent_run_id = agent_run_id or item.last_agent_run_id
    if auto_close_kind is not None:
        item.auto_close_review_kind = auto_close_kind
    # A productive settle resets the no-progress backoff. The item becomes
    # eligible again immediately (waiting) or terminal (done).
    item.next_eligible_at = None
    if not terminal:
        # Reset attempts on real progress so a long, productive multi-round
        # loop is not parked as failed (attempts count CONSECUTIVE no-progress).
        item.attempts = 0
    item.updated_at = now

    if emit_run is not None:
        emit_run.outcome = outcome or ("completed_ticket" if terminal else "posted_progress")
        if agent_run_id:
            emit_run.agent_run_id = agent_run_id

    return CompleteResult(
        status="settled",
        item_status=new_status,
        item_terminal=terminal,
        attempts=item.attempts,
        next_eligible_at=item.next_eligible_at,
        jira_event_ids=jira_event_ids,
    )


async def _queue_verdict_for_jira(
    db: AsyncSession,
    *,
    ticket_id: str,
    comment: TicketComment,
    project_id: str,
    actor_user_id: str | None,
    actor_service_key_id: str | None,
) -> list[str]:
    """Queue a trusted VERIFIED-CLEAN verdict for the linked Jira issue.

    Same rules as the comment route: only a trusted verdict whose structured
    header parses as VERIFIED-CLEAN, only for an actor that may drive Jira (a
    service key inside its boundary, or a user with edit standing). Never
    raises — a failure here must not fail the settle.
    """
    try:
        if not comment.verdict_trusted:
            return []
        from sessionfs.server.services import jira_sync
        from sessionfs.server.services.review_state import VERDICT_CLEAN
        from sessionfs.server.services.ticket_watchers import parse_verdict

        if parse_verdict(comment.content or "") != VERDICT_CLEAN:
            return []
        if actor_service_key_id is None:
            from sessionfs.server.auth.project_access import user_can_edit_project
            from sessionfs.server.db.models import Project

            project = await db.get(Project, project_id)
            if (
                project is None
                or actor_user_id is None
                or not await user_can_edit_project(db, actor_user_id, project)
            ):
                return []
        ticket = await db.get(Ticket, ticket_id)
        if ticket is None:
            return []
        return await jira_sync.enqueue_comment(
            db, ticket, comment.id, reason="verified_clean"
        )
    except Exception:  # noqa: BLE001 — best-effort side channel
        return []
