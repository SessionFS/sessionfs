"""Knowledge entries and compilation routes."""

from __future__ import annotations

import json
import logging
import os
from datetime import datetime, timedelta, timezone
from typing import Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from sessionfs.server.auth.dependencies import AuthContext, get_current_user, require_scope
from sessionfs.server.db.engine import get_db
from sessionfs.server.db.models import ContextCompilation, KnowledgeEntry, Project, User
from sessionfs.server.services.knowledge import (
    auto_promotable_evidence_clauses,
    pending_claim_clauses,
    pending_work_condition,
    promotable_note_clauses,
)
from sessionfs.server.services.org_concurrency import org_slot, project_scope
from sessionfs.server.services.personas import (
    resolve_persona,
    visible_persona_org_id_for_auth,
)
from sessionfs.server.tier_gate import get_effective_tier

logger = logging.getLogger("sessionfs.api")

router = APIRouter(prefix="/api/v1/projects", tags=["knowledge"])


# Per-user, per-hour caps for add_knowledge / POST /entries/add. Tuned so that
# a single agent on the free tier cannot starve a team on a shared project,
# while still leaving enough headroom for enterprise agents that contribute
# heavily to a knowledge base. The "admin" key handles the legacy admin tier
# (see tier_gate.get_effective_tier) which collapses to ENTERPRISE for the
# enum but should still get a higher cap when present.
KNOWLEDGE_RATE_LIMITS: dict[str, int] = {
    "free": 20,
    "starter": 50,
    "pro": 100,
    "team": 100,
    "enterprise": 200,
    "admin": 500,
}


class KnowledgeEntryResponse(BaseModel):
    id: int
    project_id: str
    session_id: str
    user_id: str
    entry_type: str
    content: str
    confidence: float
    source_context: str | None = None
    persona_name: str | None = None
    author_class: str = "human"
    created_at: datetime
    compiled_at: datetime | None = None
    dismissed: bool = False
    claim_class: str = "claim"
    entity_ref: str | None = None
    entity_type: str | None = None
    freshness_class: str = "current"
    superseded_by: int | None = None
    supersession_reason: str | None = None
    promoted_at: datetime | None = None
    promoted_by: str | None = None
    retrieved_count: int = 0
    used_in_answer_count: int = 0
    compiled_count: int = 0
    last_relevant_at: datetime | None = None
    # Audit fields surfaced from migration 031. NULL on legacy entries that
    # were dismissed before the audit columns existed; populated for any
    # dismissal made via PUT /entries/{id} or the dismiss_knowledge_entry
    # MCP tool from v0.9.9.7 onward. Agents and dashboards can use these
    # to confirm an audit row landed and to surface "dismissed by X on Y
    # because Z" review information.
    dismissed_at: datetime | None = None
    dismissed_by: str | None = None
    dismissed_reason: str | None = None
    # Approval policies (A2): held back from promotion by a blocking
    # kb_promote policy. ``approvals`` and ``warnings`` are only filled on
    # the promote response.
    approval_pending: bool = False
    approvals: list[dict] = Field(default_factory=list)
    approval_reasons: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)


def _entry_to_response(entry: KnowledgeEntry) -> "KnowledgeEntryResponse":
    """v0.10.10 — shared KnowledgeEntry serializer. Codex LOW: hand-rolled
    response construction in each route was drifting (the new /confidence
    route originally omitted retrieved_count / used_in_answer_count /
    compiled_count / last_relevant_at / supersession_reason because the
    author copied an older route's shape). Centralizing keeps every
    surface returning the same fields."""
    return KnowledgeEntryResponse(
        id=entry.id,
        project_id=entry.project_id,
        session_id=entry.session_id,
        user_id=entry.user_id,
        entry_type=entry.entry_type,
        content=entry.content,
        confidence=entry.confidence,
        source_context=entry.source_context,
        persona_name=getattr(entry, "persona_name", None),
        author_class=getattr(entry, "author_class", "human"),
        created_at=entry.created_at,
        compiled_at=entry.compiled_at,
        dismissed=entry.dismissed,
        claim_class=getattr(entry, "claim_class", "claim"),
        entity_ref=getattr(entry, "entity_ref", None),
        entity_type=getattr(entry, "entity_type", None),
        freshness_class=getattr(entry, "freshness_class", "current"),
        superseded_by=entry.superseded_by,
        supersession_reason=getattr(entry, "supersession_reason", None),
        promoted_at=getattr(entry, "promoted_at", None),
        promoted_by=getattr(entry, "promoted_by", None),
        retrieved_count=getattr(entry, "retrieved_count", 0),
        used_in_answer_count=getattr(entry, "used_in_answer_count", 0),
        compiled_count=getattr(entry, "compiled_count", 0),
        last_relevant_at=getattr(entry, "last_relevant_at", None),
        dismissed_at=getattr(entry, "dismissed_at", None),
        dismissed_by=getattr(entry, "dismissed_by", None),
        dismissed_reason=getattr(entry, "dismissed_reason", None),
        approval_pending=bool(getattr(entry, "approval_pending", False)),
    )


class CompilationResponse(BaseModel):
    id: int
    project_id: str
    user_id: str
    entries_compiled: int
    context_before: str | None = None
    context_after: str | None = None
    compiled_at: datetime
    # Structured fields surfaced for compile_knowledge_base MCP tool callers.
    # context_words_before / context_words_after are derived from
    # context_before / context_after; section_pages_updated and
    # concept_pages_updated are computed live from KnowledgePage state.
    context_words_before: int = 0
    context_words_after: int = 0
    section_pages_updated: int = 0
    concept_pages_updated: int = 0
    # v0.10.10 tk_483cede83deb443b — explain no-op compiles. Without
    # this, callers (CEO included) see entries_compiled=0 and
    # compiled_at=<now> alongside health.last_compilation_at=<older>
    # and think the surfaces are inconsistent. noop_reason makes it
    # explicit that nothing was eligible AND health is the source of
    # truth for the last real compilation.
    noop_reason: str | None = None
    # 'manual' (a user clicked Compile) or 'scheduled' (the KB compile
    # sweep).
    trigger: str = "manual"


class CompileHistoryItem(BaseModel):
    id: int
    compiled_at: datetime
    trigger: str
    entries_compiled: int
    context_words_before: int = 0
    context_words_after: int = 0


class CompileStatusResponse(BaseModel):
    last_compile_at: datetime | None = None
    pending_claims: int = 0
    # eligible_notes — notes (claim_class='note') that compile now folds into
    # claims (confidence >= 0.8, length >= 50, not dismissed/superseded/held).
    eligible_notes: int = 0
    # days_since_compile — None when the project has never been compiled.
    days_since_compile: int | None = None
    compile_needed: bool = False
    compile_schedule: str = "nightly"
    compile_after_claims: int | None = None
    last_scheduled_compile_at: datetime | None = None
    next_scheduled_at: datetime | None = None
    compile_history: list[CompileHistoryItem] = Field(default_factory=list)


class ContextSectionResponse(BaseModel):
    """A single section of a project's context document."""
    slug: str
    title: str
    content: str
    source_entries: list[dict] = Field(default_factory=list)


class CompileRequest(BaseModel):
    llm_api_key: str | None = None
    model: str | None = None
    provider: str | None = None
    base_url: str | None = None


class AddEntryRequest(BaseModel):
    """Create one KB entry.

    `persona_name`, when supplied, mirrors the v0.10.7 wiki revision
    provenance policy: it must name an existing persona in this project.
    This intentionally differs from the free-text option proposed for
    Phase 4a after checking the shipped wiki pattern.

    `author_class` may be passed by user keys. Service keys are always
    forced to `agent` server-side and cannot spoof `human`.
    """

    content: str
    entry_type: str = "discovery"
    session_id: str | None = None
    # v0.10.10 — confidence is now Optional so the server can distinguish
    # 'caller did not specify' (apply manual-source default of 0.7) from
    # 'caller explicitly set X' (honor X). Pre-fix, the field defaulted
    # to 1.0 and the server then clamped manual/cli-ask sources to 0.7
    # unconditionally — silently lowering ANY caller-supplied confidence
    # for those sources (the CEO's blocker on tk_483cede83deb443b).
    confidence: float | None = Field(None, ge=0.0, le=1.0)
    source_context: str | None = None
    entity_ref: str | None = None
    entity_type: str | None = None
    persona_name: Optional[str] = Field(None, max_length=64)
    # v0.10.23 tk_49db8d2b6c424d35 — explicit opt-in for entity_ref
    # upsert semantics (state-cache pattern). When True, requires
    # entity_ref AND treats any active entry with the same entity_ref
    # in this project as prior state to supersede (skip similarity
    # dedup, auto-dismiss the prior(s) on commit). Default False
    # preserves the original entity_ref semantics ("what this claim
    # is about" — multiple distinct claims about the same entity are
    # legitimate; compile-time _auto_supersede reasons about them).
    # Codex R1 MEDIUM on tk_49db8d2b6c424d35 — automatic-on-match
    # would clobber distinct-claim entries Scout v4 + compiler depend
    # on. Explicit opt-in keeps state-cache callers (Scout, Sentinel,
    # any future continuous agent) safe without breaking the existing
    # knowledge-base reasoning model.
    upsert: bool = False
    author_class: Optional[Literal["human", "agent"]] = None
    force_claim: bool = False


class AddEntryResponse(BaseModel):
    """Extended response for add_entry with classification feedback."""
    id: int
    project_id: str
    session_id: str
    user_id: str
    entry_type: str
    content: str
    confidence: float
    source_context: str | None = None
    persona_name: str | None = None
    author_class: str = "human"
    created_at: datetime
    compiled_at: datetime | None = None
    dismissed: bool = False
    claim_class: str = "note"
    entity_ref: str | None = None
    entity_type: str | None = None
    freshness_class: str = "current"
    classification_reason: str = ""
    tip: str | None = None
    # v0.10.23 tk_49db8d2b6c424d35 — entity_ref upsert audit. List of
    # prior active entry IDs that this write superseded, or empty when
    # the write is a brand-new add (no entity_ref collision). Callers
    # using KB entries as durable state caches can detect that their
    # previous version was rolled forward; agents that wrote a distinct
    # claim see an empty list and know they did not silently overwrite.
    upserted_from: list[int] = Field(default_factory=list)
    # Approval policies (A2): a claim-worthy entry held as a note until a
    # blocking kb_promote policy approves it.
    approval_pending: bool = False
    warnings: list[str] = Field(default_factory=list)


class DismissRequest(BaseModel):
    dismissed: bool = True
    # Optional audit reason captured when dismissed=true. Persisted on the
    # entry so reviewers can understand WHY it was dismissed (stale, wrong,
    # superseded by external evidence, etc.). Length-capped to keep the
    # column reasonable; longer rationale belongs in a wiki page.
    reason: str | None = None

    @field_validator("reason")
    @classmethod
    def _normalize_reason(cls, value: str | None) -> str | None:
        # Whitespace-only reasons are useless for an audit trail and worse
        # than no reason — they overwrite a real previous rationale on
        # re-dismiss. Strip on the server so MCP clients, dashboards, and
        # raw API callers all behave the same. None / empty / whitespace-
        # only all collapse to None and let the route's "no reason"
        # branch handle them.
        if value is None:
            return None
        stripped = value.strip()
        return stripped or None


class ConfidenceUpdateRequest(BaseModel):
    """v0.10.10 tk_483cede83deb443b — explicit confidence update path.
    The PUT /entries/{id} endpoint was dismiss-only; CEO confidence
    updates were being silently dropped. This is the missing surface."""
    confidence: float = Field(..., ge=0.0, le=1.0)


class HealthResponse(BaseModel):
    project_id: str
    total_entries: int
    # pending_entries mirrors the compile pipeline's eligibility filter
    # EXACTLY: claim_class='claim' AND compiled_at IS NULL AND not dismissed
    # AND freshness_class IN ('current', 'aging') AND superseded_by IS NULL.
    # If this surface widens, the compile filter has widened too — keep
    # them in lockstep. tk_935a4eb62be94676.
    pending_entries: int
    # uncompiled_notes — notes (claim_class='note') that aren't compiled
    # and aren't dismissed. These are NOT compile-eligible — they need
    # promotion to claim first (via /entries/{id}/promote or
    # /entries/bulk-promote). Separate from pending_entries to avoid the
    # historical inflation bug where this count was lumped into "pending".
    uncompiled_notes: int = 0
    # eligible_notes — notes that compile now folds into claims (same gate
    # as bulk_promote: confidence >= 0.8 AND len(content) >= 50 AND not
    # dismissed/superseded/held, plus current/aging freshness).
    eligible_notes: int = 0
    # days_since_compile — None when the project has never been compiled.
    days_since_compile: int | None = None
    # auto_promotable_evidence — evidence (claim_class='evidence') that
    # the compiler's Phase 2a auto-promotion will convert to claims and
    # then compile. Criteria: confidence >= 0.5 AND len(content) >= 30
    # AND not dismissed. /compile WILL process these even though
    # pending_entries skips them at audit time. tk_935a4eb62be94676 R1.
    auto_promotable_evidence: int = 0
    compiled_entries: int
    dismissed_entries: int
    total_compilations: int
    last_compilation_at: datetime | None = None
    word_count: int = 0
    section_count: int = 0
    last_compiled: datetime | None = None
    potentially_stale: bool = False
    recommendations: list[str] = []
    stale_entry_count: int = 0
    low_confidence_count: int = 0
    decayed_count: int = 0


from sessionfs.server.services.knowledge import word_overlap as _word_overlap  # noqa: E402
from sessionfs.server.services.rules import split_context_sections as _split_context_sections  # noqa: E402


async def _eligible_note_count(db: AsyncSession, project: Project) -> int:
    """Notes the next compile will promote: the promotable-note gate plus the
    editor check the compiler applies, so notes from captured-session readers
    (never promoted automatically) don't count as waiting work."""
    from sessionfs.server.auth.project_access import (
        editor_authored_clause,
        project_restricts_visibility,
    )

    restricted = await project_restricts_visibility(db, project)
    result = await db.execute(
        select(func.count(KnowledgeEntry.id)).where(
            KnowledgeEntry.project_id == project.id,
            *promotable_note_clauses(),
            editor_authored_clause(
                KnowledgeEntry.user_id,
                project,
                KnowledgeEntry.actor_type,
                restricted=restricted,
            ),
        )
    )
    return result.scalar() or 0


async def _get_project_or_404(project_id: str, db: AsyncSession, user_id: str | None = None) -> Project:
    """Get project by ID, verify access, or raise 404/403.

    Thin wrapper around `auth.project_access.load_project_for_user` —
    kept as the public name so the existing in-module + cross-route
    importers (wiki, tickets, agent_runs, retrieval_audit) don't have
    to change. The access predicate now honors OrgMember (v0.10.22 fix
    for `tk_7a457574c5624e12`); previously it only checked owner or
    captured-session-on-git-remote, locking new org members out of
    every org-scoped artifact.
    """
    from sessionfs.server.auth.project_access import load_project_for_user

    return await load_project_for_user(project_id, db, user_id)


async def _get_project_for_auth(
    project_id: str, db: AsyncSession, auth: "AuthContext"
) -> Project:
    """Load project enforcing the right boundary for the auth principal.

    Codex R1 MEDIUM 1 — for service keys, skip the legacy user-owner gate
    in `_get_project_or_404` (which 403s when the backing org admin user
    has not personally captured a session on the project's git_remote).
    The org/allowlist boundary is enforced separately via
    `assert_service_key_can_access_project(db, auth, project)`, which the
    caller MUST invoke before any side effects.

    For user keys, keep the legacy fetch-with-access-gate semantics so
    existing behavior is unchanged.
    """
    if auth.key_kind == "service":
        result = await db.execute(select(Project).where(Project.id == project_id))
        project = result.scalar_one_or_none()
        if not project:
            raise HTTPException(404, "Project not found")
        return project
    return await _get_project_or_404(project_id, db, auth.user.id)


async def _get_editable_project_or_404(
    project_id: str, db: AsyncSession, user_id: str
) -> Project:
    """Like ``_get_project_or_404`` but for changes: captured-session
    readers get 403 ``project_edit_forbidden`` (owner or org member
    required). Missing / unreadable projects keep the read responses."""
    from sessionfs.server.auth.project_access import load_project_for_editor

    return await load_project_for_editor(project_id, db, user_id)


async def _get_project_for_editor(
    project_id: str, db: AsyncSession, auth: "AuthContext"
) -> Project:
    """Edit-tier variant of ``_get_project_for_auth``.

    Service keys are unchanged: their boundary is the key's org and
    project allowlist (``assert_service_key_can_access_project``), which
    the caller must still invoke. User keys need editor standing.
    """
    if auth.key_kind == "service":
        return await _get_project_for_auth(project_id, db, auth)
    return await _get_editable_project_or_404(project_id, db, auth.user.id)


_VALID_CLAIM_CLASSES = {"evidence", "claim", "note"}
_VALID_FRESHNESS_CLASSES = {"current", "aging", "stale", "superseded"}
_VALID_SORTS = {
    "created_at_desc",
    "last_relevant_at_desc",
    "confidence_desc",
}


@router.get("/{project_id}/entries", response_model=list[KnowledgeEntryResponse])
async def list_entries(
    project_id: str,
    response: Response,
    type: str | None = Query(None, description="Filter by entry type"),
    pending: bool | None = Query(None, description="Filter by pending status"),
    search: str | None = Query(None, description="Search content (case-insensitive substring)"),
    claim_class: str | None = Query(None, description="Filter by claim class (evidence|claim|note)"),
    freshness_class: str | None = Query(None, description="Filter by freshness class (current|aging|stale|superseded)"),
    dismissed: bool | None = Query(None, description="Filter by dismissed status"),
    session_id: str | None = Query(None, description="Filter to entries created in this session"),
    persona_name: str | None = Query(None, max_length=64, description="Exact-match filter by attributed persona name"),
    author_class: Literal["human", "agent"] | None = Query(None, description="Filter by author class"),
    source_filter: str | None = Query(None, max_length=200, description="Substring filter on source_context"),
    sort: str = Query("created_at_desc", description="Sort order: created_at_desc | last_relevant_at_desc | confidence_desc"),
    page: int = Query(1, ge=1, description="Page number (1-indexed). Ignored when `cursor` is set."),
    cursor: int | None = Query(
        None,
        ge=1,
        description=(
            "Keyset pagination cursor — pass the last `id` from the previous "
            "response to fetch the next page. Snapshot-stable across "
            "concurrent inserts/deletes (no skipped or duplicated rows). "
            "Only valid when sort=created_at_desc; other sort modes return 422. "
            "Mutually exclusive with `page` (page is ignored when cursor is set). "
            "When more results are available, the response includes header "
            "`X-Next-Cursor: <last_id>`."
        ),
    ),
    used_in_answer: bool = Query(False, description="Mark matched entries as used in answer (strong signal — updates last_relevant_at)"),
    limit: int = Query(50, ge=1, le=200),
    auth: AuthContext = Depends(require_scope("knowledge:read")),
    db: AsyncSession = Depends(get_db),
) -> list[KnowledgeEntryResponse]:
    """List knowledge entries for a project.

    Two pagination modes:
    - `page` + `limit` (OFFSET): simple, but drifts under concurrent
      inserts/deletes — rows can be skipped or duplicated across page
      boundaries. Use this for dashboard-style lookups where the user
      controls the dataset.
    - `cursor` + `limit` (keyset, default sort only): snapshot-stable
      across concurrent writes. Use this when iterating from an agent
      that may run alongside writers. The response header
      `X-Next-Cursor` carries the cursor for the next page.

    Supports filtering by type, claim_class, freshness_class, dismissed,
    session_id, persona_name, author_class, source_context substring,
    and pending status. Default sort is `created_at_desc` (matches the
    pre-v0.9.9.6 behavior so existing callers don't shift).
    """
    project = await _get_project_for_auth(project_id, db, auth)
    from sessionfs.server.auth.dependencies import (
        assert_service_key_can_access_project,
    )
    await assert_service_key_can_access_project(db, auth, project)

    if claim_class is not None and claim_class not in _VALID_CLAIM_CLASSES:
        raise HTTPException(
            422,
            f"Invalid claim_class. Must be one of: {', '.join(sorted(_VALID_CLAIM_CLASSES))}",
        )
    if freshness_class is not None and freshness_class not in _VALID_FRESHNESS_CLASSES:
        raise HTTPException(
            422,
            f"Invalid freshness_class. Must be one of: {', '.join(sorted(_VALID_FRESHNESS_CLASSES))}",
        )
    if sort not in _VALID_SORTS:
        raise HTTPException(
            422,
            f"Invalid sort. Must be one of: {', '.join(sorted(_VALID_SORTS))}",
        )
    if cursor is not None and sort != "created_at_desc":
        raise HTTPException(
            422,
            "cursor pagination is only supported with sort=created_at_desc; "
            "other sort modes drift under concurrent writes and require a "
            "different cursor encoding (planned for a later release).",
        )

    stmt = select(KnowledgeEntry).where(KnowledgeEntry.project_id == project_id)
    # Keyset cursor: include only rows strictly older than the cursor id
    # under created_at_desc + id desc ordering. Because id is a stable
    # monotonic integer, `id < cursor` is equivalent to "below the cursor
    # in the canonical sort order" and is unaffected by inserts that
    # happen at smaller ids (none, since id is monotonic) or deletes
    # elsewhere. This delivers the snapshot-stable iteration the OFFSET
    # path can't provide.
    if cursor is not None:
        stmt = stmt.where(KnowledgeEntry.id < cursor)

    if search is not None:
        # Enforce a 3-char floor so every accepted search query can use
        # the gin_trgm_ops index on PostgreSQL (migration 034). 1-2
        # char queries fall back to a sequential scan and are nearly
        # always typos / partial typing from a search box — 422 with a
        # clear message is the right UX. SQLite paths get the same
        # gate so behavior is uniform across dev/test and prod.
        search_stripped = search.strip()
        if len(search_stripped) < 3:
            raise HTTPException(
                status_code=422,
                detail="`search` must be at least 3 characters",
            )
        stmt = stmt.where(KnowledgeEntry.content.ilike(f"%{search_stripped}%"))
    if type is not None:
        stmt = stmt.where(KnowledgeEntry.entry_type == type)
    if pending is True:
        stmt = stmt.where(
            KnowledgeEntry.compiled_at.is_(None),
            KnowledgeEntry.dismissed == False,  # noqa: E712
        )
    elif pending is False:
        stmt = stmt.where(KnowledgeEntry.compiled_at.isnot(None))
    if claim_class is not None:
        stmt = stmt.where(KnowledgeEntry.claim_class == claim_class)
    if freshness_class is not None:
        stmt = stmt.where(KnowledgeEntry.freshness_class == freshness_class)
    if dismissed is True:
        stmt = stmt.where(KnowledgeEntry.dismissed == True)  # noqa: E712
    elif dismissed is False:
        stmt = stmt.where(KnowledgeEntry.dismissed == False)  # noqa: E712
    if session_id is not None:
        stmt = stmt.where(KnowledgeEntry.session_id == session_id)
    if persona_name is not None:
        stmt = stmt.where(KnowledgeEntry.persona_name == persona_name)
    if author_class is not None:
        stmt = stmt.where(KnowledgeEntry.author_class == author_class)
    if source_filter is not None:
        # Codex R1 LOW: literal-substring contract — escape % and _ so they
        # match as data characters, not LIKE wildcards. `contains(...,
        # autoescape=True)` adds an ESCAPE clause that turns `%` and `_` in
        # the user input into literal matches.
        stmt = stmt.where(
            KnowledgeEntry.source_context.contains(source_filter, autoescape=True)
        )

    # KnowledgeEntry.id.desc() is the absolute final tiebreak in every
    # sort mode. Without it, entries with identical sort-key values can
    # reorder arbitrarily across pages even on a static dataset, which
    # breaks OFFSET/LIMIT pagination consumers. OFFSET pagination still
    # drifts under concurrent inserts/deletes (rows can be skipped or
    # duplicated across page boundaries) — for snapshot-stable iteration
    # under writers, use the `cursor` query param instead, which performs
    # keyset pagination on (id < cursor).
    if sort == "last_relevant_at_desc":
        # NULLs LAST — entries with last_relevant_at set are more relevant
        # than those that never got a strong signal.
        stmt = stmt.order_by(
            KnowledgeEntry.last_relevant_at.desc().nullslast(),
            KnowledgeEntry.created_at.desc(),
            KnowledgeEntry.id.desc(),
        )
    elif sort == "confidence_desc":
        stmt = stmt.order_by(
            KnowledgeEntry.confidence.desc(),
            KnowledgeEntry.created_at.desc(),
            KnowledgeEntry.id.desc(),
        )
    else:  # created_at_desc — default
        stmt = stmt.order_by(
            KnowledgeEntry.created_at.desc(),
            KnowledgeEntry.id.desc(),
        )

    if cursor is not None:
        # Keyset path — no offset. Already filtered by id < cursor above.
        stmt = stmt.limit(limit)
    else:
        offset = (page - 1) * limit
        stmt = stmt.offset(offset).limit(limit)
    result = await db.execute(stmt)
    entries = list(result.scalars().all())

    # Emit X-Next-Cursor whenever a likely-stable continuation exists
    # under the default sort. We emit in BOTH OFFSET and keyset modes
    # so a caller can bootstrap keyset iteration from the very first
    # page without inventing a sentinel cursor value: just call without
    # `cursor`, read the header, then pass it back as `cursor=` for
    # subsequent snapshot-stable pages. We treat "len == limit" as
    # "more results probably available" — a tighter test would require
    # an extra fetch (limit+1) on every page, which we avoid. Other
    # sort modes don't get the header because their cursor encoding
    # would need (sort_key, id) and we only support the id-only form
    # in v0.9.9.6.
    if (
        sort == "created_at_desc"
        and entries
        and len(entries) == limit
    ):
        response.headers["X-Next-Cursor"] = str(entries[-1].id)

    # Track retrieval when entries are returned via search.
    # Codex R1 HIGH 1 — knowledge:read is a pure-read scope; a service
    # key without knowledge:write must not mutate freshness/decay
    # counters (used_in_answer_count, last_relevant_at, retrieved_count).
    # User keys keep the existing telemetry behavior.
    _is_service_key_readonly = (
        auth.key_kind == "service" and "knowledge:write" not in auth.scopes
    )
    if search and entries and not _is_service_key_readonly:
        entry_ids = [e.id for e in entries]
        if used_in_answer:
            # Strong signal: entry was used to answer a question (ask_project flow).
            # Update last_relevant_at to keep the entry fresh.
            now = datetime.now(timezone.utc)
            await db.execute(
                update(KnowledgeEntry)
                .where(KnowledgeEntry.id.in_(entry_ids))
                .values(
                    used_in_answer_count=KnowledgeEntry.used_in_answer_count + 1,
                    last_relevant_at=now,
                )
            )
        else:
            # Weak signal: mere search match. Do NOT update last_relevant_at.
            await db.execute(
                update(KnowledgeEntry)
                .where(KnowledgeEntry.id.in_(entry_ids))
                .values(
                    retrieved_count=KnowledgeEntry.retrieved_count + 1,
                )
            )
        await db.commit()

    return [_entry_to_response(e) for e in entries]


@router.get("/{project_id}/entries/{entry_id}", response_model=KnowledgeEntryResponse)
async def get_entry(
    project_id: str,
    entry_id: int,
    auth: AuthContext = Depends(require_scope("knowledge:read")),
    db: AsyncSession = Depends(get_db),
) -> KnowledgeEntryResponse:
    """Get a single knowledge entry's full record by ID.

    Includes `last_relevant_at` so callers can decide whether to refresh
    a stale entry without a separate query.
    """
    project = await _get_project_for_auth(project_id, db, auth)
    from sessionfs.server.auth.dependencies import (
        assert_service_key_can_access_project,
    )
    await assert_service_key_can_access_project(db, auth, project)

    result = await db.execute(
        select(KnowledgeEntry).where(
            KnowledgeEntry.id == entry_id,
            KnowledgeEntry.project_id == project_id,
        )
    )
    entry = result.scalar_one_or_none()
    if not entry:
        raise HTTPException(404, "Entry not found")

    return _entry_to_response(entry)


@router.post("/{project_id}/entries/add", response_model=AddEntryResponse, status_code=201)
async def add_entry(
    project_id: str,
    body: AddEntryRequest,
    auth: AuthContext = Depends(require_scope("knowledge:write")),
    db: AsyncSession = Depends(get_db),
) -> AddEntryResponse:
    """Create a single knowledge entry (used by MCP tools and external clients).

    Entries default to claim_class='note'. Auto-promoted to 'claim' when ALL of:
    - confidence >= 0.8
    - content >= 50 chars
    - passes near-duplicate check
    - under claim quota (5 claims per session per project)
    - under total quota (20 entries per session per project per hour)

    Set force_claim=True to attempt claim classification (still enforces quality gates).
    """
    user = auth.user
    project = await _get_project_for_auth(project_id, db, auth)
    from sessionfs.server.auth.dependencies import (
        assert_service_key_can_access_project,
    )
    await assert_service_key_can_access_project(db, auth, project)
    # GH #70 — serialize with project merge (which relocates entries under
    # this lock) so no entry lands in a merged-away source project.
    from sessionfs.server.services.scope_locks import (
        lock_project_scope_authorized,
    )

    # GH #70 — lock, then re-authorize against the re-read project.
    await lock_project_scope_authorized(db, project, auth=auth)

    valid_types = {"decision", "pattern", "discovery", "convention", "bug", "dependency"}
    if body.entry_type not in valid_types:
        raise HTTPException(422, f"Invalid entry_type. Must be one of: {', '.join(sorted(valid_types))}")

    # Gate 1: Minimum content length
    if len(body.content) < 20:
        raise HTTPException(422, "Content too short — minimum 20 characters required")

    canonical_persona: str | None = None
    if body.persona_name is not None:
        # GH #70 — project persona first, then the project's org.
        persona = await resolve_persona(
            db,
            project_id,
            body.persona_name,
            org_id=await visible_persona_org_id_for_auth(db, project, auth),
            active_only=False,
        )
        if persona is None:
            raise HTTPException(
                422,
                f"persona_name {body.persona_name!r} not found in this project",
            )
        canonical_persona = persona.name

    # Codex review concern #2 — service keys cannot spoof author_class=human
    if auth.actor_type == "service_key":
        author_class = "agent"
    else:
        author_class = body.author_class or "human"

    session_id = body.session_id or "manual"

    # Gate 2: Rate limit — per-user, tier-aware. Previously this counted by
    # session_id, but every MCP add_knowledge call defaults to "manual",
    # meaning every agent on a team shared a single rate limit bucket and
    # one chatty agent could starve the rest. Counting by user.id gives each
    # contributor their own bucket, and the cap scales with their effective
    # tier. SFS_KNOWLEDGE_RATE_LIMIT_PER_HOUR overrides the per-tier value
    # for ops scenarios (e.g. backfills, CI imports).
    effective_tier = await get_effective_tier(user, db)
    tier_value = effective_tier.value if hasattr(effective_tier, "value") else str(effective_tier)
    # get_effective_tier collapses the legacy "admin" string to Tier.ENTERPRISE,
    # which would silently cap admins at the enterprise bucket (200/hr).
    # Check the raw user.tier first so admin users actually get the 500/hr
    # bucket the table advertises.
    if getattr(user, "tier", None) == "admin":
        tier_value = "admin"
    default_limit = KNOWLEDGE_RATE_LIMITS.get(tier_value, 20)
    try:
        max_per_hour = int(
            os.environ.get("SFS_KNOWLEDGE_RATE_LIMIT_PER_HOUR", str(default_limit))
        )
    except ValueError:
        max_per_hour = default_limit

    one_hour_ago = datetime.now(timezone.utc) - timedelta(hours=1)
    rate_result = await db.execute(
        select(func.count(KnowledgeEntry.id)).where(
            KnowledgeEntry.project_id == project_id,
            KnowledgeEntry.user_id == user.id,
            KnowledgeEntry.created_at >= one_hour_ago,
        )
    )
    recent_count = rate_result.scalar() or 0
    if recent_count >= max_per_hour:
        raise HTTPException(
            status_code=429,
            detail=(
                f"Rate limit exceeded — max {max_per_hour} entries per hour "
                f"for {tier_value} tier"
            ),
            headers={"Retry-After": "60"},
        )

    # v0.10.23 tk_49db8d2b6c424d35 — explicit entity_ref upsert opt-in.
    # The caller signals "this is a state-cache write, roll the slot
    # forward" by passing upsert=True. Without the flag, entity_ref
    # keeps its long-standing semantic ("what this claim is about" —
    # multiple distinct claims about one entity are intended; the
    # compile-time _auto_supersede pipeline reasons about them). With
    # upsert=True we require entity_ref (no slot, no upsert) and treat
    # every active row sharing the slot as prior state to dismiss.
    # Codex R1 MEDIUM (auto-on-match would clobber Scout v4's
    # per-signal entries + compiler regression fixtures); explicit
    # opt-in is the safe boundary.
    if body.upsert and not body.entity_ref:
        raise HTTPException(
            422,
            "upsert=true requires entity_ref (no slot to roll forward)",
        )
    # Adding an entry is append-only and open to anyone who can read the
    # project, but an upsert dismisses every active entry in the slot —
    # including other people's — so it is a curation change: owner or
    # org member only (captured-session readers get 403).
    from sessionfs.server.auth.project_access import (
        project_edit_forbidden,
        user_can_edit_project,
    )

    is_reader = auth.key_kind != "service" and not await user_can_edit_project(
        db, user.id, project
    )
    if body.upsert and is_reader:
        raise project_edit_forbidden()
    prior_active_ids: list[int] = []
    if body.upsert and body.entity_ref:
        prior_rows = await db.execute(
            select(KnowledgeEntry.id).where(
                KnowledgeEntry.project_id == project_id,
                KnowledgeEntry.entity_ref == body.entity_ref,
                KnowledgeEntry.dismissed == False,  # noqa: E712
                KnowledgeEntry.superseded_by.is_(None),
            )
        )
        prior_active_ids = [row[0] for row in prior_rows.all()]

    # Gate the similarity check on explicit intent, NOT on prior
    # presence. Codex R2 MEDIUM: bool(prior_active_ids) would re-arm
    # the 409 gate for state-cache BOOTSTRAP writes (first write to a
    # fresh slot, write to a slot whose prior was user-dismissed,
    # rename of a slot). The whole API + docs + MCP schema contract
    # is "upsert=true skips similarity dedup" — that has to be true
    # whether or not a prior exists, otherwise the caller still hits
    # the same silent-loss class on the first write of any new slot.
    skip_similarity_gate = bool(body.upsert and body.entity_ref)

    # Gate 3: Similarity check against recent non-dismissed entries.
    # Skipped when the write is an explicit entity_ref upsert (see
    # above). Without this skip, agents using KB entries as durable
    # state caches lose data on any small-delta write.
    if not skip_similarity_gate:
        recent_result = await db.execute(
            select(KnowledgeEntry.content)
            .where(
                KnowledgeEntry.project_id == project_id,
                KnowledgeEntry.dismissed == False,  # noqa: E712
            )
            .order_by(KnowledgeEntry.created_at.desc())
            .limit(50)
        )
        existing_contents = [row[0] for row in recent_result.all()]
        is_duplicate = False
        for existing_content in existing_contents:
            if _word_overlap(body.content, existing_content) > 0.85:
                is_duplicate = True
                break

        if is_duplicate:
            raise HTTPException(409, "Similar entry already exists")

    # v0.10.10 tk_483cede83deb443b — honor explicit confidence from
    # the caller. Pre-fix this branch did `min(confidence, 0.7)` for
    # manual/cli-ask sources, silently clamping CEO-supplied 0.95
    # values down to 0.7 and blocking promotion (gate is 0.8). Now:
    # if the caller passes confidence explicitly, trust them — the
    # /promote endpoint enforces quality gates at promote time, so
    # the write path doesn't need to second-guess. If the caller
    # omits confidence (request body field is None), apply the
    # legacy 0.7-for-manual / 1.0-for-session-derived defaults.
    if body.confidence is not None:
        confidence = body.confidence
    elif session_id in ("cli-ask", "manual"):
        confidence = 0.7
    else:
        confidence = 1.0
    # tk_25872885e3274a7d — a captured-session reader's entry is a
    # contribution, not curated knowledge: it stays a note below every
    # promotion gate (force_claim is ignored) until an editor promotes it.
    if is_reader:
        confidence = min(confidence, 0.7)

    # Claim classification: default to 'note', promote to 'claim' if quality gates pass
    claim_class = "note"
    classification_reason = "Default classification as note"
    tip: str | None = None

    # Check claim promotion gates
    passes_quality = True
    quality_failures: list[str] = []

    if is_reader:
        passes_quality = False
        quality_failures.append(
            "added by a project reader — an owner or org member must promote it"
        )

    if confidence < 0.8:
        passes_quality = False
        quality_failures.append(f"confidence {confidence:.1f} < 0.8")

    if len(body.content) < 50:
        passes_quality = False
        quality_failures.append(f"content length {len(body.content)} < 50 chars")

    # Specificity gate: reject vague content that lacks concrete identifiers.
    # Claims should reference specific things (files, functions, packages,
    # config keys, error codes, etc.), not just describe general behavior.
    if passes_quality:
        words = body.content.lower().split()
        # Heuristic: content is specific if it contains at least one of:
        # - a path-like token (contains / or .)
        # - a code-like token (contains _ or starts with uppercase after first word)
        # - a version-like token (contains digits + dots)
        has_specific = any(
            "/" in w or "." in w or "_" in w or
            any(c.isdigit() for c in w)
            for w in words
        )
        if not has_specific and len(words) < 15:
            passes_quality = False
            quality_failures.append("content lacks specific identifiers (files, functions, packages, versions)")

    # Check claim quota: max 5 claims per session per project
    if passes_quality:
        claim_count_result = await db.execute(
            select(func.count(KnowledgeEntry.id)).where(
                KnowledgeEntry.project_id == project_id,
                KnowledgeEntry.session_id == session_id,
                KnowledgeEntry.claim_class == "claim",
            )
        )
        claim_count = claim_count_result.scalar() or 0
        if claim_count >= 5:
            passes_quality = False
            quality_failures.append(f"claim quota reached ({claim_count}/5 per session)")

    if passes_quality:
        claim_class = "claim"
        classification_reason = "Auto-promoted: high confidence, sufficient content, unique"
    else:
        classification_reason = f"Classified as note: {'; '.join(quality_failures)}"
        if is_reader:
            tip = (
                "Entries from people who can view but not edit this project "
                "stay notes until an owner or org member promotes them"
            )
        elif body.force_claim:
            tip = f"force_claim requested but quality gates not met: {'; '.join(quality_failures)}"
        elif confidence >= 0.8 and len(body.content) < 50:
            tip = "Expand content to 50+ characters to qualify as a claim"
        elif len(body.content) >= 50 and confidence < 0.8:
            tip = "Increase confidence to 0.8+ to qualify as a claim"

    entry = KnowledgeEntry(
        project_id=project_id,
        session_id=session_id,
        user_id=user.id,
        entry_type=body.entry_type,
        content=body.content,
        confidence=confidence,
        source_context=body.source_context,
        persona_name=canonical_persona,
        author_class=author_class,
        claim_class=claim_class,
        entity_ref=body.entity_ref,
        entity_type=body.entity_type,
        actor_type=auth.actor_type,
        service_key_id=auth.service_key_id,
        service_key_name=auth.service_key_name,
    )
    db.add(entry)
    await db.flush()  # populate entry.id for the supersede update

    # Approval policies (A2): classifying a new entry as a claim is a
    # promotion too, so a matching blocking kb_promote policy holds it as a
    # note until approved (advisory policies only warn).
    approval_warnings: list[str] = []
    if claim_class == "claim":
        from sessionfs.server.services.approvals import kb_promotion_gate

        gate = await kb_promotion_gate(db, entry, user.id, project=project)
        approval_warnings = gate.warnings
        if gate.blocked:
            entry.claim_class = "note"
            classification_reason = "Held for approval: " + "; ".join(gate.reasons)
            tip = "An approver must approve this entry before it becomes a claim"
            # The replacement is not a claim yet, so the slot keeps its
            # current active entries; they are superseded only once this
            # entry is actually promoted (services.approvals
            # .apply_pending_supersede on the approval / promote paths).
            if prior_active_ids:
                entry.pending_supersede_ids = json.dumps(prior_active_ids)
                prior_active_ids = []

    # v0.10.23 tk_49db8d2b6c424d35 — atomic upsert finalisation. Use
    # synchronize_session=False so the ORM doesn't try to evaluate the
    # WHERE clause client-side (same SQLite-naive-vs-PG-tz pattern used
    # by v0.10.22's atomic invite transitions). The UPDATE is bounded
    # to the prior IDs we observed pre-insert, so even if a concurrent
    # writer landed another active entry against the same entity_ref
    # between our SELECT and UPDATE, we only dismiss the rows we
    # intended to roll forward. The next upsert from either branch
    # cleans up any stragglers.
    superseded_ids: list[int] = []
    if prior_active_ids:
        now_ts = datetime.now(timezone.utc)
        reason = f"entity_ref upsert: superseded by entry {entry.id}"
        result = await db.execute(
            update(KnowledgeEntry)
            .where(
                KnowledgeEntry.id.in_(prior_active_ids),
                KnowledgeEntry.dismissed == False,  # noqa: E712
                KnowledgeEntry.superseded_by.is_(None),
            )
            .values(
                dismissed=True,
                dismissed_at=now_ts,
                dismissed_by=user.id,
                dismissed_reason=reason,
                superseded_by=entry.id,
                supersession_reason="entity_ref upsert",
            )
            .execution_options(synchronize_session=False)
        )
        # rowcount reports how many of the snapshot IDs actually
        # transitioned (concurrent dismissal would shrink this).
        if result.rowcount and result.rowcount > 0:
            superseded_ids = prior_active_ids[: result.rowcount]

    await db.commit()
    await db.refresh(entry)

    return AddEntryResponse(
        id=entry.id,
        project_id=entry.project_id,
        session_id=entry.session_id,
        user_id=entry.user_id,
        entry_type=entry.entry_type,
        content=entry.content,
        confidence=entry.confidence,
        source_context=entry.source_context,
        persona_name=entry.persona_name,
        author_class=entry.author_class,
        created_at=entry.created_at,
        compiled_at=entry.compiled_at,
        dismissed=entry.dismissed,
        claim_class=entry.claim_class,
        entity_ref=entry.entity_ref,
        entity_type=entry.entity_type,
        freshness_class=entry.freshness_class,
        classification_reason=classification_reason,
        tip=tip,
        upserted_from=superseded_ids,
        approval_pending=bool(entry.approval_pending),
        warnings=approval_warnings,
    )


_DISMISS_REASON_MAX = 500


@router.put("/{project_id}/entries/{entry_id}", response_model=KnowledgeEntryResponse)
async def dismiss_entry(
    project_id: str,
    entry_id: int,
    body: DismissRequest,
    auth: AuthContext = Depends(require_scope("knowledge:write")),
    db: AsyncSession = Depends(get_db),
) -> KnowledgeEntryResponse:
    """Dismiss or un-dismiss a knowledge entry.

    On dismiss (transitioning from undismissed → dismissed), records audit
    fields: who dismissed, when, and an optional reason. On un-dismiss,
    clears those fields so the audit trail reflects the entry's current
    state, not its dismissal history. Idempotent: re-dismissing an already
    dismissed entry is a no-op (returns 200 with the existing audit row).
    """
    user = auth.user
    project = await _get_project_for_editor(project_id, db, auth)
    from sessionfs.server.auth.dependencies import (
        assert_service_key_can_access_project,
    )
    await assert_service_key_can_access_project(db, auth, project)
    # GH #70 — scope lock before the row update (global lock order).
    from sessionfs.server.services.scope_locks import (
        lock_project_scope_authorized,
    )

    # GH #70 — lock, then re-authorize against the re-read project.
    await lock_project_scope_authorized(db, project, edit=True, auth=auth)

    if body.reason is not None and len(body.reason) > _DISMISS_REASON_MAX:
        raise HTTPException(
            422,
            f"reason must be {_DISMISS_REASON_MAX} characters or fewer",
        )

    # Lock the row for the audit transition. Without this, two concurrent
    # dismissals can both observe dismissed=False, both take the "first
    # dismiss" path, and the second commit overwrites the first writer's
    # timestamp + dismisser — violating the "preserve the original audit
    # row" contract. SELECT FOR UPDATE serialises them on PostgreSQL;
    # SQLite no-ops the lock but its single-writer model already serialises.
    result = await db.execute(
        select(KnowledgeEntry)
        .where(
            KnowledgeEntry.id == entry_id,
            KnowledgeEntry.project_id == project_id,
        )
        .with_for_update()
    )
    entry = result.scalar_one_or_none()
    if not entry:
        raise HTTPException(404, "Entry not found")

    # Capture audit fields only on the dismiss transition. We deliberately
    # don't overwrite an existing dismissed_at when re-dismissing — the
    # audit trail should record the FIRST dismissal, not the latest no-op.
    if body.dismissed and not entry.dismissed:
        entry.dismissed = True
        entry.dismissed_at = datetime.now(timezone.utc)
        entry.dismissed_by = user.id
        entry.dismissed_reason = body.reason
    elif not body.dismissed and entry.dismissed:
        # Un-dismiss clears the audit row. The entry's state is "active
        # again", and keeping a stale dismissed_by would mislead reviewers.
        entry.dismissed = False
        entry.dismissed_at = None
        entry.dismissed_by = None
        entry.dismissed_reason = None
    elif body.dismissed and entry.dismissed and body.reason is not None:
        # Re-dismiss with a NEW reason — update the reason but preserve
        # original timestamp + dismisser. Useful for "I dismissed this
        # earlier; here's why" workflows.
        entry.dismissed_reason = body.reason
    entry.actor_type = auth.actor_type
    entry.service_key_id = auth.service_key_id
    entry.service_key_name = auth.service_key_name
    await db.commit()
    await db.refresh(entry)

    return _entry_to_response(entry)


@router.put("/{project_id}/entries/{entry_id}/refresh")
async def refresh_entry(
    project_id: str,
    entry_id: int,
    auth: AuthContext = Depends(require_scope("knowledge:write")),
    db: AsyncSession = Depends(get_db),
):
    """Mark a stale entry as 'still valid': update last_relevant_at to now
    and recompute freshness_class to 'current'. Used by the stale review
    queue's "Still Valid" action.
    """
    project = await _get_project_for_editor(project_id, db, auth)
    from sessionfs.server.auth.dependencies import (
        assert_service_key_can_access_project,
    )
    await assert_service_key_can_access_project(db, auth, project)
    # GH #70 — project scope lock before any row lock or mutation:
    # serializes with project merge (which relocates knowledge rows) and
    # refuses writes to a merged-away project.
    from sessionfs.server.services.scope_locks import (
        lock_project_scope_authorized,
    )

    # GH #70 — lock, then re-authorize against the re-read project.
    await lock_project_scope_authorized(db, project, edit=True, auth=auth)

    result = await db.execute(
        select(KnowledgeEntry).where(
            KnowledgeEntry.id == entry_id,
            KnowledgeEntry.project_id == project_id,
        )
    )
    entry = result.scalar_one_or_none()
    if not entry:
        raise HTTPException(404, "Entry not found")

    now = datetime.now(timezone.utc)
    entry.last_relevant_at = now
    entry.freshness_class = "current"
    entry.actor_type = auth.actor_type
    entry.service_key_id = auth.service_key_id
    entry.service_key_name = auth.service_key_name
    await db.commit()
    await db.refresh(entry)

    return {
        "id": entry.id,
        "freshness_class": entry.freshness_class,
        "last_relevant_at": entry.last_relevant_at.isoformat() if entry.last_relevant_at else None,
    }


@router.post("/{project_id}/entries/dismiss-stale")
async def dismiss_stale_entries(
    project_id: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Bulk-dismiss stale entries (> 90 days unreferenced + low confidence).

    Returns the count of entries dismissed so the dashboard can update its
    health banner without a full page refresh.
    """
    project = await _get_editable_project_or_404(project_id, db, user.id)
    # GH #70 — project scope lock before any row lock or mutation:
    # serializes with project merge (which relocates knowledge rows) and
    # refuses writes to a merged-away project.
    from sessionfs.server.services.scope_locks import (
        lock_project_scope_authorized,
    )

    # GH #70 — lock, then re-authorize against the re-read project.
    await lock_project_scope_authorized(db, project, edit=True, user_id=user.id)

    from sqlalchemy import or_
    ninety_days_ago = datetime.now(timezone.utc) - timedelta(days=90)

    # Only dismiss entries that are BOTH stale (old/unreferenced) AND
    # low-confidence (< 0.5). High-confidence stale entries are likely
    # real decisions/patterns that just haven't been referenced recently
    # — they should decay naturally via the compile-time 0.8x multiplier,
    # not be bulk-dismissed.
    result = await db.execute(
        update(KnowledgeEntry)
        .where(
            KnowledgeEntry.project_id == project_id,
            KnowledgeEntry.dismissed == False,  # noqa: E712
            KnowledgeEntry.confidence < 0.5,
            or_(
                KnowledgeEntry.last_relevant_at.is_(None) & (KnowledgeEntry.created_at < ninety_days_ago),
                KnowledgeEntry.last_relevant_at < ninety_days_ago,
            ),
        )
        .values(dismissed=True)
        .execution_options(synchronize_session=False)
    )
    count = result.rowcount
    await db.commit()

    return {"dismissed_count": count}


@router.post("/{project_id}/compile", response_model=CompilationResponse)
async def compile_context(
    project_id: str,
    body: CompileRequest | None = None,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> CompilationResponse:
    """Compile pending knowledge entries into project context."""
    project = await _get_editable_project_or_404(project_id, db, user.id)
    org_id, owner_id = project_scope(project)
    async with org_slot(db, "compile", org_id=org_id, user_id=owner_id):
        return await _compile_context(project_id, body, user, db)


async def _compile_context(
    project_id: str,
    body: CompileRequest | None,
    user: User,
    db: AsyncSession,
) -> CompilationResponse:
    await _get_editable_project_or_404(project_id, db, user.id)

    from sessionfs.server.services.compiler import (
        auto_generate_concepts,
        compile_project_context,
    )

    body = body or CompileRequest()
    compilation = await compile_project_context(
        project_id=project_id,
        user_id=user.id,
        db=db,
        api_key=body.llm_api_key,
        model=body.model or "claude-sonnet-4",
        provider=body.provider,
        base_url=body.base_url,
        edit=True,
    )

    # Run concept page refresh exactly once per /compile request. This
    # covers BOTH branches: real-compile (cleanup + new-concept
    # generation for entries that just committed) AND no-op compile
    # (cleanup-only for clusters that shrank below threshold or had
    # entries dismissed since the last real compile). The post-noop
    # response and the real-compile response below both read the same
    # post-generation concept_pages count.
    #
    # tk_5c124c496ea14ecc — prior code ran auto_generate_concepts here
    # AND again after the real-compile branch, doubling latency on
    # large projects and increasing timeout/OOM risk. The second call
    # was non-essential per its own "(Legacy) ... for compatibility"
    # inline comment.
    try:
        await auto_generate_concepts(
            project_id=project_id,
            user_id=user.id,
            db=db,
            api_key=body.llm_api_key,
            model=body.model or "claude-sonnet-4",
            provider=body.provider,
            base_url=body.base_url,
            edit=True,
        )
    except Exception:
        logger.warning("Concept auto-generation/cleanup failed (non-fatal)", exc_info=True)
        # tk_09d8bdf4f6374a13 R2 follow-up — clear the session state so
        # downstream calls (_count_pages, etc.) don't trip
        # PendingRollbackError. Without this, an IntegrityError from
        # auto_generate_concepts's commit leaves the AsyncSession in a
        # "pending rollback" state; the next db.execute() raises
        # PendingRollbackError uncaught, FastAPI middleware surfaces it
        # as Starlette's default text/plain 500, and the compile route
        # appears to crash even though compile_project_context already
        # committed its work successfully.
        await db.rollback()

    # Helper: count current section + concept pages so the structured
    # response gives the MCP caller a useful "what changed" footprint.
    from sessionfs.server.db.models import KnowledgePage as _KnowledgePage

    async def _count_pages(page_type: str) -> int:
        res = await db.execute(
            select(func.count(_KnowledgePage.id)).where(
                _KnowledgePage.project_id == project_id,
                _KnowledgePage.page_type == page_type,
            )
        )
        return res.scalar() or 0

    section_pages = await _count_pages("section")
    concept_pages = await _count_pages("concept")

    if not compilation:
        # v0.10.10 tk_483cede83deb443b + Codex review on tk_328006e4c6024dd8
        # — no eligible entries to compile. The response must align with
        # health.last_compilation_at and health.word_count so callers
        # don't see two surfaces disagreeing on the same data.
        last_ts = (
            await db.execute(
                select(ContextCompilation.compiled_at)
                .where(ContextCompilation.project_id == project_id)
                .order_by(ContextCompilation.compiled_at.desc())
                .limit(1)
            )
        ).scalar_one_or_none()

        # Derive word counts from project.context_document — same source
        # health uses (Codex MEDIUM 2: zero unconditional words_before/after
        # disagreed with health when a project already had context but
        # nothing new to compile).
        project_row = await _get_project_or_404(project_id, db, user.id)
        existing_context = (project_row.context_document or "").strip()
        existing_words = len(existing_context.split()) if existing_context else 0

        # Diagnose the most common reason no entries were eligible so
        # the CEO doesn't have to guess: notes vs claims, dismissed,
        # or already-compiled. The wording avoids claiming confidence
        # is the only blocker — /promote returns per-entry gate failures
        # (content length, near-duplicate) too (Codex review answer #3).
        from sessionfs.server.db.models import KnowledgeEntry as _KE
        note_count = (
            await db.execute(
                select(func.count(_KE.id)).where(
                    _KE.project_id == project_id,
                    _KE.claim_class == "note",
                    _KE.dismissed == False,  # noqa: E712
                    _KE.compiled_at.is_(None),
                )
            )
        ).scalar() or 0
        if note_count > 0:
            reason = (
                f"No claims eligible to compile. {note_count} note(s) "
                f"are uncompiled — notes do not auto-promote. Update "
                f"confidence via PUT /entries/{{id}}/confidence then "
                f"call PUT /entries/{{id}}/promote, which returns the "
                f"specific gate failures (confidence, content length, "
                f"near-duplicate) when promotion is blocked."
            )
        else:
            reason = (
                "No pending claims to compile (all claims already "
                "compiled, dismissed, or none exist)."
            )

        return CompilationResponse(
            id=0,
            project_id=project_id,
            user_id=user.id,
            entries_compiled=0,
            context_before=None,
            context_after=None,
            # Codex MEDIUM 2 — first-ever-noop should NOT pretend a
            # compile happened. If last_ts is None (no prior real
            # compilation), return the project's created_at OR a sentinel
            # epoch-ish value… actually the cleanest is to keep this
            # field non-nullable per the schema but make its semantic
            # 'last actual compile time, or now as a degenerate fallback
            # for first-ever no-op when no compile history exists'.
            # Health reports last_compilation_at=None in that case;
            # noop_reason tells callers the gap. Future v0.11 work could
            # make compiled_at: datetime | None throughout but that's a
            # breaking change deferred from this fix.
            compiled_at=last_ts or datetime.now(timezone.utc),
            context_words_before=existing_words,
            context_words_after=existing_words,
            section_pages_updated=section_pages,
            concept_pages_updated=concept_pages,
            noop_reason=reason,
        )

    # Concept generation already ran once above for both branches
    # (tk_5c124c496ea14ecc — single-pass refactor). The `concept_pages`
    # count from `_count_pages("concept")` above reflects post-
    # generation state and is reused as `concept_pages_updated` below.

    words_before = len((compilation.context_before or "").split())
    words_after = len((compilation.context_after or "").split())

    return CompilationResponse(
        id=compilation.id,
        project_id=compilation.project_id,
        user_id=compilation.user_id,
        entries_compiled=compilation.entries_compiled,
        context_before=compilation.context_before,
        context_after=compilation.context_after,
        compiled_at=compilation.compiled_at,
        context_words_before=words_before,
        context_words_after=words_after,
        section_pages_updated=section_pages,
        concept_pages_updated=concept_pages,
        trigger=compilation.trigger,
    )


@router.get("/{project_id}/compilations", response_model=list[CompilationResponse])
async def list_compilations(
    project_id: str,
    limit: int = Query(20, ge=1, le=100),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> list[CompilationResponse]:
    """List compilation history for a project."""
    await _get_project_or_404(project_id, db, user.id)

    result = await db.execute(
        select(ContextCompilation)
        .where(ContextCompilation.project_id == project_id)
        .order_by(ContextCompilation.compiled_at.desc())
        .limit(limit)
    )
    compilations = list(result.scalars().all())

    return [
        CompilationResponse(
            id=c.id,
            project_id=c.project_id,
            user_id=c.user_id,
            entries_compiled=c.entries_compiled,
            context_before=c.context_before,
            context_after=c.context_after,
            context_words_before=len((c.context_before or "").split()),
            context_words_after=len((c.context_after or "").split()),
            compiled_at=c.compiled_at,
            trigger=getattr(c, "trigger", "manual"),
        )
        for c in compilations
    ]


@router.get("/{project_id}/compile-status", response_model=CompileStatusResponse)
async def project_compile_status(
    project_id: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> CompileStatusResponse:
    """Compile status + staleness signal for a project (GitHub #93).

    ``compile_needed`` is the dashboard banner trigger: it fires when there
    is at least one pending work item (a pending claim, auto-promotable
    evidence, or an eligible note — see ``work_total``) and the last compile
    is older than 24h (or there has never been one), or when there are 20+
    pending work items regardless of age.
    """
    project = await _get_project_or_404(project_id, db, user.id)

    now = datetime.now(timezone.utc)

    # pending_claims keeps its pre-note meaning (pending claims + auto-
    # promotable evidence); eligible notes are counted separately so callers
    # can show "M updates waiting" without conflating the two.
    pending_result = await db.execute(
        select(func.count(KnowledgeEntry.id)).where(
            KnowledgeEntry.project_id == project_id,
            pending_work_condition(),
        )
    )
    pending_claims = pending_result.scalar() or 0

    eligible_notes = await _eligible_note_count(db, project)

    last_compile_result = await db.execute(
        select(ContextCompilation.compiled_at)
        .where(ContextCompilation.project_id == project_id)
        .order_by(ContextCompilation.compiled_at.desc())
        .limit(1)
    )
    last_compile_at = last_compile_result.scalar_one_or_none()

    def _as_utc(value: datetime | None) -> datetime | None:
        # SQLite stores DateTime(timezone=True) as a naive UTC string, while
        # PostgreSQL returns an aware value. Normalize both to aware UTC so
        # the comparison never mixes naive and aware datetimes.
        if value is None:
            return None
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)

    stale_window = now - timedelta(hours=24)
    last_utc = _as_utc(last_compile_at)
    older_than_24h = last_utc is None or last_utc < stale_window
    work_total = pending_claims + eligible_notes
    days_since_compile = (now - last_utc).days if last_utc is not None else None
    compile_needed = (work_total >= 1 and older_than_24h) or work_total >= 20

    schedule = getattr(project, "compile_schedule", "nightly")
    last_scheduled = getattr(project, "last_scheduled_compile_at", None)
    if schedule == "off" or last_scheduled is None:
        next_scheduled_at = None
    elif schedule == "weekly":
        next_scheduled_at = last_scheduled + timedelta(days=7)
    else:
        next_scheduled_at = last_scheduled + timedelta(hours=24)

    history_result = await db.execute(
        select(ContextCompilation)
        .where(ContextCompilation.project_id == project_id)
        .order_by(ContextCompilation.compiled_at.desc())
        .limit(10)
    )
    history = [
        CompileHistoryItem(
            id=c.id,
            compiled_at=c.compiled_at,
            trigger=getattr(c, "trigger", "manual"),
            entries_compiled=c.entries_compiled,
            context_words_before=len((c.context_before or "").split()),
            context_words_after=len((c.context_after or "").split()),
        )
        for c in history_result.scalars().all()
    ]

    return CompileStatusResponse(
        last_compile_at=last_compile_at,
        pending_claims=pending_claims,
        eligible_notes=eligible_notes,
        days_since_compile=days_since_compile,
        compile_needed=compile_needed,
        compile_schedule=schedule,
        compile_after_claims=getattr(project, "compile_after_claims", None),
        last_scheduled_compile_at=last_scheduled,
        next_scheduled_at=next_scheduled_at,
        compile_history=history,
    )


@router.get(
    "/{project_id}/context/sections/{slug}",
    response_model=ContextSectionResponse,
)
async def get_context_section(
    project_id: str,
    slug: str,
    auth: AuthContext = Depends(require_scope("knowledge:read")),
    db: AsyncSession = Depends(get_db),
) -> ContextSectionResponse:
    """Return one section of the project context document by slug.

    Slugs match what `split_context_sections()` produces: lowercase heading
    text with non-alphanumerics collapsed to `_`. On miss returns 404 with
    `available_slugs` in the error detail so the caller can recover.

    On the ``knowledge:read`` scope so resident service keys can hydrate the
    compiled project context (read-only; project access is enforced below).
    """
    project = await _get_project_for_auth(project_id, db, auth)
    from sessionfs.server.auth.dependencies import (
        assert_service_key_can_access_project,
    )
    await assert_service_key_can_access_project(
        db, auth, project, opaque_404_detail="Project not found"
    )

    sections = _split_context_sections(project.context_document or "")
    if slug not in sections:
        raise HTTPException(
            status_code=404,
            detail={
                "error": f"Section '{slug}' not found",
                "available_slugs": sorted(sections.keys()),
            },
        )

    body = sections[slug]
    # Recover a human-readable title from the slug. We don't keep the raw
    # heading text after splitting, so we reverse-derive a Title-cased name.
    title = slug.replace("_", " ").strip().title()
    source_entries: list[dict] = []
    # Pull the latest compilation's id + manifest together so each entry
    # can be decorated with the parent compile_id at response time. The
    # compile_id is not persisted inside each manifest dict — the compile
    # row's id and its source_manifest are written atomically, so the id
    # is the source of truth, not a denormalised copy.
    latest_compile = (
        await db.execute(
            select(
                ContextCompilation.id,
                ContextCompilation.source_manifest,
            )
            .where(ContextCompilation.project_id == project_id)
            # Tiebreak on id DESC (Codex R1 LOW): compile_id is part of
            # the SoD evidence contract now, so two compiles in the same
            # timestamp bucket must not flip nondeterministically.
            .order_by(
                ContextCompilation.compiled_at.desc(),
                ContextCompilation.id.desc(),
            )
            .limit(1)
        )
    ).one_or_none()
    if latest_compile:
        compile_id, latest_manifest = latest_compile
        try:
            manifest = json.loads(latest_manifest)
        except (TypeError, ValueError):
            manifest = {}
        if isinstance(manifest, dict):
            entries = manifest.get(slug, [])
            if isinstance(entries, list):
                source_entries = [
                    {**e, "compile_id": compile_id}
                    for e in entries
                    if isinstance(e, dict)
                ]

    return ContextSectionResponse(
        slug=slug,
        title=title,
        content=body,
        source_entries=source_entries,
    )


@router.get("/{project_id}/health", response_model=HealthResponse)
async def project_health(
    project_id: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> HealthResponse:
    """Get knowledge health status for a project."""
    health_project = await _get_project_or_404(project_id, db, user.id)

    # Total entries
    total_result = await db.execute(
        select(func.count(KnowledgeEntry.id)).where(
            KnowledgeEntry.project_id == project_id
        )
    )
    total_entries = total_result.scalar() or 0

    # Pending entries — count must match the compile pipeline's eligibility
    # filter EXACTLY (tk_935a4eb62be94676), otherwise the "Run compile to
    # process N pending entries" recommendation lies. Notes are not
    # compileable. Superseded or stale claims are deliberately skipped by
    # the compiler (see services/compiler.py compile_project_context Phase
    # 1 select). The mirror of those filters lives here.
    pending_result = await db.execute(
        select(func.count(KnowledgeEntry.id)).where(
            KnowledgeEntry.project_id == project_id,
            *pending_claim_clauses(),
        )
    )
    pending_entries = pending_result.scalar() or 0

    # Uncompiled notes — separate count so the operator can see "0 claims
    # eligible, 33 notes need promotion" instead of one undifferentiated
    # number. Surfaced in HealthResponse for the dashboard / agents.
    uncompiled_notes_result = await db.execute(
        select(func.count(KnowledgeEntry.id)).where(
            KnowledgeEntry.project_id == project_id,
            KnowledgeEntry.compiled_at.is_(None),
            KnowledgeEntry.dismissed == False,  # noqa: E712
            KnowledgeEntry.claim_class == "note",
        )
    )
    uncompiled_notes = uncompiled_notes_result.scalar() or 0

    # Eligible notes — the subset of uncompiled notes that compile now folds
    # into claims (the bulk_promote gate). Separate from uncompiled_notes so
    # the operator can see "33 notes, 12 ready to fold in on next compile".
    eligible_notes = await _eligible_note_count(db, health_project)

    # Auto-promotable evidence — tk_935a4eb62be94676 R1 MEDIUM 1 + R2
    # LOW 1. The count must represent evidence that will (a) auto-promote
    # in compiler.py Phase 2a (claim_class='evidence' AND confidence >= 0.5
    # AND length(content) >= 30 AND not dismissed) AND (b) survive Phase 2b
    # after promotion (compiled_at IS NULL AND current/aging freshness AND
    # superseded_by IS NULL). Otherwise we count rows that promote to claim
    # but Phase 2b skips, and the operator gets "run compile to fold them
    # into context" advice that's wrong. Promotion does NOT mutate
    # compiled_at / freshness_class / superseded_by, so the predicates we
    # check now match what Phase 2b will see post-promotion.
    auto_promotable_result = await db.execute(
        select(func.count(KnowledgeEntry.id)).where(
            KnowledgeEntry.project_id == project_id,
            *auto_promotable_evidence_clauses(),
        )
    )
    auto_promotable_evidence = auto_promotable_result.scalar() or 0

    # Compiled entries
    compiled_result = await db.execute(
        select(func.count(KnowledgeEntry.id)).where(
            KnowledgeEntry.project_id == project_id,
            KnowledgeEntry.compiled_at.isnot(None),
        )
    )
    compiled_entries = compiled_result.scalar() or 0

    # Dismissed entries
    dismissed_result = await db.execute(
        select(func.count(KnowledgeEntry.id)).where(
            KnowledgeEntry.project_id == project_id,
            KnowledgeEntry.dismissed == True,  # noqa: E712
        )
    )
    dismissed_entries = dismissed_result.scalar() or 0

    # Compilation stats
    compilation_count_result = await db.execute(
        select(func.count(ContextCompilation.id)).where(
            ContextCompilation.project_id == project_id
        )
    )
    total_compilations = compilation_count_result.scalar() or 0

    last_compilation_result = await db.execute(
        select(ContextCompilation.compiled_at)
        .where(ContextCompilation.project_id == project_id)
        .order_by(ContextCompilation.compiled_at.desc())
        .limit(1)
    )
    last_compilation_at = last_compilation_result.scalar_one_or_none()
    days_since_compile = None
    if last_compilation_at is not None:
        last_utc = last_compilation_at
        if last_utc.tzinfo is None:
            last_utc = last_utc.replace(tzinfo=timezone.utc)
        else:
            last_utc = last_utc.astimezone(timezone.utc)
        days_since_compile = (datetime.now(timezone.utc) - last_utc).days

    # Context document analysis
    project = await _get_project_or_404(project_id, db, user.id)
    context_doc = project.context_document or ""
    word_count = len(context_doc.split()) if context_doc.strip() else 0
    section_count = sum(1 for line in context_doc.splitlines() if line.startswith("## "))

    # Staleness detection: check if compile-eligible claims mention terms
    # not yet in the doc. tk_935a4eb62be94676 R1 MEDIUM 2 — must use the
    # SAME filter as pending_entries, otherwise notes / superseded / stale
    # claims drive a false-positive "Context may be stale" warning when
    # the compile-eligible pending set is actually represented in the doc.
    potentially_stale = False
    if pending_entries > 0 and context_doc.strip():
        pending_stmt = select(KnowledgeEntry.content).where(
            KnowledgeEntry.project_id == project_id,
            *pending_claim_clauses(),
        )
        pending_result_entries = await db.execute(pending_stmt)
        pending_contents = [row[0] for row in pending_result_entries.all()]
        # Flag stale if any pending entry content is not found in the document
        for content in pending_contents:
            # Extract key terms (words longer than 4 chars) from entry
            terms = [w for w in content.split() if len(w) > 4]
            if terms and not any(term.lower() in context_doc.lower() for term in terms[:3]):
                potentially_stale = True
                break

    # Actionable metrics
    ninety_days_ago = datetime.now(timezone.utc) - timedelta(days=90)

    # Stale = never referenced AND created > 90 days ago, OR referenced but
    # last_relevant_at is itself older than 90 days. This matches the decay
    # logic in the compiler which decays both flavors. Previously only the
    # first case (last_relevant_at IS NULL) was counted, underreporting
    # entries that were referenced once and then forgotten.
    from sqlalchemy import or_
    stale_result = await db.execute(
        select(func.count(KnowledgeEntry.id)).where(
            KnowledgeEntry.project_id == project_id,
            KnowledgeEntry.dismissed == False,  # noqa: E712
            or_(
                KnowledgeEntry.last_relevant_at.is_(None) & (KnowledgeEntry.created_at < ninety_days_ago),
                KnowledgeEntry.last_relevant_at < ninety_days_ago,
            ),
        )
    )
    stale_entry_count = stale_result.scalar() or 0

    low_conf_result = await db.execute(
        select(func.count(KnowledgeEntry.id)).where(
            KnowledgeEntry.project_id == project_id,
            KnowledgeEntry.dismissed == False,  # noqa: E712
            KnowledgeEntry.confidence < 0.3,
        )
    )
    low_confidence_count = low_conf_result.scalar() or 0

    decayed_result = await db.execute(
        select(func.count(KnowledgeEntry.id)).where(
            KnowledgeEntry.project_id == project_id,
            KnowledgeEntry.dismissed == False,  # noqa: E712
            KnowledgeEntry.confidence >= 0.1,
            KnowledgeEntry.confidence <= 0.5,
            KnowledgeEntry.created_at < ninety_days_ago,
        )
    )
    decayed_count = decayed_result.scalar() or 0

    # Build recommendations
    recommendations: list[str] = []
    if stale_entry_count > 10:
        recommendations.append(
            f"Consider compiling to trigger decay on {stale_entry_count} stale entries"
        )
    if low_confidence_count > 5:
        recommendations.append(
            f"{low_confidence_count} low-confidence entries may be auto-dismissed on next compile"
        )
    # Compile is a human-driven action — there is no scheduler. Surface
    # a recommendation as soon as there are pending claims OR
    # auto-promotable evidence (R1 MEDIUM 1 — the compiler's Phase 2a
    # auto-promotion means /compile will do work even when pending_entries
    # is 0 if there's eligible evidence). The message intensifies for
    # larger queues.
    compile_work_total = pending_entries + auto_promotable_evidence
    if compile_work_total > 20:
        recommendations.append(
            f"Run compile to process {compile_work_total} entries "
            f"({pending_entries} pending claims, "
            f"{auto_promotable_evidence} auto-promotable evidence)"
        )
    elif compile_work_total > 0:
        parts: list[str] = []
        if pending_entries > 0:
            plural = "claim" if pending_entries == 1 else "claims"
            parts.append(f"{pending_entries} pending {plural}")
        if auto_promotable_evidence > 0:
            plural = "evidence row" if auto_promotable_evidence == 1 else "evidence rows"
            parts.append(f"{auto_promotable_evidence} auto-promotable {plural}")
        recommendations.append(
            f"{' + '.join(parts)} — run compile to fold them into "
            f"the project context"
        )
    # Notes now auto-promote at compile time (kb-stale-visible): surface a
    # hint pointing at compile, not bulk_promote. tk_935a4eb62be94676 —
    # previously these were lumped into pending_entries and the "Run compile"
    # recommendation fired when there was nothing for compile to do.
    if uncompiled_notes > 0:
        plural = "note" if uncompiled_notes == 1 else "notes"
        recommendations.append(
            f"{uncompiled_notes} uncompiled {plural} — compile now folds "
            f"eligible notes (confidence >= 0.8) into the project context"
        )
    max_budget = getattr(project, "kb_max_context_words", 8000) or 8000
    if word_count > int(max_budget * 0.75):
        recommendations.append(
            f"Context document is {word_count} words — approaching {max_budget:,} word budget"
        )
    # R2 LOW 2 — gate the no-compilations hint on whether compile would
    # actually do work. Previously this fired for any project with entries
    # but no compilations, so a fresh project with only notes or ineligible
    # evidence would still get told to run compile (which would no-op) when
    # the correct action is bulk_promote / add claim-eligible entries first.
    if total_entries > 0 and total_compilations == 0:
        if compile_work_total > 0:
            recommendations.append(
                "No compilations yet — run compile to build context"
            )
        elif uncompiled_notes > 0:
            # Notes-hint already added above; no extra advice needed here
            pass
        else:
            recommendations.append(
                "No compile-eligible entries yet — add claims (or promote "
                "evidence) before running compile"
            )

    return HealthResponse(
        project_id=project_id,
        total_entries=total_entries,
        pending_entries=pending_entries,
        uncompiled_notes=uncompiled_notes,
        eligible_notes=eligible_notes,
        days_since_compile=days_since_compile,
        auto_promotable_evidence=auto_promotable_evidence,
        compiled_entries=compiled_entries,
        dismissed_entries=dismissed_entries,
        total_compilations=total_compilations,
        last_compilation_at=last_compilation_at,
        word_count=word_count,
        section_count=section_count,
        last_compiled=last_compilation_at,
        potentially_stale=potentially_stale,
        recommendations=recommendations,
        stale_entry_count=stale_entry_count,
        low_confidence_count=low_confidence_count,
        decayed_count=decayed_count,
    )


# ---------------------------------------------------------------------------
# Supersession
# ---------------------------------------------------------------------------


class SupersedeRequest(BaseModel):
    superseding_id: int
    reason: str


@router.put("/{project_id}/entries/{entry_id}/supersede")
async def supersede_entry(
    project_id: str,
    entry_id: int,
    body: SupersedeRequest,
    auth: AuthContext = Depends(require_scope("knowledge:write")),
    db: AsyncSession = Depends(get_db),
):
    """Mark an entry as superseded by another entry."""
    from sessionfs.server.db.models import KnowledgeLink

    project = await _get_project_for_editor(project_id, db, auth)
    from sessionfs.server.auth.dependencies import (
        assert_service_key_can_access_project,
    )
    await assert_service_key_can_access_project(db, auth, project)
    # GH #70 — project scope lock before any row lock or mutation:
    # serializes with project merge (which relocates knowledge rows) and
    # refuses writes to a merged-away project.
    from sessionfs.server.services.scope_locks import (
        lock_project_scope_authorized,
    )

    # GH #70 — lock, then re-authorize against the re-read project.
    await lock_project_scope_authorized(db, project, edit=True, auth=auth)

    # Validate old entry
    old_result = await db.execute(
        select(KnowledgeEntry).where(
            KnowledgeEntry.id == entry_id,
            KnowledgeEntry.project_id == project_id,
        )
    )
    old_entry = old_result.scalar_one_or_none()
    if not old_entry:
        raise HTTPException(404, "Entry not found")

    # Validate new entry
    new_result = await db.execute(
        select(KnowledgeEntry).where(
            KnowledgeEntry.id == body.superseding_id,
            KnowledgeEntry.project_id == project_id,
        )
    )
    new_entry = new_result.scalar_one_or_none()
    if not new_entry:
        raise HTTPException(404, "Superseding entry not found")

    if entry_id == body.superseding_id:
        raise HTTPException(422, "An entry cannot supersede itself")

    # Set supersession fields on old entry
    old_entry.superseded_by = body.superseding_id
    old_entry.supersession_reason = body.reason
    old_entry.freshness_class = "superseded"
    old_entry.actor_type = auth.actor_type
    old_entry.service_key_id = auth.service_key_id
    old_entry.service_key_name = auth.service_key_name

    # Create a 'supersedes' link
    link = KnowledgeLink(
        project_id=project_id,
        source_type="entry",
        source_id=str(body.superseding_id),
        target_type="entry",
        target_id=str(entry_id),
        link_type="supersedes",
        confidence=1.0,
    )
    db.add(link)
    await db.commit()

    return {
        "superseded_entry_id": entry_id,
        "superseding_entry_id": body.superseding_id,
        "reason": body.reason,
    }


# ---------------------------------------------------------------------------
# Promotion (note -> claim)
# ---------------------------------------------------------------------------


@router.put("/{project_id}/entries/{entry_id}/promote", response_model=KnowledgeEntryResponse)
async def promote_entry(
    project_id: str,
    entry_id: int,
    response: Response,
    auth: AuthContext = Depends(require_scope("knowledge:write")),
    db: AsyncSession = Depends(get_db),
) -> KnowledgeEntryResponse:
    """Promote a note to claim if quality gates pass.

    A matching blocking kb_promote approval policy holds the entry instead:
    202 with ``approval_pending=true`` and the request(s) in ``approvals``;
    the entry is promoted when the request is approved. Advisory policies
    only add ``warnings``."""
    user = auth.user
    project = await _get_project_for_editor(project_id, db, auth)
    from sessionfs.server.auth.dependencies import (
        assert_service_key_can_access_project,
    )
    await assert_service_key_can_access_project(db, auth, project)
    # GH #70 — project scope lock before any row lock or mutation:
    # serializes with project merge (which relocates knowledge rows) and
    # refuses writes to a merged-away project.
    from sessionfs.server.services.scope_locks import (
        lock_project_scope_authorized,
    )

    # GH #70 — lock, then re-authorize against the re-read project.
    await lock_project_scope_authorized(db, project, edit=True, auth=auth)

    result = await db.execute(
        select(KnowledgeEntry).where(
            KnowledgeEntry.id == entry_id,
            KnowledgeEntry.project_id == project_id,
        )
    )
    entry = result.scalar_one_or_none()
    if not entry:
        raise HTTPException(404, "Entry not found")

    if getattr(entry, "claim_class", "note") == "claim":
        raise HTTPException(409, "Entry is already a claim")

    # Quality gates
    failures: list[str] = []
    if entry.confidence < 0.8:
        failures.append(f"confidence {entry.confidence:.1f} < 0.8")
    if len(entry.content) < 50:
        failures.append(f"content length {len(entry.content)} < 50 chars")

    # Near-duplicate check
    recent_result = await db.execute(
        select(KnowledgeEntry.content)
        .where(
            KnowledgeEntry.project_id == project_id,
            KnowledgeEntry.claim_class == "claim",
            KnowledgeEntry.dismissed == False,  # noqa: E712
        )
        .order_by(KnowledgeEntry.created_at.desc())
        .limit(50)
    )
    for (existing_content,) in recent_result.all():
        if _word_overlap(entry.content, existing_content) > 0.85:
            failures.append("near-duplicate of existing claim")
            break

    if failures:
        raise HTTPException(
            422, f"Cannot promote: {'; '.join(failures)}"
        )

    from sessionfs.server.services.approvals import (
        apply_pending_supersede,
        kb_promotion_gate,
    )

    # A person's explicit promote may raise a rejected request again.
    gate = await kb_promotion_gate(
        db, entry, user.id, project=project, reraise_rejected=True
    )
    if gate.blocked:
        await db.commit()
        await db.refresh(entry)
        response.status_code = 202
        held = _entry_to_response(entry)
        held.approvals = gate.approvals
        held.approval_reasons = gate.reasons
        held.warnings = gate.warnings
        return held

    now = datetime.now(timezone.utc)
    entry.claim_class = "claim"
    entry.promoted_at = now
    entry.promoted_by = user.id
    entry.approval_pending = False
    entry.actor_type = auth.actor_type
    entry.service_key_id = auth.service_key_id
    entry.service_key_name = auth.service_key_name
    await apply_pending_supersede(db, entry, actor_id=user.id)
    await db.commit()
    await db.refresh(entry)

    promoted = _entry_to_response(entry)
    promoted.warnings = gate.warnings
    return promoted


class BulkPromoteRequest(BaseModel):
    """v0.10.12 tk_c64915570f4d4042 — body for bulk-promote."""

    min_length: int = Field(50, ge=1, le=10_000)
    # Codex R1 LOW (tk_03263e280f4b4732): parity with the single-entry
    # promote gate (also 0.8). A 0.85 default would skip entries that
    # PUT /entries/{id}/promote would happily accept one-by-one.
    min_confidence: float = Field(0.8, ge=0.0, le=1.0)
    set_confidence: float | None = Field(None, ge=0.0, le=1.0)
    entry_type: str | None = Field(None, max_length=64)
    dry_run: bool = True
    # Notes written by people who can view but not edit the project are
    # left out (and counted in reader_notes_excluded) unless this is set.
    include_reader_notes: bool = False


@router.post(
    "/{project_id}/entries/bulk-promote",
)
async def bulk_promote_entries(
    project_id: str,
    body: BulkPromoteRequest,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """v0.10.12 tk_c64915570f4d4042 — promote eligible KB notes to
    claims in one operation. The v0.10.10 confidence-clamp bug left
    many production projects with hundreds of stuck note entries;
    this is the practical repair path.

    `dry_run=true` (default) computes the decision but writes nothing.
    Notes by non-editors are excluded unless `include_reader_notes=true`.
    Returns `{promoted, skipped, reasons, promoted_ids, dry_run,
    reader_notes_excluded}`.
    """
    project = await _get_editable_project_or_404(project_id, db, user.id)
    # GH #70 — project scope lock before any row lock or mutation:
    # serializes with project merge (which relocates knowledge rows) and
    # refuses writes to a merged-away project.
    from sessionfs.server.services.scope_locks import (
        lock_project_scope_authorized,
    )

    # GH #70 — lock, then re-authorize against the re-read project.
    await lock_project_scope_authorized(db, project, edit=True, user_id=user.id)

    from sessionfs.server.services.bulk_promote import promote_eligible_notes

    result = await promote_eligible_notes(
        db,
        project_id,
        user_id=user.id,
        min_length=body.min_length,
        min_confidence=body.min_confidence,
        set_confidence=body.set_confidence,
        entry_type=body.entry_type,
        dry_run=body.dry_run,
        project=project,
        include_reader_notes=body.include_reader_notes,
    )
    return result.to_dict()


@router.put(
    "/{project_id}/entries/{entry_id}/confidence",
    response_model=KnowledgeEntryResponse,
)
async def update_entry_confidence(
    project_id: str,
    entry_id: int,
    body: ConfidenceUpdateRequest,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> KnowledgeEntryResponse:
    """v0.10.10 tk_483cede83deb443b — update a knowledge entry's confidence.

    Before this endpoint, PUT /entries/{id} only handled dismiss/un-dismiss,
    so confidence updates were being silently dropped — entries stayed at
    their original score (typically 0.7 for notes) and could never clear
    the 0.8 promotion gate. After updating confidence, callers can hit
    PUT /entries/{id}/promote to attempt the claim_class transition;
    that endpoint surfaces clear 422 errors when other gates fail
    (content length, near-duplicate).

    Does NOT auto-promote — keeps confidence orthogonal to claim_class
    transitions. Use /promote explicitly after updating confidence.
    """
    project = await _get_editable_project_or_404(project_id, db, user.id)
    # GH #70 — project scope lock before any row lock or mutation:
    # serializes with project merge (which relocates knowledge rows) and
    # refuses writes to a merged-away project.
    from sessionfs.server.services.scope_locks import (
        lock_project_scope_authorized,
    )

    # GH #70 — lock, then re-authorize against the re-read project.
    await lock_project_scope_authorized(db, project, edit=True, user_id=user.id)
    entry = (
        await db.execute(
            select(KnowledgeEntry).where(
                KnowledgeEntry.id == entry_id,
                KnowledgeEntry.project_id == project_id,
            )
        )
    ).scalar_one_or_none()
    if entry is None:
        raise HTTPException(404, "Entry not found")
    entry.confidence = body.confidence
    await db.commit()
    await db.refresh(entry)
    return _entry_to_response(entry)


# ---------------------------------------------------------------------------
# Rebuild
# ---------------------------------------------------------------------------


class RebuildResponse(BaseModel):
    project_id: str
    freshness_updated: int
    entries_compiled: int
    context_words: int
    section_pages_updated: int
    concept_pages_updated: int


@router.post("/{project_id}/rebuild", response_model=RebuildResponse)
async def rebuild_project(
    project_id: str,
    body: CompileRequest | None = None,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> RebuildResponse:
    """Atomic rebuild: refresh freshness, recompile context + pages from all
    active claims. Equivalent to compile() with every active claim treated
    as pending.

    tk_bc3c02a63e994717 — v0.10.13 fail-closed refactor. The destructive
    reset (NULL compiled_at + clear context_document on every active
    claim) now happens INSIDE compile_project_context under
    `force_rebuild=True`, joined to the same atomic commit as the
    recompile. If the LLM call or any downstream step fails, the wipe
    rolls back too — the prior good projection survives.

    Before v0.10.13, this route committed the wipe BEFORE calling
    compile, so a compile crash left the project's context document
    empty AND every claim's compiled_at NULL. That was the
    2026-05-20 data-loss vector on proj_c0242b0fccbd48b4.
    """
    project = await _get_editable_project_or_404(project_id, db, user.id)
    org_id, owner_id = project_scope(project)
    async with org_slot(db, "compile", org_id=org_id, user_id=owner_id):
        return await _rebuild_project(project_id, body, user, db)


async def _rebuild_project(
    project_id: str,
    body: CompileRequest | None,
    user: User,
    db: AsyncSession,
) -> RebuildResponse:
    await _get_editable_project_or_404(project_id, db, user.id)

    from sessionfs.server.services.compiler import (
        auto_generate_concepts,
        compile_project_context,
    )

    # GH #70 — no scope lock or write here. compile_project_context takes
    # the project scope lock itself (re-authorizing the caller and refusing
    # a merged-away project) and releases it around its LLM round-trip; a
    # lock or freshness UPDATE taken here would be held across that call.
    # The freshness count reported below comes from the pass compile
    # actually committed.
    compile_stats: dict = {}
    body = body or CompileRequest()
    compilation = await compile_project_context(
        project_id=project_id,
        user_id=user.id,
        db=db,
        api_key=body.llm_api_key,
        model=body.model or "claude-sonnet-4",
        provider=body.provider,
        base_url=body.base_url,
        force_rebuild=True,
        stats=compile_stats,
        edit=True,
    )
    freshness_updated = int(compile_stats.get("freshness_updated", 0))

    entries_compiled = compilation.entries_compiled if compilation else 0

    # Get updated context word count
    project_result = await db.execute(select(Project).where(Project.id == project_id))
    project = project_result.scalar_one_or_none()
    context_words = len((project.context_document or "").split()) if project else 0

    # Step 3: Regenerate concept pages
    concept_count = 0
    try:
        concepts = await auto_generate_concepts(
            project_id=project_id,
            user_id=user.id,
            db=db,
            api_key=body.llm_api_key,
            model=body.model or "claude-sonnet-4",
            provider=body.provider,
            base_url=body.base_url,
            edit=True,
        )
        concept_count = len(concepts)
    except Exception:
        logger.warning("Concept generation during rebuild failed (non-fatal)", exc_info=True)

    # Count section pages that were touched
    from sessionfs.server.db.models import KnowledgePage
    section_result = await db.execute(
        select(func.count(KnowledgePage.id)).where(
            KnowledgePage.project_id == project_id,
            KnowledgePage.page_type == "section",
        )
    )
    section_count = section_result.scalar() or 0

    return RebuildResponse(
        project_id=project_id,
        freshness_updated=freshness_updated,
        entries_compiled=entries_compiled,
        context_words=context_words,
        section_pages_updated=section_count,
        concept_pages_updated=concept_count,
    )
