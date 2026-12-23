"""Review Loop A2 — dismissing a review finding (people-only).

Covers the ``finding-dismissals`` routes plus their downstream effects:
- dismiss + list round trip, and idempotent repeat (same row, 200).
- 404 parity: a missing project / ticket / non-reviewer run / out-of-range
  index are byte-identical to the loop routes' single miss body.
- people-only writes: a service key is refused (service_key_not_allowed) and
  a captured-session reader (read but not edit) is refused
  (project_edit_forbidden).
- undismiss authorizes the dismisser or a project admin only.
- Community edition (SFS_EDITION=community) raises a Free user to the plan
  floor that carries review_loop, so dismissal works.
- a dismissal only feeds counts: ``loop-insights`` gains findings_raised /
  findings_dismissed and drops the dismissed finding from ``caught``; the
  ``story`` marks it dismissed; merge readiness and review state are
  byte-identical before and after.
"""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from sessionfs.server.auth.keys import generate_api_key, hash_api_key
from sessionfs.server.db.models import (
    AgentRun,
    ApiKey,
    LoopFindingDismissal,
    OrgMember,
    Organization,
    Project,
    Session,
    Ticket,
    TicketComment,
    User,
)

HEAD = "a" * 40
_REVIEWER_ROLES = ("reviewer", "design-reviewer", "security-reviewer")


async def _make_user(
    db: AsyncSession, name: str = "owner", tier: str = "team"
) -> tuple[User, str]:
    user = User(
        id=str(uuid.uuid4()),
        email=f"{name}-{uuid.uuid4().hex}@example.com",
        display_name=name.capitalize(),
        tier=tier,
        email_verified=True,
        created_at=datetime.now(timezone.utc),
    )
    db.add(user)
    await db.commit()
    await db.refresh(user)
    raw = generate_api_key()
    db.add(
        ApiKey(
            id=str(uuid.uuid4()),
            user_id=user.id,
            key_hash=hash_api_key(raw),
            name=f"{name}-key",
            created_at=datetime.now(timezone.utc),
        )
    )
    await db.commit()
    return user, raw


def _hdrs(key: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {key}"}


async def _make_org(db: AsyncSession) -> Organization:
    org = Organization(
        id=f"org_{uuid.uuid4().hex[:8]}",
        name=f"Org-{uuid.uuid4().hex[:6]}",
        slug=f"o-{uuid.uuid4().hex[:6]}",
        tier="team",
        created_at=datetime.now(timezone.utc),
    )
    db.add(org)
    await db.commit()
    await db.refresh(org)
    return org


async def _add_org_member(db: AsyncSession, org: Organization, user: User, role: str) -> None:
    db.add(
        OrgMember(
            org_id=org.id,
            user_id=user.id,
            role=role,
            joined_at=datetime.now(timezone.utc),
        )
    )
    await db.commit()


async def _make_project(
    db: AsyncSession, owner: User, org: Organization | None = None
) -> Project:
    project = Project(
        id=f"proj_{uuid.uuid4().hex[:16]}",
        name=f"loop-{uuid.uuid4().hex[:6]}",
        git_remote_normalized=f"acme/loop-{uuid.uuid4().hex[:6]}",
        context_document="",
        owner_id=owner.id,
        org_id=org.id if org else None,
    )
    db.add(project)
    await db.commit()
    await db.refresh(project)
    return project


async def _make_ticket(db: AsyncSession, project: Project, owner: User) -> Ticket:
    ticket = Ticket(
        id=f"tk_{uuid.uuid4().hex[:16]}",
        project_id=project.id,
        title=f"loop ticket {uuid.uuid4().hex[:6]}",
        description="finding dismissal coverage",
        created_by_user_id=owner.id,
        status="open",
    )
    db.add(ticket)
    await db.commit()
    await db.refresh(ticket)
    return ticket


async def _make_run(
    db: AsyncSession,
    project: Project,
    *,
    ticket_id: str,
    role: str = "reviewer",
    findings: list[dict] | None = None,
    occurred_at: datetime | None = None,
) -> AgentRun:
    run = AgentRun(
        id=f"run_{uuid.uuid4().hex[:16]}",
        project_id=project.id,
        persona_name="codex-reviewer",
        role=role,
        ticket_id=ticket_id,
        status="passed",
        findings=json.dumps(findings or []),
        occurred_at=occurred_at or datetime.now(timezone.utc),
        created_at=datetime.now(timezone.utc),
    )
    db.add(run)
    await db.commit()
    await db.refresh(run)
    return run


async def _make_comment(
    db: AsyncSession,
    ticket: Ticket,
    user: User,
    *,
    content: str,
    verdict_trusted: bool = False,
    reviewed_commit: str | None = None,
) -> TicketComment:
    comment = TicketComment(
        id=f"tc_{uuid.uuid4().hex[:16]}",
        ticket_id=ticket.id,
        author_user_id=user.id,
        author_persona="codex-reviewer",
        content=content,
        verdict_trusted=verdict_trusted,
        reviewed_commit=reviewed_commit,
        created_at=datetime.now(timezone.utc),
    )
    db.add(comment)
    await db.commit()
    await db.refresh(comment)
    return comment


async def _make_service_key(
    db: AsyncSession, org: Organization, minter: User, scopes: list[str]
) -> tuple[ApiKey, str]:
    raw = generate_api_key()
    row = ApiKey(
        id=str(uuid.uuid4()),
        user_id=minter.id,
        key_hash=hash_api_key(raw),
        name=f"svc-{uuid.uuid4().hex[:6]}",
        is_active=True,
        key_kind="service",
        org_id=org.id,
        scopes=json.dumps(scopes),
        created_by_user_id=minter.id,
        service_key_name=f"svc-{uuid.uuid4().hex[:6]}",
        created_at=datetime.now(timezone.utc),
    )
    db.add(row)
    await db.commit()
    await db.refresh(row)
    return row, raw


async def _capture_session(db: AsyncSession, user: User, project: Project) -> None:
    db.add(
        Session(
            id=f"ses_{uuid.uuid4().hex[:16]}",
            user_id=user.id,
            title="synced from the same repo",
            tags="[]",
            source_tool="claude-code",
            blob_key="x",
            blob_size_bytes=0,
            etag="x",
            git_remote_normalized=project.git_remote_normalized,
            project_id=project.id,
            created_at=datetime.now(timezone.utc),
            updated_at=datetime.now(timezone.utc),
            uploaded_at=datetime.now(timezone.utc),
        )
    )
    await db.commit()


def _dismiss_url(project: Project, ticket: Ticket) -> str:
    return f"/api/v1/projects/{project.id}/tickets/{ticket.id}/finding-dismissals"


@pytest.mark.asyncio
async def test_dismiss_list_and_idempotent_repeat(
    client: AsyncClient, db_session: AsyncSession
):
    owner, key = await _make_user(db_session)
    project = await _make_project(db_session, owner)
    ticket = await _make_ticket(db_session, project, owner)
    run = await _make_run(
        db_session,
        project,
        ticket_id=ticket.id,
        findings=[
            {"round": 2, "stage": "code", "harm": "crash", "class": "xss",
             "file": "a.py", "line": 10, "title": "stored XSS"},
        ],
    )

    resp = await client.post(
        _dismiss_url(project, ticket),
        headers=_hdrs(key),
        json={"run_id": run.id, "finding_index": 0, "reason": "false positive"},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["run_id"] == run.id
    assert body["finding_index"] == 0
    assert body["finding_title"] == "stored XSS"
    assert body["reason"] == "false positive"
    assert body["dismissed_by_user_id"] == owner.id
    first_id = body["id"]
    assert first_id.startswith("lfd_")

    # Repeating the same (run_id, finding_index) returns the SAME row (200).
    again = await client.post(
        _dismiss_url(project, ticket),
        headers=_hdrs(key),
        json={"run_id": run.id, "finding_index": 0},
    )
    assert again.status_code == 200, again.text
    assert again.json()["id"] == first_id

    listed = await client.get(_dismiss_url(project, ticket), headers=_hdrs(key))
    assert listed.status_code == 200, listed.text
    assert [d["id"] for d in listed.json()] == [first_id]

    rows = (await db_session.execute(select(LoopFindingDismissal))).scalars().all()
    assert len(rows) == 1


@pytest.mark.asyncio
async def test_dismiss_404_parity_across_miss_kinds(
    client: AsyncClient, db_session: AsyncSession
):
    owner, key = await _make_user(db_session)
    project = await _make_project(db_session, owner)
    ticket = await _make_ticket(db_session, project, owner)
    reviewer_run = await _make_run(
        db_session, project, ticket_id=ticket.id, findings=[{"title": "x"}]
    )
    implementer_run = await _make_run(
        db_session, project, ticket_id=ticket.id, role="implementer", findings=[{"title": "x"}]
    )
    other_ticket = await _make_ticket(db_session, project, owner)

    missing_project = await client.post(
        f"/api/v1/projects/proj_{uuid.uuid4().hex[:16]}/tickets/{ticket.id}"
        "/finding-dismissals",
        headers=_hdrs(key),
        json={"run_id": reviewer_run.id, "finding_index": 0},
    )
    missing_ticket = await client.post(
        f"/api/v1/projects/{project.id}/tickets/tk_{uuid.uuid4().hex[:16]}"
        "/finding-dismissals",
        headers=_hdrs(key),
        json={"run_id": reviewer_run.id, "finding_index": 0},
    )
    non_reviewer_run = await client.post(
        _dismiss_url(project, ticket),
        headers=_hdrs(key),
        json={"run_id": implementer_run.id, "finding_index": 0},
    )
    run_on_other_ticket = await client.post(
        _dismiss_url(project, ticket),
        headers=_hdrs(key),
        json={"run_id": reviewer_run.id, "finding_index": 0},
    ) if False else await client.post(
        f"/api/v1/projects/{project.id}/tickets/{other_ticket.id}"
        "/finding-dismissals",
        headers=_hdrs(key),
        json={"run_id": reviewer_run.id, "finding_index": 0},
    )
    out_of_range = await client.post(
        _dismiss_url(project, ticket),
        headers=_hdrs(key),
        json={"run_id": reviewer_run.id, "finding_index": 3},
    )

    bodies = {
        resp.content for resp in (
            missing_project, missing_ticket, non_reviewer_run,
            run_on_other_ticket, out_of_range,
        )
    }
    assert all(r.status_code == 404 for r in (
        missing_project, missing_ticket, non_reviewer_run,
        run_on_other_ticket, out_of_range,
    ))
    assert len(bodies) == 1
    assert missing_project.json() == {
        "error": {"code": "404", "details": {}, "message": "Loop not found"}
    }


@pytest.mark.asyncio
async def test_dismiss_service_key_refused(
    client: AsyncClient, db_session: AsyncSession
):
    admin, _ = await _make_user(db_session, name="admin")
    org = await _make_org(db_session)
    await _add_org_member(db_session, org, admin, "admin")
    project = await _make_project(db_session, admin, org)
    ticket = await _make_ticket(db_session, project, admin)
    run = await _make_run(db_session, project, ticket_id=ticket.id, findings=[{"title": "x"}])
    _, svc = await _make_service_key(db_session, org, admin, ["loops:write"])

    resp = await client.post(
        _dismiss_url(project, ticket),
        headers=_hdrs(svc),
        json={"run_id": run.id, "finding_index": 0},
    )
    assert resp.status_code == 403
    assert resp.json()["error"]["code"] == "service_key_not_allowed"

    rows = (await db_session.execute(select(LoopFindingDismissal))).scalars().all()
    assert rows == []


@pytest.mark.asyncio
async def test_dismiss_non_editor_refused(
    client: AsyncClient, db_session: AsyncSession
):
    owner, _ = await _make_user(db_session, name="owner")
    project = await _make_project(db_session, owner)
    ticket = await _make_ticket(db_session, project, owner)
    run = await _make_run(db_session, project, ticket_id=ticket.id, findings=[{"title": "x"}])

    reader, reader_key = await _make_user(db_session, name="reader")
    await _capture_session(db_session, reader, project)

    resp = await client.post(
        _dismiss_url(project, ticket),
        headers=_hdrs(reader_key),
        json={"run_id": run.id, "finding_index": 0},
    )
    assert resp.status_code == 403
    assert resp.json()["error"]["code"] == "project_edit_forbidden"


@pytest.mark.asyncio
async def test_undismiss_only_dismisser_or_admin(
    client: AsyncClient, db_session: AsyncSession
):
    owner, owner_key = await _make_user(db_session, name="owner")
    org = await _make_org(db_session)
    await _add_org_member(db_session, org, owner, "admin")
    project = await _make_project(db_session, owner, org)
    ticket = await _make_ticket(db_session, project, owner)
    run = await _make_run(db_session, project, ticket_id=ticket.id, findings=[{"title": "x"}])

    other, other_key = await _make_user(db_session, name="other")
    await _add_org_member(db_session, org, other, "member")

    created = await client.post(
        _dismiss_url(project, ticket),
        headers=_hdrs(owner_key),
        json={"run_id": run.id, "finding_index": 0},
    )
    dismissal_id = created.json()["id"]

    # A non-admin editor who is not the dismisser cannot undo it.
    denied = await client.delete(
        f"{_dismiss_url(project, ticket)}/{dismissal_id}", headers=_hdrs(other_key)
    )
    assert denied.status_code == 403

    # A project admin can undo it.
    undone = await client.delete(
        f"{_dismiss_url(project, ticket)}/{dismissal_id}", headers=_hdrs(owner_key)
    )
    assert undone.status_code == 200, undone.text
    assert undone.json() == {"dismissed": False}

    rows = (await db_session.execute(select(LoopFindingDismissal))).scalars().all()
    assert rows == []


@pytest.mark.asyncio
async def test_community_edition_free_user_dismisses(
    client: AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setenv("SFS_EDITION", "community")
    free, key = await _make_user(db_session, name="free", tier="free")
    project = await _make_project(db_session, free)
    ticket = await _make_ticket(db_session, project, free)
    run = await _make_run(db_session, project, ticket_id=ticket.id, findings=[{"title": "x"}])

    resp = await client.post(
        _dismiss_url(project, ticket),
        headers=_hdrs(key),
        json={"run_id": run.id, "finding_index": 0},
    )
    assert resp.status_code == 200, resp.text


@pytest.mark.asyncio
async def test_insights_counts_dismissed_and_excludes_from_caught(
    client: AsyncClient, db_session: AsyncSession
):
    owner, key = await _make_user(db_session)
    project = await _make_project(db_session, owner)
    ticket = await _make_ticket(db_session, project, owner)
    run = await _make_run(
        db_session,
        project,
        ticket_id=ticket.id,
        occurred_at=datetime(2026, 10, 6, 12, 0, tzinfo=timezone.utc),
        findings=[
            {"round": 1, "stage": "code", "harm": "crash", "class": "xss",
             "file": "a.py", "line": 10, "title": "stored XSS",
             "status": "fixed", "fixed_in_sha": "abc1234567"},
            {"round": 1, "stage": "code", "harm": "money-spent", "class": "sql-injection",
             "file": "b.py", "line": 20, "title": "SQLi",
             "status": "fixed", "fixed_in_sha": "def2345678"},
        ],
    )

    await client.post(
        _dismiss_url(project, ticket),
        headers=_hdrs(key),
        json={"run_id": run.id, "finding_index": 0},
    )

    resp = await client.get(
        f"/api/v1/projects/{project.id}/loop-insights"
        "?from=2026-10-01T00:00:00Z&to=2026-11-01T00:00:00Z",
        headers=_hdrs(key),
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["findings_raised"] == 2
    assert body["findings_dismissed"] == 1
    # The dismissed finding is dropped from caught; the other remains.
    assert [c["finding"] for c in body["caught"]] == ["SQLi"]


@pytest.mark.asyncio
async def test_story_marks_dismissed_finding(
    client: AsyncClient, db_session: AsyncSession
):
    owner, key = await _make_user(db_session)
    project = await _make_project(db_session, owner)
    ticket = await _make_ticket(db_session, project, owner)
    run = await _make_run(
        db_session,
        project,
        ticket_id=ticket.id,
        occurred_at=datetime(2026, 10, 2, 11, 0, tzinfo=timezone.utc),
        findings=[
            {"round": 2, "stage": "code", "harm": "crash", "class": "xss",
             "file": "a.py", "line": 10, "title": "stored XSS"},
        ],
    )

    created = await client.post(
        _dismiss_url(project, ticket),
        headers=_hdrs(key),
        json={"run_id": run.id, "finding_index": 0},
    )
    assert created.status_code == 200

    resp = await client.get(
        f"/api/v1/projects/{project.id}/tickets/{ticket.id}/story", headers=_hdrs(key)
    )
    assert resp.status_code == 200, resp.text
    finding = next(e for e in resp.json()["events"] if e["kind"] == "finding")
    assert finding["title"] == "stored XSS"
    assert finding["dismissed"] is True
    assert finding["dismissed_at"] is not None


@pytest.mark.asyncio
async def test_dismiss_does_not_change_readiness_or_review_state(
    client: AsyncClient, db_session: AsyncSession
):
    owner, key = await _make_user(db_session)
    project = await _make_project(db_session, owner)
    ticket = await _make_ticket(db_session, project, owner)
    run = await _make_run(
        db_session,
        project,
        ticket_id=ticket.id,
        findings=[
            {"round": 2, "stage": "code", "harm": "crash", "class": "xss",
             "file": "a.py", "line": 10, "title": "stored XSS"},
        ],
    )
    # A trusted CHANGES_REQUESTED verdict carrying one harmful open finding:
    # readiness is not-ready and review state has an open finding. Dismissing
    # the agent-run finding above must not touch either (they read comments).
    await _make_comment(
        db_session,
        ticket,
        owner,
        content=f"Codex R2 review on {ticket.id}: CHANGES_REQUESTED\n\n"
        "Findings:\n- HIGH — open harmful finding harm: crash\n",
        verdict_trusted=True,
    )

    readiness_url = (
        f"/api/v1/projects/{project.id}/tickets/{ticket.id}/readiness?sha={HEAD}"
    )
    review_url = (
        f"/api/v1/projects/{project.id}/tickets/{ticket.id}/review-state"
    )

    before_ready = await client.get(readiness_url, headers=_hdrs(key))
    before_state = await client.get(review_url, headers=_hdrs(key))
    assert before_ready.status_code == 200, before_ready.text
    assert before_state.status_code == 200, before_state.text
    assert before_ready.json()["ready"] is False
    assert before_state.json()["review_state"]["open_findings"]

    dismissed = await client.post(
        _dismiss_url(project, ticket),
        headers=_hdrs(key),
        json={"run_id": run.id, "finding_index": 0},
    )
    assert dismissed.status_code == 200

    after_ready = await client.get(readiness_url, headers=_hdrs(key))
    after_state = await client.get(review_url, headers=_hdrs(key))
    assert after_ready.content == before_ready.content
    assert after_state.content == before_state.content
