"""Handoff routes: create, claim, inbox, sent + v0.10.9 revoke/decline/comments/events."""

from __future__ import annotations

import hashlib
import hmac
import logging
import secrets
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Header, Depends, HTTPException, Request
from sqlalchemy import or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from sessionfs.server.auth.dependencies import (
    AuthContext,
    get_current_user,
    require_scope,
)
from sessionfs.server.db.engine import get_db
from sessionfs.server.db.models import (
    Handoff,
    HandoffAttachment,
    HandoffComment,
    HandoffEvent,
    Project,
    Session,
    Team,
    TeamMember,
    User,
)
from sessionfs.server.services.handoff_helpers import (
    assert_service_key_handoff_boundary,
    claim_inbox_match,
    lazy_expire,
    parse_event_payload,
    persist_lazy_expire,
    resolve_handoff_source_project,
    resolve_sender_source_project,
    team_ids_for_user,
    validate_attachments_for_recipient,
    validate_attachments_for_sender,
    validate_provenance_for_sender,
    write_event,
)
from sessionfs.server.metrics import HANDOFF_CLAIM_TOTAL, HANDOFF_CREATE_TOTAL
from sessionfs.server.tier_gate import UserContext, check_feature, get_user_context
from sessionfs.session_id import generate_session_id

logger = logging.getLogger("sessionfs.api")
from sessionfs.server.schemas.handoffs import (
    ActiveTicketPayload,
    CreateHandoffRequest,
    DeclineHandoffRequest,
    DroppedAttachment,
    HandoffAttachmentResponse,
    HandoffCommentCreate,
    HandoffCommentResponse,
    HandoffEventResponse,
    HandoffListResponse,
    HandoffPreviewResponse,
    HandoffResponse,
    HandoffSummaryResponse,
    PreviewMessage,
    RevokeHandoffRequest,
)

router = APIRouter(prefix="/api/v1/handoffs", tags=["handoffs"])

HANDOFF_EXPIRY_DAYS = 7
HANDOFF_DEFAULT_EXPIRES_HOURS = 168  # 7d, matches HANDOFF_EXPIRY_DAYS
HANDOFF_MAX_EXPIRES_HOURS_STANDARD = 720  # 30d (Free/Pro/Team)
HANDOFF_MAX_EXPIRES_HOURS_ENTERPRISE = 2160  # 90d (Enterprise only)
HANDOFF_COMMENT_PAGE_LIMIT = 200
HANDOFF_EVENT_PAGE_LIMIT = 200


def _clamp_expires_hours(requested: int | None, tier_value: str) -> int:
    """Clamp the requested expires_in_hours to tier-permitted ceiling.
    Default 168 (7d) preserves the v0.10.8 HANDOFF_EXPIRY_DAYS contract.
    Enterprise tier may go up to 90d; everyone else caps at 30d."""
    if requested is None:
        return HANDOFF_DEFAULT_EXPIRES_HOURS
    ceiling = (
        HANDOFF_MAX_EXPIRES_HOURS_ENTERPRISE
        if tier_value == "enterprise"
        else HANDOFF_MAX_EXPIRES_HOURS_STANDARD
    )
    return max(1, min(requested, ceiling))


def normalize_email(value: str | None) -> str:
    """Strip + lowercase. Single source of truth for handoff email keys.

    Used at write time (recipient_email_normalized column), at read time
    in the inbox legacy fallback, in admin cleanup, and in migration 032
    backfill. Anywhere we compare emails for equality, route them
    through here so the on-disk column matches what queries look for.
    Returns "" (not None) so callers can compare directly without a
    None-guard.
    """
    return (value or "").strip().lower()


def _generate_handoff_id() -> str:
    """Generate a handoff ID like hnd_xxxxxxxxxx."""
    return f"hnd_{secrets.token_hex(8)}"


def _effective_status(handoff: Handoff) -> str:
    """Derive status from stored status + expiry."""
    if handoff.status == "claimed":
        return "claimed"
    if handoff.expires_at:
        exp = handoff.expires_at.replace(tzinfo=timezone.utc) if handoff.expires_at.tzinfo is None else handoff.expires_at
        if exp < datetime.now(timezone.utc):
            return "expired"
    return handoff.status


def _handoff_to_response(
    handoff: Handoff,
    sender_email: str,
    session: Session | None = None,
    session_title: str | None = None,
    session_tool: str | None = None,
    *,
    attachments: list[HandoffAttachment] | None = None,
    comments: list[HandoffComment] | None = None,
    events: list[HandoffEvent] | None = None,
    active_ticket_payload: ActiveTicketPayload | None = None,
    dropped_attachments: list[DroppedAttachment] | None = None,
) -> HandoffResponse:
    # Prefer snapshot fields (immune to session-ID reuse) over live session
    snap_title = getattr(handoff, "snapshot_title", None)
    snap_tool = getattr(handoff, "snapshot_tool", None)
    snap_model = getattr(handoff, "snapshot_model_id", None)
    snap_msgs = getattr(handoff, "snapshot_message_count", None)
    snap_tokens = getattr(handoff, "snapshot_total_tokens", None)

    return HandoffResponse(
        id=handoff.id,
        session_id=handoff.session_id,
        recipient_session_id=getattr(handoff, "recipient_session_id", None),
        sender_email=sender_email,
        recipient_email=handoff.recipient_email,
        recipient_user_id=getattr(handoff, "recipient_user_id", None),
        recipient_team_id=getattr(handoff, "recipient_team_id", None),
        message=handoff.message,
        status=_effective_status(handoff),
        session_title=session_title or snap_title or (session.title if session else None),
        session_tool=session_tool or snap_tool or (session.source_tool if session else None),
        session_model_id=snap_model or (session.model_id if session else None),
        session_message_count=snap_msgs if snap_msgs is not None else (session.message_count if session else None),
        session_total_tokens=snap_tokens if snap_tokens is not None else (
            (session.total_input_tokens or 0) + (session.total_output_tokens or 0)
            if session else None
        ),
        created_at=handoff.created_at,
        claimed_at=handoff.claimed_at,
        expires_at=handoff.expires_at,
        # v0.10.9 fields — None/[] when row predates v0.10.9 schema
        ticket_id=getattr(handoff, "ticket_id", None),
        persona_name=getattr(handoff, "persona_name", None),
        revoked_at=getattr(handoff, "revoked_at", None),
        revoked_by_user_id=getattr(handoff, "revoked_by_user_id", None),
        revoke_reason=getattr(handoff, "revoke_reason", None),
        handoff_kind=getattr(handoff, "handoff_kind", None) or "individual",
        viewed_at=getattr(handoff, "viewed_at", None),
        snapshot_persona_name=getattr(handoff, "snapshot_persona_name", None),
        snapshot_ticket_title=getattr(handoff, "snapshot_ticket_title", None),
        sender_tier_snapshot=getattr(handoff, "sender_tier_snapshot", None),
        source_project_id=getattr(handoff, "source_project_id", None),
        attachments=[
            HandoffAttachmentResponse(
                kind=att.kind,
                ref_id=att.ref_id,
                project_id=att.project_id or None,
                created_at=att.created_at,
            )
            for att in (attachments or [])
        ],
        comments=[
            HandoffCommentResponse(
                id=c.id,
                handoff_id=c.handoff_id,
                author_user_id=c.author_user_id,
                content=c.content,
                created_at=c.created_at,
            )
            for c in (comments or [])
        ],
        events=[
            HandoffEventResponse(
                id=e.id,
                handoff_id=e.handoff_id,
                event_type=e.event_type,
                actor_user_id=e.actor_user_id,
                payload=parse_event_payload(e.payload),
                created_at=e.created_at,
            )
            for e in (events or [])
        ],
        active_ticket_payload=active_ticket_payload,
        dropped_attachments=list(dropped_attachments or []),
    )


@router.post("", status_code=201, response_model=HandoffResponse)
async def create_handoff(
    body: CreateHandoffRequest,
    request: Request,
    auth: AuthContext = Depends(require_scope("handoffs:write")),
    ctx: UserContext = Depends(get_user_context),
    db: AsyncSession = Depends(get_db),
):
    """Create a handoff — push session to recipient.

    v0.10.9 — recipient may be specified as exactly one of:
    recipient_email (any user, by email — same as v0.10.8),
    recipient_user_id (direct account match), or
    recipient_team_id (team handoff, Team+ tier required).
    Optional provenance: ticket_id + persona_name (validated against
    session's project). Optional attachments: kb_entry / wiki_page /
    ticket refs (validated against session's project).

    v0.10.10 — accepts service keys with `handoffs:write` scope via
    require_scope. The created event records actor_type='service_key'
    when a service key was used (Codex R1 HIGH 2).
    """
    user = auth.user
    check_feature(ctx, "handoff")

    # Team handoffs require Team+ tier (gates broadcast/first-come team flow).
    # A team belongs to one org and a person can belong to several, so the
    # TEAM'S org plan decides when the sender is a member there; otherwise
    # (unknown team, not a member, service key) the caller's own context
    # answers as before and the team checks below give the 404/403.
    if body.recipient_team_id is not None:
        gate_ctx = ctx
        if auth.key_kind != "service":
            from sessionfs.server.tier_gate import build_org_user_context

            team_org_id = (
                await db.execute(
                    select(Team.org_id).where(Team.id == body.recipient_team_id)
                )
            ).scalar_one_or_none()
            if team_org_id is not None:
                gate_ctx = (
                    await build_org_user_context(user, team_org_id, db)
                ) or ctx
        check_feature(gate_ctx, "team_handoff")

    # Verify session exists and belongs to sender
    result = await db.execute(
        select(Session).where(Session.id == body.session_id, Session.user_id == user.id)
    )
    session = result.scalar_one_or_none()
    if session is None:
        raise HTTPException(status_code=404, detail="Session not found")

    # Codex R5 HIGH 2 — service-key org/project boundary BEFORE any
    # state change. Resolves the source session's project and asserts
    # it belongs to the service key's org (+ project allowlist).
    # User-key callers are unaffected. No Handoff row exists yet, so the
    # durable anchor is None and the session's project is authoritative.
    await assert_service_key_handoff_boundary(db, auth, None, session)

    # If team handoff, validate the team exists and the sender belongs to it
    # (you can only hand off to teams you're a member of).
    resolved_team: Team | None = None
    if body.recipient_team_id is not None:
        resolved_team = (
            await db.execute(
                select(Team).where(Team.id == body.recipient_team_id)
            )
        ).scalar_one_or_none()
        if resolved_team is None:
            raise HTTPException(status_code=404, detail="Team not found")
        is_member = (
            await db.execute(
                select(TeamMember.id).where(
                    TeamMember.team_id == body.recipient_team_id,
                    TeamMember.user_id == user.id,
                )
            )
        ).scalar_one_or_none()
        if is_member is None:
            raise HTTPException(
                status_code=403,
                detail="Sender must be a member of the recipient team",
            )

    # If recipient_user_id, validate user exists (case-insensitive email lookup not needed here)
    if body.recipient_user_id is not None:
        target_user = (
            await db.execute(
                select(User.id, User.email).where(User.id == body.recipient_user_id)
            )
        ).one_or_none()
        if target_user is None:
            raise HTTPException(status_code=404, detail="Recipient user not found")

    # GH #70 — resolve the handoff's durable project anchor up front.
    # It is stored on the row (source_project_id) so the persona
    # stranding guards and the merge persona-reference rewrite can
    # attribute PENDING handoffs to a project without re-resolving the
    # session's remote (legacy sessions have project_id NULL).
    # Shield-SR L1 (0.34.6 review): the refs are checked against this project, so
    # a user-key sender must be able to read it — a project found only by
    # the session's git remote is not proof of access. An unreadable one
    # counts as no source project (same refusal as an unregistered one).
    source_project = await resolve_sender_source_project(db, auth, session)

    # GH #70 (Codex R10) — a persona-bearing handoff validates the
    # persona, then INSERTs: without the project scope lock the persona
    # could be deleted, the project transferred, or a merge's rename
    # could land between the check and the write. The delete/transfer
    # guards count pending handoffs and merge rewrites persona references
    # under the same lock, so take it (with re-authorization against the
    # refreshed project), then re-read and revalidate everything before
    # inserting. The lock is held until the commit at the end.
    if body.persona_name and source_project is not None:
        from sessionfs.server.services.scope_locks import (
            lock_project_scope_authorized,
        )

        await lock_project_scope_authorized(db, source_project, auth=auth)
        # Re-read the session under the lock — ownership/existence may
        # have changed while we waited.
        session = (
            await db.execute(
                select(Session)
                .where(Session.id == body.session_id)
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
        if session is None or session.user_id != user.id:
            raise HTTPException(status_code=404, detail="Session not found")
        # The anchor must still resolve to the project we locked; a
        # concurrent re-link would have changed it.
        recheck_project = await resolve_sender_source_project(db, auth, session)
        if recheck_project is None or recheck_project.id != source_project.id:
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "handoff_project_changed",
                    "message": (
                        "The session's project changed concurrently; "
                        "retry the handoff creation."
                    ),
                },
            )

    # Validate provenance + attachments against the session's project scope.
    try:
        snap_ticket_title, snap_persona_name = await validate_provenance_for_sender(
            db,
            auth=auth,
            session=session,
            ticket_id=body.ticket_id,
            persona_name=body.persona_name,
            project=source_project,
            project_resolved=True,
        )
        await validate_attachments_for_sender(
            db,
            sender_id=user.id,
            session=session,
            attachments=[a.model_dump() for a in body.attachments],
            project=source_project,
            project_resolved=True,
        )
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))

    # Tier-aware expiry clamp. Enterprise gets up to 90d; everyone else 30d.
    expires_hours = _clamp_expires_hours(body.expires_in_hours, ctx.effective_tier.value)

    now = datetime.now(timezone.utc)
    total_tokens = (session.total_input_tokens or 0) + (session.total_output_tokens or 0)
    handoff_kind = "team" if body.recipient_team_id is not None else "individual"
    handoff = Handoff(
        id=_generate_handoff_id(),
        session_id=body.session_id,
        sender_id=user.id,
        recipient_email=body.recipient_email,
        # Lowercased + stripped copy used by inbox lookups via the
        # dedicated index (migration 032). Keep raw `recipient_email`
        # for display. Routed through the shared helper so the runtime
        # write path, the migration backfill, and admin cleanup all
        # produce byte-identical keys.
        recipient_email_normalized=normalize_email(body.recipient_email) or None,
        recipient_user_id=body.recipient_user_id,
        recipient_team_id=body.recipient_team_id,
        message=body.message,
        status="pending",
        created_at=now,
        expires_at=now + timedelta(hours=expires_hours),
        # Snapshot metadata at creation — immune to session-ID reuse
        snapshot_title=session.title,
        snapshot_tool=session.source_tool,
        snapshot_model_id=session.model_id,
        snapshot_message_count=session.message_count,
        snapshot_total_tokens=total_tokens or None,
        # v0.10.9 provenance + display snapshots + tier snapshot
        ticket_id=body.ticket_id,
        # GH #70 — the validated canonical name when provenance resolved it.
        persona_name=snap_persona_name or body.persona_name,
        handoff_kind=handoff_kind,
        snapshot_ticket_title=snap_ticket_title,
        snapshot_persona_name=snap_persona_name,
        sender_tier_snapshot=ctx.effective_tier.value,
        # GH #70 — durable project anchor for the stranding guards,
        # merge rewrite and claim-time resolution.
        source_project_id=source_project.id if source_project else None,
    )
    # P1 pre-signup landing — generate a single-purpose preview token.
    # Only the sha256 hash is stored; the raw token goes into the
    # recipient email link alone. Irrecoverable if lost.
    _preview_token = f"hpr_{secrets.token_hex(32)}"
    handoff.preview_token_hash = hashlib.sha256(
        _preview_token.encode()
    ).hexdigest()
    db.add(handoff)
    await db.flush()  # surface handoff.id for attachment + event FK

    # Attachments — stored with project_id (R2 MEDIUM #3) so the
    # recipient-side validator can do unambiguous (project_id, kind,
    # ref_id) lookup at claim time without slug ambiguity.
    # P2 (§3.3 A9) + GH #70: the durable anchor resolved above (prefers
    # session.project_id, falls back to remote resolution).
    project_id_for_atts: str | None = source_project.id if source_project else None
    for att in body.attachments:
        db.add(
            HandoffAttachment(
                handoff_id=handoff.id,
                kind=att.kind,
                ref_id=att.ref_id,
                project_id=project_id_for_atts or "",
                created_at=now,
            )
        )

    # Durable audit row. v0.10.10 — capture service-key provenance
    # (Codex R1 HIGH 2) so audit viewers can distinguish service-key
    # actions from direct human actions.
    await write_event(
        db,
        handoff_id=handoff.id,
        event_type="created",
        actor_user_id=user.id,
        payload={
            "handoff_kind": handoff_kind,
            "expires_in_hours": expires_hours,
            "attachment_count": len(body.attachments),
            "has_ticket": bool(body.ticket_id),
            "has_persona": bool(body.persona_name),
        },
        actor_type=auth.actor_type,
        service_key_id=auth.service_key_id,
        service_key_name=auth.service_key_name,
    )

    # M2: precompute the bounded preview ONCE here (authenticated, rate-limited
    # path) and store it on the row — the unauthenticated preview endpoint
    # serves ONLY this snapshot and never touches the blob store.
    try:
        _pv_blob_store = getattr(request.app.state, "blob_store", None)
        if _pv_blob_store and session.blob_key:
            import io as _io
            import json as _json
            import tarfile as _tarfile

            _pv_data = await _pv_blob_store.get(session.blob_key)
            if _pv_data:
                _pv_raw: list[dict] = []
                with _tarfile.open(fileobj=_io.BytesIO(_pv_data), mode="r:gz") as _tar:
                    for _m in _tar.getmembers():
                        if not _m.name.endswith("messages.jsonl"):
                            continue
                        _f = _tar.extractfile(_m)
                        if _f:
                            for _line in _f.read().decode("utf-8", errors="replace").splitlines():
                                _line = _line.strip()
                                if _line:
                                    _pv_raw.append(_json.loads(_line))
                        break
                handoff.preview_snapshot = _json.dumps(
                    _build_preview_snapshot(_pv_raw)
                )
    except Exception:
        logger.warning("Handoff preview snapshot build failed for %s", handoff.id)

    await db.commit()
    await db.refresh(handoff)
    HANDOFF_CREATE_TOTAL.inc()

    # Send handoff email if email service is available.
    # Team handoffs without a recipient_email skip the email step here —
    # Phase 4 will fan out to each team member's email separately.
    email_service = getattr(request.app.state, "email_service", None)
    if email_service is not None and body.recipient_email:
        try:
            total_tokens = (session.total_input_tokens or 0) + (session.total_output_tokens or 0)

            # Read workspace for git info
            git_remote = None
            git_branch = None
            blob_store = getattr(request.app.state, "blob_store", None)
            if blob_store and session.blob_key:
                try:
                    import io
                    import json
                    import tarfile

                    data = await blob_store.get(session.blob_key)
                    if data:
                        with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tar:
                            for member in tar.getmembers():
                                if member.name == "workspace.json":
                                    f = tar.extractfile(member)
                                    if f:
                                        workspace = json.loads(f.read())
                                        git_info = workspace.get("git", {})
                                        git_remote = git_info.get("remote_url")
                                        git_branch = git_info.get("branch")
                except Exception:
                    pass  # Non-critical — email still sends without git info

            # Resolve dashboard URL for the landing-page link (P1).
            _dashboard_url: str | None = getattr(
                request.app.state, "dashboard_url", None
            )
            if not _dashboard_url:
                import os
                _dashboard_url = os.environ.get(
                    "SFS_DASHBOARD_URL", ""
                ).rstrip("/") or None

            await email_service.send_handoff(
                to_email=body.recipient_email,
                sender_email=user.email,
                session_title=session.title,
                source_tool=session.source_tool,
                model_id=session.model_id,
                message_count=session.message_count or 0,
                total_tokens=total_tokens,
                git_remote=git_remote,
                git_branch=git_branch,
                sender_message=body.message,
                handoff_id=handoff.id,
                dashboard_url=_dashboard_url,
                preview_token=_preview_token,
            )
        except Exception:
            pass  # Email failure should not fail the handoff

    return _handoff_to_response(
        handoff,
        sender_email=user.email,
        session=session,
    )


@router.get("/inbox", response_model=HandoffListResponse)
async def inbox(
    include_team: bool = True,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """List handoffs sent TO this user.

    Three match paths (all OR-combined):
      1. recipient_email_normalized == user_email (indexed since migration 032)
      2. legacy raw recipient_email fallback for pre-migration rows
         (whitespace + mixed case)
      3. recipient_user_id == user.id (v0.10.9 direct account match)
      4. recipient_team_id IN (teams user belongs to) (v0.10.9 team handoff)

    Pass `include_team=false` to drop the team-handoff dimension.
    """
    from sqlalchemy import func as sa_func

    user_email_lower = normalize_email(user.email)
    user_team_ids = await team_ids_for_user(db, user.id) if include_team else []

    email_match = or_(
        Handoff.recipient_email_normalized == user_email_lower,
        # Safety net for pre-migration rows where the normalized
        # column is NULL. Migration 032 backfills these but a
        # self-hosted deploy may not have run it yet. Match the
        # raw column with the SAME normalization the runtime
        # write path uses (strip + lower) so a row with leading
        # whitespace doesn't slip past both predicates.
        (Handoff.recipient_email_normalized.is_(None))
        & (
            sa_func.lower(sa_func.trim(Handoff.recipient_email))
            == user_email_lower
        ),
    )
    user_id_match = Handoff.recipient_user_id == user.id
    predicates = [email_match, user_id_match]
    if user_team_ids:
        predicates.append(Handoff.recipient_team_id.in_(user_team_ids))

    result = await db.execute(
        select(Handoff)
        .where(or_(*predicates))
        .order_by(Handoff.created_at.desc())
    )
    handoffs = list(result.scalars().all())

    return HandoffListResponse(
        handoffs=await _hydrate_handoffs(db, handoffs, missing_sender_email="unknown"),
        total=len(handoffs),
    )


@router.get("/sent", response_model=HandoffListResponse)
async def sent(
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """List handoffs sent BY this user.

    Pre-perf-2 the inner loop set sender_email to user.email directly
    without doing a sender lookup. We preserve that — /sent is always
    the viewer's own handoffs, so falling back to viewer_email when the
    User row is unreachable matches the legacy behavior.
    """
    result = await db.execute(
        select(Handoff)
        .where(Handoff.sender_id == user.id)
        .order_by(Handoff.created_at.desc())
    )
    handoffs = list(result.scalars().all())

    return HandoffListResponse(
        handoffs=await _hydrate_handoffs(
            db, handoffs, missing_sender_email=user.email or "unknown"
        ),
        total=len(handoffs),
    )


async def _hydrate_handoffs(
    db: AsyncSession,
    handoffs: list[Handoff],
    *,
    missing_sender_email: str,
) -> list[HandoffResponse]:
    """Batch-load Senders + Sessions referenced by `handoffs` in one
    query each, then assemble responses without the N+1 round-trips.

    `missing_sender_email` is the fallback used when the User row for a
    sender_id is not found. /inbox passes "unknown" (matching the
    pre-perf-2 behavior so an inbox row never claims its OWN viewer is
    the sender). /sent passes the viewer's email since /sent is always
    the viewer's own handoffs.
    """
    if not handoffs:
        return []

    # Batch sender lookup. /sent always shares one sender (viewer); /inbox
    # can have many. Keep it generic — empty fetch when set is empty.
    sender_ids = {h.sender_id for h in handoffs}
    senders_by_id: dict[str, User] = {}
    if sender_ids:
        sender_result = await db.execute(
            select(User).where(User.id.in_(sender_ids))
        )
        senders_by_id = {s.id: s for s in sender_result.scalars().all()}

    # Batch session lookup.
    session_ids = {h.session_id for h in handoffs}
    sessions_by_id: dict[str, Session] = {}
    if session_ids:
        sessions_result = await db.execute(
            select(Session).where(Session.id.in_(session_ids))
        )
        sessions_by_id = {s.id: s for s in sessions_result.scalars().all()}

    out: list[HandoffResponse] = []
    for h in handoffs:
        sender = senders_by_id.get(h.sender_id)
        sender_email = sender.email if sender else missing_sender_email
        session = sessions_by_id.get(h.session_id)
        out.append(_handoff_to_response(
            h, sender_email=sender_email, session=session,
        ))
    return out


@router.get("/{handoff_id}", response_model=HandoffResponse)
async def get_handoff(
    handoff_id: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Get handoff details (auth required).

    Returns 404 — not 403 — when the caller is neither sender nor a
    valid recipient (individual/team). v0.10.9 design: handoff IDs leak
    secrets if existence is exposed to non-parties.

    Lazy expiry: pending handoffs past expires_at flip to 'expired' on
    this call (atomic, with audit event). Per Codex G, no background
    sweeper in v0.10.9.

    Recipient's first GET records viewed_at + a viewed event so the
    sender knows the handoff was opened (independent of claim).
    """
    result = await db.execute(select(Handoff).where(Handoff.id == handoff_id))
    handoff = result.scalar_one_or_none()
    if handoff is None:
        raise HTTPException(status_code=404, detail="Handoff not found")

    # Lazy expiry: flip pending→expired atomically + record audit event.
    # We do the in-memory check first so we know whether to issue the
    # UPDATE; the UPDATE itself uses WHERE status='pending' as a guard
    # against concurrent claims winning the race.
    if lazy_expire(handoff):
        flipped = await persist_lazy_expire(
            db, handoff_id=handoff.id, current_status="pending"
        )
        if flipped:
            await write_event(
                db,
                handoff_id=handoff.id,
                event_type="expired",
                actor_user_id=None,
            )
            await db.commit()
        else:
            # Concurrent claim/revoke won — reload to see canonical state.
            await db.refresh(handoff)

    # Sender always sees. Recipient sees by email/user_id/team membership.
    # Anything else → 404 (existence is sensitive).
    is_sender = user.id == handoff.sender_id
    if not (is_sender or await claim_inbox_match(db, user, handoff)):
        raise HTTPException(status_code=404, detail="Handoff not found")

    # Preserve the v0.10.8 410-on-expiry contract for callers that
    # branch on status; the lazy-expire UPDATE has already persisted
    # the new state but the route still surfaces 410 for symmetry with
    # the existing /summary + /claim endpoints.
    if handoff.status == "expired":
        raise HTTPException(status_code=410, detail="Handoff has expired")

    # Record viewed_at on first recipient view (does not apply to sender
    # opening their own handoff). Atomic, idempotent — only writes if
    # viewed_at is still NULL.
    if not is_sender and getattr(handoff, "viewed_at", None) is None:
        now = datetime.now(timezone.utc)
        viewed_update = await db.execute(
            update(Handoff)
            .where(Handoff.id == handoff.id, Handoff.viewed_at.is_(None))
            .values(viewed_at=now)
        )
        if viewed_update.rowcount == 1:
            await write_event(
                db,
                handoff_id=handoff.id,
                event_type="viewed",
                actor_user_id=user.id,
            )
            await db.commit()
            handoff.viewed_at = now

    # Look up sender email and session info
    sender = await db.execute(select(User).where(User.id == handoff.sender_id))
    sender_user = sender.scalar_one_or_none()
    sender_email = sender_user.email if sender_user else "unknown"

    session_result = await db.execute(select(Session).where(Session.id == handoff.session_id))
    session = session_result.scalar_one_or_none()

    # Hydrate attachments, comments, events for detail view.
    attachments = list(
        (
            await db.execute(
                select(HandoffAttachment)
                .where(HandoffAttachment.handoff_id == handoff.id)
                .order_by(HandoffAttachment.created_at.asc())
            )
        ).scalars().all()
    )
    comments = list(
        (
            await db.execute(
                select(HandoffComment)
                .where(HandoffComment.handoff_id == handoff.id)
                .order_by(HandoffComment.created_at.asc())
                .limit(HANDOFF_COMMENT_PAGE_LIMIT)
            )
        ).scalars().all()
    )
    events = list(
        (
            await db.execute(
                select(HandoffEvent)
                .where(HandoffEvent.handoff_id == handoff.id)
                .order_by(HandoffEvent.created_at.asc())
                .limit(HANDOFF_EVENT_PAGE_LIMIT)
            )
        ).scalars().all()
    )

    return _handoff_to_response(
        handoff,
        sender_email=sender_email,
        session=session,
        attachments=attachments,
        comments=comments,
        events=events,
    )


@router.post("/{handoff_id}/claim", response_model=HandoffResponse)
async def claim_handoff(
    handoff_id: str,
    request: Request,
    auth: AuthContext = Depends(require_scope("handoffs:write")),
    db: AsyncSession = Depends(get_db),
):
    """Claim a handoff — copy session data to recipient and mark as claimed.

    v0.10.10 — accepts service keys with `handoffs:write` scope. The
    claimed event records actor_type='service_key' when applicable.

    v0.10.9 — supports individual + team handoffs. Uses an atomic
    rowcount-1 UPDATE WHERE status='pending' so concurrent team-member
    claims serialize cleanly: the loser sees 409 with a hint pointing
    to the winning claimant. Returns active_ticket_payload (ticket +
    persona + project_id + lease_epoch) the recipient's CLI/MCP can
    drop into ~/.sessionfs/active_ticket.json. Cross-project attachment
    refs the recipient can't access are silently dropped but surfaced
    in dropped_attachments + an audit event.
    """
    user = auth.user
    result = await db.execute(select(Handoff).where(Handoff.id == handoff_id))
    handoff = result.scalar_one_or_none()
    if handoff is None:
        raise HTTPException(status_code=404, detail="Handoff not found")

    # R3 HIGH 1 — eligibility check FIRST. If the caller isn't a valid
    # recipient, return 404 without revealing whether the handoff is
    # pending vs claimed vs revoked vs expired. Lazy-expire writes are
    # held back until after authorization to prevent an unauthorized
    # caller from triggering a state-changing UPDATE.
    if not await claim_inbox_match(db, user, handoff):
        raise HTTPException(status_code=404, detail="Handoff not found")

    # Lazy expiry — only safe AFTER eligibility confirmed. Same pattern
    # as get_handoff. If we expire here the rest of the function will
    # see status='expired' and 410.
    if lazy_expire(handoff):
        flipped = await persist_lazy_expire(
            db, handoff_id=handoff.id, current_status="pending"
        )
        if flipped:
            await write_event(
                db,
                handoff_id=handoff.id,
                event_type="expired",
                actor_user_id=None,
            )
            await db.commit()
        else:
            await db.refresh(handoff)

    if handoff.status == "expired":
        raise HTTPException(status_code=410, detail="Handoff has expired")
    if handoff.status == "claimed":
        raise HTTPException(status_code=409, detail="Handoff already claimed")
    if handoff.status in {"revoked", "declined"}:
        raise HTTPException(
            status_code=409,
            detail=f"Handoff is {handoff.status} and cannot be claimed",
        )

    # Look up source session
    session_result = await db.execute(select(Session).where(Session.id == handoff.session_id))
    source_session = session_result.scalar_one_or_none()
    if source_session is None:
        raise HTTPException(status_code=404, detail="Source session no longer exists")

    # Codex R5 HIGH 2 — service-key boundary before atomic claim. A
    # cloud-agent key minted for org_A cannot claim a handoff whose
    # source session lives in org_B even if the backing user has
    # eligibility on both. GH #70 (R6 HIGH): authorize the DURABLE
    # anchor (source_project_id) AND the session's current project.
    await assert_service_key_handoff_boundary(db, auth, handoff, source_session)

    # GH #70 (Codex R10) — a persona-bearing claim must serialize with
    # merge's pending-handoff rename and with persona delete/transfer:
    # without the project scope lock the atomic UPDATE below could mark
    # the row claimed before merge rewrites its persona_name, returning
    # the OLD persona/project in the recipient's bundle. Take the source
    # project's scope lock (BEFORE the atomic UPDATE — a scope lock taken
    # after a row lock would deadlock against merge), then re-read the
    # handoff and re-run eligibility, status and the service-key boundary
    # under it. The lock is held until commit.
    #
    # Note: lock_project_scope (not the _authorized variant) — the claim
    # authorization is recipient eligibility + the service-key boundary,
    # NOT project access: a recipient without project access legitimately
    # claims and simply gets the persona dropped (see the visibility
    # check when the bundle is built below).
    if handoff.persona_name:
        from sessionfs.server.services.scope_locks import lock_project_scope

        claim_project = await resolve_handoff_source_project(
            db, handoff, source_session
        )
        if claim_project is not None:
            await lock_project_scope(db, claim_project)
            # Re-read the handoff under the lock — a merge (which holds
            # the same project locks) may have rewritten its persona and
            # moved its anchor while we waited.
            handoff = (
                await db.execute(
                    select(Handoff)
                    .where(Handoff.id == handoff_id)
                    .execution_options(populate_existing=True)
                )
            ).scalar_one()
            if not await claim_inbox_match(db, user, handoff):
                raise HTTPException(status_code=404, detail="Handoff not found")
            if lazy_expire(handoff):
                flipped = await persist_lazy_expire(
                    db, handoff_id=handoff.id, current_status="pending"
                )
                if flipped:
                    await write_event(
                        db,
                        handoff_id=handoff.id,
                        event_type="expired",
                        actor_user_id=None,
                    )
                    await db.commit()
                else:
                    await db.refresh(handoff)
            if handoff.status == "expired":
                raise HTTPException(status_code=410, detail="Handoff has expired")
            if handoff.status == "claimed":
                raise HTTPException(status_code=409, detail="Handoff already claimed")
            if handoff.status in {"revoked", "declined"}:
                raise HTTPException(
                    status_code=409,
                    detail=f"Handoff is {handoff.status} and cannot be claimed",
                )
            # The anchor must still resolve to the project we locked; a
            # merge committed while we waited moves it to the target.
            recheck_project = await resolve_handoff_source_project(
                db, handoff, source_session
            )
            if recheck_project is None or recheck_project.id != claim_project.id:
                raise HTTPException(
                    status_code=409,
                    detail={
                        "code": "handoff_project_changed",
                        "message": (
                            "The handoff's project changed concurrently "
                            "(a merge landed); retry the claim."
                        ),
                    },
                )
            # Re-read the source session under the lock too — a merge may
            # have reassigned its project while we waited, which changes the
            # session-side boundary the claim blob copies from.
            source_session = (
                await db.execute(
                    select(Session)
                    .where(Session.id == handoff.session_id)
                    .execution_options(populate_existing=True)
                )
            ).scalar_one_or_none()
            if source_session is None:
                raise HTTPException(
                    status_code=404, detail="Source session no longer exists"
                )
            # Re-assert the service-key boundary against the locked state,
            # using the re-read anchor (handoff) and session.
            await assert_service_key_handoff_boundary(db, auth, handoff, source_session)

    # R3 MEDIUM 2 — win the atomic claim BEFORE doing any blob copy
    # side effect. Pre-allocate new_session_id so we can include it in
    # the atomic UPDATE, but defer the blob copy + Session insert until
    # the UPDATE confirms we won the race. Race losers therefore never
    # write to object storage and never leave orphan blobs.
    blob_store = getattr(request.app.state, "blob_store", None)
    new_session_id = generate_session_id()
    now = datetime.now(timezone.utc)
    new_blob_key = f"sessions/{user.id}/{new_session_id}.tar.gz"

    claim_result = await db.execute(
        update(Handoff)
        .where(Handoff.id == handoff.id, Handoff.status == "pending")
        .values(
            status="claimed",
            recipient_id=user.id,
            recipient_session_id=new_session_id,
            claimed_at=now,
        )
    )
    if claim_result.rowcount != 1:
        # Lost the race — another claimer (or revoke) won. No blob copy
        # was attempted; nothing to clean up. Refresh + report 409 with
        # the canonical winner identity.
        await db.refresh(handoff)
        winner_email = None
        if handoff.recipient_id:
            w = (
                await db.execute(select(User.email).where(User.id == handoff.recipient_id))
            ).scalar_one_or_none()
            winner_email = w
        raise HTTPException(
            status_code=409,
            detail={
                "error": "claim_race_lost",
                "winner_user_id": handoff.recipient_id,
                "winner_email": winner_email,
                "current_status": handoff.status,
            },
        )

    # We won — now safe to copy the blob.
    if blob_store and source_session.blob_key:
        try:
            data = await blob_store.get(source_session.blob_key)
            if data:
                await blob_store.put(new_blob_key, data)
            else:
                logger.warning("Handoff claim: source blob empty for %s", handoff.session_id)
                new_blob_key = source_session.blob_key  # fallback: share blob
        except Exception:
            logger.exception("Handoff claim: failed to copy blob for %s", handoff.session_id)
            new_blob_key = source_session.blob_key  # fallback: share blob

    # Create new session record owned by recipient
    new_etag = hashlib.sha256(f"{new_session_id}{now.isoformat()}".encode()).hexdigest()[:16]
    copied_session = Session(
        id=new_session_id,
        user_id=user.id,
        title=source_session.title,
        tags=source_session.tags,
        source_tool=source_session.source_tool,
        source_tool_version=source_session.source_tool_version,
        original_session_id=source_session.id,
        model_provider=source_session.model_provider,
        model_id=source_session.model_id,
        message_count=source_session.message_count,
        turn_count=source_session.turn_count,
        tool_use_count=source_session.tool_use_count,
        total_input_tokens=source_session.total_input_tokens,
        total_output_tokens=source_session.total_output_tokens,
        duration_ms=source_session.duration_ms,
        blob_key=new_blob_key,
        blob_size_bytes=source_session.blob_size_bytes,
        etag=new_etag,
        parent_session_id=source_session.id,
        created_at=source_session.created_at,
        updated_at=now,
        uploaded_at=now,
        messages_text=source_session.messages_text,
        # C-site (§2.2C C3): denormalized snapshot on the copied
        # session row — NOT project resolution.  The session's
        # project_id (resolved above) is the authoritative anchor.
        git_remote_normalized=source_session.git_remote_normalized,
        git_branch=source_session.git_branch,
        git_commit=source_session.git_commit,
    )
    db.add(copied_session)

    # Validate attachments recipient can actually see; structurally drop
    # the rest. Dropped refs surface in the response + audit event for
    # the sender to investigate.
    attachments = list(
        (
            await db.execute(
                select(HandoffAttachment)
                .where(HandoffAttachment.handoff_id == handoff.id)
                .order_by(HandoffAttachment.created_at.asc())
            )
        ).scalars().all()
    )
    dropped_raw = await validate_attachments_for_recipient(
        db, recipient_id=user.id, attachments=attachments,
    )
    dropped = [DroppedAttachment(**d) for d in dropped_raw]
    # Filter the response attachment list to what survived validation,
    # so the recipient's UI doesn't render dangling refs.
    dropped_pairs = {(d.kind, d.ref_id) for d in dropped}
    visible_attachments = [a for a in attachments if (a.kind, a.ref_id) not in dropped_pairs]

    # Build active_ticket_payload — the recipient's CLI/MCP writes this
    # into ~/.sessionfs/active_ticket.json so their next command picks
    # up the right ticket + persona + project context automatically.
    #
    # R3 MEDIUM 1 — persona-only handoffs (persona_name set, ticket_id
    # absent) ALSO need project_id, otherwise write_bundle() rejects
    # the payload and the recipient agent can't load the persona. We
    # resolve project_id from the source session's git_remote when
    # ticket_id is not the source of truth.
    active_payload: ActiveTicketPayload | None = None
    if handoff.ticket_id or handoff.persona_name:
        from sessionfs.server.db.models import Ticket
        from sessionfs.server.services.handoff_helpers import _accessible_project_ids

        proj_id: str | None = None
        lease_epoch: int | None = None
        accessible: set[str] | None = None
        if handoff.ticket_id:
            # Re-validate ticket is still in a project the recipient can
            # see. If not, drop it from the payload and add a sentinel
            # to dropped_attachments so the recipient knows.
            t_row = (
                await db.execute(
                    select(Ticket.project_id, Ticket.lease_epoch).where(
                        Ticket.id == handoff.ticket_id
                    )
                )
            ).one_or_none()
            if t_row is not None:
                t_project_id, t_lease = t_row
                accessible = await _accessible_project_ids(db, user.id)
                if t_project_id in accessible:
                    proj_id = t_project_id
                    lease_epoch = t_lease
        # R3 MEDIUM 1 — persona-only path: resolve project_id so
        # write_bundle has what it needs. Only used when we don't
        # already have a project_id from ticket resolution above.
        # GH #70: the durable anchor (source_project_id, set at create)
        # is authoritative — it survives a merge reassigning the
        # session's project or its repo rows. Fall back to
        # session.project_id, then remote resolution (legacy rows whose
        # anchor stayed NULL).
        if proj_id is None and handoff.persona_name:
            src_proj_id: str | None = handoff.source_project_id
            if src_proj_id is None:
                src_proj_id = source_session.project_id
            if src_proj_id is None and source_session.git_remote_normalized:
                from sessionfs.server.services.project_resolver import (
                    resolve_project_by_remote,
                )
                proj = await resolve_project_by_remote(
                    db, source_session.git_remote_normalized,
                )
                src_proj_id = proj.id if proj else None
            if src_proj_id is not None:
                if accessible is None:
                    accessible = await _accessible_project_ids(db, user.id)
                if src_proj_id in accessible:
                    proj_id = src_proj_id

        # Drop persona from payload if we have a persona but no
        # accessible project to anchor it to — that's the only way
        # write_bundle would reject the payload downstream.
        keep_persona = handoff.persona_name if proj_id else None
        if handoff.persona_name and not proj_id:
            dropped.append(
                DroppedAttachment(
                    kind="persona",
                    ref_id=handoff.persona_name,
                    reason="project_not_accessible",
                )
            )
        elif keep_persona and proj_id:
            # GH #70 (Codex R10): resolve the persona with the
            # RECIPIENT's AuthContext and current project scope. An org
            # persona is only visible to a recipient who can see that
            # org (member for user keys, own org for service keys); a
            # soft-deleted or transferred persona no longer resolves.
            # Drop it with the existing dropped-reference reporting so
            # the recipient knows why their bundle lost the persona.
            from sessionfs.server.services.personas import (
                resolve_persona,
                visible_persona_org_id_for_auth,
            )

            persona_project = (
                await db.execute(
                    select(Project).where(Project.id == proj_id)
                )
            ).scalar_one_or_none()
            resolved_persona = None
            if persona_project is not None:
                resolved_persona = await resolve_persona(
                    db,
                    proj_id,
                    keep_persona,
                    org_id=await visible_persona_org_id_for_auth(
                        db, persona_project, auth
                    ),
                    active_only=True,
                )
            if resolved_persona is None:
                dropped.append(
                    DroppedAttachment(
                        kind="persona",
                        ref_id=handoff.persona_name,
                        reason="persona_not_visible",
                    )
                )
                keep_persona = None
            else:
                # Store the canonical name, never the sender's spelling.
                keep_persona = resolved_persona.name
        active_payload = ActiveTicketPayload(
            ticket_id=handoff.ticket_id if proj_id else None,
            persona_name=keep_persona,
            project_id=proj_id,
            lease_epoch=lease_epoch,
        )

    # Refresh in-memory handoff so the response reflects the updated
    # status/claimed_at/recipient_id we wrote via UPDATE above.
    await db.refresh(handoff)

    await write_event(
        db,
        handoff_id=handoff.id,
        event_type="claimed",
        actor_user_id=user.id,
        actor_type=auth.actor_type,
        service_key_id=auth.service_key_id,
        service_key_name=auth.service_key_name,
        payload={
            "new_session_id": new_session_id,
            "dropped_attachment_count": len(dropped),
            "active_ticket_id": active_payload.ticket_id if active_payload else None,
        },
    )

    await db.commit()
    await db.refresh(handoff)
    HANDOFF_CLAIM_TOTAL.inc()

    logger.info(
        "Handoff %s claimed: session %s copied to %s for user %s",
        handoff_id, handoff.session_id, new_session_id, user.email,
    )

    # Look up sender email
    sender = await db.execute(select(User).where(User.id == handoff.sender_id))
    sender_user = sender.scalar_one_or_none()
    sender_email = sender_user.email if sender_user else "unknown"

    # Notify sender that recipient claimed (best-effort; never fails op).
    email_service = getattr(request.app.state, "email_service", None)
    if email_service is not None and sender_user is not None and sender_user.email:
        try:
            await email_service.send_handoff_claimed(
                to_email=sender_user.email,
                recipient_email=user.email or "unknown",
                session_title=handoff.snapshot_title,
                handoff_id=handoff.id,
            )
        except Exception:
            logger.exception("Handoff %s claim-notify email failed", handoff.id)

    return _handoff_to_response(
        handoff,
        sender_email=sender_email,
        session=copied_session,
        attachments=visible_attachments,
        active_ticket_payload=active_payload,
        dropped_attachments=dropped,
    )


def _generate_comment_id() -> str:
    return f"hcm_{secrets.token_hex(8)}"


@router.post("/{handoff_id}/revoke", response_model=HandoffResponse)
async def revoke_handoff(
    handoff_id: str,
    body: RevokeHandoffRequest,
    request: Request,
    auth: AuthContext = Depends(require_scope("handoffs:write")),
    db: AsyncSession = Depends(get_db),
):
    """Sender (or org admin override — Phase 3) revokes a pending handoff.
    Atomic UPDATE WHERE status='pending' guards against a claim winning
    the race; loser sees 409 with the canonical status.

    v0.10.10 — accepts service keys with `handoffs:write` scope.
    """
    user = auth.user
    result = await db.execute(select(Handoff).where(Handoff.id == handoff_id))
    handoff = result.scalar_one_or_none()
    if handoff is None:
        raise HTTPException(status_code=404, detail="Handoff not found")

    # Only the sender can revoke in v0.10.9 scope (admin-override deferred).
    if user.id != handoff.sender_id:
        # 404 — recipient shouldn't even learn revoke is an option for them.
        raise HTTPException(status_code=404, detail="Handoff not found")

    # Codex R5 HIGH 2 + R6 MEDIUM — service-key boundary before any
    # state change. Helper now denies on None source session (orphan
    # handoff) so service keys can't mutate handoffs without an anchor.
    src = (
        await db.execute(select(Session).where(Session.id == handoff.session_id))
    ).scalar_one_or_none()
    await assert_service_key_handoff_boundary(db, auth, handoff, src)

    if handoff.status != "pending":
        raise HTTPException(
            status_code=409,
            detail=f"Cannot revoke a {handoff.status} handoff",
        )

    now = datetime.now(timezone.utc)
    update_result = await db.execute(
        update(Handoff)
        .where(Handoff.id == handoff.id, Handoff.status == "pending")
        .values(
            status="revoked",
            revoked_at=now,
            revoked_by_user_id=user.id,
            revoke_reason=body.reason,
        )
    )
    if update_result.rowcount != 1:
        await db.refresh(handoff)
        raise HTTPException(
            status_code=409,
            detail=f"Cannot revoke a {handoff.status} handoff",
        )

    await write_event(
        db,
        handoff_id=handoff.id,
        event_type="revoked",
        actor_user_id=user.id,
        actor_type=auth.actor_type,
        service_key_id=auth.service_key_id,
        service_key_name=auth.service_key_name,
        payload={"reason": body.reason},
    )
    await db.commit()
    await db.refresh(handoff)

    sender_email = user.email

    # Notify recipient (individual handoffs with an email only). Team
    # handoffs without a stable per-recipient email are skipped here —
    # they'd require fanning out to each team member, deferred to a
    # later phase.
    email_service = getattr(request.app.state, "email_service", None)
    if (
        email_service is not None
        and handoff.recipient_email
        and handoff.handoff_kind == "individual"
    ):
        try:
            await email_service.send_handoff_revoked(
                to_email=handoff.recipient_email,
                sender_email=sender_email or "unknown",
                session_title=handoff.snapshot_title,
                reason=body.reason,
                handoff_id=handoff.id,
            )
        except Exception:
            logger.exception("Handoff %s revoke-notify email failed", handoff.id)

    return _handoff_to_response(handoff, sender_email=sender_email)


@router.post("/{handoff_id}/decline", response_model=HandoffResponse)
async def decline_handoff(
    handoff_id: str,
    body: DeclineHandoffRequest,
    request: Request,
    auth: AuthContext = Depends(require_scope("handoffs:write")),
    db: AsyncSession = Depends(get_db),
):
    """Recipient explicitly declines a pending handoff (optional reason).
    Status flips pending → declined atomically; sender can then redirect.

    v0.10.10 — accepts service keys with `handoffs:write` scope.
    """
    user = auth.user
    result = await db.execute(select(Handoff).where(Handoff.id == handoff_id))
    handoff = result.scalar_one_or_none()
    if handoff is None:
        raise HTTPException(status_code=404, detail="Handoff not found")

    # R3 HIGH 1 — eligibility check before status check. A non-recipient
    # otherwise distinguishes pending (would 200) from non-pending (409)
    # via the response code.
    if not await claim_inbox_match(db, user, handoff):
        raise HTTPException(status_code=404, detail="Handoff not found")

    # Codex R5 HIGH 2 + R6 MEDIUM — service-key boundary before any
    # state change. Helper now denies on None source session (orphan
    # handoff) so service keys can't mutate handoffs without an anchor.
    src = (
        await db.execute(select(Session).where(Session.id == handoff.session_id))
    ).scalar_one_or_none()
    await assert_service_key_handoff_boundary(db, auth, handoff, src)

    if handoff.status != "pending":
        raise HTTPException(
            status_code=409,
            detail=f"Cannot decline a {handoff.status} handoff",
        )

    update_result = await db.execute(
        update(Handoff)
        .where(Handoff.id == handoff.id, Handoff.status == "pending")
        .values(status="declined")
    )
    if update_result.rowcount != 1:
        await db.refresh(handoff)
        raise HTTPException(
            status_code=409,
            detail=f"Cannot decline a {handoff.status} handoff",
        )

    await write_event(
        db,
        handoff_id=handoff.id,
        event_type="declined",
        actor_user_id=user.id,
        payload={"reason": body.reason} if body.reason else None,
        actor_type=auth.actor_type,
        service_key_id=auth.service_key_id,
        service_key_name=auth.service_key_name,
    )
    await db.commit()
    await db.refresh(handoff)

    sender = await db.execute(select(User).where(User.id == handoff.sender_id))
    sender_user = sender.scalar_one_or_none()
    sender_email = sender_user.email if sender_user else "unknown"

    # Notify sender that recipient declined.
    email_service = getattr(request.app.state, "email_service", None)
    if email_service is not None and sender_user is not None and sender_user.email:
        try:
            await email_service.send_handoff_declined(
                to_email=sender_user.email,
                recipient_email=user.email or "unknown",
                session_title=handoff.snapshot_title,
                reason=body.reason,
                handoff_id=handoff.id,
            )
        except Exception:
            logger.exception("Handoff %s decline-notify email failed", handoff.id)
    return _handoff_to_response(handoff, sender_email=sender_email)


@router.post(
    "/{handoff_id}/comments",
    response_model=HandoffCommentResponse,
    status_code=201,
)
async def create_handoff_comment(
    handoff_id: str,
    body: HandoffCommentCreate,
    request: Request,
    auth: AuthContext = Depends(require_scope("handoffs:write")),
    db: AsyncSession = Depends(get_db),
):
    """Post a comment to the handoff thread. Author must be the sender
    or a valid recipient (individual or team).

    v0.10.10 — accepts service keys with `handoffs:write` scope.
    """
    user = auth.user
    result = await db.execute(select(Handoff).where(Handoff.id == handoff_id))
    handoff = result.scalar_one_or_none()
    if handoff is None:
        raise HTTPException(status_code=404, detail="Handoff not found")

    is_sender = user.id == handoff.sender_id
    if not (is_sender or await claim_inbox_match(db, user, handoff)):
        raise HTTPException(status_code=404, detail="Handoff not found")

    # Codex R5 HIGH 2 + R6 MEDIUM — service-key boundary before comment
    # side effect; helper denies on orphan handoff so service keys
    # cannot mutate handoffs whose source session is unavailable.
    src = (
        await db.execute(select(Session).where(Session.id == handoff.session_id))
    ).scalar_one_or_none()
    await assert_service_key_handoff_boundary(db, auth, handoff, src)

    now = datetime.now(timezone.utc)
    comment = HandoffComment(
        id=_generate_comment_id(),
        handoff_id=handoff.id,
        author_user_id=user.id,
        content=body.content,
        created_at=now,
    )
    db.add(comment)
    await write_event(
        db,
        handoff_id=handoff.id,
        event_type="commented",
        actor_user_id=user.id,
        payload={"comment_id": comment.id},
        actor_type=auth.actor_type,
        service_key_id=auth.service_key_id,
        service_key_name=auth.service_key_name,
    )
    await db.commit()
    await db.refresh(comment)

    # Notify the "other party" — if author is sender, notify recipient;
    # if author is recipient, notify sender. Only individual handoffs
    # with a stable recipient email get notified here; team comment
    # fan-out is deferred.
    email_service = getattr(request.app.state, "email_service", None)
    if email_service is not None:
        try:
            target_email: str | None = None
            if user.id == handoff.sender_id:
                if handoff.handoff_kind == "individual" and handoff.recipient_email:
                    target_email = handoff.recipient_email
            else:
                sender_row = (
                    await db.execute(
                        select(User.email).where(User.id == handoff.sender_id)
                    )
                ).scalar_one_or_none()
                if sender_row:
                    target_email = sender_row
            if target_email:
                await email_service.send_handoff_comment(
                    to_email=target_email,
                    author_email=user.email or "unknown",
                    session_title=handoff.snapshot_title,
                    content=body.content,
                    handoff_id=handoff.id,
                )
        except Exception:
            logger.exception("Handoff %s comment-notify email failed", handoff.id)

    return HandoffCommentResponse(
        id=comment.id,
        handoff_id=comment.handoff_id,
        author_user_id=comment.author_user_id,
        content=comment.content,
        created_at=comment.created_at,
    )


@router.get(
    "/{handoff_id}/comments",
    response_model=list[HandoffCommentResponse],
)
async def list_handoff_comments(
    handoff_id: str,
    limit: int = 200,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """List all comments on a handoff, oldest first. Caller must be the
    sender or a valid recipient."""
    result = await db.execute(select(Handoff).where(Handoff.id == handoff_id))
    handoff = result.scalar_one_or_none()
    if handoff is None:
        raise HTTPException(status_code=404, detail="Handoff not found")

    is_sender = user.id == handoff.sender_id
    if not (is_sender or await claim_inbox_match(db, user, handoff)):
        raise HTTPException(status_code=404, detail="Handoff not found")

    limit = max(1, min(limit, HANDOFF_COMMENT_PAGE_LIMIT))
    rows = (
        await db.execute(
            select(HandoffComment)
            .where(HandoffComment.handoff_id == handoff.id)
            .order_by(HandoffComment.created_at.asc())
            .limit(limit)
        )
    ).scalars().all()
    return [
        HandoffCommentResponse(
            id=c.id,
            handoff_id=c.handoff_id,
            author_user_id=c.author_user_id,
            content=c.content,
            created_at=c.created_at,
        )
        for c in rows
    ]


@router.get(
    "/{handoff_id}/events",
    response_model=list[HandoffEventResponse],
)
async def list_handoff_events(
    handoff_id: str,
    limit: int = 200,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Audit-log view of the handoff's lifecycle events. Caller must be
    the sender or a valid recipient."""
    result = await db.execute(select(Handoff).where(Handoff.id == handoff_id))
    handoff = result.scalar_one_or_none()
    if handoff is None:
        raise HTTPException(status_code=404, detail="Handoff not found")

    is_sender = user.id == handoff.sender_id
    if not (is_sender or await claim_inbox_match(db, user, handoff)):
        raise HTTPException(status_code=404, detail="Handoff not found")

    limit = max(1, min(limit, HANDOFF_EVENT_PAGE_LIMIT))
    rows = (
        await db.execute(
            select(HandoffEvent)
            .where(HandoffEvent.handoff_id == handoff.id)
            .order_by(HandoffEvent.created_at.asc())
            .limit(limit)
        )
    ).scalars().all()
    return [
        HandoffEventResponse(
            id=e.id,
            handoff_id=e.handoff_id,
            event_type=e.event_type,
            actor_user_id=e.actor_user_id,
            payload=parse_event_payload(e.payload),
            created_at=e.created_at,
        )
        for e in rows
    ]


@router.get("/{handoff_id}/summary", response_model=HandoffSummaryResponse)
async def get_handoff_summary(
    handoff_id: str,
    request: Request,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Get a deterministic summary of the handoff's session context."""
    import io
    import json
    import tarfile

    from sessionfs.server.services.summarizer import summarize_session
    from sessionfs.server.storage.base import BlobStore

    result = await db.execute(select(Handoff).where(Handoff.id == handoff_id))
    handoff = result.scalar_one_or_none()
    if handoff is None:
        raise HTTPException(status_code=404, detail="Handoff not found")

    # R3 MEDIUM 3 — eligibility check first, then status. Matches
    # claim/decline ordering and uses claim_inbox_match so user_id and
    # team recipients are honored (the old email-only check rejected
    # both). 404-not-403 keeps existence sensitive for non-parties.
    is_sender = user.id == handoff.sender_id
    if not (is_sender or await claim_inbox_match(db, user, handoff)):
        raise HTTPException(status_code=404, detail="Handoff not found")

    # Enforce expiry, claimed status
    exp = handoff.expires_at.replace(tzinfo=timezone.utc) if handoff.expires_at.tzinfo is None else handoff.expires_at
    if exp < datetime.now(timezone.utc):
        raise HTTPException(status_code=410, detail="Handoff has expired")
    if handoff.status == "claimed":
        raise HTTPException(status_code=410, detail="Handoff already claimed")

    session_result = await db.execute(
        select(Session).where(Session.id == handoff.session_id)
    )
    session = session_result.scalar_one_or_none()
    if session is None:
        raise HTTPException(status_code=404, detail="Session not found")

    # Extract messages from blob storage
    blob_store: BlobStore = request.app.state.blob_store
    data = await blob_store.get(session.blob_key) if session.blob_key else None

    messages: list[dict] = []
    manifest: dict = {}
    workspace: dict = {}

    if data:
        try:
            with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tar:
                for member in tar.getmembers():
                    f = tar.extractfile(member)
                    if not f:
                        continue
                    content = f.read().decode("utf-8", errors="replace")
                    if member.name.endswith("messages.jsonl"):
                        for line in content.splitlines():
                            line = line.strip()
                            if line:
                                messages.append(json.loads(line))
                    elif member.name.endswith("manifest.json"):
                        manifest = json.loads(content)
                    elif member.name.endswith("workspace.json"):
                        workspace = json.loads(content)
        except Exception:
            logger.warning("Failed to extract session archive for handoff summary")

    # Run deterministic summarizer
    if messages:
        summary = summarize_session(messages, manifest, workspace)
        files_modified = summary.files_modified[:10]
        errors = summary.errors_encountered[:3]
        commands_executed = summary.commands_executed
        tests_run = summary.tests_run
        tests_passed = summary.tests_passed
        tests_failed = summary.tests_failed
    else:
        files_modified = []
        errors = []
        commands_executed = 0
        tests_run = 0
        tests_passed = 0
        tests_failed = 0

    # Extract last 3 assistant messages (truncated)
    last_assistant: list[str] = []
    for msg in reversed(messages):
        if msg.get("role") == "assistant":
            text = ""
            content = msg.get("content", "")
            if isinstance(content, str):
                text = content
            elif isinstance(content, list):
                for block in content:
                    if isinstance(block, dict) and block.get("type") == "text":
                        text = block.get("text", "")
                        break
            if text:
                last_assistant.append(text[:200])
            if len(last_assistant) >= 3:
                break

    return HandoffSummaryResponse(
        session_id=session.id,
        title=session.title or "Untitled",
        tool=session.source_tool or "",
        model=session.model_id,
        message_count=session.message_count or 0,
        files_modified=files_modified,
        commands_executed=commands_executed,
        tests_run=tests_run,
        tests_passed=tests_passed,
        tests_failed=tests_failed,
        errors_encountered=errors,
        last_assistant_messages=last_assistant,
    )


# ---------------------------------------------------------------------------
#  Pre-signup landing preview (P1 — tk_d1de83ad4a5d4187)
# ---------------------------------------------------------------------------

def _build_preview_snapshot(raw_messages: list[dict]) -> list[dict]:
    """Bounded, redacted preview built ONCE at handoff creation (M2).

    Order matters (L3): DLP-redact the FULL text first, then truncate — a
    secret straddling the truncation boundary must not leak its prefix.
    Redaction is secrets-pattern based and best-effort; truncation +
    text-blocks-only is the primary bound.
    """
    out: list[dict] = []
    for idx, msg in enumerate(raw_messages):
        if len(out) >= PREVIEW_MESSAGE_LIMIT:
            break
        role = msg.get("role", "unknown")
        content = msg.get("content", "")
        text_parts: list[str] = []
        if isinstance(content, str):
            text_parts.append(content)
        elif isinstance(content, list):
            for block in content:
                if isinstance(block, dict) and block.get("type") == "text":
                    text_parts.append(block.get("text", ""))
        text = " ".join(text_parts).strip()
        if not text:
            continue
        # DLP FIRST (full text), then truncate (L3).
        try:
            from sessionfs.server.dlp import redact_text, scan_dlp

            findings = scan_dlp(text, categories=["secrets"])
            if findings:
                text = redact_text(text, findings)
        except Exception:
            pass  # best-effort; the bounds below still apply
        if len(text) > PREVIEW_MESSAGE_CHAR_LIMIT:
            text = text[: PREVIEW_MESSAGE_CHAR_LIMIT - 1] + "…"
        out.append({"role": role, "text": text, "index": idx})
    return out


PREVIEW_MESSAGE_LIMIT = 6
PREVIEW_MESSAGE_CHAR_LIMIT = 400


@router.get("/{handoff_id}/preview", response_model=HandoffPreviewResponse)
async def preview_handoff(
    handoff_id: str,
    request: Request,
    db: AsyncSession = Depends(get_db),
    token: str = Header(default="", alias="X-Preview-Token"),
):
    """Unauthenticated handoff preview gated by a single-purpose preview token.

    The token's sha256 must match handoff.preview_token_hash. The raw
    token goes ONLY into the recipient email link — the server stores
    only the hash, so a lost token is irrecoverable.

    Returns a bounded preview (title, sender, tool, message count, status,
    expiry, and first N=6 messages truncated to 400 chars each, text blocks
    only, DLP-cleaned). Never includes the raw session archive, attachments,
    or API keys.

    All failure modes return constant 404 — wrong/absent token, revoked,
    expired, already-claimed-by-someone-else, or handoff does not exist.
    """
    import json

    # --- 1. Look up handoff; 404 on miss ---
    result = await db.execute(select(Handoff).where(Handoff.id == handoff_id))
    handoff = result.scalar_one_or_none()
    if handoff is None:
        raise HTTPException(status_code=404, detail="Handoff not found")

    # --- 2. Validate token; constant 404 on any mismatch ---
    if not token or not handoff.preview_token_hash:
        raise HTTPException(status_code=404, detail="Handoff not found")
    token_hash = hashlib.sha256(token.encode()).hexdigest()
    if not hmac.compare_digest(token_hash, handoff.preview_token_hash):
        raise HTTPException(status_code=404, detail="Handoff not found")

    # --- 3. Lazy-expire pending handoffs past expires_at ---
    if lazy_expire(handoff):
        flipped = await persist_lazy_expire(
            db, handoff_id=handoff.id, current_status="pending"
        )
        if flipped:
            await write_event(
                db,
                handoff_id=handoff.id,
                event_type="expired",
                actor_user_id=None,
            )
            await db.commit()
        else:
            await db.refresh(handoff)

    # --- 4. Revoked, expired, or already-claimed → 404 ---
    if handoff.status in ("revoked", "declined", "expired", "claimed"):
        raise HTTPException(status_code=404, detail="Handoff not found")

    # --- 5. Look up sender (resolve sender email) ---
    sender = await db.execute(select(User).where(User.id == handoff.sender_id))
    sender_user = sender.scalar_one_or_none()
    sender_email = sender_user.email if sender_user else "unknown"

    # --- 6. Serve the PRECOMPUTED preview snapshot (M2: this endpoint is
    # unauthenticated — it must never fetch or parse the session blob). A
    # missing snapshot (creation-time build failed) yields an empty preview.
    preview_messages: list[PreviewMessage] = []
    if handoff.preview_snapshot:
        try:
            for entry in json.loads(handoff.preview_snapshot):
                preview_messages.append(
                    PreviewMessage(
                        role=str(entry.get("role", "unknown")),
                        text=str(entry.get("text", "")),
                        index=int(entry.get("index", 0)),
                    )
                )
        except Exception:
            preview_messages = []

    return HandoffPreviewResponse(
        title=handoff.snapshot_title,
        sender_email=sender_email,
        tool=handoff.snapshot_tool,
        message_count=handoff.snapshot_message_count,
        status=_effective_status(handoff),
        expires_at=handoff.expires_at,
        preview_messages=preview_messages,
    )
