"""Same-owner review (0.34.7).

One person may build with one model and have a trusted reviewer key on a
different model family review the work. Such a verdict counts for merge
readiness only where the project allows it (personal projects; org projects
when the org turns it on, on by default in the Community edition), is
labelled ``same_owner`` (never independent), and never covers the same key,
a human reviewing their own key's work, an unknown model or the same family.
"""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from sessionfs.server.db.models import (
    AgentRun,
    Organization,
    OrgAuditEvent,
    OrgMember,
    Project,
)
from sessionfs.server.services.review_state import (
    SAME_OWNER_MODEL_UNKNOWN_REASON,
    SAME_OWNER_SAME_FAMILY_REASON,
    SameOwnerContext,
    identity_overlap,
    model_family,
    org_same_owner_review,
)
from tests.server.integration.test_merge_readiness import (
    HEAD,
    _hdrs,
    _make_project,
    _make_service_key,
    _make_ticket,
    _make_user,
    _readiness,
    _seed_clean_verdict,
    _seed_implementer,
)

SELF_REASON = "reviewer identity matches an implementer identity"


async def _run(
    db: AsyncSession,
    project_id: str,
    ticket_id: str,
    *,
    role: str,
    model: str | None,
    provider: str | None = None,
    service_key_id: str | None = None,
    trigger_ref: str | None = None,
) -> None:
    db.add(
        AgentRun(
            id=f"run_{uuid.uuid4().hex[:16]}",
            project_id=project_id,
            persona_name="atlas" if role == "implementer" else "reviewer",
            role=role,
            ticket_id=ticket_id,
            head_sha=HEAD,
            model=model,
            provider=provider,
            service_key_id=service_key_id,
            trigger_ref=trigger_ref,
            created_at=datetime.now(timezone.utc),
        )
    )
    await db.commit()


async def _same_owner_setup(
    client: AsyncClient,
    db: AsyncSession,
    *,
    impl_model: str | None,
    reviewer_model: str | None,
    project: Project | None = None,
    owner=None,
    key: str | None = None,
    same_key: bool = False,
):
    """The owner built with one key and reviewed with another of their keys."""
    if owner is None:
        owner, key = await _make_user(db)
    if project is None:
        project = await _make_project(db, owner)
    ticket_id = await _make_ticket(client, project, key)
    impl_svc = await _make_service_key(db, owner)
    reviewer_svc = impl_svc if same_key else await _make_service_key(db, owner)
    await _seed_implementer(db, project, ticket_id, user_id=None, service_key_id=impl_svc.id)
    await _run(
        db, project.id, ticket_id, role="implementer", model=impl_model,
        service_key_id=impl_svc.id,
    )
    comment = await _seed_clean_verdict(
        db, ticket_id, owner, reviewed_commit=HEAD, service_key_id=reviewer_svc.id
    )
    await _run(
        db, project.id, ticket_id, role="reviewer", model=reviewer_model,
        service_key_id=reviewer_svc.id, trigger_ref=comment.id,
    )
    return project, ticket_id, key


@pytest.mark.asyncio
async def test_other_model_family_review_counts_on_a_personal_project(
    client: AsyncClient, db_session: AsyncSession
):
    project, ticket_id, key = await _same_owner_setup(
        client, db_session, impl_model="claude-opus-5-5", reviewer_model="gpt-6.2-sol"
    )
    body = (await _readiness(client, project, ticket_id, key, HEAD)).json()
    assert body["ready"] is True, body
    assert body["verdict"]["independence"] == "same_owner"


@pytest.mark.asyncio
async def test_same_model_family_does_not_count(
    client: AsyncClient, db_session: AsyncSession
):
    project, ticket_id, key = await _same_owner_setup(
        client, db_session, impl_model="claude-opus-5-5", reviewer_model="claude-sonnet-5-5"
    )
    body = (await _readiness(client, project, ticket_id, key, HEAD)).json()
    assert body["ready"] is False
    assert SELF_REASON in body["reasons"]
    assert SAME_OWNER_SAME_FAMILY_REASON in body["reasons"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("impl_model", "reviewer_model"),
    [(None, "gemini-3-pro"), ("claude-opus-5-5", None), ("", "")],
)
async def test_unknown_model_does_not_count(
    client: AsyncClient, db_session: AsyncSession, impl_model, reviewer_model
):
    project, ticket_id, key = await _same_owner_setup(
        client, db_session, impl_model=impl_model, reviewer_model=reviewer_model
    )
    body = (await _readiness(client, project, ticket_id, key, HEAD)).json()
    assert body["ready"] is False
    assert SAME_OWNER_MODEL_UNKNOWN_REASON in body["reasons"]


@pytest.mark.asyncio
async def test_implementer_with_no_recorded_run_does_not_count(
    client: AsyncClient, db_session: AsyncSession
):
    """Work recorded only as a work-queue item has no model: fail closed."""
    owner, key = await _make_user(db_session)
    project = await _make_project(db_session, owner)
    ticket_id = await _make_ticket(client, project, key)
    impl_svc = await _make_service_key(db_session, owner)
    reviewer_svc = await _make_service_key(db_session, owner)
    await _seed_implementer(db_session, project, ticket_id, user_id=None, service_key_id=impl_svc.id)
    comment = await _seed_clean_verdict(
        db_session, ticket_id, owner, reviewed_commit=HEAD, service_key_id=reviewer_svc.id
    )
    await _run(
        db_session, project.id, ticket_id, role="reviewer", model="gemini-3-pro",
        service_key_id=reviewer_svc.id, trigger_ref=comment.id,
    )
    body = (await _readiness(client, project, ticket_id, key, HEAD)).json()
    assert body["ready"] is False
    assert SAME_OWNER_MODEL_UNKNOWN_REASON in body["reasons"]


@pytest.mark.asyncio
async def test_the_same_key_never_reviews_itself(
    client: AsyncClient, db_session: AsyncSession
):
    project, ticket_id, key = await _same_owner_setup(
        client, db_session, impl_model="claude-opus-5-5", reviewer_model="gpt-6.2-sol",
        same_key=True,
    )
    body = (await _readiness(client, project, ticket_id, key, HEAD)).json()
    assert body["ready"] is False
    assert SELF_REASON in body["reasons"]
    assert SAME_OWNER_SAME_FAMILY_REASON not in body["reasons"]


@pytest.mark.asyncio
async def test_a_human_reviewing_their_own_keys_work_never_counts(
    client: AsyncClient, db_session: AsyncSession
):
    owner, key = await _make_user(db_session)
    project = await _make_project(db_session, owner)
    ticket_id = await _make_ticket(client, project, key)
    impl_svc = await _make_service_key(db_session, owner)
    await _seed_implementer(db_session, project, ticket_id, user_id=None, service_key_id=impl_svc.id)
    await _run(
        db_session, project.id, ticket_id, role="implementer", model="claude-opus-5-5",
        service_key_id=impl_svc.id,
    )
    await _seed_clean_verdict(db_session, ticket_id, owner, reviewed_commit=HEAD)
    body = (await _readiness(client, project, ticket_id, key, HEAD)).json()
    assert body["ready"] is False
    assert SELF_REASON in body["reasons"]


async def _org_project(db: AsyncSession, *, same_owner: bool | None):
    owner, key = await _make_user(db)
    general = {} if same_owner is None else {"same_owner_review": same_owner}
    org = Organization(
        id=f"org_{uuid.uuid4().hex[:16]}",
        name="Acme",
        slug=f"acme-{uuid.uuid4().hex[:6]}",
        tier="team",
        settings=json.dumps({"general": general}),
    )
    db.add(org)
    await db.flush()
    db.add(OrgMember(org_id=org.id, user_id=owner.id, role="owner"))
    project = await _make_project(db, owner)
    project.org_id = org.id
    await db.commit()
    return org, owner, key, project


@pytest.mark.asyncio
async def test_org_projects_are_off_by_default_in_enterprise(
    client: AsyncClient, db_session: AsyncSession, monkeypatch
):
    monkeypatch.setenv("SFS_EDITION", "enterprise")
    _, owner, key, project = await _org_project(db_session, same_owner=None)
    project, ticket_id, key = await _same_owner_setup(
        client, db_session, impl_model="claude-opus-5-5", reviewer_model="gpt-6.2-sol",
        project=project, owner=owner, key=key,
    )
    body = (await _readiness(client, project, ticket_id, key, HEAD)).json()
    assert body["ready"] is False
    # Off: only the plain self-review reason, no same-owner hint.
    assert body["reasons"] == [SELF_REASON]


@pytest.mark.asyncio
async def test_org_that_turns_it_on_counts(
    client: AsyncClient, db_session: AsyncSession, monkeypatch
):
    monkeypatch.setenv("SFS_EDITION", "enterprise")
    _, owner, key, project = await _org_project(db_session, same_owner=True)
    project, ticket_id, key = await _same_owner_setup(
        client, db_session, impl_model="deepseek-v4-pro", reviewer_model="gemini-3-pro",
        project=project, owner=owner, key=key,
    )
    body = (await _readiness(client, project, ticket_id, key, HEAD)).json()
    assert body["ready"] is True, body
    assert body["verdict"]["independence"] == "same_owner"


@pytest.mark.asyncio
async def test_independent_reviewer_is_labelled_independent(
    client: AsyncClient, db_session: AsyncSession
):
    owner, key = await _make_user(db_session)
    project = await _make_project(db_session, owner)
    ticket_id = await _make_ticket(client, project, key)
    other, _ = await _make_user(db_session, name="reviewer")
    impl_svc = await _make_service_key(db_session, owner)
    reviewer_svc = await _make_service_key(db_session, other)
    await _seed_implementer(db_session, project, ticket_id, user_id=None, service_key_id=impl_svc.id)
    await _seed_clean_verdict(
        db_session, ticket_id, other, reviewed_commit=HEAD, service_key_id=reviewer_svc.id
    )
    body = (await _readiness(client, project, ticket_id, key, HEAD)).json()
    assert body["ready"] is True
    assert body["verdict"]["independence"] == "independent"


@pytest.mark.asyncio
async def test_org_setting_round_trips_and_is_audited(
    client: AsyncClient, db_session: AsyncSession, monkeypatch
):
    monkeypatch.setenv("SFS_EDITION", "enterprise")
    org, owner, key, _ = await _org_project(db_session, same_owner=None)
    url = f"/api/v1/orgs/{org.id}/settings"
    assert (await client.get(url, headers=_hdrs(key))).json()["same_owner_review"] is False
    resp = await client.put(url, headers=_hdrs(key), json={"same_owner_review": True})
    assert resp.status_code == 200, resp.text
    assert resp.json()["same_owner_review"] is True
    # An unrelated save leaves it alone.
    resp = await client.put(url, headers=_hdrs(key), json={"kb_retention_days": 30})
    assert resp.json()["same_owner_review"] is True
    events = (
        await db_session.execute(
            select(OrgAuditEvent).where(
                OrgAuditEvent.org_id == org.id,
                OrgAuditEvent.event_type == "org_settings_same_owner_review_changed",
            )
        )
    ).scalars().all()
    assert len(events) == 1
    # Explicit null goes back to the edition default.
    resp = await client.put(url, headers=_hdrs(key), json={"same_owner_review": None})
    assert resp.json()["same_owner_review"] is False


@pytest.mark.parametrize(
    ("provider", "model", "family"),
    [
        (None, "claude-opus-5-5", "anthropic"),
        ("anthropic", None, "anthropic"),
        (None, "gpt-6.2-sol", "openai"),
        (None, "o3-mini", "openai"),
        (None, "codex-mini", "openai"),
        ("openrouter", "google/gemini-3-pro", "google"),
        ("openrouter", "deepseek/deepseek-v4-pro", "deepseek"),
        ("bedrock", "us.anthropic.claude-sonnet-5-5-v1:0", "anthropic"),
        (None, "kimi-k3", "moonshot"),
        (None, "grok-5", "xai"),
        (None, "qwen3-coder", "qwen"),
        (None, "glm-5", "zai"),
        ("ollama", "llama4:70b", "meta"),
        ("ollama", "my-local-model", None),
        (None, None, None),
        (None, "openish-model", None),
    ],
)
def test_model_family(provider, model, family):
    assert model_family(provider, model) == family


def test_identity_overlap_kinds():
    owner = frozenset({"u_owner"})
    other = frozenset({"u_other"})
    assert identity_overlap("k1", None, owner, "k1", None, owner) == "self"
    assert identity_overlap("k1", None, owner, "k2", None, owner) == "owner"
    assert identity_overlap("k1", None, owner, "k2", None, other) is None
    assert identity_overlap("k1", None, None, "k2", None, owner) == "self"
    assert identity_overlap("k1", None, owner, None, "u_owner", None) == "owner"
    # A human reviewer is never "another model".
    assert identity_overlap(None, "u_owner", None, "k2", None, owner) == "self"
    assert identity_overlap(None, "u_owner", None, None, "u_owner", None) == "self"


def test_same_owner_context_refusals():
    ctx = SameOwnerContext(
        allowed=True,
        implementer_families=frozenset({"anthropic"}),
        reviewer_families={"c1": "openai", "c2": "anthropic", "c3": None},
    )
    assert ctx.refusal("c1") is None
    assert ctx.refusal("c2") == SAME_OWNER_SAME_FAMILY_REASON
    assert ctx.refusal("c3") == SAME_OWNER_MODEL_UNKNOWN_REASON
    assert ctx.refusal("missing") == SAME_OWNER_MODEL_UNKNOWN_REASON
    assert SameOwnerContext(False, frozenset({"anthropic"}), {"c1": "openai"}).refusal("c1")


def test_org_setting_defaults(monkeypatch):
    monkeypatch.setenv("SFS_EDITION", "enterprise")
    assert org_same_owner_review(None) is False
    assert org_same_owner_review('{"general": {"same_owner_review": true}}') is True
    assert org_same_owner_review("not json") is False
    monkeypatch.setenv("SFS_EDITION", "community")
    assert org_same_owner_review("{}") is True
    assert org_same_owner_review('{"general": {"same_owner_review": false}}') is False


@pytest.mark.asyncio
async def test_every_implementer_key_must_record_its_model(
    client: AsyncClient, db_session: AsyncSession
):
    """A second implementer key that recorded no run could have used the
    reviewer's model family: the review doesn't count."""
    project, ticket_id, key = await _same_owner_setup(
        client, db_session, impl_model="deepseek-v4-pro", reviewer_model="claude-opus-5-5"
    )
    owner_id = project.owner_id
    from sessionfs.server.db.models import User

    owner = await db_session.get(User, owner_id)
    silent = await _make_service_key(db_session, owner)
    await _seed_implementer(db_session, project, ticket_id, user_id=None, service_key_id=silent.id)
    body = (await _readiness(client, project, ticket_id, key, HEAD)).json()
    assert body["ready"] is False
    assert SAME_OWNER_MODEL_UNKNOWN_REASON in body["reasons"]


@pytest.mark.asyncio
async def test_another_keys_run_cannot_speak_for_the_reviewer(
    client: AsyncClient, db_session: AsyncSession
):
    """A run pointing at the verdict comment from a key other than the
    verdict's own never sets the reviewer's model family."""
    project, ticket_id, key = await _same_owner_setup(
        client, db_session, impl_model="claude-opus-5-5", reviewer_model="claude-sonnet-5-5"
    )
    from sessionfs.server.db.models import TicketComment, User

    comment = (
        await db_session.execute(
            select(TicketComment).where(TicketComment.ticket_id == ticket_id)
        )
    ).scalars().first()
    other, _ = await _make_user(db_session, name="other")
    other_key = await _make_service_key(db_session, other)
    await _run(
        db_session, project.id, ticket_id, role="reviewer", model="gpt-6.2-sol",
        service_key_id=other_key.id, trigger_ref=comment.id,
    )
    assert await db_session.get(User, project.owner_id) is not None
    body = (await _readiness(client, project, ticket_id, key, HEAD)).json()
    assert body["ready"] is False
    assert SAME_OWNER_SAME_FAMILY_REASON in body["reasons"]
