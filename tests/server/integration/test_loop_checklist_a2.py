"""Review Loop A2 — checklist reword, "Not useful", restore, revisions.

Covers the second half of A2 on the checklist surface:

- Rewording an ACTIVE item writes the previous wording as a revision, bumps
  ``version`` and resets ``effective_since``; the slug never changes. Editing
  a proposed/retired item changes text in place with no revision.
- "Not useful" (decline) sets the declined columns on a proposed item;
  restore clears them. Each transition is a guarded UPDATE, so a concurrent
  rival wins and the loser gets 409 (review checklist #11).
- ``GET .../revisions`` lists the immutable wording history oldest-first.
- The "Not useful" re-hit rule: re-hits 1 and 2 keep a declined item retired,
  re-hit 3 returns it to proposed (clearing the declined columns).
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone

import pytest
from httpx import AsyncClient
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from sessionfs.server.auth.keys import generate_api_key, hash_api_key
from sessionfs.server.db.models import (
    ApiKey,
    LoopChecklistItem,
    Project,
    User,
)
from sessionfs.server.routes import loop_checklist
from sessionfs.server.routes.loop_checklist import propose_from_findings


async def _make_user(
    db: AsyncSession, name: str = "owner", tier: str = "team"
) -> tuple[User, str]:
    user = User(
        id=str(uuid.uuid4()),
        email=f"{name}-{uuid.uuid4().hex[:6]}@example.com",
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


async def _make_project(db: AsyncSession, owner: User) -> Project:
    project = Project(
        id=f"proj_{uuid.uuid4().hex[:16]}",
        name=f"loop-{uuid.uuid4().hex[:6]}",
        git_remote_normalized=f"acme/loop-{uuid.uuid4().hex[:6]}",
        context_document="",
        owner_id=owner.id,
        org_id=None,
    )
    db.add(project)
    await db.commit()
    await db.refresh(project)
    return project


async def _seed(client: AsyncClient, project: Project, key: str) -> None:
    resp = await client.post(
        f"/api/v1/projects/{project.id}/loop-checklist/seed", headers=_hdrs(key)
    )
    assert resp.status_code == 200, resp.text


async def _items(db: AsyncSession, project: Project) -> list[LoopChecklistItem]:
    rows = (
        await db.execute(
            select(LoopChecklistItem)
            .where(LoopChecklistItem.project_id == project.id)
            .order_by(LoopChecklistItem.created_at, LoopChecklistItem.id)
        )
    ).scalars().all()
    return list(rows)


def _url(project: Project, item_id: str, suffix: str = "") -> str:
    return f"/api/v1/projects/{project.id}/loop-checklist/{item_id}{suffix}"


# ── Reword (active) ───────────────────────────────────────────────


@pytest.mark.asyncio
async def test_reword_active_writes_revision_and_bumps_version(
    client: AsyncClient, db_session: AsyncSession
):
    user, key = await _make_user(db_session)
    project = await _make_project(db_session, user)
    await _seed(client, project, key)
    item = (await _items(db_session, project))[0]

    acc = await client.patch(
        _url(project, item.id), headers=_hdrs(key), json={"status": "active"}
    )
    assert acc.status_code == 200, acc.text
    assert acc.json()["version"] == 1
    assert acc.json()["effective_since"] is not None
    old_title = acc.json()["title"]
    old_check_text = acc.json()["check_text"]

    reworded = await client.patch(
        _url(project, item.id),
        headers=_hdrs(key),
        json={"title": "Reworded trap", "check_text": "Check it harder."},
    )
    assert reworded.status_code == 200, reworded.text
    body = reworded.json()
    assert body["title"] == "Reworded trap"
    assert body["check_text"] == "Check it harder."
    assert body["slug"] == item.slug
    assert body["version"] == 2
    assert body["effective_since"] is not None

    revisions = await client.get(_url(project, item.id, "/revisions"), headers=_hdrs(key))
    assert revisions.status_code == 200, revisions.text
    revs = revisions.json()
    assert len(revs) == 1
    rev = revs[0]
    assert rev["version"] == 1
    assert rev["title"] == old_title
    assert rev["check_text"] == old_check_text
    assert rev["actor_user_id"] == user.id


@pytest.mark.asyncio
async def test_reword_proposed_edits_in_place_without_revision(
    client: AsyncClient, db_session: AsyncSession
):
    user, key = await _make_user(db_session)
    project = await _make_project(db_session, user)
    await _seed(client, project, key)
    item = (await _items(db_session, project))[0]

    patched = await client.patch(
        _url(project, item.id),
        headers=_hdrs(key),
        json={"title": "Tweaked while proposed"},
    )
    assert patched.status_code == 200, patched.text
    assert patched.json()["title"] == "Tweaked while proposed"
    assert patched.json()["version"] == 1
    assert patched.json()["effective_since"] is None

    revisions = await client.get(_url(project, item.id, "/revisions"), headers=_hdrs(key))
    assert revisions.status_code == 200
    assert revisions.json() == []


# ── Decline ("Not useful") / restore ──────────────────────────────


@pytest.mark.asyncio
async def test_decline_sets_declined_columns_then_restore_clears_them(
    client: AsyncClient, db_session: AsyncSession
):
    user, key = await _make_user(db_session)
    project = await _make_project(db_session, user)
    await _seed(client, project, key)
    item = (await _items(db_session, project))[0]

    declined = await client.post(_url(project, item.id, "/decline"), headers=_hdrs(key))
    assert declined.status_code == 200, declined.text
    body = declined.json()
    assert body["status"] == "retired"
    assert body["declined_at"] is not None
    assert body["declined_by_user_id"] == user.id
    assert body["declined_at_times_found"] == 0  # times_found at decline time

    # Re-declining a non-proposed item is a 409, not a second transition.
    again = await client.post(_url(project, item.id, "/decline"), headers=_hdrs(key))
    assert again.status_code == 409
    assert again.json()["error"]["message"] == "Only a proposed item can be declined"

    restored = await client.post(_url(project, item.id, "/restore"), headers=_hdrs(key))
    assert restored.status_code == 200, restored.text
    body = restored.json()
    assert body["status"] == "proposed"
    assert body["declined_at"] is None
    assert body["declined_by_user_id"] is None
    assert body["declined_at_times_found"] is None

    # Restoring a non-declined item is a 409.
    again2 = await client.post(_url(project, item.id, "/restore"), headers=_hdrs(key))
    assert again2.status_code == 409
    assert again2.json()["error"]["message"] == "Only a declined item can be restored"


@pytest.mark.asyncio
async def test_restore_refuses_manually_retired_item(
    client: AsyncClient, db_session: AsyncSession
):
    """A manually retired item (declined_at NULL) can't be 'restored'."""
    user, key = await _make_user(db_session)
    project = await _make_project(db_session, user)
    await _seed(client, project, key)
    item = (await _items(db_session, project))[0]

    ret = await client.patch(
        _url(project, item.id), headers=_hdrs(key), json={"status": "retired"}
    )
    assert ret.status_code == 200

    resp = await client.post(_url(project, item.id, "/restore"), headers=_hdrs(key))
    assert resp.status_code == 409
    assert resp.json()["error"]["message"] == "Only a declined item can be restored"


@pytest.mark.asyncio
async def test_revisions_list_oldest_first_across_two_rewrites(
    client: AsyncClient, db_session: AsyncSession
):
    user, key = await _make_user(db_session)
    project = await _make_project(db_session, user)
    await _seed(client, project, key)
    item = (await _items(db_session, project))[0]
    original_title = item.title
    await client.patch(_url(project, item.id), headers=_hdrs(key), json={"status": "active"})

    await client.patch(
        _url(project, item.id), headers=_hdrs(key), json={"title": "Second wording"}
    )
    await client.patch(
        _url(project, item.id), headers=_hdrs(key), json={"title": "Third wording"}
    )

    revisions = await client.get(_url(project, item.id, "/revisions"), headers=_hdrs(key))
    assert revisions.status_code == 200
    revs = revisions.json()
    assert [r["version"] for r in revs] == [1, 2]
    assert revs[0]["title"] == original_title
    assert revs[1]["title"] == "Second wording"
    assert revs[0]["check_text"] == revs[1]["check_text"]


# ── "Not useful" re-hit rule ──────────────────────────────────────


@pytest.mark.asyncio
async def test_not_useful_rehit_rule(
    client: AsyncClient, db_session: AsyncSession
):
    user, key = await _make_user(db_session)
    project = await _make_project(db_session, user)
    await _seed(client, project, key)
    item = (await _items(db_session, project))[0]
    item_id = item.id
    slug = item.slug

    declined = await client.post(_url(project, item_id, "/decline"), headers=_hdrs(key))
    assert declined.status_code == 200
    assert declined.json()["declined_at_times_found"] == 0
    # The client's decline committed in another session; detach our stale copy
    # so propose_from_findings re-reads the item's retired state.
    db_session.expunge(item)

    # Re-hit 1: still retired.
    await propose_from_findings(
        db_session, project.id, "run_a", [{"class": slug, "title": "re-hit"}], user.id
    )
    hit1 = next(r for r in await _items(db_session, project) if r.id == item_id)
    assert hit1.times_found == 1
    assert hit1.status == "retired"

    # Re-hit 2: still retired.
    await propose_from_findings(
        db_session, project.id, "run_b", [{"class": slug, "title": "re-hit"}], user.id
    )
    hit2 = next(r for r in await _items(db_session, project) if r.id == item_id)
    assert hit2.times_found == 2
    assert hit2.status == "retired"
    assert hit2.declined_at is not None

    # Re-hit 3: clears the decline and returns to proposed.
    await propose_from_findings(
        db_session, project.id, "run_c", [{"class": slug, "title": "re-hit"}], user.id
    )
    hit3 = next(r for r in await _items(db_session, project) if r.id == item_id)
    assert hit3.times_found == 3
    assert hit3.status == "proposed"
    assert hit3.declined_at is None
    assert hit3.declined_by_user_id is None
    assert hit3.declined_at_times_found is None


# ── Concurrency: guarded transitions (one wins) ───────────────────


@pytest.mark.asyncio
async def test_concurrent_decline_loses(
    client: AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
):
    user, key = await _make_user(db_session)
    project = await _make_project(db_session, user)
    await _seed(client, project, key)
    item = (await _items(db_session, project))[0]

    real_write_scope = loop_checklist._write_scope

    async def write_then_flip(project_id, auth, db):
        proj = await real_write_scope(project_id, auth, db)
        # A rival decline wins between auth and our guarded UPDATE.
        await db.execute(
            update(LoopChecklistItem)
            .where(LoopChecklistItem.id == item.id)
            .values(
                status="retired",
                declined_at=datetime.now(timezone.utc),
                declined_by_user_id=user.id,
                declined_at_times_found=item.times_found,
            )
        )
        await db.flush()
        return proj

    monkeypatch.setattr(loop_checklist, "_write_scope", write_then_flip)

    resp = await client.post(_url(project, item.id, "/decline"), headers=_hdrs(key))
    assert resp.status_code == 409
    assert resp.json()["error"]["message"] == "Only a proposed item can be declined"


@pytest.mark.asyncio
async def test_concurrent_restore_loses(
    client: AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
):
    user, key = await _make_user(db_session)
    project = await _make_project(db_session, user)
    await _seed(client, project, key)
    item = (await _items(db_session, project))[0]
    declined = await client.post(_url(project, item.id, "/decline"), headers=_hdrs(key))
    assert declined.status_code == 200

    real_write_scope = loop_checklist._write_scope

    async def write_then_flip(project_id, auth, db):
        proj = await real_write_scope(project_id, auth, db)
        # A rival restore wins between auth and our guarded UPDATE.
        await db.execute(
            update(LoopChecklistItem)
            .where(LoopChecklistItem.id == item.id)
            .values(
                status="proposed",
                declined_at=None,
                declined_by_user_id=None,
                declined_at_times_found=None,
            )
        )
        await db.flush()
        return proj

    monkeypatch.setattr(loop_checklist, "_write_scope", write_then_flip)

    resp = await client.post(_url(project, item.id, "/restore"), headers=_hdrs(key))
    assert resp.status_code == 409
    assert resp.json()["error"]["message"] == "Only a declined item can be restored"


# ── Community edition ─────────────────────────────────────────────


@pytest.mark.asyncio
async def test_community_edition_free_user_rewords_and_declines(
    client: AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setenv("SFS_EDITION", "community")
    free, key = await _make_user(db_session, name="free", tier="free")
    project = await _make_project(db_session, free)
    await _seed(client, project, key)
    item = (await _items(db_session, project))[0]

    declined = await client.post(_url(project, item.id, "/decline"), headers=_hdrs(key))
    assert declined.status_code == 200, declined.text
    assert declined.json()["status"] == "retired"

    restored = await client.post(_url(project, item.id, "/restore"), headers=_hdrs(key))
    assert restored.status_code == 200, restored.text
    assert restored.json()["status"] == "proposed"

    acc = await client.patch(
        _url(project, item.id), headers=_hdrs(key), json={"status": "active"}
    )
    assert acc.status_code == 200
    reworded = await client.patch(
        _url(project, item.id), headers=_hdrs(key), json={"title": "Reworded in community"}
    )
    assert reworded.status_code == 200, reworded.text
    assert reworded.json()["version"] == 2
