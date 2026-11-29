"""Review Loop R3 — loop start + status (Brief D1).

``POST /api/v1/projects/{p}/loops`` turns an issue into (or creates) a loop
parent and files one child task per brief under it, then stands up a
``review_until_clean`` work queue for the reviewer persona. ``GET …/loops``
and ``GET …/loops/{id}`` roll the stored records up into the shape
``dashboard/src/api/reviewLoop.ts`` expects (children with status, branch,
head, rounds, harm, tokens/dollars, budget, needs_human, readiness).

Design: docs/design/review-loop-r3.md §4–§6.
"""

from __future__ import annotations

import json
import math
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field, StrictInt, field_validator, model_validator
from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from sessionfs.server.api_contract import StrictRequestModel
from sessionfs.server.auth.dependencies import (
    AuthContext,
    assert_service_key_can_access_project,
    get_current_user,
    require_scope,
)
from sessionfs.server.auth.project_access import (
    load_project_for_editor,
    user_can_access_project,
    user_can_view_spend_dollars,
    user_is_project_admin,
)
from sessionfs.server.db.engine import get_db
from sessionfs.server.db.timeouts import bound_heavy_reads
from sessionfs.server.db.models import (
    AgentRun,
    LoopChecklistItem,
    LoopFindingDismissal,
    Project,
    Ticket,
    TrustedReviewer,
    User,
    WorkQueue,
    WorkQueueItem,
    WorkQueueRun,
)
from sessionfs.server.routes.knowledge import _get_project_for_editor
from sessionfs.server.routes.loop_checklist import _sanitize_text
from sessionfs.server.routes.tickets import (
    TicketUpdate,
    _actor_fields,
    _record_create_events,
    _viewer_sees_emails,
    mask_verdict_reviewer,
)
from sessionfs.server.services import ticket_watchers
from sessionfs.server.services.loop_budget import ImplementerProgress, implementer_progress
from sessionfs.server.services.loops import load_loops
from sessionfs.server.services.review_loop import decode_findings
from sessionfs.server.services.scope_locks import lock_project_scope_authorized
from sessionfs.server.services.ticket_events import record_ticket_event
from sessionfs.server.services.ticket_writes import (
    apply_ticket_update,
    authorize_ticket_edit,
    resolve_persona_name,
)
from sessionfs.server.tier_gate import UserContext, check_project_feature, get_user_context

router = APIRouter(prefix="/api/v1/projects", tags=["loops"])


# review_until_clean queues stop when every item has a clean verdict.
_STOP_ALL_CLEAN = "all_clean"

# Loop routes share one 404 body for every miss (unknown project, loop,
# child, or queue item) so ids can't be probed (review checklist #2).
_LOOP_NOT_FOUND = "Loop not found"

# Stop/resume (Review Loop A1) response messages — plain English, no ids.
_STOP_MESSAGE = (
    "Loop stopped. The ticket and the branch are kept, and the ticket is now "
    "assigned to you. Nothing was merged."
)
_RESUME_MESSAGE = "Loop resumed. The ticket is back in its prior state."


class LoopTicketSpec(BaseModel):
    # A brand-new child needs a title; an adopted child is named by
    # ``existing_ticket_id`` and ignores the title/description/criteria.
    title: str | None = None
    description: str = ""
    acceptance_criteria: list[str] = []
    existing_ticket_id: str | None = None

    @field_validator("title")
    @classmethod
    def _title_shape(cls, v: str | None) -> str | None:
        if v is None:
            return None
        v = v.strip()
        if not v:
            raise ValueError("title is required when existing_ticket_id is not set")
        if len(v) > 200:
            raise ValueError("title must be 200 characters or fewer")
        return v

    @field_validator("existing_ticket_id")
    @classmethod
    def _existing_ticket_shape(cls, v: str | None) -> str | None:
        if v is None:
            return None
        v = v.strip()
        return v or None

    @model_validator(mode="after")
    def _title_or_existing(self) -> "LoopTicketSpec":
        if self.existing_ticket_id is None and not (self.title or "").strip():
            raise ValueError(
                "title is required when existing_ticket_id is not set"
            )
        return self

    @field_validator("description")
    @classmethod
    def _description_shape(cls, v: str) -> str:
        if len(v) > 20000:
            raise ValueError("description must be 20000 characters or fewer")
        return v

    @field_validator("acceptance_criteria")
    @classmethod
    def _criteria_shape(cls, v: list[str]) -> list[str]:
        if len(v) > 50:
            raise ValueError("acceptance_criteria must have 50 items or fewer")
        for criterion in v:
            if len(criterion) > 1000:
                raise ValueError(
                    "each acceptance criterion must be 1000 characters or fewer"
                )
        return v


class LoopCreate(BaseModel):
    title: str = ""
    description: str = ""
    # The issue to adopt as the loop parent. ``ticket_id`` is accepted as an
    # alias so loop create and workflow start (which calls it ``ticket_id``)
    # take the same body (tk_3855ef8b11f94ee2). Sending both with different
    # values is a 422, never a silent pick.
    from_ticket_id: str | None = None
    ticket_id: str | None = Field(
        None,
        description="Alias of from_ticket_id (same meaning as on workflow start).",
    )
    tickets: list[LoopTicketSpec] = Field(min_length=1, max_length=50)
    reviewer_persona: str
    # The persona every child is assigned to as its writer (redesign item:
    # name the writer). Optional — when unset, children are filed unassigned.
    implementer_persona: str | None = None
    token_budget: StrictInt | None = Field(None, ge=1)
    cost_budget_usd: float | None = Field(None, gt=0)
    # No default — the caller must opt in to capping review rounds.
    max_review_rounds: StrictInt | None = Field(None, ge=1)

    @field_validator("reviewer_persona")
    @classmethod
    def _persona_shape(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("reviewer_persona is required")
        if len(v) > 50:
            raise ValueError("reviewer_persona must be 50 characters or fewer")
        return v

    @field_validator("implementer_persona")
    @classmethod
    def _implementer_shape(cls, v: str | None) -> str | None:
        if v is None:
            return None
        v = v.strip()
        if not v:
            return None
        if len(v) > 50:
            raise ValueError("implementer_persona must be 50 characters or fewer")
        return v

    @field_validator("title")
    @classmethod
    def _title_shape(cls, v: str) -> str:
        v = v.strip()
        if len(v) > 200:
            raise ValueError("title must be 200 characters or fewer")
        return v

    @field_validator("description")
    @classmethod
    def _description_shape(cls, v: str) -> str:
        if len(v) > 20000:
            raise ValueError("description must be 20000 characters or fewer")
        return v

    @field_validator("cost_budget_usd", mode="before")
    @classmethod
    def _reject_bool_cost(cls, v: Any) -> Any:
        # ``bool`` is a subclass of ``int`` in Python; a ``true`` would
        # otherwise coerce to 1.0 and slip past ``gt=0``.
        if isinstance(v, bool):
            raise ValueError("cost_budget_usd must be a finite number, not a boolean")
        return v

    @field_validator("cost_budget_usd")
    @classmethod
    def _finite_cost(cls, v: float | None) -> float | None:
        if v is not None and not math.isfinite(v):
            raise ValueError("cost_budget_usd must be a finite number")
        return v

    @field_validator("from_ticket_id", "ticket_id")
    @classmethod
    def _blank_ticket_is_none(cls, v: str | None) -> str | None:
        if v is None:
            return None
        v = v.strip()
        return v or None

    @model_validator(mode="after")
    def _reconcile_ticket_alias(self) -> "LoopCreate":
        if self.ticket_id is not None:
            if self.from_ticket_id is not None and self.from_ticket_id != self.ticket_id:
                raise ValueError(
                    "from_ticket_id and ticket_id are the same field (the issue to "
                    "adopt as the loop parent) but were sent with different values; "
                    "send only one of them"
                )
            self.from_ticket_id = self.ticket_id
        self.ticket_id = self.from_ticket_id
        return self


class LoopUpdate(BaseModel):
    """Patch body for ``PATCH …/loops/{id}``.

    Only fields present in the request are changed. An explicit ``null`` clears
    that budget cap; a field that is absent is left untouched.
    """

    token_budget: StrictInt | None = Field(None, ge=1)
    max_review_rounds: StrictInt | None = Field(None, ge=1)
    cost_budget_usd: float | None = Field(None, gt=0)

    @field_validator("cost_budget_usd", mode="before")
    @classmethod
    def _reject_bool_cost(cls, v: Any) -> Any:
        # ``bool`` is a subclass of ``int`` in Python; a ``true`` would
        # otherwise coerce to 1.0 and slip past ``gt=0``.
        if isinstance(v, bool):
            raise ValueError("cost_budget_usd must be a finite number, not a boolean")
        return v

    @field_validator("cost_budget_usd")
    @classmethod
    def _finite_cost(cls, v: float | None) -> float | None:
        if v is not None and not math.isfinite(v):
            raise ValueError("cost_budget_usd must be a finite number")
        return v


def _load_loop_config(raw: str | None) -> dict[str, Any]:
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


async def _active_checklist_items(
    db: AsyncSession, project_id: str
) -> list[dict[str, str]]:
    """Active ``loop_checklist_items`` for the briefs' "Known traps" section."""
    rows = (
        await db.execute(
            select(LoopChecklistItem.title, LoopChecklistItem.check_text)
            .where(
                LoopChecklistItem.project_id == project_id,
                LoopChecklistItem.status == "active",
            )
            .order_by(LoopChecklistItem.slug)
        )
    ).all()
    return [{"title": title, "check": check} for title, check in rows]


def _render_brief(
    *,
    description: str,
    acceptance_criteria: list[str],
    checklist_items: list[dict[str, str]],
) -> str:
    sections: list[str] = []
    if description.strip():
        sections.append(description.strip())
    if acceptance_criteria:
        sections.append(
            "## Acceptance criteria\n" + "\n".join(f"- {c}" for c in acceptance_criteria)
        )
    if checklist_items:
        sections.append(
            "## Known traps\n"
            + "\n".join(
                f"- **{item['title']}** — {item['check']}" for item in checklist_items
            )
        )
    return "\n\n".join(sections)


async def _reviewer_is_trusted(
    db: AsyncSession, project: Project, reviewer_persona: str
) -> bool:
    """True iff an ACTIVE trusted_reviewers row exists for ``reviewer_persona``
    scoped to the project OR org-wide for the project's org (identity-agnostic
    — this answers "is anyone registered to review as this persona here")."""
    scope_clause = or_(
        TrustedReviewer.project_id == project.id,
        and_(
            TrustedReviewer.project_id.is_(None),
            TrustedReviewer.org_id == project.org_id,
        )
        if project.org_id is not None
        else False,
    )
    stmt = (
        select(TrustedReviewer.id)
        .where(
            TrustedReviewer.is_active.is_(True),
            TrustedReviewer.revoked_at.is_(None),
            TrustedReviewer.reviewer_persona == reviewer_persona,
            scope_clause,
        )
        .limit(1)
    )
    return (await db.execute(stmt)).scalar_one_or_none() is not None


def _require_loop_downstream_scopes(auth: AuthContext) -> None:
    """A service key that starts a loop files child tickets and stands up a
    work queue, so it needs those write scopes in addition to ``loops:write``
    (same downstream-scope rule as the work-queue act paths). User keys carry
    ``*`` and pass."""
    if "*" in auth.scopes:
        return
    needed = ("tickets:write", "work_queues:write")
    missing = [s for s in needed if s not in auth.scopes]
    if missing:
        raise HTTPException(
            403,
            {
                "error": "insufficient_scope",
                "required": sorted(needed),
                "current": auth.scopes,
                "message": (
                    "starting a review loop requires the downstream write "
                    f"scopes it exercises: missing {missing}."
                ),
            },
        )


async def _require_dollar_budget(db: AsyncSession, auth: AuthContext, project: Project) -> None:
    """``cost_budget_usd`` is org-admin/owner only; service keys never see
    dollars (same rule as the spend rollups)."""
    if auth.key_kind == "service":
        raise HTTPException(
            403,
            "cost_budget_usd requires org owner/admin standing; service keys "
            "cannot set a dollar budget.",
        )
    from sessionfs.server.auth.project_access import user_can_view_spend_dollars

    if not await user_can_view_spend_dollars(db, auth.user.id, project):
        raise HTTPException(
            403,
            "cost_budget_usd requires org owner/admin standing (or personal-"
            "project ownership).",
        )


async def _load_loop_ticket(db: AsyncSession, project_id: str, ticket_id: str) -> Ticket:
    ticket = (
        await db.execute(
            select(Ticket).where(
                Ticket.id == ticket_id,
                Ticket.project_id == project_id,
            )
        )
    ).scalar_one_or_none()
    if ticket is None:
        raise HTTPException(404, "Ticket not found")
    return ticket


@dataclass
class LoopChildSpec:
    """One child task of a new loop: its title, rendered brief and criteria.

    When ``existing_ticket_id`` is set, the task already exists and is adopted
    as the child instead of being created; ``title``/``brief_markdown``/
    ``acceptance_criteria`` are then ignored.
    """

    title: str
    brief_markdown: str
    acceptance_criteria: list[str] = field(default_factory=list)
    assigned_to: str | None = None
    existing_ticket_id: str | None = None


async def _load_adoptable_child(
    db: AsyncSession,
    *,
    project: Project,
    ticket_id: str,
    auth: AuthContext,
) -> Ticket:
    """Load and validate a task for adoption as a loop child.

    Every refusal is a plain 422 that never names another ticket, so a probe
    cannot tell a missing ticket from a wrong-project ticket from one the
    caller may not touch. A ticket must be a task, not done or cancelled, not
    already a child of a loop, not already in an open work queue, and one the
    caller can edit.
    """
    ticket = (
        await db.execute(
            select(Ticket).where(
                Ticket.id == ticket_id,
                Ticket.project_id == project.id,
            )
        )
    ).scalar_one_or_none()
    if ticket is None:
        raise HTTPException(422, "Ticket not found")

    if ticket.kind != "task":
        raise HTTPException(422, "Only a task can be adopted into a review loop.")
    if ticket.status in ("done", "cancelled"):
        raise HTTPException(422, "A done or cancelled ticket cannot be adopted.")
    if ticket.parent_ticket_id is not None:
        parent_is_loop = (
            await db.execute(
                select(Ticket.loop_config).where(
                    Ticket.id == ticket.parent_ticket_id
                )
            )
        ).scalar_one_or_none()
        if parent_is_loop:
            raise HTTPException(
                422, "A ticket already in a review loop cannot be adopted."
            )
    open_item = (
        await db.execute(
            select(WorkQueueItem.id)
            .where(
                WorkQueueItem.ticket_id == ticket.id,
                WorkQueueItem.item_status.in_(
                    ("pending", "active", "waiting", "needs_human", "stopped")
                ),
            )
            .limit(1)
        )
    ).first()
    if open_item is not None:
        raise HTTPException(422, "A ticket already being worked cannot be adopted.")

    # A user key must be allowed to edit the ticket it adopts (creator or
    # admin, since changing the parent is not an assignee-only change); a
    # service key's scope and boundary are the authority. Both are 422 here,
    # so "not yours" and "does not exist" stay indistinguishable.
    if auth.key_kind != "service":
        try:
            await authorize_ticket_edit(
                db, ticket=ticket, project=project, user_id=auth.user.id, fields=None
            )
        except HTTPException as exc:
            if exc.status_code == 403:
                raise HTTPException(
                    422, "You can only adopt a ticket you created or administer."
                )
            raise
    return ticket


async def _adopt_child_ticket(
    db: AsyncSession,
    *,
    child: Ticket,
    parent: Ticket,
    implementer: str | None,
    auth: AuthContext,
) -> None:
    """Make an existing task a child of the loop and assign its writer.

    The parent swap is a rowcount-guarded UPDATE (checklist #11) so a lost
    race refuses the whole start (all-or-nothing). The writer assignment is a
    plain field set plus the usual ``assigned`` timeline event (the ticket
    already exists, so there is no create event to carry it).
    """
    old_parent = child.parent_ticket_id
    parent_clause = (
        Ticket.parent_ticket_id.is_(None)
        if old_parent is None
        else Ticket.parent_ticket_id == old_parent
    )
    result = await db.execute(
        update(Ticket)
        .where(Ticket.id == child.id, parent_clause)
        .values(parent_ticket_id=parent.id)
        .execution_options(synchronize_session="fetch")
    )
    if result.rowcount != 1:
        raise HTTPException(
            422, "The ticket changed while the loop was starting; try again."
        )

    actor = _actor_fields(
        key_kind=auth.key_kind,
        user_id=auth.user.id,
        service_key_name=auth.service_key_name,
    )
    await record_ticket_event(
        db,
        child,
        "loop_child_adopted",
        field="parent_ticket_id",
        before=old_parent,
        after=parent.id,
        **actor,
    )
    if implementer is not None and child.assigned_to != implementer:
        before = child.assigned_to
        # One assignee at a time: the writer persona replaces any person or
        # contact the task was assigned to.
        child.assigned_to = implementer
        child.assigned_user_id = None
        child.assigned_contact_id = None
        await record_ticket_event(
            db,
            child,
            "assigned",
            field="assigned_to",
            before={"persona": before} if before else None,
            after={"persona": implementer},
            **actor,
        )


async def create_loop_records(
    db: AsyncSession,
    *,
    project: Project,
    auth: AuthContext,
    from_ticket_id: str | None,
    title: str,
    description: str,
    reviewer_persona: str,
    implementer_persona: str | None,
    loop_extra: dict[str, Any],
    build_children: Callable[[Ticket], list[LoopChildSpec]],
) -> tuple[Ticket, list[Ticket], WorkQueue]:
    """Create (or adopt) a loop parent, its child tasks and its review queue.

    Shared by ``start_review_loop`` and workflow start. The caller has
    already authorized the write, taken the project scope lock and
    sanitized ``title``/``description``; this flushes but never commits so
    the caller can add rows in the same transaction. ``loop_extra`` is merged
    into ``loop_config`` (budgets, ``workflow``). ``implementer_persona`` is
    the resolved writer assigned to every new or adopted child (None leaves
    children unassigned). Raises 404/422/409 like the route (unknown ticket,
    not an issue, already a loop).
    """
    if from_ticket_id is not None:
        parent = await _load_loop_ticket(db, project.id, from_ticket_id)
        if parent.kind != "issue":
            raise HTTPException(
                422,
                "from_ticket_id must reference an issue ticket (a loop parent "
                "is an issue that rolls up its child tasks).",
            )
    else:
        if not title.strip():
            raise HTTPException(
                422,
                "title is missing or blank: send a non-empty title to create a "
                "new loop issue, or send from_ticket_id (alias ticket_id) to "
                "adopt an existing issue as the loop parent",
            )
        parent = Ticket(
            id=f"tk_{uuid.uuid4().hex[:16]}",
            project_id=project.id,
            title=title.strip(),
            description=description,
            priority="medium",
            kind="issue",
            status="open",
            created_by_user_id=auth.user.id,
            actor_type=auth.actor_type,
            service_key_id=auth.service_key_id,
            service_key_name=auth.service_key_name,
        )
        db.add(parent)
        await db.flush()
        await _record_create_events(
            db, parent, auth=auth, assigned_to=None, assigned_user_id=None
        )
        # Same creator auto-subscribe as the standalone create route: the
        # creator follows the loop parent; a service key's minter is not.
        if auth.key_kind != "service":
            await ticket_watchers.subscribe_guarded(
                db, ticket_id=parent.id, user_id=auth.user.id, source="creator"
            )

    # Claim the parent atomically BEFORE any child/queue rows are created
    # (review checklist #11): the queue id is pre-assigned so loop_config can
    # be written now. The conditional UPDATE only lands while loop_config is
    # still NULL, so two concurrent adopters can't both stand up children and
    # a queue — the loser sees rowcount 0 and aborts with 409.
    queue_id = f"wq_{uuid.uuid4().hex[:16]}"
    loop_config: dict[str, Any] = {
        "queue_id": queue_id,
        "reviewer_persona": reviewer_persona,
    }
    loop_config.update(loop_extra)
    claimed = await db.execute(
        update(Ticket)
        .where(Ticket.id == parent.id, Ticket.loop_config.is_(None))
        .values(loop_config=json.dumps(loop_config))
    )
    if claimed.rowcount != 1:
        raise HTTPException(
            409, f"Ticket {parent.id!r} is already a review loop."
        )

    # Child tasks (one per spec, in order). Specs are built after the parent
    # is resolved so a caller can render briefs from it. A spec with an
    # ``existing_ticket_id`` adopts that task instead of creating one.
    children: list[Ticket] = []
    for spec in build_children(parent):
        if spec.existing_ticket_id is not None:
            child = await _load_adoptable_child(
                db,
                project=project,
                ticket_id=spec.existing_ticket_id,
                auth=auth,
            )
            await _adopt_child_ticket(
                db,
                child=child,
                parent=parent,
                implementer=implementer_persona,
                auth=auth,
            )
            children.append(child)
            continue
        child = Ticket(
            id=f"tk_{uuid.uuid4().hex[:16]}",
            project_id=project.id,
            title=spec.title,
            description=spec.brief_markdown,
            priority="medium",
            kind="task",
            parent_ticket_id=parent.id,
            acceptance_criteria=json.dumps(spec.acceptance_criteria),
            assigned_to=spec.assigned_to,
            status="open",
            created_by_user_id=auth.user.id,
            actor_type=auth.actor_type,
            service_key_id=auth.service_key_id,
            service_key_name=auth.service_key_name,
        )
        db.add(child)
        children.append(child)
        # Child tickets get the same create event and creator auto-subscribe
        # as the parent (and as the standalone ticket-create route): the
        # event shares the loop's transaction, and a service key's minter is
        # NOT auto-subscribed (the key acts on the minter's behalf).
        await _record_create_events(
            db, child, auth=auth, assigned_to=spec.assigned_to, assigned_user_id=None
        )
        if auth.key_kind != "service":
            await ticket_watchers.subscribe_guarded(
                db, ticket_id=child.id, user_id=auth.user.id, source="creator"
            )

    # review_until_clean queue for the reviewer persona over the children.
    # Reuses the queue_id recorded in loop_config at claim time.
    queue = WorkQueue(
        id=queue_id,
        project_id=project.id,
        name=f"Review loop {parent.id}",
        mode="review_until_clean",
        assigned_persona=reviewer_persona,
        selector=json.dumps({"ticket_ids": [c.id for c in children]}),
        auto_adopt=True,
        max_adopt_per_wake=5,
        stop_condition=_STOP_ALL_CLEAN,
        cadence_seconds=300,
        max_tickets_per_run=1,
        max_attempts_per_item=3,
        status="active",
        lease_epoch=0,
        created_by_user_id=auth.user.id,
        actor_type=auth.actor_type,
        service_key_id=auth.service_key_id,
        service_key_name=auth.service_key_name,
    )
    db.add(queue)
    await db.flush()
    for child in children:
        db.add(
            WorkQueueItem(
                id=f"wqi_{uuid.uuid4().hex[:16]}",
                work_queue_id=queue.id,
                ticket_id=child.id,
                item_status="pending",
                attempts=0,
            )
        )

    return parent, children, queue


@router.post("/{project_id}/loops", status_code=201)
async def start_review_loop(
    project_id: str,
    body: LoopCreate,
    auth: AuthContext = Depends(require_scope("loops:write")),
    ctx: UserContext = Depends(get_user_context),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Start (or adopt) a review loop.

    Editor-gated: user keys need editor standing; service keys need the
    ``loops:write`` scope and their org/allowlist boundary (enforced below).
    ``from_ticket_id`` adopts an existing ISSUE as the loop parent; otherwise
    a new issue is created from ``title``.
    """
    project = await _get_project_for_editor(project_id, db, auth)
    await assert_service_key_can_access_project(db, auth, project)
    _require_loop_downstream_scopes(auth)
    await check_project_feature(ctx, "review_loop", project, db)
    # GH #70 — serialize with project merge / persona-delete guards, then
    # re-authorize against the re-read project (same as ticket create).
    await lock_project_scope_authorized(
        db, project, auth=auth, ctx=ctx, feature="review_loop"
    )

    if body.cost_budget_usd is not None:
        await _require_dollar_budget(db, auth, project)

    # Text hygiene (review checklist #7): strip NULs/lone surrogates and
    # redact secrets before anything is stored or rendered into a brief.
    body.title = _sanitize_text(body.title)
    body.description = _sanitize_text(body.description)

    # Name the writer (redesign item): resolve the implementer to an active
    # persona, and refuse a writer that is the same persona as the reviewer.
    implementer: str | None = None
    if body.implementer_persona:
        from sessionfs.server.services.personas import visible_persona_org_id_for_auth

        org_id = await visible_persona_org_id_for_auth(db, project, auth)
        implementer = await resolve_persona_name(
            db, project.id, body.implementer_persona, org_id=org_id
        )
        if implementer is None:
            raise HTTPException(
                422,
                {
                    "error": "implementer_not_found",
                    "message": "The writer persona is not active in this project.",
                },
            )
        if implementer.lower() == body.reviewer_persona.lower():
            raise HTTPException(
                422,
                {
                    "error": "same_agent",
                    "message": "The writer and the reviewer must be different agents.",
                },
            )

    checklist_items = await _active_checklist_items(db, project_id)

    def _children(_parent: Ticket) -> list[LoopChildSpec]:
        specs: list[LoopChildSpec] = []
        for spec in body.tickets:
            spec.title = _sanitize_text(spec.title or "")
            spec.description = _sanitize_text(spec.description)
            spec.acceptance_criteria = [
                _sanitize_text(c) for c in spec.acceptance_criteria
            ]
            specs.append(
                LoopChildSpec(
                    title=spec.title or "",
                    brief_markdown=_render_brief(
                        description=spec.description,
                        acceptance_criteria=spec.acceptance_criteria,
                        checklist_items=checklist_items,
                    ),
                    acceptance_criteria=spec.acceptance_criteria,
                    assigned_to=implementer,
                    existing_ticket_id=spec.existing_ticket_id,
                )
            )
        return specs

    budgets: dict[str, Any] = {}
    if body.token_budget is not None:
        budgets["token_budget"] = body.token_budget
    if body.cost_budget_usd is not None:
        budgets["cost_budget_usd"] = body.cost_budget_usd
    if body.max_review_rounds is not None:
        budgets["max_review_rounds"] = body.max_review_rounds
    parent, children, queue = await create_loop_records(
        db,
        project=project,
        auth=auth,
        from_ticket_id=body.from_ticket_id,
        title=body.title,
        description=body.description,
        reviewer_persona=body.reviewer_persona,
        implementer_persona=implementer,
        loop_extra=budgets,
        build_children=_children,
    )
    briefs = [
        {"id": c.id, "title": c.title, "brief_markdown": c.description}
        for c in children
    ]

    await db.commit()

    trusted = await _reviewer_is_trusted(db, project, body.reviewer_persona)
    return {
        "loop_id": parent.id,
        "tickets": briefs,
        "queue_id": queue.id,
        "reviewer": {
            "persona": body.reviewer_persona,
            "trusted": trusted,
            "setup_hint": (
                None
                if trusted
                else (
                    f"No active trusted reviewer is registered for persona "
                    f"{body.reviewer_persona!r} in this project (or org-wide). "
                    "Register one before the loop can self-close."
                )
            ),
        },
        "env": {
            "implementer": {"SESSIONFS_PROFILE": "implementer"},
            "reviewer": {"SESSIONFS_PROFILE": "reviewer"},
        },
    }


async def _show_policy_names(db: AsyncSession, auth: AuthContext, project: Project) -> bool:
    """Approval policy names in loop readiness are for active members of the
    project's org; other readers and service keys get generic reasons."""
    from sessionfs.server.services.approvals import is_active_org_member

    if auth.key_kind == "service":
        return False
    return await is_active_org_member(db, project.org_id, auth.user.id)


async def _show_flags_for_user(
    db: AsyncSession, user: User, project: Project
) -> tuple[bool, bool]:
    """Dollar and policy-name visibility for a user-key loop write response
    (mirrors ``_show_dollars`` / ``_show_policy_names`` without an
    ``AuthContext`` — the stop/resume routes admit only people)."""
    from sessionfs.server.services.approvals import is_active_org_member

    show_dollars = await user_can_view_spend_dollars(db, user.id, project)
    show_policy_names = await is_active_org_member(db, project.org_id, user.id)
    return show_dollars, show_policy_names


async def _mask_reviewers(
    db: AsyncSession, auth: AuthContext, project: Project, loops: list[dict]
) -> list[dict]:
    """Blank each child's ``verdict.reviewer`` (a user or service-key id) for
    readers without project read standing, as the readiness route does."""
    if await _viewer_sees_emails(db, auth, project):
        return loops
    for loop in loops:
        loop["children"] = [
            mask_verdict_reviewer(child) for child in loop.get("children", [])
        ]
    return loops


async def _show_dollars(db: AsyncSession, auth: AuthContext, project: Project) -> bool:
    if auth.key_kind == "service":
        return False
    from sessionfs.server.auth.project_access import user_can_view_spend_dollars

    return await user_can_view_spend_dollars(db, auth.user.id, project)


def _viewer_user_id(auth: AuthContext) -> str | None:
    """The authenticated user id for ``stopped_by_you``, or None for a service
    key (whose ``auth.user`` is the minter, never a viewer)."""
    return auth.user.id if auth.key_kind == "user" else None


def _fold_project_miss(exc: HTTPException) -> HTTPException:
    """Fold a project-level 404 into the loop routes' single miss body.

    ``_get_project_for_editor`` / ``load_project_for_editor`` report a missing
    project as ``Project not found``; the loop routes must be byte-identical
    with a missing loop (review checklist #2), so the project miss is
    rewritten to ``Loop not found``. No-access 403s pass through untouched
    (write routes keep the 403 oracle).
    """
    if exc.status_code == 404:
        return HTTPException(404, _LOOP_NOT_FOUND)
    return exc


async def _readable_project(
    project_id: str, db: AsyncSession, auth: AuthContext
) -> Project:
    """Project boundary for the read loop routes, folded into the loop 404.

    No plan gate here: callers gate after the loop lookup so a tier error
    never leaks the org's plan ahead of the existence oracle (checklist #2).
    """
    if auth.key_kind == "service":
        project = (
            await db.execute(select(Project).where(Project.id == project_id))
        ).scalar_one_or_none()
        if project is None:
            raise HTTPException(404, _LOOP_NOT_FOUND)
        # Existence oracle (review checklist #2): a cross-org or unallowlisted
        # project is byte-identical to one that does not exist, never a
        # cross_org_denied / project_not_in_allowlist probe.
        await assert_service_key_can_access_project(
            db, auth, project, opaque_404_detail=_LOOP_NOT_FOUND
        )
    else:
        # Existence-oracle protection (review checklist #2): user keys get a
        # byte-identical 404 for "unknown" and "not yours" instead of a 403.
        project = (
            await db.execute(select(Project).where(Project.id == project_id))
        ).scalar_one_or_none()
        if project is None or not await user_can_access_project(
            db, auth.user.id, project
        ):
            raise HTTPException(404, _LOOP_NOT_FOUND)
    return project


@router.get("/{project_id}/loops")
async def list_loops(
    project_id: str,
    auth: AuthContext = Depends(require_scope("loops:read")),
    ctx: UserContext = Depends(get_user_context),
    db: AsyncSession = Depends(get_db),
) -> list[dict]:
    """Every loop in the project (parent tickets with a ``loop_config``)."""
    await bound_heavy_reads(db)
    project = await _readable_project(project_id, db, auth)
    await check_project_feature(ctx, "review_loop", project, db)
    loops = (
        await db.execute(
            select(Ticket)
            .where(
                Ticket.project_id == project_id,
                Ticket.loop_config.isnot(None),
            )
            .order_by(Ticket.created_at.desc(), Ticket.id.desc())
        )
    ).scalars().all()
    result = await load_loops(
        db, loop_tickets=list(loops), show_dollars=await _show_dollars(db, auth, project),
        show_policy_names=await _show_policy_names(db, auth, project),
        viewer_user_id=_viewer_user_id(auth),
    )
    return await _mask_reviewers(db, auth, project, result)


@router.get("/{project_id}/loops/{loop_id}")
async def get_loop(
    project_id: str,
    loop_id: str,
    auth: AuthContext = Depends(require_scope("loops:read")),
    ctx: UserContext = Depends(get_user_context),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """One loop by id (404 unless it is a loop in this project)."""
    await bound_heavy_reads(db)
    project = await _readable_project(project_id, db, auth)
    loop = (
        await db.execute(
            select(Ticket).where(
                Ticket.id == loop_id,
                Ticket.project_id == project_id,
                Ticket.loop_config.isnot(None),
            )
        )
    ).scalar_one_or_none()
    if loop is None:
        raise HTTPException(404, _LOOP_NOT_FOUND)
    await check_project_feature(ctx, "review_loop", project, db)
    results = await load_loops(
        db, loop_tickets=[loop], show_dollars=await _show_dollars(db, auth, project),
        show_policy_names=await _show_policy_names(db, auth, project),
        viewer_user_id=_viewer_user_id(auth),
    )
    return (await _mask_reviewers(db, auth, project, results))[0]


@router.get("/{project_id}/trusted-reviewer-names")
async def list_trusted_reviewer_names(
    project_id: str,
    auth: AuthContext = Depends(require_scope("loops:read")),
    db: AsyncSession = Depends(get_db),
) -> list[dict]:
    """The active trusted-reviewer persona names for a project (Review Loop C2).

    Same visibility as ``list_loops`` — a byte-identical 404 for an unknown or
    unreadable project, and service keys need ``loops:read`` — but with no plan
    gate: every project member may read these names. Project-scoped rows win
    over org-scoped rows with the same name; results are sorted by name.
    """
    project = await _readable_project(project_id, db, auth)

    scope_clause = or_(
        TrustedReviewer.project_id == project.id,
        and_(
            TrustedReviewer.project_id.is_(None),
            TrustedReviewer.org_id == project.org_id,
        )
        if project.org_id is not None
        else False,
    )
    rows = (
        await db.execute(
            select(TrustedReviewer)
            .where(
                TrustedReviewer.is_active.is_(True),
                TrustedReviewer.revoked_at.is_(None),
                scope_clause,
            )
        )
    ).scalars().all()

    # De-duplicate with project scope winning over org scope.
    scope_by_name: dict[str, str] = {}
    for row in rows:
        scope = "project" if row.project_id is not None else "org"
        if row.reviewer_persona not in scope_by_name or scope == "project":
            scope_by_name[row.reviewer_persona] = scope
    return [
        {"persona": name, "scope": scope_by_name[name]}
        for name in sorted(scope_by_name)
    ]


async def _load_loop_for_editor(
    db: AsyncSession, project_id: str, loop_id: str
) -> Ticket:
    loop = (
        await db.execute(
            select(Ticket).where(
                Ticket.id == loop_id,
                Ticket.project_id == project_id,
                Ticket.loop_config.isnot(None),
            )
        )
    ).scalar_one_or_none()
    if loop is None:
        raise HTTPException(404, _LOOP_NOT_FOUND)
    return loop


@router.patch("/{project_id}/loops/{loop_id}")
async def update_loop(
    project_id: str,
    loop_id: str,
    body: LoopUpdate,
    auth: AuthContext = Depends(require_scope("loops:write")),
    ctx: UserContext = Depends(get_user_context),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Raise or clear a loop's budget caps.

    Only the fields present in the body change; an explicit ``null`` clears a
    cap, an absent field is left as-is. ``cost_budget_usd`` follows the same
    org-owner/admin-only rule as loop create (service keys may never touch
    dollars); ``token_budget``/``max_review_rounds`` are editor-gated.
    """
    try:
        project = await _get_project_for_editor(project_id, db, auth)
    except HTTPException as exc:
        raise _fold_project_miss(exc)
    await assert_service_key_can_access_project(db, auth, project)

    # Resolve loop visibility before any plan/authorization gate (checklist
    # #2): a missing loop 404s first, so the plan and dollar standing never
    # leak ahead of the loop oracle.
    loop = await _load_loop_for_editor(db, project_id, loop_id)
    await check_project_feature(ctx, "review_loop", project, db)

    fields = body.model_fields_set
    if "cost_budget_usd" in fields:
        await _require_dollar_budget(db, auth, project)

    config = _load_loop_config(loop.loop_config)

    for key in ("token_budget", "max_review_rounds"):
        if key in fields:
            value = getattr(body, key)
            if value is None:
                config.pop(key, None)
            else:
                config[key] = value
    if "cost_budget_usd" in fields:
        if body.cost_budget_usd is None:
            config.pop("cost_budget_usd", None)
        else:
            config["cost_budget_usd"] = body.cost_budget_usd

    loop.loop_config = json.dumps(config)
    await db.commit()

    results = await load_loops(
        db, loop_tickets=[loop], show_dollars=await _show_dollars(db, auth, project),
        show_policy_names=await _show_policy_names(db, auth, project),
        viewer_user_id=_viewer_user_id(auth),
    )
    return (await _mask_reviewers(db, auth, project, results))[0]


@router.post("/{project_id}/loops/{loop_id}/children/{ticket_id}/close")
async def close_loop_item(
    project_id: str,
    loop_id: str,
    ticket_id: str,
    user: User = Depends(get_current_user),
    ctx: UserContext = Depends(get_user_context),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Settle one ``needs_human`` child as done-by-human.

    People only — a human closes a loop item the agent handed back. Service
    keys are rejected by ``get_current_user`` with the standard 403 before
    any side effect. Parks the queue cursor in ``done`` so the loop can stop
    waiting, WITHOUT touching ``Ticket.status`` (the ticket keeps its real
    state). Only a currently-``needs_human`` item may be closed this way.
    """
    try:
        project = await load_project_for_editor(project_id, db, user.id)
    except HTTPException as exc:
        raise _fold_project_miss(exc)

    # Resolve every level of visibility (loop, child, queue item) before the
    # plan gate (checklist #2): a gated project still 404s on a missing loop,
    # child, or queue item instead of leaking its plan.
    loop = await _load_loop_for_editor(db, project_id, loop_id)
    config = _load_loop_config(loop.loop_config)
    queue_id = config.get("queue_id")
    if not queue_id:
        raise HTTPException(409, "Loop has no work queue")

    child = (
        await db.execute(
            select(Ticket).where(
                Ticket.id == ticket_id,
                Ticket.project_id == project_id,
                Ticket.parent_ticket_id == loop.id,
            )
        )
    ).scalar_one_or_none()
    if child is None:
        raise HTTPException(404, _LOOP_NOT_FOUND)

    item = (
        await db.execute(
            select(WorkQueueItem).where(
                WorkQueueItem.work_queue_id == queue_id,
                WorkQueueItem.ticket_id == ticket_id,
            )
        )
    ).scalar_one_or_none()
    if item is None:
        raise HTTPException(404, _LOOP_NOT_FOUND)

    await check_project_feature(ctx, "review_loop", project, db)

    # Guarded settle (checklist #11): the UPDATE only lands while the item is
    # still needs_human, so two concurrent closes cannot both append a run.
    now = datetime.now(timezone.utc)
    result = await db.execute(
        update(WorkQueueItem)
        .where(
            WorkQueueItem.id == item.id,
            WorkQueueItem.item_status == "needs_human",
        )
        .values(
            item_status="done",
            closed_by_user_id=user.id,
            closed_by_service_key_id=None,
            auto_close_review_kind="human",
            next_eligible_at=None,
            updated_at=now,
        )
    )
    if result.rowcount != 1:
        raise HTTPException(
            409, "Only a needs_human loop item can be closed by hand"
        )

    db.add(
        WorkQueueRun(
            id=f"wqr_{uuid.uuid4().hex[:16]}",
            work_queue_id=queue_id,
            work_queue_item_id=item.id,
            outcome="closed_by_human",
        )
    )
    await db.commit()

    return {
        "ticket_id": ticket_id,
        "loop_id": loop.id,
        "item_status": "done",
        "closed_by": {"kind": "user", "user_id": user.id},
    }


def _parse_assignee(raw: str | None) -> dict[str, Any]:
    """The ``stop_prior_assignee`` JSON, tolerant of a missing/malformed value."""
    if not raw:
        return {}
    try:
        loaded = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    return loaded if isinstance(loaded, dict) else {}


async def _loop_child_and_item(
    db: AsyncSession,
    *,
    project_id: str,
    loop: Ticket,
    queue_id: str,
    ticket_id: str,
) -> tuple[Ticket, WorkQueueItem]:
    """Resolve a loop child and its queue item for a stop/resume write.

    Every miss — unknown child or missing queue item — is the loop routes'
    single 404 body (checklist #2), resolved before any plan gate.
    """
    child = (
        await db.execute(
            select(Ticket).where(
                Ticket.id == ticket_id,
                Ticket.project_id == project_id,
                Ticket.parent_ticket_id == loop.id,
            )
        )
    ).scalar_one_or_none()
    if child is None:
        raise HTTPException(404, _LOOP_NOT_FOUND)

    item = (
        await db.execute(
            select(WorkQueueItem).where(
                WorkQueueItem.work_queue_id == queue_id,
                WorkQueueItem.ticket_id == ticket_id,
            )
        )
    ).scalar_one_or_none()
    if item is None:
        raise HTTPException(404, _LOOP_NOT_FOUND)

    return child, item


async def _loop_child_response(
    db: AsyncSession,
    *,
    project: Project,
    user: User,
    loop: Ticket,
    ticket_id: str,
) -> dict:
    """The updated child in the loop-detail shape for a stop/resume response."""
    show_dollars, show_policy_names = await _show_flags_for_user(db, user, project)
    results = await load_loops(
        db,
        loop_tickets=[loop],
        show_dollars=show_dollars,
        show_policy_names=show_policy_names,
        viewer_user_id=user.id,
    )
    return next(c for c in results[0]["children"] if c["ticket_id"] == ticket_id)


@router.post("/{project_id}/loops/{loop_id}/children/{ticket_id}/stop")
async def stop_loop_item(
    project_id: str,
    loop_id: str,
    ticket_id: str,
    user: User = Depends(get_current_user),
    ctx: UserContext = Depends(get_user_context),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Park one loop child as ``stopped`` and hand its ticket to the stopper.

    People only — service keys get the standard 403 from ``get_current_user``
    before any side effect. The queue cursor moves to ``stopped`` so the loop
    stops working the child, the ticket is reassigned to the person who
    stopped it through the normal assignment path (persona XOR person XOR
    contact, watchers, ticket events and For You), and any open worker lease
    is dropped so a late finish is refused. ``Ticket.status`` is never
    changed; git and the pull request are never touched. Only a pending,
    active, waiting, needs_human or failed item can be stopped; done or
    already-stopped is a 409.
    """
    try:
        project = await load_project_for_editor(project_id, db, user.id)
    except HTTPException as exc:
        raise _fold_project_miss(exc)

    # Resolve every level of visibility (loop, child, queue item) before the
    # plan gate (checklist #2): a gated project still 404s on a missing loop,
    # child, or queue item instead of leaking its plan.
    loop = await _load_loop_for_editor(db, project_id, loop_id)
    config = _load_loop_config(loop.loop_config)
    queue_id = config.get("queue_id")
    if not queue_id:
        raise HTTPException(409, "Loop has no work queue")
    child, item = await _loop_child_and_item(
        db, project_id=project_id, loop=loop, queue_id=queue_id, ticket_id=ticket_id
    )

    await check_project_feature(ctx, "review_loop", project, db)

    # Scope lock, then re-read and re-authorize under it (checklist #1): the
    # editor standing and the item's live status are re-evaluated after any
    # concurrent transfer / stop waited for the lock.
    await lock_project_scope_authorized(
        db, project, user_id=user.id, ctx=ctx, feature="review_loop", edit=True
    )
    await db.refresh(child)
    await db.refresh(item)
    if child.project_id != project_id:
        raise HTTPException(404, _LOOP_NOT_FOUND)

    prior_status = item.item_status
    prior_assignee = {
        "persona": child.assigned_to,
        "user_id": child.assigned_user_id,
        "contact_id": child.assigned_contact_id,
    }
    now = datetime.now(timezone.utc)
    # Guarded settle (checklist #11): the UPDATE only lands while the item is
    # still in a stoppable status, so two concurrent stops cannot both win,
    # and done / already-stopped is refused atomically.
    result = await db.execute(
        update(WorkQueueItem)
        .where(
            WorkQueueItem.id == item.id,
            WorkQueueItem.item_status.in_(
                ("pending", "active", "waiting", "needs_human", "failed")
            ),
        )
        .values(
            item_status="stopped",
            stopped_at=now,
            stopped_by_user_id=user.id,
            stop_prior_status=prior_status,
            stop_prior_assignee=json.dumps(prior_assignee),
            # A dead lease is never revived: drop any open directive/run so a
            # running worker's late finish is refused (directive_mismatch).
            open_directive_id=None,
            open_directive_run_id=None,
            last_agent_run_id=None,
            updated_at=now,
        )
    )
    if result.rowcount != 1:
        raise HTTPException(
            409, "This loop item is already done or stopped, so it cannot be stopped."
        )

    await record_ticket_event(
        db,
        child,
        "loop_child_stopped",
        field="item_status",
        before=prior_status,
        after="stopped",
        actor_type="user",
        actor_user_id=user.id,
    )

    # Reassign to the stopper through the normal assignment path (watchers,
    # events, For You). The caller is already editor-gated, so the assignee-
    # only edit is allowed; a no-op when the ticket is already theirs.
    await authorize_ticket_edit(
        db, ticket=child, project=project, user_id=user.id, fields=("assigned_user_id",)
    )
    await apply_ticket_update(
        db,
        project=project,
        ticket=child,
        user_id=user.id,
        ctx=ctx,
        body=TicketUpdate(assigned_user_id=user.id),
    )

    await db.commit()

    child_out = await _loop_child_response(
        db, project=project, user=user, loop=loop, ticket_id=ticket_id
    )
    return {**child_out, "message": _STOP_MESSAGE}


@router.post("/{project_id}/loops/{loop_id}/children/{ticket_id}/resume")
async def resume_loop_item(
    project_id: str,
    loop_id: str,
    ticket_id: str,
    user: User = Depends(get_current_user),
    ctx: UserContext = Depends(get_user_context),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Resume a ``stopped`` loop child (undo a stop).

    People only. The queue cursor returns to its prior state — ``needs_human``
    and ``failed`` come back as they were; ``pending``, ``active`` and
    ``waiting`` come back as ``pending`` (a dead lease is never revived). The
    prior assignee is restored only while the ticket is still assigned to the
    person who stopped it; otherwise the current assignee is kept. Only a
    currently-``stopped`` item can be resumed.
    """
    try:
        project = await load_project_for_editor(project_id, db, user.id)
    except HTTPException as exc:
        raise _fold_project_miss(exc)

    loop = await _load_loop_for_editor(db, project_id, loop_id)
    config = _load_loop_config(loop.loop_config)
    queue_id = config.get("queue_id")
    if not queue_id:
        raise HTTPException(409, "Loop has no work queue")
    child, item = await _loop_child_and_item(
        db, project_id=project_id, loop=loop, queue_id=queue_id, ticket_id=ticket_id
    )

    await check_project_feature(ctx, "review_loop", project, db)

    await lock_project_scope_authorized(
        db, project, user_id=user.id, ctx=ctx, feature="review_loop", edit=True
    )
    await db.refresh(child)
    await db.refresh(item)
    if child.project_id != project_id:
        raise HTTPException(404, _LOOP_NOT_FOUND)

    # Capture the stop provenance before the guarded UPDATE clears it.
    stopped_by = item.stopped_by_user_id
    prior_status = item.stop_prior_status
    prior_assignee_raw = item.stop_prior_assignee
    restored_status = (
        prior_status if prior_status in ("needs_human", "failed") else "pending"
    )

    now = datetime.now(timezone.utc)
    result = await db.execute(
        update(WorkQueueItem)
        .where(
            WorkQueueItem.id == item.id,
            WorkQueueItem.item_status == "stopped",
        )
        .values(
            item_status=restored_status,
            stopped_at=None,
            stopped_by_user_id=None,
            stop_prior_status=None,
            stop_prior_assignee=None,
            updated_at=now,
        )
    )
    if result.rowcount != 1:
        raise HTTPException(
            409, "This loop item is not stopped, so it cannot be resumed."
        )

    await record_ticket_event(
        db,
        child,
        "loop_child_resumed",
        field="item_status",
        before="stopped",
        after=restored_status,
        actor_type="user",
        actor_user_id=user.id,
    )

    # Restore the prior assignee only while the ticket is still assigned to
    # the person who stopped it (a reassign since the stop wins).
    if stopped_by is not None and child.assigned_user_id == stopped_by:
        prior = _parse_assignee(prior_assignee_raw)
        before_assignee = {
            "persona": child.assigned_to,
            "user_id": child.assigned_user_id,
            "contact_id": child.assigned_contact_id,
        }
        after_assignee = {
            "persona": prior.get("persona"),
            "user_id": prior.get("user_id"),
            "contact_id": prior.get("contact_id"),
        }
        if before_assignee != after_assignee:
            # Through the normal assignment path, so eligibility (a deleted
            # persona, a person who left, a merged contact) is re-checked and
            # watchers/events fire. If the prior assignee is no longer valid,
            # the current assignee (the stopper) is kept.
            restore: TicketUpdate | None
            if after_assignee["persona"]:
                # The plain ticket update accepts any persona name; handing
                # the ticket back to a persona that no longer exists would
                # strand it, so only an active persona is restored.
                from sessionfs.server.services.personas import visible_persona_org_id

                live = await resolve_persona_name(
                    db,
                    project_id,
                    after_assignee["persona"],
                    org_id=await visible_persona_org_id(db, project, user_id=user.id),
                )
                restore = TicketUpdate(assigned_to=live) if live else None
            elif after_assignee["user_id"]:
                restore = TicketUpdate(assigned_user_id=after_assignee["user_id"])
            elif after_assignee["contact_id"]:
                restore = TicketUpdate(assigned_contact_id=after_assignee["contact_id"])
            else:
                restore = TicketUpdate(assigned_user_id=None)
            if restore is not None:
                try:
                    async with db.begin_nested():
                        await authorize_ticket_edit(
                            db,
                            ticket=child,
                            project=project,
                            user_id=user.id,
                            fields=tuple(restore.model_fields_set),
                        )
                        await apply_ticket_update(
                            db,
                            project=project,
                            ticket=child,
                            user_id=user.id,
                            ctx=ctx,
                            body=restore,
                        )
                except HTTPException:
                    await db.refresh(child)

    await db.commit()

    child_out = await _loop_child_response(
        db, project=project, user=user, loop=loop, ticket_id=ticket_id
    )
    return {**child_out, "message": _RESUME_MESSAGE}


async def _loop_child_progress(
    db: AsyncSession, ticket_id: str
) -> ImplementerProgress:
    """The child's no-progress position from its implementer runs."""
    runs = (
        await db.execute(
            select(AgentRun)
            .where(AgentRun.ticket_id == ticket_id)
            .order_by(
                func.coalesce(AgentRun.occurred_at, AgentRun.created_at),
                AgentRun.id,
            )
        )
    ).scalars().all()
    return implementer_progress(runs)


@router.post("/{project_id}/loops/{loop_id}/children/{ticket_id}/keep-going")
async def keep_going_loop_item(
    project_id: str,
    loop_id: str,
    ticket_id: str,
    user: User = Depends(get_current_user),
    ctx: UserContext = Depends(get_user_context),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Acknowledge a child's no-progress warning (people only).

    Records the current "tokens since the last change" and that change's head
    so the warning stays quiet while the writer is still working toward the
    same head, and only returns once tokens since that change pass the ack
    value plus the threshold. A guarded UPDATE (checklist #11) on the queue
    item; the ticket and branch are never touched.
    """
    try:
        project = await load_project_for_editor(project_id, db, user.id)
    except HTTPException as exc:
        raise _fold_project_miss(exc)

    loop = await _load_loop_for_editor(db, project_id, loop_id)
    config = _load_loop_config(loop.loop_config)
    queue_id = config.get("queue_id")
    if not queue_id:
        raise HTTPException(409, "Loop has no work queue")
    child, item = await _loop_child_and_item(
        db, project_id=project_id, loop=loop, queue_id=queue_id, ticket_id=ticket_id
    )

    await check_project_feature(ctx, "review_loop", project, db)

    await lock_project_scope_authorized(
        db, project, user_id=user.id, ctx=ctx, feature="review_loop", edit=True
    )
    await db.refresh(child)
    await db.refresh(item)
    if child.project_id != project_id:
        raise HTTPException(404, _LOOP_NOT_FOUND)

    progress = await _loop_child_progress(db, ticket_id)
    now = datetime.now(timezone.utc)
    result = await db.execute(
        update(WorkQueueItem)
        .where(WorkQueueItem.id == item.id)
        .values(
            progress_ack_tokens=progress.tokens_since_change,
            progress_ack_head_sha=progress.last_change_head_sha,
            updated_at=now,
        )
    )
    if result.rowcount != 1:
        raise HTTPException(404, _LOOP_NOT_FOUND)

    await record_ticket_event(
        db,
        child,
        "loop_keep_going",
        field="no_progress",
        after={"acknowledged": True},
        actor_type="user",
        actor_user_id=user.id,
    )

    await db.commit()
    return {
        "ticket_id": ticket_id,
        "loop_id": loop.id,
        "progress_ack_tokens": progress.tokens_since_change,
        "progress_ack_head_sha": progress.last_change_head_sha,
    }


@router.delete("/{project_id}/loops/{loop_id}/children/{ticket_id}/keep-going")
async def unkeep_going_loop_item(
    project_id: str,
    loop_id: str,
    ticket_id: str,
    user: User = Depends(get_current_user),
    ctx: UserContext = Depends(get_user_context),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Clear a no-progress acknowledgement (people only).

    The warning becomes eligible again the moment tokens since the last
    change are at or past the threshold.
    """
    try:
        project = await load_project_for_editor(project_id, db, user.id)
    except HTTPException as exc:
        raise _fold_project_miss(exc)

    loop = await _load_loop_for_editor(db, project_id, loop_id)
    config = _load_loop_config(loop.loop_config)
    queue_id = config.get("queue_id")
    if not queue_id:
        raise HTTPException(409, "Loop has no work queue")
    child, item = await _loop_child_and_item(
        db, project_id=project_id, loop=loop, queue_id=queue_id, ticket_id=ticket_id
    )

    await check_project_feature(ctx, "review_loop", project, db)

    await lock_project_scope_authorized(
        db, project, user_id=user.id, ctx=ctx, feature="review_loop", edit=True
    )
    await db.refresh(child)
    await db.refresh(item)
    if child.project_id != project_id:
        raise HTTPException(404, _LOOP_NOT_FOUND)

    now = datetime.now(timezone.utc)
    result = await db.execute(
        update(WorkQueueItem)
        .where(WorkQueueItem.id == item.id)
        .values(
            progress_ack_tokens=None,
            progress_ack_head_sha=None,
            updated_at=now,
        )
    )
    if result.rowcount != 1:
        raise HTTPException(404, _LOOP_NOT_FOUND)

    await record_ticket_event(
        db,
        child,
        "loop_keep_going_cleared",
        field="no_progress",
        after={"acknowledged": False},
        actor_type="user",
        actor_user_id=user.id,
    )

    await db.commit()
    return {
        "ticket_id": ticket_id,
        "loop_id": loop.id,
        "progress_ack_tokens": None,
        "progress_ack_head_sha": None,
    }


# ── Finding dismissals (Review Loop A2) ─────────────────────────────


_REVIEWER_ROLES = ("reviewer", "design-reviewer", "security-reviewer")
_MAX_FINDING_TITLE = 200
_MAX_FINDING_REASON = 500


class FindingDismissalBody(StrictRequestModel):
    run_id: str
    finding_index: StrictInt = Field(ge=0)
    reason: str | None = None

    @field_validator("reason")
    @classmethod
    def _reason_shape(cls, v: str | None) -> str | None:
        if v is None:
            return None
        v = v.strip()
        if not v:
            return None
        if len(v) > _MAX_FINDING_REASON:
            raise ValueError(f"reason must be {_MAX_FINDING_REASON} characters or fewer")
        return v


def _dismissal_iso(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.isoformat()


def _dismissal_to_dict(d: LoopFindingDismissal) -> dict[str, Any]:
    return {
        "id": d.id,
        "project_id": d.project_id,
        "ticket_id": d.ticket_id,
        "run_id": d.run_id,
        "finding_index": d.finding_index,
        "finding_title": d.finding_title,
        "reason": d.reason,
        "dismissed_by_user_id": d.dismissed_by_user_id,
        "created_at": _dismissal_iso(d.created_at),
    }


async def _dismissal_run(
    db: AsyncSession, *, project_id: str, ticket_id: str, run_id: str
) -> tuple[Ticket, AgentRun]:
    """Resolve a ticket and its reviewer run for a finding-dismissal write.

    Every miss — unknown ticket, unknown run, or a run that is not a reviewer
    run on that ticket in that project — is the loop routes' single 404 body
    (checklist #2), resolved before any plan gate.
    """
    ticket = (
        await db.execute(
            select(Ticket).where(
                Ticket.id == ticket_id, Ticket.project_id == project_id
            )
        )
    ).scalar_one_or_none()
    if ticket is None:
        raise HTTPException(404, _LOOP_NOT_FOUND)

    run = (
        await db.execute(
            select(AgentRun).where(
                AgentRun.id == run_id,
                AgentRun.project_id == project_id,
                AgentRun.ticket_id == ticket_id,
                AgentRun.role.in_(_REVIEWER_ROLES),
            )
        )
    ).scalar_one_or_none()
    if run is None:
        raise HTTPException(404, _LOOP_NOT_FOUND)

    return ticket, run


async def _existing_dismissal(
    db: AsyncSession, run_id: str, finding_index: int
) -> LoopFindingDismissal | None:
    return (
        await db.execute(
            select(LoopFindingDismissal).where(
                LoopFindingDismissal.run_id == run_id,
                LoopFindingDismissal.finding_index == finding_index,
            )
        )
    ).scalar_one_or_none()


@router.post("/{project_id}/tickets/{ticket_id}/finding-dismissals")
async def dismiss_finding(
    project_id: str,
    ticket_id: str,
    body: FindingDismissalBody,
    user: User = Depends(get_current_user),
    ctx: UserContext = Depends(get_user_context),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Dismiss one review finding as not a real problem (people only).

    A dismissal only feeds counts — it never changes merge readiness, verdict
    trust, review state, the merge check or loop state. Repeating the same
    ``(run_id, finding_index)`` returns the existing row (idempotent, 200).
    """
    try:
        project = await load_project_for_editor(project_id, db, user.id)
    except HTTPException as exc:
        raise _fold_project_miss(exc)

    # Resolve ticket, run and finding index before the plan gate (checklist
    # #2): a gated project still 404s on a missing ticket/run/finding.
    ticket, run = await _dismissal_run(
        db, project_id=project_id, ticket_id=ticket_id, run_id=body.run_id
    )
    findings = decode_findings(run.findings)
    if not 0 <= body.finding_index < len(findings):
        raise HTTPException(404, _LOOP_NOT_FOUND)
    finding = findings[body.finding_index]

    await check_project_feature(ctx, "review_loop", project, db)

    # Scope lock, then the idempotent insert under it (checklist #1). A repeat
    # dismiss re-reads the existing row instead of double-writing; the unique
    # (run_id, finding_index) constraint is the last-resort guard.
    await lock_project_scope_authorized(
        db, project, user_id=user.id, ctx=ctx, feature="review_loop", edit=True
    )

    existing = await _existing_dismissal(db, body.run_id, body.finding_index)
    if existing is not None:
        return _dismissal_to_dict(existing)

    title = _sanitize_text(
        str(finding.get("title") or finding.get("text") or "")
    )[:_MAX_FINDING_TITLE]
    reason = (
        _sanitize_text(body.reason)[:_MAX_FINDING_REASON] if body.reason else None
    )

    dismissal = LoopFindingDismissal(
        id=f"lfd_{uuid.uuid4().hex[:16]}",
        project_id=project.id,
        ticket_id=ticket_id,
        run_id=body.run_id,
        finding_index=body.finding_index,
        finding_title=title,
        reason=reason,
        dismissed_by_user_id=user.id,
    )
    try:
        async with db.begin_nested():
            db.add(dismissal)
            await db.flush()
    except IntegrityError:
        # A concurrent dismiss won the unique key; return its row (idempotent).
        existing = await _existing_dismissal(db, body.run_id, body.finding_index)
        if existing is not None:
            return _dismissal_to_dict(existing)
        raise

    await record_ticket_event(
        db,
        ticket,
        "finding_dismissed",
        field="finding",
        after={
            "run_id": body.run_id,
            "finding_index": body.finding_index,
            "title": title,
        },
        actor_type="user",
        actor_user_id=user.id,
    )

    await db.commit()
    await db.refresh(dismissal)
    return _dismissal_to_dict(dismissal)


@router.delete(
    "/{project_id}/tickets/{ticket_id}/finding-dismissals/{dismissal_id}"
)
async def undismiss_finding(
    project_id: str,
    ticket_id: str,
    dismissal_id: str,
    user: User = Depends(get_current_user),
    ctx: UserContext = Depends(get_user_context),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Undo a finding dismissal (people only).

    Only the person who dismissed it, or a project admin, may undo it.
    """
    try:
        project = await load_project_for_editor(project_id, db, user.id)
    except HTTPException as exc:
        raise _fold_project_miss(exc)

    ticket = (
        await db.execute(
            select(Ticket).where(
                Ticket.id == ticket_id, Ticket.project_id == project_id
            )
        )
    ).scalar_one_or_none()
    if ticket is None:
        raise HTTPException(404, _LOOP_NOT_FOUND)

    dismissal = (
        await db.execute(
            select(LoopFindingDismissal).where(
                LoopFindingDismissal.id == dismissal_id,
                LoopFindingDismissal.project_id == project_id,
                LoopFindingDismissal.ticket_id == ticket_id,
            )
        )
    ).scalar_one_or_none()
    if dismissal is None:
        raise HTTPException(404, _LOOP_NOT_FOUND)

    await check_project_feature(ctx, "review_loop", project, db)

    await lock_project_scope_authorized(
        db, project, user_id=user.id, ctx=ctx, feature="review_loop", edit=True
    )

    # Re-read under the lock, then authorize (checklist #1).
    dismissal = (
        await db.execute(
            select(LoopFindingDismissal).where(
                LoopFindingDismissal.id == dismissal_id
            )
        )
    ).scalar_one_or_none()
    if dismissal is None:
        raise HTTPException(404, _LOOP_NOT_FOUND)

    if (
        dismissal.dismissed_by_user_id != user.id
        and not await user_is_project_admin(db, user.id, project)
    ):
        raise HTTPException(
            403,
            "Only the person who dismissed this finding or a project admin "
            "can undo it.",
        )

    await db.delete(dismissal)
    await record_ticket_event(
        db,
        ticket,
        "finding_undismissed",
        field="finding",
        after={
            "run_id": dismissal.run_id,
            "finding_index": dismissal.finding_index,
        },
        actor_type="user",
        actor_user_id=user.id,
    )

    await db.commit()
    return {"dismissed": False}


@router.get("/{project_id}/tickets/{ticket_id}/finding-dismissals")
async def list_finding_dismissals(
    project_id: str,
    ticket_id: str,
    auth: AuthContext = Depends(require_scope("loops:read")),
    ctx: UserContext = Depends(get_user_context),
    db: AsyncSession = Depends(get_db),
) -> list[dict]:
    """List the findings dismissed on one ticket (readers)."""
    await bound_heavy_reads(db)
    project = await _readable_project(project_id, db, auth)

    ticket = (
        await db.execute(
            select(Ticket).where(
                Ticket.id == ticket_id, Ticket.project_id == project_id
            )
        )
    ).scalar_one_or_none()
    if ticket is None:
        raise HTTPException(404, _LOOP_NOT_FOUND)

    await check_project_feature(ctx, "review_loop", project, db)

    rows = (
        await db.execute(
            select(LoopFindingDismissal)
            .where(
                LoopFindingDismissal.project_id == project_id,
                LoopFindingDismissal.ticket_id == ticket_id,
            )
            .order_by(LoopFindingDismissal.created_at, LoopFindingDismissal.id)
        )
    ).scalars().all()
    return [_dismissal_to_dict(d) for d in rows]
