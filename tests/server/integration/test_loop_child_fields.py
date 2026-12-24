"""Review Loop C2 — trusted reviewer names + per-child fields.

Covers the new loop-child fields (``reviewer_persona``, ``pull_request``,
``merge_check``, ``stopped_by_you``, ``working_role``) and the
``GET /projects/{id}/trusted-reviewer-names`` route, plus the no-N+1
guarantee that the new batch loads stay constant with child count.
"""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone

import pytest
from httpx import AsyncClient
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncSession

from sessionfs.server.auth.keys import generate_api_key, hash_api_key
from sessionfs.server.db.models import (
    AgentRun,
    ApiKey,
    MergeCheckPost,
    OrgMember,
    Organization,
    Project,
    PullRequest,
    Ticket,
    TicketPrLink,
    TrustedReviewer,
    User,
)
from sessionfs.server.services.loops import load_loops

HEAD = "a1b2c3d4e5f6a7b8"


async def _make_user(
    db: AsyncSession, name: str = "alice", tier: str = "team"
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


async def _make_service_key(
    db: AsyncSession,
    org: Organization,
    minter: User,
    scopes: list[str],
    *,
    project_ids: list[str] | None = None,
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
        project_ids=json.dumps(project_ids) if project_ids else None,
        created_at=datetime.now(timezone.utc),
    )
    db.add(row)
    await db.commit()
    await db.refresh(row)
    return row, raw


async def _make_run(
    db: AsyncSession,
    project: Project,
    *,
    ticket_id: str,
    head_sha: str = HEAD,
    branch: str = "feat/loop",
    role: str | None = "implementer",
    status: str = "queued",
    input_tokens: int = 0,
    output_tokens: int = 0,
) -> AgentRun:
    run = AgentRun(
        id=f"run_{uuid.uuid4().hex[:16]}",
        project_id=project.id,
        persona_name="atlas",
        role=role,
        ticket_id=ticket_id,
        head_sha=head_sha,
        branch=branch,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        status=status,
        created_at=datetime.now(timezone.utc),
    )
    db.add(run)
    await db.commit()
    await db.refresh(run)
    return run


def _loop_body(tickets: list[dict], reviewer_persona: str = "reviewer", **extra) -> dict:
    body: dict = {"tickets": tickets, "reviewer_persona": reviewer_persona}
    body.update(extra)
    return body


async def _start_loop(client: AsyncClient, project: Project, key: str, body: dict):
    return await client.post(
        f"/api/v1/projects/{project.id}/loops", headers=_hdrs(key), json=body
    )


async def _make_parent_with_children(
    db: AsyncSession, project: Project, owner: User, n: int, config: dict | None = None
) -> Ticket:
    parent = Ticket(
        id=f"tk_{uuid.uuid4().hex[:16]}",
        project_id=project.id,
        title=f"parent-{n}",
        kind="issue",
        status="open",
        created_by_user_id=owner.id,
        loop_config=json.dumps(
            config if config is not None else {"queue_id": "wq_x", "reviewer_persona": "reviewer"}
        ),
    )
    db.add(parent)
    await db.flush()
    for _ in range(n):
        db.add(
            Ticket(
                id=f"tk_{uuid.uuid4().hex[:16]}",
                project_id=project.id,
                title=f"child-{uuid.uuid4().hex[:6]}",
                kind="task",
                status="open",
                parent_ticket_id=parent.id,
                created_by_user_id=owner.id,
            )
        )
    await db.commit()
    await db.refresh(parent)
    return parent


async def _make_pull_request(
    db: AsyncSession,
    project: Project,
    *,
    number: int,
    provider: str = "github",
    repo: str = "acme/repo",
    head_sha: str | None = HEAD,
    external_url: str | None = "https://github.com/acme/repo/pull/1",
    state: str = "open",
    merged_at: datetime | None = None,
    updated_at: datetime | None = None,
) -> PullRequest:
    pr = PullRequest(
        id=f"pr_{uuid.uuid4().hex[:16]}",
        project_id=project.id,
        provider=provider,
        repo=repo,
        number=number,
        title=f"PR {number}",
        state=state,
        branch=f"feat/pr-{number}",
        head_sha=head_sha,
        merged_at=merged_at,
        external_url=external_url,
        created_at=datetime.now(timezone.utc),
        updated_at=updated_at or datetime.now(timezone.utc),
    )
    db.add(pr)
    await db.commit()
    await db.refresh(pr)
    return pr


async def _link_pr(db: AsyncSession, ticket_id: str, pr: PullRequest) -> None:
    db.add(
        TicketPrLink(
            ticket_id=ticket_id,
            pr_id=pr.id,
            link_source="loop",
        )
    )
    await db.commit()


async def _make_merge_check_post(
    db: AsyncSession,
    project: Project,
    *,
    provider: str = "github",
    repo: str = "acme/repo",
    head_sha: str = HEAD,
    posted_state: str | None = "success",
) -> MergeCheckPost:
    row = MergeCheckPost(
        project_id=project.id,
        provider=provider,
        repo=repo,
        head_sha=head_sha,
        posted_state=posted_state,
    )
    db.add(row)
    await db.commit()
    await db.refresh(row)
    return row


async def _make_trusted_reviewer(
    db: AsyncSession,
    *,
    org: Organization,
    user: User,
    persona: str,
    project: Project | None = None,
    is_active: bool = True,
    revoked_at: datetime | None = None,
) -> TrustedReviewer:
    row = TrustedReviewer(
        id=f"tr_{uuid.uuid4().hex[:16]}",
        org_id=org.id if project is None else None,
        project_id=project.id if project is not None else None,
        user_id=user.id,
        reviewer_persona=persona,
        is_active=is_active,
        created_by_user_id=user.id,
        created_at=datetime.now(timezone.utc),
        revoked_at=revoked_at,
    )
    db.add(row)
    await db.commit()
    await db.refresh(row)
    return row


def _child(body: dict, ticket_id: str) -> dict:
    return next(c for c in body["children"] if c["ticket_id"] == ticket_id)


# ── reviewer_persona ─────────────────────────────────────────────


@pytest.mark.asyncio
async def test_reviewer_persona_present_and_absent(
    client: AsyncClient, db_session: AsyncSession
):
    owner, key = await _make_user(db_session)
    project = await _make_project(db_session, owner)

    resp = await _start_loop(
        client, project, key, _loop_body([{"title": "c"}], title="Loop")
    )
    assert resp.status_code == 201, resp.text
    loop_id = resp.json()["loop_id"]
    child_id = resp.json()["tickets"][0]["id"]

    one = await client.get(
        f"/api/v1/projects/{project.id}/loops/{loop_id}", headers=_hdrs(key)
    )
    assert one.status_code == 200, one.text
    assert _child(one.json(), child_id)["reviewer_persona"] == "reviewer"

    # A loop config without a reviewer persona yields null, not a key error.
    parent = await _make_parent_with_children(
        db_session, project, owner, 1, config={"queue_id": "wq_x"}
    )
    one = await client.get(
        f"/api/v1/projects/{project.id}/loops/{parent.id}", headers=_hdrs(key)
    )
    assert one.status_code == 200, one.text
    assert one.json()["children"][0]["reviewer_persona"] is None


# ── pull_request + merge_check ───────────────────────────────────


@pytest.mark.asyncio
async def test_pull_request_present_absent_and_shape(
    client: AsyncClient, db_session: AsyncSession
):
    owner, key = await _make_user(db_session)
    project = await _make_project(db_session, owner)
    resp = await _start_loop(
        client, project, key, _loop_body([{"title": "c"}], title="Loop")
    )
    loop_id = resp.json()["loop_id"]
    child_id = resp.json()["tickets"][0]["id"]

    one = await client.get(
        f"/api/v1/projects/{project.id}/loops/{loop_id}", headers=_hdrs(key)
    )
    assert _child(one.json(), child_id)["pull_request"] is None

    pr = await _make_pull_request(db_session, project, number=7)
    await _link_pr(db_session, child_id, pr)

    one = await client.get(
        f"/api/v1/projects/{project.id}/loops/{loop_id}", headers=_hdrs(key)
    )
    got = _child(one.json(), child_id)["pull_request"]
    assert got == {
        "provider": "github",
        "number": 7,
        "url": "https://github.com/acme/repo/pull/1",
        "state": "open",
    }


@pytest.mark.asyncio
async def test_pull_request_url_dropped_for_non_http_and_state_merged(
    client: AsyncClient, db_session: AsyncSession
):
    owner, key = await _make_user(db_session)
    project = await _make_project(db_session, owner)
    resp = await _start_loop(
        client, project, key, _loop_body([{"title": "c"}], title="Loop")
    )
    loop_id = resp.json()["loop_id"]
    child_id = resp.json()["tickets"][0]["id"]

    pr = await _make_pull_request(
        db_session,
        project,
        number=9,
        external_url="git@github.com:acme/repo.git",
        state="closed",
        merged_at=datetime.now(timezone.utc),
    )
    await _link_pr(db_session, child_id, pr)

    one = await client.get(
        f"/api/v1/projects/{project.id}/loops/{loop_id}", headers=_hdrs(key)
    )
    got = _child(one.json(), child_id)["pull_request"]
    assert got["url"] is None
    assert got["state"] == "merged"
    assert got["number"] == 9


@pytest.mark.asyncio
async def test_pull_request_newest_linked_wins(
    client: AsyncClient, db_session: AsyncSession
):
    owner, key = await _make_user(db_session)
    project = await _make_project(db_session, owner)
    resp = await _start_loop(
        client, project, key, _loop_body([{"title": "c"}], title="Loop")
    )
    loop_id = resp.json()["loop_id"]
    child_id = resp.json()["tickets"][0]["id"]

    older = datetime(2024, 1, 1, tzinfo=timezone.utc)
    newer = datetime(2025, 1, 1, tzinfo=timezone.utc)
    pr_old = await _make_pull_request(
        db_session, project, number=1, updated_at=older
    )
    pr_new = await _make_pull_request(
        db_session, project, number=2, updated_at=newer
    )
    await _link_pr(db_session, child_id, pr_old)
    await _link_pr(db_session, child_id, pr_new)

    one = await client.get(
        f"/api/v1/projects/{project.id}/loops/{loop_id}", headers=_hdrs(key)
    )
    assert _child(one.json(), child_id)["pull_request"]["number"] == 2


@pytest.mark.asyncio
async def test_merge_check_null_and_set(
    client: AsyncClient, db_session: AsyncSession
):
    owner, key = await _make_user(db_session)
    project = await _make_project(db_session, owner)
    resp = await _start_loop(
        client, project, key, _loop_body([{"title": "c"}], title="Loop")
    )
    loop_id = resp.json()["loop_id"]
    child_id = resp.json()["tickets"][0]["id"]

    pr = await _make_pull_request(db_session, project, number=3)
    await _link_pr(db_session, child_id, pr)

    one = await client.get(
        f"/api/v1/projects/{project.id}/loops/{loop_id}", headers=_hdrs(key)
    )
    assert _child(one.json(), child_id)["merge_check"] is None

    await _make_merge_check_post(
        db_session, project, provider="github", repo=pr.repo, head_sha=HEAD,
        posted_state="success",
    )
    one = await client.get(
        f"/api/v1/projects/{project.id}/loops/{loop_id}", headers=_hdrs(key)
    )
    assert _child(one.json(), child_id)["merge_check"] == {"state": "success"}


@pytest.mark.asyncio
async def test_merge_check_null_when_pr_has_no_head_sha(
    client: AsyncClient, db_session: AsyncSession
):
    owner, key = await _make_user(db_session)
    project = await _make_project(db_session, owner)
    resp = await _start_loop(
        client, project, key, _loop_body([{"title": "c"}], title="Loop")
    )
    loop_id = resp.json()["loop_id"]
    child_id = resp.json()["tickets"][0]["id"]

    pr = await _make_pull_request(db_session, project, number=4, head_sha=None)
    await _link_pr(db_session, child_id, pr)

    one = await client.get(
        f"/api/v1/projects/{project.id}/loops/{loop_id}", headers=_hdrs(key)
    )
    assert _child(one.json(), child_id)["merge_check"] is None


# ── stopped_by_you ───────────────────────────────────────────────


@pytest.mark.asyncio
async def test_stopped_by_you_stopper_other_and_service(
    client: AsyncClient, db_session: AsyncSession
):
    owner, owner_key = await _make_user(db_session, name="owner")
    org = await _make_org(db_session)
    await _add_org_member(db_session, org, owner, "admin")
    project = await _make_project(db_session, owner, org=org)

    editor, editor_key = await _make_user(db_session, name="editor")
    await _add_org_member(db_session, org, editor, "member")

    _, svc_key = await _make_service_key(
        db_session, org, owner, scopes=["loops:read"]
    )

    resp = await _start_loop(
        client, project, owner_key, _loop_body([{"title": "c"}], title="Loop")
    )
    assert resp.status_code == 201, resp.text
    loop_id = resp.json()["loop_id"]
    child_id = resp.json()["tickets"][0]["id"]

    stopped = await client.post(
        f"/api/v1/projects/{project.id}/loops/{loop_id}/children/{child_id}/stop",
        headers=_hdrs(owner_key),
    )
    assert stopped.status_code == 200, stopped.text
    assert stopped.json()["stopped_by_you"] is True

    # Another editor reading the same loop sees false (their id is not the
    # stopper's), and a service key sees false (no viewer identity).
    for key in (editor_key, svc_key):
        one = await client.get(
            f"/api/v1/projects/{project.id}/loops/{loop_id}", headers=_hdrs(key)
        )
        assert one.status_code == 200, one.text
        assert _child(one.json(), child_id)["stopped_by_you"] is False


# ── working_role ─────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_working_role_writer_and_reviewer(
    client: AsyncClient, db_session: AsyncSession
):
    owner, key = await _make_user(db_session)
    project = await _make_project(db_session, owner)
    resp = await _start_loop(
        client, project, key, _loop_body([{"title": "c"}], title="Loop")
    )
    loop_id = resp.json()["loop_id"]
    child_id = resp.json()["tickets"][0]["id"]

    await _make_run(
        db_session, project, ticket_id=child_id, role="implementer", status="queued"
    )
    one = await client.get(
        f"/api/v1/projects/{project.id}/loops/{loop_id}", headers=_hdrs(key)
    )
    working = [
        s for s in _child(one.json(), child_id)["trail"] if s["kind"] == "working"
    ]
    assert working and working[0]["working_role"] == "writer"

    await _make_run(
        db_session, project, ticket_id=child_id, role="reviewer", status="running"
    )
    one = await client.get(
        f"/api/v1/projects/{project.id}/loops/{loop_id}", headers=_hdrs(key)
    )
    working = [
        s for s in _child(one.json(), child_id)["trail"] if s["kind"] == "working"
    ]
    assert working and working[0]["working_role"] == "reviewer"


# ── no N+1 ───────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_load_loops_has_no_per_child_n_plus_one(
    db_engine, db_session: AsyncSession
):
    """The child-field batch loads (PR links, merge checks) keep the loop
    rollup's statement count constant regardless of child count."""
    owner, _ = await _make_user(db_session)
    project = await _make_project(db_session, owner)

    p3 = await _make_parent_with_children(db_session, project, owner, 3)
    p6 = await _make_parent_with_children(db_session, project, owner, 6)

    captured: list[str] = []

    def _capture(conn, cursor, statement, parameters, context, executemany):
        captured.append(statement)

    event.listen(db_engine.sync_engine, "before_cursor_execute", _capture)
    try:
        await load_loops(db_session, loop_tickets=[p3], show_dollars=False)
        count_3 = len(captured)
        captured.clear()
        await load_loops(db_session, loop_tickets=[p6], show_dollars=False)
        count_6 = len(captured)
    finally:
        event.remove(db_engine.sync_engine, "before_cursor_execute", _capture)

    # 11 = 8 + the batched same-owner context (projects/orgs, agent runs, verdict-bound review runs).
    assert count_3 == count_6 == 11, captured


# ── trusted reviewer names ───────────────────────────────────────


@pytest.mark.asyncio
async def test_trusted_reviewer_names_member_reads_and_dedup(
    client: AsyncClient, db_session: AsyncSession
):
    owner, owner_key = await _make_user(db_session, name="owner")
    org = await _make_org(db_session)
    await _add_org_member(db_session, org, owner, "admin")
    project = await _make_project(db_session, owner, org=org)

    member, member_key = await _make_user(db_session, name="member")
    await _add_org_member(db_session, org, member, "member")

    # Org-wide row and a project-scoped row with the same name: project wins.
    await _make_trusted_reviewer(db_session, org=org, user=owner, persona="alpha")
    await _make_trusted_reviewer(
        db_session, org=org, user=owner, persona="alpha", project=project
    )
    await _make_trusted_reviewer(db_session, org=org, user=owner, persona="beta")

    resp = await client.get(
        f"/api/v1/projects/{project.id}/trusted-reviewer-names",
        headers=_hdrs(member_key),
    )
    assert resp.status_code == 200, resp.text
    assert resp.json() == [
        {"persona": "alpha", "scope": "project"},
        {"persona": "beta", "scope": "org"},
    ]


@pytest.mark.asyncio
async def test_trusted_reviewer_names_excludes_revoked_and_inactive(
    client: AsyncClient, db_session: AsyncSession
):
    owner, key = await _make_user(db_session, name="owner")
    org = await _make_org(db_session)
    await _add_org_member(db_session, org, owner, "admin")
    project = await _make_project(db_session, owner, org=org)

    await _make_trusted_reviewer(db_session, org=org, user=owner, persona="active")
    await _make_trusted_reviewer(
        db_session, org=org, user=owner, persona="inactive", is_active=False
    )
    await _make_trusted_reviewer(
        db_session,
        org=org,
        user=owner,
        persona="revoked",
        revoked_at=datetime.now(timezone.utc),
    )

    resp = await client.get(
        f"/api/v1/projects/{project.id}/trusted-reviewer-names", headers=_hdrs(key)
    )
    assert resp.status_code == 200, resp.text
    assert resp.json() == [{"persona": "active", "scope": "org"}]


@pytest.mark.asyncio
async def test_trusted_reviewer_names_unreadable_project_404_identical(
    client: AsyncClient, db_session: AsyncSession
):
    owner, key = await _make_user(db_session, name="owner")
    org = await _make_org(db_session)
    await _add_org_member(db_session, org, owner, "admin")
    project = await _make_project(db_session, owner, org=org)

    loop_404 = {
        "error": {"code": "404", "details": {}, "message": "Loop not found"}
    }

    # Unknown project id.
    resp = await client.get(
        "/api/v1/projects/proj_missing/trusted-reviewer-names", headers=_hdrs(key)
    )
    assert resp.status_code == 404
    assert resp.json() == loop_404

    # An unrelated user who cannot read the project gets the same body.
    outsider, outsider_key = await _make_user(db_session, name="outsider")
    resp = await client.get(
        f"/api/v1/projects/{project.id}/trusted-reviewer-names",
        headers=_hdrs(outsider_key),
    )
    assert resp.status_code == 404
    assert resp.json() == loop_404


@pytest.mark.asyncio
async def test_trusted_reviewer_names_service_key_without_scope_403(
    client: AsyncClient, db_session: AsyncSession
):
    admin, _ = await _make_user(db_session, name="admin")
    org = await _make_org(db_session)
    await _add_org_member(db_session, org, admin, "admin")
    project = await _make_project(db_session, admin, org=org)

    _, svc_key = await _make_service_key(
        db_session, org, admin, scopes=["tickets:read"]
    )
    resp = await client.get(
        f"/api/v1/projects/{project.id}/trusted-reviewer-names", headers=_hdrs(svc_key)
    )
    assert resp.status_code == 403


@pytest.mark.asyncio
async def test_trusted_reviewer_names_service_key_with_scope_reads(
    client: AsyncClient, db_session: AsyncSession
):
    admin, _ = await _make_user(db_session, name="admin")
    org = await _make_org(db_session)
    await _add_org_member(db_session, org, admin, "admin")
    project = await _make_project(db_session, admin, org=org)

    await _make_trusted_reviewer(db_session, org=org, user=admin, persona="gamma")
    _, svc_key = await _make_service_key(
        db_session, org, admin, scopes=["loops:read"]
    )
    resp = await client.get(
        f"/api/v1/projects/{project.id}/trusted-reviewer-names", headers=_hdrs(svc_key)
    )
    assert resp.status_code == 200, resp.text
    assert resp.json() == [{"persona": "gamma", "scope": "org"}]


@pytest.mark.asyncio
async def test_trusted_reviewer_names_community_edition(
    client: AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
):
    """No plan gate — a Free user in the Community edition still reads names."""
    monkeypatch.setenv("SFS_EDITION", "community")
    free, key = await _make_user(db_session, name="free", tier="free")
    org = await _make_org(db_session)
    await _add_org_member(db_session, org, free, "member")
    project = await _make_project(db_session, free, org=org)

    await _make_trusted_reviewer(db_session, org=org, user=free, persona="delta")
    resp = await client.get(
        f"/api/v1/projects/{project.id}/trusted-reviewer-names", headers=_hdrs(key)
    )
    assert resp.status_code == 200, resp.text
    assert resp.json() == [{"persona": "delta", "scope": "org"}]
