"""v0.10.12 — bulk promote eligible KB notes to claims.

Background: the v0.10.10 confidence clamp bug (since fixed) left many
production projects with hundreds of stuck note-class entries that
never reached the 0.8 promotion gate. The per-entry repair path
(`PUT /entries/{id}/confidence` then `PUT /entries/{id}/promote`)
isn't viable at 270+ entries. This service does it in one operation.

Eligibility, in this order:
  1. Skip if NOT class=note (already_claim or other).
  2. Skip if dismissed.
  3. Skip if superseded.
  4. Skip if entry_type doesn't match the optional filter.
  5. Skip if content length < min_length.
  6. If set_confidence is None and entry.confidence < min_confidence:
     skip (low_confidence). This is the "caller doesn't want to assert
     confidence, just promote already-confident notes" path.
     If set_confidence is provided, override before the duplicate check.
  7. Skip if near-duplicate (word_overlap > 0.85) against any active claim.
  8. Otherwise: promote — set claim_class='claim', promoted_at,
     promoted_by. If set_confidence was used, also update confidence.

Notes written by someone who can view but not edit the project (a
captured-session reader) are left out by default — an editor promoting
in bulk should not sweep up collaborators' contributions unseen. They are
counted in ``reader_notes_excluded``; pass ``include_reader_notes=True``
to consider them like any other note (tk_25872885e3274a7d).

dry_run=True is the default. The service does ALL filtering work but
makes zero writes — useful for `--dry-run` to see what WOULD happen.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from sessionfs.server.db.models import KnowledgeEntry, Project
from sessionfs.server.services.knowledge import word_overlap


# Mirror the single-entry promote gates so behaviour stays consistent.
_PROMOTE_GATE_CONFIDENCE = 0.8
_PROMOTE_GATE_LENGTH = 50
_NEAR_DUPLICATE_THRESHOLD = 0.85
# Cap recent-claims fetched for duplicate comparison. Same number the
# single-entry promote endpoint uses (limit 50).
_RECENT_CLAIMS_LIMIT = 50


SKIP_REASONS = (
    "already_claim",
    "dismissed",
    "superseded",
    "wrong_type",
    "too_short",
    "low_confidence",
    "duplicate",
    # Approval policies (A2): a blocking kb_promote policy holds the note
    # until its request is approved.
    "approval_pending",
)


@dataclass
class BulkPromoteResult:
    """Structured result from a bulk-promote operation.

    `promoted` and `skipped` are counts; `reasons` is a per-reason
    breakdown so the caller can show "12 too short, 8 duplicates,
    3 dismissed" rather than just "23 skipped".

    `dry_run` echoes the input so callers can pipe the result without
    losing the safety state. `promoted_ids` is a list of entry IDs
    that flipped to claim (or would have, in dry-run mode).
    """

    promoted: int = 0
    skipped: int = 0
    reasons: dict[str, int] = field(default_factory=lambda: {r: 0 for r in SKIP_REASONS})
    promoted_ids: list[int] = field(default_factory=list)
    dry_run: bool = True
    # Notes by non-editors left out because include_reader_notes was False.
    reader_notes_excluded: int = 0
    # Approval policies (A2): ids held for approval, and advisory warnings.
    approval_pending_ids: list[int] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    def _bump_skip(self, reason: str) -> None:
        if reason not in self.reasons:
            self.reasons[reason] = 0
        self.reasons[reason] += 1
        self.skipped += 1

    def to_dict(self) -> dict:
        return {
            "promoted": self.promoted,
            "skipped": self.skipped,
            "reasons": dict(self.reasons),
            "promoted_ids": list(self.promoted_ids),
            "dry_run": self.dry_run,
            "reader_notes_excluded": self.reader_notes_excluded,
            "approval_pending_ids": list(self.approval_pending_ids),
            "warnings": list(self.warnings),
        }


async def promote_notes_in_txn(
    db: AsyncSession,
    project: Optional[Project],
    *,
    user_id: Optional[str],
    min_length: int = _PROMOTE_GATE_LENGTH,
    min_confidence: float = _PROMOTE_GATE_CONFIDENCE,
    set_confidence: Optional[float] = None,
    entry_type: Optional[str] = None,
    dry_run: bool = True,
    include_reader_notes: bool = False,
    mark_duplicates_superseded: bool = False,
) -> BulkPromoteResult:
    """The per-note eligibility decision + flip, WITHOUT committing.

    Runs the whole bulk-promote gate (reader exclusion, dismissal,
    supersession, entry-type filter, length, confidence, near-duplicate,
    approval policies) and flips passing notes to claims in the current
    transaction, but leaves the commit to the caller. Used by
    :func:`promote_eligible_notes` (which commits) and by the compiler's
    housekeeping pass (which folds the writes into its single atomic
    compile commit).

    Args:
      db: AsyncSession (caller manages the transaction and commit).
      project: the project row; needed to tell editors' notes from
        readers'. Pass None to consider every note (legacy callers that
        only had a project_id).
      user_id: stamped onto `promoted_by` on the rows we flip, and the actor
        for approval requests. None for a scheduled compile, which acts for
        nobody (same as the evidence auto-promote path).
      min_length: skip entries with content shorter than this.
      min_confidence: ONLY used when set_confidence is None — entries
        below this stay note-class.
      set_confidence: when provided, override each candidate's confidence
        BEFORE the near-duplicate check.
      entry_type: optional filter — only consider this entry_type.
      include_reader_notes: consider notes written by non-editors too.
      dry_run: when True, compute the eligibility decision but make zero
        writes (except when mark_duplicates_superseded, which is a
        compile-path-only option that only writes on the real path).
      mark_duplicates_superseded: when True, a note skipped ONLY because
        it near-duplicates an active claim is stamped with
        `superseded_by=<that claim id>` so it leaves the promotable-notes
        pool for the next sweep. Only applies on the non-dry-run path and
        only to the compile path (the bulk endpoint keeps its current
        behaviour of leaving duplicates untouched).

    Returns: BulkPromoteResult (never commits).
    """
    result = BulkPromoteResult(dry_run=dry_run)
    project_id = project.id if project is not None else None
    if project_id is None:
        # A legacy caller without a project row cannot know the project id;
        # nothing to do — but this is unreachable from the current callers
        # (promote_eligible_notes resolves the project first).
        return result

    # Fetch every note in the project. We do NOT pre-filter on length
    # or confidence in SQL because we want the per-reason breakdown in
    # the response — knowing "8 too short, 12 low_confidence" is more
    # actionable than "20 ineligible." For 270 entries this is trivial
    # in-memory work.
    notes = (
        await db.execute(
            select(KnowledgeEntry)
            .where(
                KnowledgeEntry.project_id == project_id,
                KnowledgeEntry.claim_class == "note",
            )
            # The compile's housekeeping runs bulk UPDATEs (decay, freshness)
            # with synchronize_session=False before this read; re-read the
            # rows so the confidence gate sees post-decay values, not the
            # identity map's stale copies.
            .execution_options(populate_existing=True)
        )
    ).scalars().all()

    # Pre-fetch active claims ONCE for near-duplicate comparison instead
    # of re-querying inside the loop. The single-entry promote endpoint
    # caps at 50 recent claims; we keep parity. Selecting id alongside
    # content lets the compile path stamp `superseded_by` on near-duplicate
    # notes so they leave the promotable pool.
    existing_claims = (
        await db.execute(
            select(KnowledgeEntry.id, KnowledgeEntry.content)
            .where(
                KnowledgeEntry.project_id == project_id,
                KnowledgeEntry.claim_class == "claim",
                KnowledgeEntry.dismissed == False,  # noqa: E712
            )
            .order_by(KnowledgeEntry.created_at.desc())
            .limit(_RECENT_CLAIMS_LIMIT)
        )
    ).all()
    existing_claim_texts = [c[1] for c in existing_claims if c[1]]
    existing_claim_ids = [c[0] for c in existing_claims if c[1]]

    now = datetime.now(timezone.utc)

    editor_ids: set[str] | None = None
    if project is not None and not include_reader_notes:
        from sessionfs.server.auth.project_access import project_editor_user_ids

        editor_ids = await project_editor_user_ids(db, project)

    from sessionfs.server.services.approvals import (
        active_kb_policies,
        kb_promotion_gate,
    )

    kb_policies = (
        await active_kb_policies(db, project.org_id)
        if project is not None and project.org_id
        else []
    )

    for entry in notes:
        # 0. Reader-authored notes (same rule as editor_authored_clause:
        #    owner, org member or service key) stay out unless asked for.
        if editor_ids is not None and not (
            entry.user_id in editor_ids or entry.actor_type == "service_key"
        ):
            result.reader_notes_excluded += 1
            continue
        # 1. Defensive: claim_class filter already excludes claims, but
        #    a row with claim_class=None or another value should skip.
        if getattr(entry, "claim_class", "note") != "note":
            result._bump_skip("already_claim")
            continue
        # 2. Dismissed
        if entry.dismissed:
            result._bump_skip("dismissed")
            continue
        # 3. Superseded
        if entry.superseded_by is not None:
            result._bump_skip("superseded")
            continue
        # 4. Entry-type filter
        if entry_type is not None and entry.entry_type != entry_type:
            result._bump_skip("wrong_type")
            continue
        # 5. Length gate
        if len(entry.content or "") < min_length:
            result._bump_skip("too_short")
            continue
        # 6. Confidence: either override via set_confidence, or check
        #    the existing value against min_confidence.
        if set_confidence is None:
            if (entry.confidence or 0.0) < min_confidence:
                result._bump_skip("low_confidence")
                continue
        # 7. Near-duplicate
        is_dup = False
        dup_claim_id: int | None = None
        for cid, existing in zip(existing_claim_ids, existing_claim_texts):
            if word_overlap(entry.content, existing) > _NEAR_DUPLICATE_THRESHOLD:
                is_dup = True
                dup_claim_id = cid
                break
        if is_dup:
            result._bump_skip("duplicate")
            # Compile path only: stamp the near-duplicate note so it stops
            # being counted as promotable work on the next sweep (it is
            # already represented by the claim it duplicates).
            if mark_duplicates_superseded and not dry_run and dup_claim_id is not None:
                entry.superseded_by = dup_claim_id
                entry.supersession_reason = (
                    "Auto-superseded at compile: near-duplicate of an active claim"
                )
                entry.freshness_class = "superseded"
            continue

        # 8. Approval policies (A2). A dry run only reports what would be
        #    held; a real run creates/loads the request and marks the note.
        if kb_policies:
            gate = await kb_promotion_gate(
                db, entry, user_id, project=project,
                policies=kb_policies, create=not dry_run,
            )
            for warning in gate.warnings:
                if warning not in result.warnings:
                    result.warnings.append(warning)
            if gate.blocked:
                result.approval_pending_ids.append(entry.id)
                result._bump_skip("approval_pending")
                continue

        # All gates passed — promote (or pretend to in dry-run).
        result.promoted += 1
        result.promoted_ids.append(entry.id)
        # Codex R1 MEDIUM (tk_03263e280f4b4732): the eligible entry
        # joins the comparison set regardless of dry_run so subsequent
        # candidates in this pass see the same duplicate-suppression
        # behaviour. Otherwise a dry-run with two near-duplicate notes
        # would report both as promoted while the confirmed run would
        # skip one — breaking the "inspect-then-mutate" safety contract.
        existing_claim_texts.append(entry.content)
        existing_claim_ids.append(entry.id)
        if not dry_run:
            if set_confidence is not None and (
                entry.confidence is None or entry.confidence < set_confidence
            ):
                entry.confidence = set_confidence
            entry.claim_class = "claim"
            entry.promoted_at = now
            entry.promoted_by = user_id
            entry.approval_pending = False
            if entry.pending_supersede_ids:
                from sessionfs.server.services.approvals import apply_pending_supersede

                await apply_pending_supersede(db, entry, actor_id=user_id)

    return result


async def promote_eligible_notes(
    db: AsyncSession,
    project_id: str,
    *,
    user_id: str,
    min_length: int = _PROMOTE_GATE_LENGTH,
    min_confidence: float = _PROMOTE_GATE_CONFIDENCE,
    set_confidence: Optional[float] = None,
    entry_type: Optional[str] = None,
    dry_run: bool = True,
    project: Optional[Project] = None,
    include_reader_notes: bool = False,
) -> BulkPromoteResult:
    """Promote eligible note entries to claim in one operation.

    Wraps :func:`promote_notes_in_txn` (the non-committing per-note gate +
    flip) and commits exactly as before: when not dry-run and something was
    promoted or held by an approval policy.

    Args:
      db: AsyncSession (caller manages transaction; we commit at the end).
      project_id: project to scan.
      user_id: stamped onto `promoted_by` on the rows we flip.
      min_length: skip entries with content shorter than this. Matches the
        single-entry promote gate (50 chars) by default.
      min_confidence: ONLY used when set_confidence is None — entries
        below this stay note-class. Matches the 0.8 single-entry gate.
      set_confidence: when provided, override each candidate's confidence
        BEFORE the near-duplicate check.
      entry_type: optional filter — only consider this entry_type.
      project: the project row; needed to tell editors' notes from readers'.
        Without it every note is considered (legacy callers).
      include_reader_notes: consider notes written by non-editors too.
      dry_run: when True (default), compute the eligibility decision but
        make zero writes.

    Returns: BulkPromoteResult with promoted count, skipped count,
    per-reason breakdown, the list of promoted ids, and an echo of
    dry_run.
    """
    if project is None:
        project = await db.get(Project, project_id)

    result = await promote_notes_in_txn(
        db,
        project,
        user_id=user_id,
        min_length=min_length,
        min_confidence=min_confidence,
        set_confidence=set_confidence,
        entry_type=entry_type,
        dry_run=dry_run,
        include_reader_notes=include_reader_notes,
    )

    if not dry_run and (result.promoted > 0 or result.approval_pending_ids):
        await db.commit()

    return result
