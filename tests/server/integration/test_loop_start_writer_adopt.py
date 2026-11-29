"""Review Loop redesign C1: name the writer, adopt existing tasks, keep going."""

from __future__ import annotations

import uuid

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from sessionfs.server.db.models import AgentPersona, AgentRun, Ticket, WorkQueueItem
from tests.server.integration.test_loops_api import (
    _hdrs,
    _loop_body,
    _make_project,
    _make_user,
    _start_loop,
)


async def _persona(db: AsyncSession, project, owner, name: str) -> AgentPersona:
    p = AgentPersona(
        id=f"per_{uuid.uuid4().hex[:16]}",
        project_id=project.id,
        name=name,
        role="Backend",
        created_by=owner.id,
    )
    db.add(p)
    await db.commit()
    return p


async def _task(db: AsyncSession, project, owner, **kw) -> Ticket:
    t = Ticket(
        id=f"tk_{uuid.uuid4().hex[:16]}",
        project_id=project.id,
        title=kw.pop("title", "Existing task"),
        description="",
        created_by_user_id=owner.id,
        kind=kw.pop("kind", "task"),
        status=kw.pop("status", "open"),
        **kw,
    )
    db.add(t)
    await db.commit()
    return t


@pytest.mark.asyncio
async def test_writer_is_assigned_to_new_children(client: AsyncClient, db_session: AsyncSession):
    owner, key = await _make_user(db_session)
    project = await _make_project(db_session, owner)
    await _persona(db_session, project, owner, "atlas")
    resp = await _start_loop(
        client, project, key,
        _loop_body([{"title": "a"}], reviewer_persona="codex-reviewer", implementer_persona="Atlas", title="Loop"),
    )
    assert resp.status_code == 201, resp.text
    child = await db_session.get(Ticket, resp.json()["tickets"][0]["id"])
    await db_session.refresh(child)
    assert child.assigned_to == "atlas"


@pytest.mark.asyncio
async def test_writer_must_exist_and_differ_from_reviewer(client: AsyncClient, db_session: AsyncSession):
    owner, key = await _make_user(db_session)
    project = await _make_project(db_session, owner)
    await _persona(db_session, project, owner, "atlas")
    resp = await _start_loop(
        client, project, key, _loop_body([{"title": "a"}], implementer_persona="ghost")
    )
    assert resp.status_code == 422
    assert "implementer_not_found" in resp.text
    resp = await _start_loop(
        client, project, key,
        _loop_body([{"title": "a"}], reviewer_persona="ATLAS", implementer_persona="atlas"),
    )
    assert resp.status_code == 422
    assert "same_agent" in resp.text


@pytest.mark.asyncio
async def test_adopt_existing_task_replaces_a_person_assignee(client: AsyncClient, db_session: AsyncSession):
    owner, key = await _make_user(db_session)
    project = await _make_project(db_session, owner)
    await _persona(db_session, project, owner, "atlas")
    task = await _task(db_session, project, owner, assigned_user_id=owner.id)
    resp = await _start_loop(
        client, project, key,
        _loop_body([{"existing_ticket_id": task.id}], reviewer_persona="codex-reviewer",
                   implementer_persona="atlas", title="Loop"),
    )
    assert resp.status_code == 201, resp.text
    loop_id = resp.json()["loop_id"]
    await db_session.refresh(task)
    assert task.parent_ticket_id == loop_id
    assert task.assigned_to == "atlas"
    assert task.assigned_user_id is None
    item = (await db_session.execute(
        select(WorkQueueItem).where(WorkQueueItem.ticket_id == task.id)
    )).scalars().one()
    assert item.item_status == "pending"


@pytest.mark.asyncio
@pytest.mark.parametrize("kw", [{"kind": "issue"}, {"status": "done"}, {"status": "cancelled"}])
async def test_adopt_refuses_wrong_kind_or_state(client: AsyncClient, db_session: AsyncSession, kw):
    owner, key = await _make_user(db_session)
    project = await _make_project(db_session, owner)
    task = await _task(db_session, project, owner, **kw)
    resp = await _start_loop(
        client, project, key, _loop_body([{"existing_ticket_id": task.id}], title="Loop")
    )
    assert resp.status_code == 422, resp.text
    await db_session.refresh(task)
    assert task.parent_ticket_id is None


@pytest.mark.asyncio
async def test_adopt_refuses_unknown_and_other_project_alike(client: AsyncClient, db_session: AsyncSession):
    owner, key = await _make_user(db_session)
    project = await _make_project(db_session, owner)
    other = await _make_project(db_session, owner)
    foreign = await _task(db_session, other, owner)
    r1 = await _start_loop(client, project, key, _loop_body([{"existing_ticket_id": "tk_nope"}], title="L"))
    r2 = await _start_loop(client, project, key, _loop_body([{"existing_ticket_id": foreign.id}], title="L"))
    assert r1.status_code == r2.status_code == 422
    assert r1.json() == r2.json()


@pytest.mark.asyncio
async def test_adopt_refuses_a_task_already_in_a_loop(client: AsyncClient, db_session: AsyncSession):
    owner, key = await _make_user(db_session)
    project = await _make_project(db_session, owner)
    task = await _task(db_session, project, owner)
    first = await _start_loop(client, project, key, _loop_body([{"existing_ticket_id": task.id}], title="L1"))
    assert first.status_code == 201, first.text
    second = await _start_loop(client, project, key, _loop_body([{"existing_ticket_id": task.id}], title="L2"))
    assert second.status_code == 422
    await db_session.refresh(task)
    assert task.parent_ticket_id == first.json()["loop_id"]


@pytest.mark.asyncio
async def test_keep_going_acknowledges_and_undo_clears(client: AsyncClient, db_session: AsyncSession):
    owner, key = await _make_user(db_session)
    project = await _make_project(db_session, owner)
    resp = await _start_loop(client, project, key, _loop_body([{"title": "a"}], token_budget=200000, title="Loop"))
    loop_id = resp.json()["loop_id"]
    child_id = resp.json()["tickets"][0]["id"]
    db_session.add(AgentRun(
        id=f"run_{uuid.uuid4().hex[:16]}", project_id=project.id, persona_name="atlas",
        role="implementer", ticket_id=child_id, status="running", input_tokens=80000,
    ))
    await db_session.commit()

    base = f"/api/v1/projects/{project.id}/loops/{loop_id}/children/{child_id}/keep-going"
    resp = await client.post(base, headers=_hdrs(key))
    assert resp.status_code == 200, resp.text
    item = (await db_session.execute(
        select(WorkQueueItem).where(WorkQueueItem.ticket_id == child_id)
    )).scalars().one()
    await db_session.refresh(item)
    assert item.progress_ack_tokens == 80000

    resp = await client.delete(base, headers=_hdrs(key))
    assert resp.status_code == 200, resp.text
    await db_session.refresh(item)
    assert item.progress_ack_tokens is None
    assert item.progress_ack_head_sha is None


@pytest.mark.asyncio
async def test_keep_going_is_people_only_and_hides_unknown_loops(client: AsyncClient, db_session: AsyncSession):
    owner, key = await _make_user(db_session)
    project = await _make_project(db_session, owner)
    resp = await _start_loop(client, project, key, _loop_body([{"title": "a"}], title="Loop"))
    loop_id = resp.json()["loop_id"]
    child_id = resp.json()["tickets"][0]["id"]
    miss = await client.post(
        f"/api/v1/projects/{project.id}/loops/tk_nope/children/{child_id}/keep-going",
        headers=_hdrs(key),
    )
    miss2 = await client.post(
        f"/api/v1/projects/{project.id}/loops/{loop_id}/children/tk_nope/keep-going",
        headers=_hdrs(key),
    )
    assert miss.status_code == miss2.status_code == 404
    assert miss.json() == miss2.json()
