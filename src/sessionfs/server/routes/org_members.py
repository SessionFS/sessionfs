"""Multi-org member management — v0.10.0 Phase 3a.

Parallels the existing single-org routes in `routes/org.py` but takes
an explicit `org_id` path parameter so callers can manage any org they
admin, not just their `default_org_id`. The single-org `/api/v1/org/*`
surface stays as a compatibility shim for the dashboard's existing
single-org assumptions; new dashboard code (Phase 3b) targets these
multi-org routes.

Endpoints:
    GET    /api/v1/orgs/{org_id}/members             — list (member or admin)
    POST   /api/v1/orgs/{org_id}/members/invite      — invite (admin only)
    PUT    /api/v1/orgs/{org_id}/members/{user_id}/role
                                                     — promote/demote (admin only)
    DELETE /api/v1/orgs/{org_id}/members/{user_id}   — remove (admin only)

CEO invariants enforced on removal (KB entry 230 #3 — data stays,
access revoked):
    1. Sessions stay with the user (no change — sessions are user-owned).
    2. Projects owned by the removed member that are org-scoped here
       auto-transfer to the removing admin (project.owner_id ← admin.id;
       project.org_id stays). Audited via a ProjectTransfer row in
       state='accepted' (initiated_by=admin, target_user=admin,
       from_scope=org_id, to_scope=org_id). Same shape as a normal
       org→org admin-initiated transfer.
    3. KB entries authored by the removed member stay; authored_by
       preserved (no FK CASCADE; honoring the audit identity).
    4. If the removed member's default_org_id was THIS org, null it; the
       read-time rule then resolves their earliest remaining membership
       (a person can belong to several orgs; the others are untouched).
    5. Pending transfers where the removed member is the target →
       cancel them (target standing is gone; KB entry 248 invariant).

Self-removal of the last admin is blocked. Role-demotion of the last
admin is blocked (extends the existing single-org route's guard).
"""

from __future__ import annotations

import json
import logging
import secrets
import uuid
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field, StrictInt, field_validator
from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from sessionfs.server.api_contract import StrictRequestModel
from sessionfs.server.auth.dependencies import get_current_user
from sessionfs.server.db.engine import get_db
from sessionfs.server.db.models import (
    ApiKey,
    ExternalIdentity,
    OrgAuditEvent,
    OrgDomainVerification,
    OrgIdentityProvider,
    OrgInvite,
    OrgMember,
    Organization,
    OrgOwnerTransfer,
    Project,
    ProjectTransfer,
    Ticket,
    TicketWatcher,
    User,
)
from sessionfs.server.services.auto_join import org_has_oidc_sso
from sessionfs.server.services.bulk import (
    bulk_refusal,
    check_bulk_duplicates,
    check_bulk_size,
)
from sessionfs.server.services.personas import clear_represented_user

logger = logging.getLogger("sessionfs.api")
router = APIRouter(prefix="/api/v1/orgs", tags=["org-members"])


# ── Request / response models ──


class InviteRequest(BaseModel):
    email: str
    role: str = "member"

    @field_validator("email")
    @classmethod
    def _norm_email(cls, v: str) -> str:
        return v.strip().lower()


class ChangeRoleRequest(BaseModel):
    role: str


class MemberInfo(BaseModel):
    user_id: str
    email: str
    display_name: str | None
    role: str
    joined_at: datetime | None


class MembersListResponse(BaseModel):
    org_id: str
    members: list[MemberInfo]
    seats_used: int
    seats_limit: int
    current_user_role: str | None


class InviteResponse(BaseModel):
    invite_id: str
    email: str
    role: str
    # False when no email provider is configured (or the send failed): the
    # admin then shares ``accept_url`` with the invitee themselves.
    email_sent: bool = False
    accept_url: str | None = None


class RemoveMemberResponse(BaseModel):
    removed: str
    projects_transferred: int
    pending_transfers_cancelled: int


class DigestPrefsResponse(BaseModel):
    org_id: str
    opt_out: bool


class DigestPrefsRequest(BaseModel):
    opt_out: bool


# ── Helpers ──


async def _user_role_in_org(
    db: AsyncSession, user_id: str, org_id: str
) -> str | None:
    row = (
        await db.execute(
            select(OrgMember).where(
                OrgMember.org_id == org_id,
                OrgMember.user_id == user_id,
            )
        )
    ).scalar_one_or_none()
    return row.role if row else None


async def _count_admins(db: AsyncSession, org_id: str) -> int:
    """Count owner+admin members (the administrative tier).

    P4 extends the last-admin guard: the org invariant is exactly one
    owner (immutable except via transfer) + zero or more admins.
    An org with an owner + zero admins is a valid, non-orphaned state
    — the owner alone satisfies the administrative-count guard.
    """
    result = await db.execute(
        select(OrgMember).where(
            OrgMember.org_id == org_id,
            OrgMember.role.in_(["owner", "admin"]),
        )
    )
    return len(result.scalars().all())


async def _org_or_404(db: AsyncSession, org_id: str) -> Organization:
    org = (
        await db.execute(
            select(Organization).where(Organization.id == org_id)
        )
    ).scalar_one_or_none()
    if org is None:
        raise HTTPException(404, "Org not found")
    return org


async def _require_admin(
    db: AsyncSession, user: User, org_id: str
) -> None:
    """Require admin or owner role. Owner has all admin powers."""
    role = await _user_role_in_org(db, user.id, org_id)
    if role not in ("admin", "owner"):
        raise HTTPException(403, "Admin or owner role required")


async def _require_member(
    db: AsyncSession, user: User, org_id: str
) -> str:
    role = await _user_role_in_org(db, user.id, org_id)
    if role is None:
        raise HTTPException(403, "You are not a member of this org")
    return role


def _now() -> datetime:
    return datetime.now(timezone.utc)


# ── Routes ──


class MyOrgEntry(BaseModel):
    """One row of GET /api/v1/orgs — the current user's membership."""

    org_id: str
    name: str
    role: str


class MyOrgsResponse(BaseModel):
    orgs: list[MyOrgEntry]


@router.get("", response_model=MyOrgsResponse)
async def list_my_orgs(
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> MyOrgsResponse:
    """List orgs the current user belongs to.

    v0.10.0 Phase 4 Round 3 (KB entry 278): the dashboard's `useMyOrgs`
    needs the full membership set so TransferPanel's destination
    dropdown isn't truncated to the single legacy "primary org". This
    endpoint joins OrgMember → Organization and returns every active
    membership for the requesting user.
    """
    rows = (
        await db.execute(
            select(OrgMember, Organization)
            .join(Organization, OrgMember.org_id == Organization.id)
            .where(OrgMember.user_id == user.id)
            .order_by(Organization.name)
        )
    ).all()
    return MyOrgsResponse(
        orgs=[
            MyOrgEntry(org_id=org.id, name=org.name, role=m.role)
            for m, org in rows
        ]
    )


# ─────────────────────────────────────────────────────────────────────────
# v0.10.0 Phase 6 — org-level KB creation defaults.
#
# DLP policy is handled by its own route (routes/dlp.py), feature-gated
# on `dlp_secrets`. This route owns the three kb_* defaults that new
# org-scoped projects inherit at project-create time (see
# routes/projects.py:create_project). Stored in Organization.settings
# JSON under the "general" key (same column used by DLP under "dlp";
# no migration needed). Admin role required to PUT; any member can GET.
#
# Round 3 (KB entry 298) intentionally removed `retention_days` and
# `compile_model` from this surface — they had no runtime consumers
# and gave admins a misleading success toast. Re-add them once the
# daemon retention path / compile-route model selection are wired.
# ─────────────────────────────────────────────────────────────────────────


class OrgGeneralSettings(BaseModel):
    """Org-level creation defaults for new projects.

    Phase 6 Round 3 (KB entry 298): pared down to the three kb_* fields
    that are actually consumed at project-creation time (see
    routes/projects.py:create_project). The earlier surface also
    exposed `retention_days` and `compile_model`, but Codex flagged
    that no runtime path consumed them — admins saw a success toast
    while production behavior didn't change. Those fields are removed
    from the schema until concrete runtime consumers exist; future
    phases can re-add them once wired."""

    kb_retention_days: int | None = None
    kb_max_context_words: int | None = None
    kb_section_page_limit: int | None = None
    # Session-helper retention window in days (per message). ``None`` means
    # "use the platform default (90)"; the stored value is validated 1–3650.
    helper_retention_days: int | None = None
    # GitHub #116 — stored meeting-transcript retention in days. ``None`` means
    # "use the platform default (180)"; the stored value is validated 1–3650.
    meeting_retention_days: StrictInt | None = None
    # GitHub #125 — external-contact retention in days (decision 6). ``None``
    # (the default) means no sweep: contacts live as long as the org. When
    # set (30–3650), archived or unreferenced contacts older than N days are
    # deleted by POST /admin/sweeps/contact-retention.
    contact_retention_days: StrictInt | None = None
    # GitHub #121 — eval result output/notes retention in days. ``None`` means
    # "use the platform default (180)"; the stored value is validated 1–3650.
    eval_output_retention_days: StrictInt | None = None
    # GitHub #59 — verified-email-domain auto-join (v0.17.0). ``None``
    # is the "leave unchanged on partial PUT" sentinel; the stored/returned
    # value is always a list ([] when unset).
    auto_join_domains: list[str] | None = None
    # GitHub #101 — restricted project visibility (opt-in). OFF (False) keeps
    # today's behavior: every org member reads/edits every org project. ON
    # (True) narrows read to owner / org admin / group grant (a captured
    # session no longer grants read), and edit to owner / org admin / group
    # editor-or-admin. Turning it on requires the `project_groups` feature
    # (Team+). ``None`` is the partial-PUT "leave unchanged" sentinel; reads
    # always return a bool.
    restrict_project_visibility: bool | None = None
    # Same-owner review (0.34.7): a trusted reviewer key on a different model
    # family may close the review of work done by another key of the same
    # owner. Reads return the effective value (default: on in the Community
    # edition, off otherwise). On PUT an omitted key is left alone and an
    # explicit ``null`` clears the override back to that default.
    same_owner_review: bool | None = None


def _read_general_settings(org: Organization) -> OrgGeneralSettings:
    import json as _json
    try:
        raw = _json.loads(org.settings) if isinstance(org.settings, str) else (org.settings or {})
    except (ValueError, TypeError):
        raw = {}
    general = raw.get("general", {}) if isinstance(raw, dict) else {}
    auto_join = general.get("auto_join_domains")
    if not isinstance(auto_join, list):
        auto_join = []
    from sessionfs.server.auth.project_access import settings_restrict_visibility

    return OrgGeneralSettings(
        kb_retention_days=general.get("kb_retention_days"),
        kb_max_context_words=general.get("kb_max_context_words"),
        kb_section_page_limit=general.get("kb_section_page_limit"),
        helper_retention_days=general.get("helper_retention_days"),
        meeting_retention_days=general.get("meeting_retention_days"),
        contact_retention_days=general.get("contact_retention_days"),
        eval_output_retention_days=general.get("eval_output_retention_days"),
        auto_join_domains=auto_join,
        # Always a bool on read. Unreadable settings report True: access
        # checks treat them as restricted (fail closed).
        restrict_project_visibility=settings_restrict_visibility(org.settings),
        same_owner_review=_same_owner_setting(org.settings),
    )


def _same_owner_setting(settings: object) -> bool:
    from sessionfs.server.services.review_state import org_same_owner_review

    return org_same_owner_review(settings)


@router.get("/{org_id}/settings", response_model=OrgGeneralSettings)
async def get_org_settings(
    org_id: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> OrgGeneralSettings:
    """Return the org's general settings. Any member can read."""
    org = await _org_or_404(db, org_id)
    await _require_member(db, user, org_id)
    return _read_general_settings(org)


@router.put("/{org_id}/settings", response_model=OrgGeneralSettings)
async def update_org_settings(
    org_id: str,
    body: OrgGeneralSettings,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> OrgGeneralSettings:
    """Update the org's general settings. Admin only.

    Server-side validation: ranges that protect against accidentally
    setting nonsensical defaults that would brick new projects (e.g.,
    kb_retention_days=0). Negative values, zero, or values past the
    24-month / word / page ceilings are rejected.
    """
    org = await _org_or_404(db, org_id)
    role = await _require_member(db, user, org_id)
    if role not in ("admin", "owner"):
        raise HTTPException(403, "Only org admins or owners can change settings")
    # Lock and re-read the org before merging: the whole settings JSON is
    # rewritten below, so a concurrent save based on a stale read could
    # otherwise restore a value another admin just removed (e.g. an
    # auto-join domain).
    org = (
        await db.execute(
            select(Organization)
            .where(Organization.id == org_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one()

    # Range guards — None means "no override" and is always accepted.
    if body.kb_retention_days is not None and not (1 <= body.kb_retention_days <= 730):
        raise HTTPException(400, "kb_retention_days must be between 1 and 730")
    if body.kb_max_context_words is not None and not (
        100 <= body.kb_max_context_words <= 50000
    ):
        raise HTTPException(400, "kb_max_context_words must be between 100 and 50000")
    if body.kb_section_page_limit is not None and not (
        1 <= body.kb_section_page_limit <= 200
    ):
        raise HTTPException(400, "kb_section_page_limit must be between 1 and 200")
    if body.helper_retention_days is not None and not (
        1 <= body.helper_retention_days <= 3650
    ):
        raise HTTPException(400, "helper_retention_days must be between 1 and 3650")
    if body.meeting_retention_days is not None and not (
        1 <= body.meeting_retention_days <= 3650
    ):
        raise HTTPException(400, "meeting_retention_days must be between 1 and 3650")
    if body.contact_retention_days is not None and not (
        30 <= body.contact_retention_days <= 3650
    ):
        raise HTTPException(400, "contact_retention_days must be between 30 and 3650")
    if body.eval_output_retention_days is not None and not (
        1 <= body.eval_output_retention_days <= 3650
    ):
        raise HTTPException(400, "eval_output_retention_days must be between 1 and 3650")

    # GitHub #101 — restricted visibility requires the project_groups feature
    # (Team+). Only the OFF -> ON transition is gated: clearing it is always
    # allowed, re-saving an already-on setting (e.g. a settings form that sends
    # every field after a downgrade) must not fail, and kb_*-only PUTs must not
    # hit the entitlement gate. If the plan later drops the feature the
    # restriction stays on (fail closed).
    from sessionfs.server.auth.project_access import settings_restrict_visibility

    prev_restrict = settings_restrict_visibility(org.settings)
    if body.restrict_project_visibility is True and not prev_restrict:
        from sessionfs.server.tier_gate import resolve_org_plan_tier
        from sessionfs.server.tiers import (
            get_features_for_tier,
            get_minimum_tier_for_feature,
        )

        plan = await resolve_org_plan_tier(org_id, db)
        if "project_groups" not in get_features_for_tier(plan):
            raise HTTPException(
                status_code=403,
                detail={
                    "error": "upgrade_required",
                    "feature": "project_groups",
                    "plan_scope": "org",
                    "current_tier": plan.value,
                    "required_tier": get_minimum_tier_for_feature("project_groups"),
                    "message": "Restricted project visibility requires the Team plan or above.",
                },
            )

    # GitHub #59 — auto-join domains: normalize, validate against THIS
    # org's verified domains, and gate the feature on oidc_sso (only when
    # a non-empty list is actually being set — clearing the list is always
    # allowed, and kb_*-only PUTs must not hit the entitlement gate).
    if body.auto_join_domains is not None:
        normalized: list[str] = []
        for raw_domain in body.auto_join_domains:
            d = (raw_domain or "").strip().lower()
            if d and d not in normalized:
                normalized.append(d)
        body.auto_join_domains = normalized

        # Validate only domains being ADDED. Domains already stored stay
        # accepted (auto-join re-checks verification and entitlement at join
        # time), so a domain that later lost verification never blocks
        # saving other settings or removing it.
        try:
            _stored_settings = (
                json.loads(org.settings) if isinstance(org.settings, str) else (org.settings or {})
            )
        except (ValueError, TypeError):
            _stored_settings = {}
        _stored_general = (
            _stored_settings.get("general") if isinstance(_stored_settings, dict) else None
        )
        _stored_domains = (
            _stored_general.get("auto_join_domains") if isinstance(_stored_general, dict) else None
        )
        already_stored = set(_stored_domains) if isinstance(_stored_domains, list) else set()
        added = [d for d in normalized if d not in already_stored]

        if added:
            if not await org_has_oidc_sso(org, db):
                raise HTTPException(
                    403,
                    {
                        "error": "upgrade_required",
                        "feature": "oidc_sso",
                        "message": "Auto-join by verified domain requires a paid plan (OIDC SSO).",
                    },
                )
            verified_domains = set(
                (
                    await db.execute(
                        select(OrgDomainVerification.domain).where(
                            OrgDomainVerification.org_id == org_id,
                            OrgDomainVerification.status == "verified",
                        )
                    )
                ).scalars().all()
            )
            for d in added:
                if d not in verified_domains:
                    raise HTTPException(
                        422,
                        {
                            "code": "unverified_domain",
                            "message": f"Domain '{d}' is not verified by this organization",
                            "domain": d,
                        },
                    )

    import json as _json
    try:
        raw = _json.loads(org.settings) if isinstance(org.settings, str) else (org.settings or {})
    except (ValueError, TypeError):
        raw = {}
    if not isinstance(raw, dict):
        raw = {}
    stored_general = raw.get("general")
    previous_general: dict = stored_general if isinstance(stored_general, dict) else {}
    # Merge into the stored general block: keys the caller omits are preserved,
    # so an unrelated save (e.g. only kb_retention_days) can no longer wipe
    # helper_retention_days / kb_* fields (N4).  ``model_fields_set`` separates
    # an omitted key from an explicit ``null``: omitted leaves the stored value
    # alone, explicit ``null`` clears the override (drops the key so it reverts
    # to the platform default).  ``auto_join_domains`` keeps its own sentinel —
    # ``[]`` clears it, ``null``/omitted leaves it unchanged.
    prev_same_owner = _same_owner_setting(org.settings)
    general = dict(previous_general)
    fields_set = body.model_fields_set
    for key, value in body.model_dump().items():
        if key not in fields_set:
            continue
        if key == "auto_join_domains":
            if value is not None:
                general[key] = value
            continue
        if value is None:
            general.pop(key, None)
        else:
            general[key] = value
    # Unreadable stored settings counted as restricted (fail closed); a save
    # that doesn't address the flag must not silently lift that by rewriting
    # the document, so carry the restriction forward explicitly.
    if prev_restrict and "restrict_project_visibility" not in fields_set:
        general["restrict_project_visibility"] = True
    raw["general"] = general
    org.settings = _json.dumps(raw)
    # Audit a restricted-visibility toggle (GitHub #101) — an org-wide access
    # change is exactly what the org audit trail is for.
    new_restrict = settings_restrict_visibility(org.settings)
    if prev_same_owner != _same_owner_setting(org.settings):
        db.add(
            OrgAuditEvent(
                id=f"oae_{uuid.uuid4().hex[:24]}",
                org_id=org.id,
                org_name_snapshot=org.name,
                event_type="org_settings_same_owner_review_changed",
                actor_user_id=user.id,
                actor_email_snapshot=user.email,
                actor_role_at_time=role,
                target_type="settings",
                target_id=org.id,
                before=json.dumps({"same_owner_review": prev_same_owner}),
                after=json.dumps({"same_owner_review": _same_owner_setting(org.settings)}),
            )
        )
    if prev_restrict != new_restrict:
        db.add(
            OrgAuditEvent(
                id=f"oae_{uuid.uuid4().hex[:24]}",
                org_id=org.id,
                org_name_snapshot=org.name,
                event_type="org_settings_restrict_visibility_changed",
                actor_user_id=user.id,
                actor_email_snapshot=user.email,
                actor_role_at_time=role,
                target_type="settings",
                target_id=org.id,
                before=json.dumps(
                    {"restrict_project_visibility": prev_restrict}
                ),
                after=json.dumps({"restrict_project_visibility": new_restrict}),
            )
        )
    await db.commit()
    await db.refresh(org)
    return _read_general_settings(org)


@router.get("/{org_id}/members", response_model=MembersListResponse)
async def list_members(
    org_id: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> MembersListResponse:
    """List members of an org. Any member (admin or plain) can see the roster."""
    org = await _org_or_404(db, org_id)
    role = await _require_member(db, user, org_id)

    rows = (
        await db.execute(
            select(OrgMember, User)
            .join(User, OrgMember.user_id == User.id)
            .where(OrgMember.org_id == org_id)
        )
    ).all()

    members = [
        MemberInfo(
            user_id=m.user_id,
            email=u.email,
            display_name=u.display_name,
            role=m.role,
            joined_at=m.joined_at,
        )
        for m, u in rows
    ]
    return MembersListResponse(
        org_id=org_id,
        members=members,
        seats_used=len(members),
        seats_limit=org.seats_limit,
        current_user_role=role,
    )


@router.get("/{org_id}/members/me/digest", response_model=DigestPrefsResponse)
async def get_my_digest_prefs(
    org_id: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> DigestPrefsResponse:
    """Read the caller's weekly-digest opt-out for this org. Owner/admin only."""
    await _org_or_404(db, org_id)
    await _require_admin(db, user, org_id)
    member = (
        await db.execute(
            select(OrgMember).where(
                OrgMember.org_id == org_id,
                OrgMember.user_id == user.id,
            )
        )
    ).scalar_one()
    return DigestPrefsResponse(org_id=org_id, opt_out=member.digest_opt_out)


@router.put("/{org_id}/members/me/digest", response_model=DigestPrefsResponse)
async def update_my_digest_prefs(
    org_id: str,
    data: DigestPrefsRequest,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> DigestPrefsResponse:
    """Set the caller's weekly-digest opt-out for this org. Owner/admin only.

    Opt-out is per member, per org, and ON by default. Only owners and
    admins receive the digest, so only they can opt out.
    """
    await _org_or_404(db, org_id)
    await _require_admin(db, user, org_id)
    member = (
        await db.execute(
            select(OrgMember).where(
                OrgMember.org_id == org_id,
                OrgMember.user_id == user.id,
            )
        )
    ).scalar_one()
    member.digest_opt_out = data.opt_out
    await db.commit()
    return DigestPrefsResponse(org_id=org_id, opt_out=member.digest_opt_out)


class InviteRefused(Exception):
    """One invite the UPSERT refuses: ``status`` + ``detail`` are what the
    single route answers, ``code`` is the per-item code the bulk route uses."""

    def __init__(self, status: int, code: str, detail: str) -> None:
        super().__init__(detail)
        self.status = status
        self.code = code
        self.detail = detail


async def upsert_org_invite(
    db: AsyncSession,
    *,
    org_id: str,
    email: str,
    role: str,
    inviter: User,
    now: datetime,
) -> OrgInvite:
    """Create (or re-arm a stale) invite for ``email``. Not committed.

    Shared by the single and bulk invite routes. Raises ``InviteRefused`` for
    a bad role, an active invite or an existing member; nothing is written
    in that case.
    """
    if role not in ("admin", "member"):
        raise InviteRefused(400, "invalid_role", "Role must be 'admin' or 'member'")

    # Lookup ANY existing row for this (org_id, email). Migration 016
    # enforces uq_org_invites_org_email so at most one row can exist.
    # We classify by state: stale (declined / expired / orphan-
    # accepted) → UPDATE in place; active → 409.
    #
    # tk_d88678e6fe384de6 — pairs with the same fix in routes/org.py
    # so both invite endpoints behave identically. Without this, the
    # v0.10.22 R1 MED route predicate is more permissive than the DB
    # constraint can support, and a fresh INSERT on top of a stale row
    # raises IntegrityError → 409 duplicate_resource.
    #
    # `.with_for_update()` serializes concurrent re-invites against
    # the same stale row on PG (Codex R1 MED on this ticket). SQLite
    # ignores FOR UPDATE; the engine's single-writer model serializes
    # anyway. Without the lock, two requests can both read the old
    # primary key and the second UPDATE collides against a row whose
    # id was just rewritten by the first → StaleDataError → 500.
    stale = (
        await db.execute(
            select(OrgInvite)
            .where(
                OrgInvite.org_id == org_id,
                OrgInvite.email == email,
            )
            .with_for_update()
        )
    ).scalar_one_or_none()

    if stale is not None:
        stale_expires = stale.expires_at
        if stale_expires.tzinfo is None:
            stale_expires = stale_expires.replace(tzinfo=timezone.utc)
        is_active = (
            stale.accepted_at is None
            and stale.declined_at is None
            and stale_expires > now
        )
        if is_active:
            raise InviteRefused(
                409, "invite_active", "An active invite already exists for this email"
            )

    # Existing member? Covers both: user already added via a different
    # path AND orphan-accepted stale invite with a live OrgMember.
    target_user = (
        await db.execute(select(User).where(User.email == email))
    ).scalar_one_or_none()
    if target_user:
        existing = (
            await db.execute(
                select(OrgMember).where(
                    OrgMember.org_id == org_id,
                    OrgMember.user_id == target_user.id,
                )
            )
        ).scalar_one_or_none()
        if existing:
            raise InviteRefused(409, "already_member", "This user is already a member")

    new_invite_id = f"inv_{secrets.token_hex(8)}"
    new_expires_at = now.replace(microsecond=0) + _invite_ttl()

    if stale is not None:
        # UPDATE-in-place: regenerate `id` to invalidate stale email
        # links, refresh `expires_at`, clear all terminal-state fields,
        # update role/invited_by. Preserve `created_at` as the audit
        # signal of when the email was first onboarded.
        stale.id = new_invite_id
        stale.role = role
        stale.invited_by = inviter.id
        stale.expires_at = new_expires_at
        stale.accepted_at = None
        stale.declined_at = None
        stale.decline_reason = None
        stale.last_emailed_at = None
        return stale
    invite = OrgInvite(
        id=new_invite_id,
        org_id=org_id,
        email=email,
        role=role,
        invited_by=inviter.id,
        created_at=now,
        expires_at=new_expires_at,
    )
    db.add(invite)
    return invite


@router.post("/{org_id}/members/invite", response_model=InviteResponse)
async def invite_member(
    org_id: str,
    data: InviteRequest,
    request: Request,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> InviteResponse:
    """Invite a user to the org. Admin only."""
    org = await _org_or_404(db, org_id)
    await _require_admin(db, user, org_id)

    if data.role not in ("admin", "member"):
        raise HTTPException(400, "Role must be 'admin' or 'member'")

    # Seat limit.
    current = (
        await db.execute(select(OrgMember).where(OrgMember.org_id == org_id))
    ).scalars().all()
    if len(current) >= org.seats_limit:
        raise HTTPException(
            403,
            {
                "error": "seat_limit",
                "seats_used": len(current),
                "seats_limit": org.seats_limit,
                "message": "All seats are in use. Upgrade for more seats.",
            },
        )

    try:
        invite = await upsert_org_invite(
            db, org_id=org_id, email=data.email, role=data.role, inviter=user, now=_now()
        )
    except InviteRefused as exc:
        raise HTTPException(exc.status, exc.detail) from None

    await db.commit()
    await db.refresh(invite)
    invite_id = invite.id

    # v0.10.22 (tk_6afbcfefe5804c1d) — best-effort email send. The
    # invite row is already durable; a transient email failure logs
    # but does not 500 the route (admin can resend later via the
    # /invites/{invite_id}/resend endpoint below).
    from sessionfs.server.services.invite_helpers import (
        dispatch_invite_email,
        invite_accept_url,
    )

    sent = await dispatch_invite_email(
        request=request,
        db=db,
        invite=invite,
        org=org,
        inviter=user,
    )

    return InviteResponse(
        invite_id=invite_id,
        email=data.email,
        role=data.role,
        email_sent=sent,
        accept_url=invite_accept_url(request, invite_id),
    )


# ── Bulk invites ──


class BulkInviteItem(StrictRequestModel):
    email: str = Field(..., min_length=1, max_length=320)
    role: str = "member"

    @field_validator("email")
    @classmethod
    def _norm_email(cls, v: str) -> str:
        return v.strip().lower()


class BulkInviteRequest(StrictRequestModel):
    # The 100-item cap is checked in the route so it answers too_many_items.
    invites: list[BulkInviteItem] = Field(..., min_length=1)


class BulkInviteResult(BaseModel):
    index: int
    email: str
    role: str
    ok: bool
    invite_id: str | None = None
    email_sent: bool = False
    accept_url: str | None = None
    code: str | None = None
    message: str | None = None


class BulkInviteResponse(BaseModel):
    org_id: str
    invited: int
    results: list[BulkInviteResult]


@router.post("/{org_id}/invites/bulk", response_model=BulkInviteResponse)
async def bulk_invite_members(
    org_id: str,
    data: BulkInviteRequest,
    request: Request,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> BulkInviteResponse:
    """Invite up to 100 people in one all-or-nothing request. Admin only.

    Each item goes through the same UPSERT as the single invite route. The
    seat cap is checked once for the whole batch (current members plus every
    invite in this request) under the org lock. If any item is refused
    nothing is written and the answer is a 422 listing every item. Emails go
    out after commit, best-effort.
    """
    check_bulk_size(len(data.invites))
    check_bulk_duplicates([i.email for i in data.invites], "email")

    await _org_or_404(db, org_id)
    await _require_admin(db, user, org_id)

    from sessionfs.server.services.scope_locks import lock_scopes

    # Org scope lock, then the org row (the order invite acceptance uses),
    # so the seat count can't move under the batch.
    await lock_scopes(db, org_ids=[org_id])
    org = (
        await db.execute(
            select(Organization)
            .where(Organization.id == org_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if org is None:
        raise HTTPException(404, "Org not found")
    # Re-check standing under the lock.
    await _require_admin(db, user, org_id)

    seats_used = len(
        (
            await db.execute(select(OrgMember.id).where(OrgMember.org_id == org_id))
        ).scalars().all()
    )
    if org.seats_limit is not None and seats_used + len(data.invites) > org.seats_limit:
        raise HTTPException(
            403,
            {
                "error": "seat_limit",
                "seats_used": seats_used,
                "seats_limit": org.seats_limit,
                "seats_requested": len(data.invites),
                "message": "Not enough free seats for this batch. Upgrade for more seats.",
            },
        )

    now = _now()
    results: list[BulkInviteResult] = []
    invites: list[OrgInvite] = []
    failed = False
    for index, item in enumerate(data.invites):
        try:
            invite = await upsert_org_invite(
                db, org_id=org_id, email=item.email, role=item.role, inviter=user, now=now
            )
        except InviteRefused as exc:
            failed = True
            results.append(
                BulkInviteResult(
                    index=index,
                    email=item.email,
                    role=item.role,
                    ok=False,
                    code=exc.code,
                    message=exc.detail,
                )
            )
            continue
        invites.append(invite)
        results.append(
            BulkInviteResult(index=index, email=item.email, role=item.role, ok=True)
        )

    if failed:
        await db.rollback()
        raise bulk_refusal(results)

    await db.commit()

    from sessionfs.server.services.invite_helpers import (
        dispatch_invite_email,
        invite_accept_url,
    )

    for result, invite in zip(results, invites):
        await db.refresh(invite)
        result.invite_id = invite.id
        result.accept_url = invite_accept_url(request, invite.id)

    # Best-effort, after commit: a failed send never undoes the batch.
    for result, invite in zip(results, invites):
        result.email_sent = await dispatch_invite_email(
            request=request, db=db, invite=invite, org=org, inviter=user
        )

    return BulkInviteResponse(org_id=org_id, invited=len(results), results=results)


def _invite_ttl():
    # 7-day TTL — matches the existing single-org invite contract.
    from datetime import timedelta

    return timedelta(days=7)


class ResendInviteResponse(BaseModel):
    invite_id: str
    email: str
    last_emailed_at: datetime | None
    sent: bool


@router.post(
    "/{org_id}/invites/{invite_id}/resend",
    response_model=ResendInviteResponse,
)
async def resend_invite(
    org_id: str,
    invite_id: str,
    request: Request,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> ResendInviteResponse:
    """Re-fire the invite email without creating a new invite row.

    Admin-only. Refuses if the invite has already been accepted/declined
    or has expired — those are operator errors that should land as a
    fresh invite, not a resend. v0.10.22 — tk_6afbcfefe5804c1d.
    """
    org = await _org_or_404(db, org_id)
    await _require_admin(db, user, org_id)

    invite = (
        await db.execute(
            select(OrgInvite).where(
                OrgInvite.id == invite_id,
                OrgInvite.org_id == org_id,
            )
        )
    ).scalar_one_or_none()
    if invite is None:
        raise HTTPException(404, "Invite not found")
    if invite.accepted_at is not None:
        raise HTTPException(409, "Invite already accepted")
    if invite.declined_at is not None:
        raise HTTPException(409, "Invite was declined")
    # SQLite roundtrips DateTime(timezone=True) as naive; PG keeps the
    # tzinfo. Coerce to tz-aware before comparing to avoid
    # offset-naive/offset-aware errors in tests + on SQLite-backed
    # Helm deployments.
    expires = invite.expires_at
    if expires.tzinfo is None:
        expires = expires.replace(tzinfo=timezone.utc)
    if expires < _now():
        raise HTTPException(
            409, "Invite expired — create a fresh invite instead of resending"
        )

    from sessionfs.server.services.invite_helpers import dispatch_invite_email

    sent = await dispatch_invite_email(
        request=request,
        db=db,
        invite=invite,
        org=org,
        inviter=user,
    )
    await db.refresh(invite)
    return ResendInviteResponse(
        invite_id=invite.id,
        email=invite.email,
        last_emailed_at=invite.last_emailed_at,
        sent=sent,
    )


async def perform_role_change(
    db: AsyncSession,
    actor: User,
    org_id: str,
    target_user_id: str,
    new_role: str,
) -> dict:
    """Shared role-change service called by BOTH the new multi-org
    route AND the legacy `/api/v1/org/members/{user_id}/role` route.

    Codex Phase-3a round-5 MEDIUM (KB entry 262): without this
    extraction the legacy route bypassed the admin→member source-
    authority cleanup that the new route enforced. Both routes now
    delegate so the demotion-side cleanup fires regardless of URL.

    Guards:
      - new_role must be 'admin' or 'member' (400)
      - new_role='owner' is rejected — ownership changes ONLY via
        the dedicated /owner/transfer endpoint (§2.4.3)
      - actor cannot change their own role (400)
      - non-member target (404)
      - admin cannot target the owner (403) — only the owner can
        relinquish via transfer
      - owner self-demote to admin: allowed only if another admin
        exists (409 — no orphan ownership)
      - owner self-demote to member: blocked (must transfer first)
      - last-admin demotion (400) — counts owner+admin

    Side effect on admin→member demotion:
      - `cancel_outgoing_pending_from_org()` revokes source-authority
        pending transfers initiated from this org by the demoted user.

    Caller MUST have already verified that `actor` is an admin or owner
    of `org_id` (legacy via `check_role`, new via `_require_admin`).
    Service trusts that and runs the rest.
    """
    # GH #70 — org scope lock first (before any row lock), then re-read the
    # actor's standing under it: merges, transfers and org-persona writes
    # read membership under the same lock.
    from sessionfs.server.services.scope_locks import lock_scopes

    await lock_scopes(db, org_ids=[org_id])
    await _require_admin(db, actor, org_id)

    # P4: ownership changes ONLY via the dedicated transfer endpoint.
    if new_role == "owner":
        raise HTTPException(
            400,
            "Ownership is transferred via /owner/transfer, not role change",
        )
    if new_role not in ("admin", "member"):
        raise HTTPException(400, "Role must be 'admin' or 'member'")

    member = (
        await db.execute(
            select(OrgMember).where(
                OrgMember.org_id == org_id,
                OrgMember.user_id == target_user_id,
            )
        )
    ).scalar_one_or_none()
    if member is None:
        raise HTTPException(404, "Member not found in this org")

    # Resolve actor's role for owner-specific guards.
    actor_member = (
        await db.execute(
            select(OrgMember).where(
                OrgMember.org_id == org_id,
                OrgMember.user_id == actor.id,
            )
        )
    ).scalar_one_or_none()
    actor_role = actor_member.role if actor_member else None

    # P4: admin cannot target the owner — only the owner can
    # relinquish via transfer.
    if member.role == "owner" and actor_role != "owner":
        raise HTTPException(
            403,
            "Only the owner can change the owner role. "
            "Use /owner/transfer to transfer ownership.",
        )

    # P4: owner self-demotion guards.
    if target_user_id == actor.id and actor_role == "owner":
        if new_role == "member":
            raise HTTPException(
                400,
                "Cannot demote yourself to member. "
                "Transfer ownership first, or demote to admin if another admin exists.",
            )
        if new_role == "admin":
            # Owner→admin self-demotion: require at least one other
            # admin to exist so the org is not orphaned.
            await db.execute(
                select(OrgMember)
                .where(
                    OrgMember.org_id == org_id,
                    OrgMember.role.in_(["owner", "admin"]),
                )
                .with_for_update()
            )
            if await _count_admins(db, org_id) <= 1:
                raise HTTPException(
                    409,
                    "Cannot demote — you are the last administrator. "
                    "Promote another member to admin first, or transfer ownership.",
                )
    elif target_user_id == actor.id:
        raise HTTPException(400, "Cannot change your own role")

    # Last-admin demotion guard — Codex Phase-3a round-6 MEDIUM (KB
    # 264) noted the pre-UPDATE COUNT was concurrency-unsafe: two
    # concurrent cross-demotions could both observe `count == 2` and
    # both commit, leaving 0 admins. Fix: SELECT ... FOR UPDATE on
    # ALL owner+admin rows of this org BEFORE counting. PG row-locks
    # the administrative set; a concurrent demotion blocks until our
    # transaction commits, then sees the updated count and fires its
    # own guard. SQLite ignores FOR UPDATE but its single-writer model
    # already serializes by default, so the race doesn't exist there.
    #
    # P4: lock covers owner+admin now that _count_admins() counts both.
    if member.role in ("admin", "owner") and new_role == "member":
        await db.execute(
            select(OrgMember)
            .where(
                OrgMember.org_id == org_id,
                OrgMember.role.in_(["owner", "admin"]),
            )
            .with_for_update()
        )
        if await _count_admins(db, org_id) <= 1:
            raise HTTPException(
                400, "Cannot demote the last administrator of the org"
            )

    # Snapshot the old role for the post-UPDATE demotion-edge check.
    was_admin = member.role in ("admin", "owner")

    await db.execute(
        update(OrgMember)
        .where(
            OrgMember.org_id == org_id, OrgMember.user_id == target_user_id
        )
        .values(role=new_role)
    )

    # Admin/owner→member demotion revokes source-side authority.
    # Symmetric with `perform_member_removal` (KB entries 258, 260, 262).
    if was_admin and new_role == "member":
        await cancel_outgoing_pending_from_org(
            db, target_user_id, org_id, _now()
        )

    await db.commit()
    return {"user_id": target_user_id, "role": new_role}


@router.put("/{org_id}/members/{user_id}/role")
async def change_member_role(
    org_id: str,
    user_id: str,
    data: ChangeRoleRequest,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Change a member's role. Admin only.

    Thin route — all logic delegated to `perform_role_change()` so
    the legacy `/api/v1/org/members/{user_id}/role` route applies
    the same guards and demotion-cleanup (Codex Phase-3a round-5
    MEDIUM, KB entry 262).
    """
    await _org_or_404(db, org_id)
    await _require_admin(db, user, org_id)
    return await perform_role_change(db, user, org_id, user_id, data.role)


async def cancel_outgoing_pending_from_org(
    db: AsyncSession,
    user_id: str,
    org_id: str,
    now: datetime,
) -> int:
    """Cancel pending transfers whose source authority was the
    user's admin role in `org_id`.

    Called from `perform_member_removal` (user removed entirely) AND
    `change_member_role` when demoting admin→member (Codex Phase-3a
    round-4 MEDIUM, KB entry 260). In both cases the user has lost
    the source-side authority that authorized the transfer at
    initiate-time.

    Returns the count of transfers cancelled.

    `from_scope == 'personal'` outgoing transfers stay — their
    source authority is project ownership, not org role. Outgoing
    transfers from OTHER orgs stay — different authority source.
    """
    outgoing = (
        await db.execute(
            select(ProjectTransfer).where(
                ProjectTransfer.state == "pending",
                ProjectTransfer.initiated_by == user_id,
                ProjectTransfer.from_scope == org_id,
            )
        )
    ).scalars().all()
    cancelled = 0
    for transfer in outgoing:
        if transfer.state != "pending":
            continue
        transfer.state = "cancelled"
        transfer.updated_at = now
        cancelled += 1
    return cancelled


async def perform_member_removal(
    db: AsyncSession,
    removing_admin: User,
    org_id: str,
    target_user_id: str,
) -> RemoveMemberResponse:
    """Shared service: enforce ALL Phase 3a CEO invariants on member
    removal regardless of which route called us.

    Called by both:
      - the new `/api/v1/orgs/{org_id}/members/{user_id}` DELETE
      - the legacy `/api/v1/org/members/{user_id}` DELETE (so the
        old compatibility surface ALSO honors the data-stays
        invariants — Codex Phase-3a round-1 HIGH, KB entry 254).

    Caller MUST have already confirmed `removing_admin` is an admin
    or owner of `org_id` (the legacy route does this via ctx.role;
    the new route does via `_require_admin`). This function trusts
    that and runs the invariants.

    Invariants enforced (KB 230 #3):
      1. Member-owned org-scoped projects auto-transfer to admin.
      2. ProjectTransfer audit row created per transferred project.
      3. removed_user.default_org_id ← NULL if it pointed at this org.
      4. Pending transfers whose target standing was THIS org's
         membership are cancelled — narrowed (Codex Phase-3a round-1
         MEDIUM, KB 254): only transfers with `to_scope == org_id`,
         not the user's global pending inbox.
      5. OrgMember row deleted last (no FK cascade issues).

    Guards (raised as HTTPException for clean propagation through
    both routes):
      - self-removal blocked (400)
      - owner cannot be removed (409 — transfer first)
      - admin cannot remove the owner (403 — only the owner can
        relinquish via transfer)
      - last-admin removal blocked (400) — counts owner+admin
      - non-member target (404)
    """
    # GH #70 — removal auto-transfers the member's org projects, so take
    # their project scope locks (sorted) and then the org lock, before any
    # row lock; then re-read the actor's standing under the locks.
    from sessionfs.server.services.scope_locks import lock_scopes

    owned_project_ids = (
        await db.execute(
            select(Project.id).where(
                Project.org_id == org_id, Project.owner_id == target_user_id
            )
        )
    ).scalars().all()
    await lock_scopes(
        db,
        project_ids=owned_project_ids,
        user_ids=[target_user_id],
        org_ids=[org_id],
    )
    await _require_admin(db, removing_admin, org_id)

    member = (
        await db.execute(
            select(OrgMember).where(
                OrgMember.org_id == org_id,
                OrgMember.user_id == target_user_id,
            )
        )
    ).scalar_one_or_none()
    if member is None:
        raise HTTPException(404, "Member not found in this org")

    # Resolve remover's role for owner-specific guards.
    remover_member = (
        await db.execute(
            select(OrgMember).where(
                OrgMember.org_id == org_id,
                OrgMember.user_id == removing_admin.id,
            )
        )
    ).scalar_one_or_none()
    remover_role = remover_member.role if remover_member else None

    # P4: owner cannot be removed — must transfer ownership first.
    if member.role == "owner":
        raise HTTPException(
            409,
            "Cannot remove the org owner. Transfer ownership first "
            "via /owner/transfer.",
        )

    # P4: admin cannot remove the owner (defense-in-depth — already
    # caught by the role=='owner' guard above, but kept explicit).
    if target_user_id == removing_admin.id:
        if remover_role == "owner":
            raise HTTPException(
                400,
                "Cannot remove yourself as owner. "
                "Transfer ownership first, or demote yourself to admin if another admin exists.",
            )
        raise HTTPException(
            400,
            "Cannot remove yourself. Promote another admin and ask them to remove you, or delete the org.",
        )

    if member.role in ("admin", "owner"):
        # Same TOCTOU concern as `perform_role_change`'s demotion
        # guard (Codex Phase-3a rounds 6/8, KB 264/266): two
        # concurrent cross-removals could each observe `count == 2`
        # and both succeed, leaving 0 admins. Lock the owner+admin
        # set before counting. PG row-locks the rows; SQLite ignores
        # FOR UPDATE but serializes writes globally.
        # P4: lock covers owner+admin now that _count_admins counts both.
        await db.execute(
            select(OrgMember)
            .where(
                OrgMember.org_id == org_id,
                OrgMember.role.in_(["owner", "admin"]),
            )
            .with_for_update()
        )
        if await _count_admins(db, org_id) <= 1:
            raise HTTPException(
                400,
                "Cannot remove the last administrator; promote another member first",
            )

    now = _now()
    projects_transferred = 0
    pending_cancelled = 0

    # SSO-P4: deprovision the user's SSO identities and revoke their
    # sso_minted keys IN THIS TRANSACTION so offboarding genuinely
    # cuts access immediately (§5.4).
    sso_keys_revoked = 0

    # Find the org's IdP(s) — typically one.
    idp_ids_result = await db.execute(
        select(OrgIdentityProvider.id).where(
            OrgIdentityProvider.org_id == org_id,
        )
    )
    org_idp_ids = [row[0] for row in idp_ids_result.fetchall()]

    if org_idp_ids:
        # 1. Deactivate ExternalIdentity rows for this org's IdP(s).
        ext_result = await db.execute(
            select(ExternalIdentity).where(
                ExternalIdentity.user_id == target_user_id,
                ExternalIdentity.org_idp_id.in_(org_idp_ids),
                ExternalIdentity.deactivated_at.is_(None),
            )
        )
        ext_rows = ext_result.scalars().all()
        for ext in ext_rows:
            ext.deactivated_at = now

        # 2. Revoke this user's sso_minted user ApiKeys.
        key_result = await db.execute(
            select(ApiKey).where(
                ApiKey.user_id == target_user_id,
                ApiKey.sso_minted.is_(True),
                ApiKey.key_kind == "user",
                ApiKey.revoked_at.is_(None),
            )
        )
        keys = key_result.scalars().all()
        for k in keys:
            k.revoked_at = now
            k.revoke_reason = "deprovisioned"
            sso_keys_revoked += 1

        if ext_rows or keys:
            db.add(
                OrgAuditEvent(
                    id=f"oae_{secrets.token_hex(12)}",
                    org_id=org_id,
                    org_name_snapshot="",
                    event_type="sso_keys_revoked_on_deprovision",
                    actor_user_id=removing_admin.id,
                    actor_email_snapshot=removing_admin.email,
                    actor_role_at_time=remover_role,
                    target_type="external_identity",
                    target_id=target_user_id,
                    after=json.dumps({
                        "identities_deactivated": len(ext_rows),
                        "keys_revoked": sso_keys_revoked,
                        "reason": "member_removed",
                    }),
                )
            )

    # 1. Auto-transfer member-owned org-scoped projects. Track the
    #    project_ids whose ownership we change so step 3 can also
    #    cancel pending org→personal transfers that now-stale-target
    #    the removed user (Codex round-2 MEDIUM, KB entry 256).
    member_projects = (
        await db.execute(
            select(Project).where(
                Project.org_id == org_id,
                Project.owner_id == target_user_id,
            )
        )
    ).scalars().all()
    # P2 (§3.3 E2): resolve primary remote from project_repos.
    from sessionfs.server.services.project_resolver import get_primary_remote

    ownership_flipped_project_ids: list[str] = []
    for project in member_projects:
        primary = await get_primary_remote(db, project.id)
        db.add(
            ProjectTransfer(
                id=f"xfer_{uuid.uuid4().hex[:16]}",
                project_id=project.id,
                project_git_remote_snapshot=primary or project.git_remote_normalized,
                project_name_snapshot=project.name,
                initiated_by=removing_admin.id,
                target_user_id=removing_admin.id,
                from_scope=org_id,
                to_scope=org_id,
                state="accepted",
                accepted_by=removing_admin.id,
                accepted_at=now,
                created_at=now,
                updated_at=now,
            )
        )
        project.owner_id = removing_admin.id
        project.updated_at = now
        projects_transferred += 1
        ownership_flipped_project_ids.append(project.id)

    # 2. Clear default_org_id if it pointed at this org. The read-time rule
    #    (tier_gate.get_user_org_membership) then picks their earliest
    #    remaining membership. Other memberships are untouched.
    await db.execute(
        update(User)
        .where(
            User.id == target_user_id, User.default_org_id == org_id
        )
        .values(default_org_id=None)
    )

    # 3. Cancel stale pending transfers tied to this membership.
    #    Two distinct stale classes need cancellation:
    #
    #    (a) INCOMING (target_user_id == removed_user): the removed
    #        user no longer has standing to accept. Sub-classified
    #        by to_scope:
    #          - `to_scope == org_id`: target standing came from
    #            admin/member role here, now gone. CANCEL.
    #          - `to_scope == 'personal'` AND project just flipped:
    #            target was waiting to receive personal custody of
    #            a project they no longer own. CANCEL.
    #          - `to_scope == 'personal'` AND project NOT flipped:
    #            standing comes from owning a different project;
    #            unrelated. LEAVE.
    #          - `to_scope == different_org_id`: standing comes from
    #            a different org's membership; unrelated. LEAVE.
    #
    #    (b) OUTGOING (initiated_by == removed_user, from_scope ==
    #        org_id): the removed admin's source-side authority for
    #        this org just disappeared. The target accept path only
    #        re-checks TARGET standing, not initiator standing, so a
    #        pending outgoing transfer would otherwise survive
    #        removal and let the target later land a project move
    #        that no current source-org admin authorized. CANCEL
    #        (Codex Phase-3a round-3 MEDIUM, KB entry 258).
    #
    #        Outgoing transfers with `from_scope == 'personal'` or a
    #        different org_id stay — those rely on personal/other-
    #        org authority that isn't touched by removing the user
    #        from THIS org.
    incoming_pending = (
        await db.execute(
            select(ProjectTransfer).where(
                ProjectTransfer.state == "pending",
                ProjectTransfer.target_user_id == target_user_id,
            )
        )
    ).scalars().all()
    for transfer in incoming_pending:
        target_was_here = transfer.to_scope == org_id
        target_was_owner_of_flipped = (
            transfer.to_scope == "personal"
            and transfer.project_id in ownership_flipped_project_ids
        )
        if target_was_here or target_was_owner_of_flipped:
            transfer.state = "cancelled"
            transfer.updated_at = now
            pending_cancelled += 1

    pending_cancelled += await cancel_outgoing_pending_from_org(
        db, target_user_id, org_id, now
    )

    # GitHub #81 — the removed member no longer represents this org's
    # personas, so rejoining later does not restore their edit rights.
    await clear_represented_user(
        db,
        user_id=target_user_id,
        org_id=org_id,
        actor_user_id=removing_admin.id,
        actor_email=removing_admin.email,
        actor_role=remover_role,
        reason="member_removed",
    )

    # GitHub #101 — revoke the removed member's group grants in this org's
    # groups (product decision #3). A grant only has meaning for an active org
    # member, so membership removal revokes every grant; without this a
    # re-added member would silently regain their old group standing. Done in
    # the same transaction as the membership delete.
    # One project_group_member_revoked audit row per grant.
    from sessionfs.server.services.project_groups import revoke_user_group_grants

    revoked_grants = await revoke_user_group_grants(
        db,
        user_id=target_user_id,
        org_id=org_id,
        actor_user_id=removing_admin.id,
        actor_email=removing_admin.email,
        actor_role=remover_role,
        reason="member_removed",
    )

    # 4. Delete the membership row last.
    await db.execute(
        delete(OrgMember).where(
            OrgMember.org_id == org_id, OrgMember.user_id == target_user_id
        )
    )

    # Drop the removed member's watcher subscriptions on this org's tickets so
    # they stop accumulating notification rows for tickets they can no longer
    # access. Watchers on other orgs' tickets (and on personal projects) are
    # left untouched. The subquery keeps the delete set-served on large orgs
    # instead of materializing a Python list of every ticket id.
    await db.execute(
        delete(TicketWatcher).where(
            TicketWatcher.ticket_id.in_(
                select(Ticket.id)
                .join(Project, Project.id == Ticket.project_id)
                .where(Project.org_id == org_id)
            ),
            TicketWatcher.user_id == target_user_id,
        )
    )

    # GitHub #59 — audit the removal so auto-join can detect previously
    # removed members (OrgMember rows are hard-deleted; there is no
    # removed_at / is_active column to key off).
    target_user = (
        await db.execute(select(User).where(User.id == target_user_id))
    ).scalar_one_or_none()
    org_name = (
        await db.execute(select(Organization.name).where(Organization.id == org_id))
    ).scalar_one_or_none()
    db.add(
        OrgAuditEvent(
            id=f"oae_{secrets.token_hex(12)}",
            org_id=org_id,
            org_name_snapshot=org_name or "",
            event_type="member_removed",
            actor_user_id=removing_admin.id,
            actor_email_snapshot=removing_admin.email,
            actor_role_at_time=remover_role,
            target_type="user",
            target_id=target_user_id,
            target_email_snapshot=target_user.email if target_user else None,
            after=(
                json.dumps(
                    {
                        "revoked_group_grants": [
                            {"group_id": g["group_id"], "role": g["role"]}
                            for g in revoked_grants
                        ]
                    }
                )
                if revoked_grants
                else None
            ),
        )
    )

    await db.commit()

    return RemoveMemberResponse(
        removed=target_user_id,
        projects_transferred=projects_transferred,
        pending_transfers_cancelled=pending_cancelled,
    )


@router.delete(
    "/{org_id}/members/{user_id}", response_model=RemoveMemberResponse
)
async def remove_member(
    org_id: str,
    user_id: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> RemoveMemberResponse:
    """Remove a member from the org. Admin only.

    Delegates to `perform_member_removal()` so the legacy
    `/api/v1/org/members/{user_id}` route can enforce the exact
    same CEO invariants — Codex Phase-3a round-1 HIGH (KB 254).
    """
    await _org_or_404(db, org_id)
    await _require_admin(db, user, org_id)
    return await perform_member_removal(db, user, org_id, user_id)


# ─────────────────────────────────────────────────────────────────────────
# P4 — Two-step ownership transfer (§2.4.3)
#
# Owner is immutable except via dedicated transfer flow. Initiate +
# accept pattern with single-pending invariant enforced by the DB
# partial unique index uq_org_owner_transfer_one_pending.
# ─────────────────────────────────────────────────────────────────────────

TRANSFER_EXPIRY_DAYS = 7


class TransferRequest(BaseModel):
    to_user_id: str


class TransferResponse(BaseModel):
    transfer_id: int
    org_id: str
    from_user_id: str
    to_user_id: str
    status: str
    created_at: datetime
    expires_at: datetime | None


async def _emit_owner_transfer_audit(
    db: AsyncSession,
    *,
    org: Organization,
    event_type: str,
    actor: User,
    actor_role: str,
    target_user: User | None = None,
    before_role: str | None = None,
    after_role: str | None = None,
) -> None:
    """Insert an OrgAuditEvent for an ownership transfer mutation."""
    import json as _json

    before = None
    after = None
    if before_role or after_role:
        before = _json.dumps({"role": before_role}) if before_role else None
        after = _json.dumps({"role": after_role}) if after_role else None

    audit = OrgAuditEvent(
        id=f"oae_{secrets.token_hex(12)}",
        org_id=org.id,
        org_name_snapshot=org.name,
        event_type=event_type,
        actor_user_id=actor.id,
        actor_email_snapshot=actor.email,
        actor_role_at_time=actor_role,
        target_type="user",
        target_id=target_user.id if target_user else None,
        target_email_snapshot=target_user.email if target_user else None,
        before=before,
        after=after,
    )
    db.add(audit)


def _transfer_is_expired(transfer: "OrgOwnerTransfer", now: datetime) -> bool:
    """True if the transfer's expiry has passed. SQLite roundtrips
    DateTime(timezone=True) as naive — coerce to UTC before comparing."""
    if transfer.expires_at is None:
        return False
    expires = transfer.expires_at
    if expires.tzinfo is None:
        expires = expires.replace(tzinfo=timezone.utc)
    return expires < now


async def _lazy_expire_transfer(
    db: AsyncSession,
    *,
    transfer: "OrgOwnerTransfer",
    org: Organization,
    actor: User,
    actor_role: str,
) -> bool:
    """Flip an expired-but-still-'pending' transfer to 'expired' and emit a
    durable `owner_transfer_expired` audit event (Shield MEDIUM-1).

    This persists the otherwise-never-set 'expired' terminal state and frees
    the one-pending-per-org slot so a fresh transfer can be initiated.
    Mirrors the handoff lazy-expire pattern. Rowcount-1 guarded so a concurrent
    expirer/canceler doesn't double-emit. Returns True if it flipped."""
    rc = await db.execute(
        update(OrgOwnerTransfer)
        .where(
            OrgOwnerTransfer.id == transfer.id,
            OrgOwnerTransfer.status == "pending",
        )
        .values(status="expired")
    )
    if rc.rowcount:
        await _emit_owner_transfer_audit(
            db,
            org=org,
            event_type="owner_transfer_expired",
            actor=actor,
            actor_role=actor_role,
        )
        return True
    return False


async def _notify_transfer_email(
    request: Request,
    to_email: str,
    subject: str,
    body_html: str,
) -> None:
    """Best-effort email notification. Never raises."""
    email_service = getattr(request.app.state, "email_service", None)
    if email_service is None:
        return
    try:
        await email_service.send(to_email, subject, body_html)
    except Exception:
        from sessionfs.server.email import mask_address

        logger.exception("Owner transfer email to %s failed", mask_address(to_email))


def _html_escape(s: str) -> str:
    import html
    return html.escape(s)


@router.post(
    "/{org_id}/owner/transfer",
    response_model=TransferResponse,
)
async def initiate_owner_transfer(
    org_id: str,
    body: TransferRequest,
    request: Request,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> TransferResponse:
    """Initiate a two-step ownership transfer. Owner only.

    Target must be an existing admin of the org. At most one pending
    transfer per org (enforced by DB partial unique index). A 7-day
    expiry window starts at creation.
    """
    org = await _org_or_404(db, org_id)
    # GH #70 — org scope lock before ANY membership read or FOR UPDATE:
    # role changes, removals and the other owner-transfer steps take the
    # same lock, so every role check below sees state that cannot change
    # until this transaction commits.
    from sessionfs.server.services.scope_locks import lock_scopes

    await lock_scopes(db, org_ids=[org_id])

    # Caller must be the owner.
    actor_role = await _user_role_in_org(db, user.id, org_id)
    if actor_role != "owner":
        raise HTTPException(403, "Only the org owner can initiate a transfer")

    # Target must be an existing admin.
    target_role = await _user_role_in_org(db, body.to_user_id, org_id)
    if target_role is None:
        raise HTTPException(404, "Target user is not a member of this org")
    if target_role != "admin":
        raise HTTPException(400, "Target user must be an admin of the org")

    # Cannot transfer to self.
    if body.to_user_id == user.id:
        raise HTTPException(400, "Cannot transfer ownership to yourself")

    now = _now()

    # Check for existing pending transfer. A stale (expired) pending row is
    # lazily expired here so it frees the one-pending slot (Shield MEDIUM-1)
    # rather than blocking new transfers until a manual cancel.
    existing = (
        await db.execute(
            select(OrgOwnerTransfer).where(
                OrgOwnerTransfer.org_id == org_id,
                OrgOwnerTransfer.status == "pending",
            )
        )
    ).scalar_one_or_none()
    if existing is not None:
        if _transfer_is_expired(existing, now):
            await _lazy_expire_transfer(
                db, transfer=existing, org=org, actor=user, actor_role=actor_role,
            )
        else:
            raise HTTPException(
                409,
                "A pending ownership transfer already exists. "
                "Cancel it or wait for it to expire before initiating a new one.",
            )

    expires_at = now + timedelta(days=TRANSFER_EXPIRY_DAYS)

    transfer = OrgOwnerTransfer(
        org_id=org_id,
        from_user_id=user.id,
        to_user_id=body.to_user_id,
        status="pending",
        created_at=now,
        expires_at=expires_at,
    )
    db.add(transfer)
    await db.flush()

    # Resolve target user for audit + email.
    target_user = (
        await db.execute(select(User).where(User.id == body.to_user_id))
    ).scalar_one_or_none()
    target_email_snapshot = target_user.email if target_user else "unknown"

    # Emit audit event.
    await _emit_owner_transfer_audit(
        db,
        org=org,
        event_type="owner_transfer_initiated",
        actor=user,
        actor_role="owner",
        target_user=target_user,
    )

    await db.commit()
    await db.refresh(transfer)

    await _notify_transfer_email(
        request,
        user.email,
        f"Ownership transfer initiated — {org.name}",
        "<div style='font-family: system-ui, sans-serif; max-width: 480px; "
        "margin: 0 auto;'>"
        f"<h2>Ownership transfer initiated</h2>"
        f"<p>A transfer of ownership for <strong>{_html_escape(org.name)}</strong> "
        f"has been initiated to {_html_escape(target_email_snapshot)}.</p>"
        "<p>If you did not request this, contact support immediately.</p>"
        "</div>",
    )

    return TransferResponse(
        transfer_id=transfer.id,
        org_id=org_id,
        from_user_id=transfer.from_user_id,
        to_user_id=transfer.to_user_id,
        status=transfer.status,
        created_at=transfer.created_at,
        expires_at=transfer.expires_at,
    )


@router.post("/{org_id}/owner/transfer/{transfer_id}/accept")
async def accept_owner_transfer(
    org_id: str,
    transfer_id: int,
    request: Request,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Accept a pending ownership transfer. Target admin only.

    ONE atomic transaction:
    1. Fetch transfer, validate caller=target, not expired.
    2. Re-validate initiator is STILL owner + target is STILL admin
       (SELECT FOR UPDATE on both org_member rows).
    3. Rowcount-1 consume the transfer (pending → accepted).
    4. Demote old owner → admin + promote target → owner.
    5. Emit audit event + commit.

    Re-validations run BEFORE any writes so failures don't need
    to revert. The rowcount-1 guard on the transfer UPDATE is the
    linearization point; the uq_org_members_one_owner_per_org
    partial unique index is the structural backstop.
    """
    org = await _org_or_404(db, org_id)
    # GH #70 — org scope lock before ANY membership read or FOR UPDATE:
    # role changes, removals and the other owner-transfer steps take the
    # same lock, so every role check below sees state that cannot change
    # until this transaction commits.
    from sessionfs.server.services.scope_locks import lock_scopes

    await lock_scopes(db, org_ids=[org_id])

    caller_role = await _user_role_in_org(db, user.id, org_id)
    if caller_role is None:
        raise HTTPException(403, "You are not a member of this org")

    now = _now()

    # 1. Fetch the transfer; validate caller, expiry, and status.
    transfer = (
        await db.execute(
            select(OrgOwnerTransfer).where(
                OrgOwnerTransfer.id == transfer_id,
                OrgOwnerTransfer.org_id == org_id,
            )
        )
    ).scalar_one_or_none()
    if transfer is None:
        raise HTTPException(404, "Transfer not found")

    if transfer.status != "pending":
        raise HTTPException(
            409, f"Transfer is already {transfer.status}"
        )
    # Expired: lazily flip pending → 'expired' + emit audit, then reject
    # (Shield MEDIUM-1 — persist the terminal state + record the event).
    if _transfer_is_expired(transfer, now):
        await _lazy_expire_transfer(
            db, transfer=transfer, org=org, actor=user, actor_role=caller_role,
        )
        await db.commit()
        raise HTTPException(409, "Transfer has expired")

    if transfer.to_user_id != user.id:
        raise HTTPException(
            403, "Only the target admin can accept this transfer"
        )

    # 2. Re-validate BEFORE any writes: initiator is STILL owner + target
    #    is STILL admin. SELECT FOR UPDATE on both rows to serialize
    #    concurrent role changes.
    initiator_member = (
        await db.execute(
            select(OrgMember)
            .where(
                OrgMember.org_id == org_id,
                OrgMember.user_id == transfer.from_user_id,
            )
            .with_for_update()
        )
    ).scalar_one_or_none()
    if initiator_member is None or initiator_member.role != "owner":
        raise HTTPException(
            409,
            "Initiator is no longer the org owner. "
            "The transfer cannot proceed.",
        )

    target_member = (
        await db.execute(
            select(OrgMember)
            .where(
                OrgMember.org_id == org_id,
                OrgMember.user_id == transfer.to_user_id,
            )
            .with_for_update()
        )
    ).scalar_one_or_none()
    if target_member is None or target_member.role != "admin":
        raise HTTPException(
            409,
            "Target is no longer an admin of the org. "
            "The transfer cannot proceed.",
        )

    # 3. Rowcount-1 consume the transfer (linearization point).
    result = await db.execute(
        update(OrgOwnerTransfer)
        .where(
            OrgOwnerTransfer.id == transfer_id,
            OrgOwnerTransfer.status == "pending",
        )
        .values(status="accepted", accepted_at=now)
    )
    if result.rowcount == 0:
        # Another concurrent accept consumed it between our read and now.
        raise HTTPException(
            409, "Transfer already accepted or no longer pending"
        )

    # 4. Atomic swap: demote old owner → admin, promote target → owner.
    old_owner_id = transfer.from_user_id
    new_owner_id = transfer.to_user_id

    await db.execute(
        update(OrgMember)
        .where(
            OrgMember.org_id == org_id,
            OrgMember.user_id == old_owner_id,
        )
        .values(role="admin")
    )
    await db.execute(
        update(OrgMember)
        .where(
            OrgMember.org_id == org_id,
            OrgMember.user_id == new_owner_id,
        )
        .values(role="owner")
    )

    # 5. Emit audit event.
    old_owner = (
        await db.execute(select(User).where(User.id == old_owner_id))
    ).scalar_one()
    new_owner = (
        await db.execute(select(User).where(User.id == new_owner_id))
    ).scalar_one()
    await _emit_owner_transfer_audit(
        db,
        org=org,
        event_type="owner_transferred",
        actor=user,
        actor_role=caller_role,
        target_user=new_owner,
        before_role="admin",
        after_role="owner",
    )

    await db.commit()

    # Best-effort emails: notify old + new owner.
    await _notify_transfer_email(
        request,
        old_owner.email,
        f"Ownership transferred — {org.name}",
        "<div style='font-family: system-ui, sans-serif; max-width: 480px; "
        "margin: 0 auto;'>"
        f"<h2>Ownership transferred</h2>"
        f"<p>Ownership of <strong>{_html_escape(org.name)}</strong> has been "
        f"transferred to {_html_escape(new_owner.email)}. "
        "You are now an admin of the org.</p>"
        "</div>",
    )
    await _notify_transfer_email(
        request,
        new_owner.email,
        f"You are now the owner of {org.name}",
        "<div style='font-family: system-ui, sans-serif; max-width: 480px; "
        "margin: 0 auto;'>"
        f"<h2>You are now the owner</h2>"
        f"<p>You are now the owner of <strong>{_html_escape(org.name)}</strong>.</p>"
        "</div>",
    )

    return {
        "status": "accepted",
        "org_id": org_id,
        "from_user_id": old_owner_id,
        "to_user_id": new_owner_id,
    }


@router.post("/{org_id}/owner/transfer/{transfer_id}/cancel")
async def cancel_owner_transfer(
    org_id: str,
    transfer_id: int,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Cancel a pending ownership transfer. Owner or target may cancel."""
    org = await _org_or_404(db, org_id)
    # GH #70 — org scope lock before ANY membership read or FOR UPDATE:
    # role changes, removals and the other owner-transfer steps take the
    # same lock, so every role check below sees state that cannot change
    # until this transaction commits.
    from sessionfs.server.services.scope_locks import lock_scopes

    await lock_scopes(db, org_ids=[org_id])

    caller_role = await _user_role_in_org(db, user.id, org_id)
    if caller_role is None:
        raise HTTPException(403, "You are not a member of this org")

    transfer = (
        await db.execute(
            select(OrgOwnerTransfer).where(
                OrgOwnerTransfer.id == transfer_id,
                OrgOwnerTransfer.org_id == org_id,
            )
        )
    ).scalar_one_or_none()
    if transfer is None:
        raise HTTPException(404, "Transfer not found")

    if transfer.status != "pending":
        raise HTTPException(
            409, f"Transfer is already {transfer.status}"
        )

    # Owner or target may cancel.
    if user.id not in (transfer.from_user_id, transfer.to_user_id):
        raise HTTPException(403, "Only the owner or target can cancel")

    transfer.status = "cancelled"
    await _emit_owner_transfer_audit(
        db,
        org=org,
        event_type="owner_transfer_cancelled",
        actor=user,
        actor_role=caller_role,
    )
    await db.commit()

    return {"status": "cancelled", "transfer_id": transfer_id}


@router.get(
    "/{org_id}/owner/transfer",
    response_model=TransferResponse | dict,
)
async def get_pending_transfer(
    org_id: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Return the current pending transfer for the org, if any.

    Any member can view the pending transfer.
    """
    await _org_or_404(db, org_id)
    await _require_member(db, user, org_id)

    transfer = (
        await db.execute(
            select(OrgOwnerTransfer).where(
                OrgOwnerTransfer.org_id == org_id,
                OrgOwnerTransfer.status == "pending",
            )
        )
    ).scalar_one_or_none()

    if transfer is None:
        return {"pending": False}

    return TransferResponse(
        transfer_id=transfer.id,
        org_id=org_id,
        from_user_id=transfer.from_user_id,
        to_user_id=transfer.to_user_id,
        status=transfer.status,
        created_at=transfer.created_at,
        expires_at=transfer.expires_at,
    )
