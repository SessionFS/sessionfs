"""SSO-P3 — provider config CRUD + domain verification admin surface.

Covers:
  - Provider CRUD: create/get/update/delete
  - client_secret_ref: only refs accepted, plaintext rejected
  - OIDC discovery validation on save (mock oidc_fetch_json)
  - One-enabled-per-org partial-unique → 409 on second enable
  - Domain verification: request → TXT token, verify happy path, deny list,
    cross-org already-verified → 409, DNS-miss → not verified
  - DNS resolver mockability
  - Authz: non-member → 404, member-but-not-admin/owner → 403,
    owner allowed, admin allowed
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from unittest.mock import AsyncMock, patch

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from sessionfs.server.auth.keys import generate_api_key, hash_api_key
from sessionfs.server.db.models import (
    ApiKey,
    OrgMember,
    Organization,
    User,
)


# ---------------------------------------------------------------------------
# Helpers (mirror test_org_members.py pattern)
# ---------------------------------------------------------------------------



@pytest.fixture(autouse=True)
def _fixture_secret_names_allowed(monkeypatch):
    """The fixtures' client secret variables aren't bound to the random test
    org ids, so the operator allowlist admits them (v0.34.6 org binding)."""
    monkeypatch.setenv("SFS_OIDC_SECRET_ENV_ALLOWLIST", "SFS_OIDC_CLIENT_SECRET_TEST_OIDC_CLIENT_SECRET,SFS_OIDC_CLIENT_SECRET_SECRET,SFS_OIDC_CLIENT_SECRET_S1,SFS_OIDC_CLIENT_SECRET_S2,SFS_OIDC_CLIENT_SECRET_X,SFS_OIDC_CLIENT_SECRET_OWNER_SECRET,SFS_OIDC_CLIENT_SECRET_MY_OIDC_SECRET")

async def _make_user(
    db: AsyncSession, name: str = "alice"
) -> tuple[User, str]:
    """Create a User + ApiKey, return (user, raw_key)."""
    user = User(
        id=str(uuid.uuid4()),
        email=f"{name}-{uuid.uuid4().hex}@example.com",
        display_name=name.capitalize(),
        tier="team",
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


async def _make_org(
    db: AsyncSession,
    admin: User,
    *,
    owner: User | None = None,
    name: str = "Test Org",
) -> Organization:
    """Create an org with *admin* as admin and optional *owner*."""
    org = Organization(
        id=f"org_{uuid.uuid4().hex[:12]}",
        name=name,
        slug=f"test-{uuid.uuid4().hex[:8]}",
        tier="team",
        seats_limit=10,
    )
    db.add(org)
    await db.commit()
    db.add(OrgMember(org_id=org.id, user_id=admin.id, role="admin"))
    if owner is not None and owner.id != admin.id:
        db.add(OrgMember(org_id=org.id, user_id=owner.id, role="owner"))
    elif owner is not None and owner.id == admin.id:
        # Upgrade admin → owner
        member = (
            await db.execute(
                select(OrgMember).where(
                    OrgMember.org_id == org.id, OrgMember.user_id == admin.id
                )
            )
        ).scalar_one()
        member.role = "owner"
    await db.commit()
    await db.refresh(org)
    return org


# A minimal valid OIDC discovery doc for testing
_MINIMAL_DISCOVERY = {
    "issuer": "https://accounts.example.com",
    "authorization_endpoint": "https://accounts.example.com/authorize",
    "token_endpoint": "https://accounts.example.com/token",
    "jwks_uri": "https://accounts.example.com/jwks",
}


async def _mock_oidc_fetch_json(url: str, **kwargs) -> dict:
    """Mock oidc_fetch_json — returns a valid discovery doc for any HTTPS URL."""
    return dict(_MINIMAL_DISCOVERY, issuer=url.replace("/.well-known/openid-configuration", ""))


# ---------------------------------------------------------------------------
# A. Provider CRUD
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_create_provider_persists_secret_ref_only(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    """POST creates the provider; client_secret_ref is stored as-is.
    The response NEVER contains a plaintext secret — only the ref field."""
    admin, admin_key = await _make_user(db_session, "admin")
    org = await _make_org(db_session, admin)

    with patch(
        "sessionfs.server.routes.sso_admin.oidc_fetch_json",
        new=AsyncMock(side_effect=_mock_oidc_fetch_json),
    ):
        resp = await client.post(
            f"/api/v1/orgs/{org.id}/sso/provider",
            headers=_hdrs(admin_key),
            json={
                "display_name": "Acme Okta",
                "issuer": "https://acme.okta.com",
                "client_id": "client-123",
                "client_secret_ref": "env:SFS_OIDC_CLIENT_SECRET_SECRET",
                "allowed_scopes": ["openid", "email", "profile"],
            },
        )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["display_name"] == "Acme Okta"
    assert body["client_secret_ref"] == "env:SFS_OIDC_CLIENT_SECRET_SECRET"
    # No plaintext secret field exists
    assert "client_secret" not in body
    assert body["enabled"] is False
    assert body["enforced"] is False


@pytest.mark.asyncio
async def test_create_provider_rejects_plaintext_secret_ref(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    """client_secret_ref must match an allowed scheme prefix."""
    admin, admin_key = await _make_user(db_session, "admin")
    org = await _make_org(db_session, admin)

    resp = await client.post(
        f"/api/v1/orgs/{org.id}/sso/provider",
        headers=_hdrs(admin_key),
        json={
            "display_name": "Acme Okta",
            "issuer": "https://acme.okta.com",
            "client_id": "client-123",
            "client_secret_ref": "my-raw-secret-value-12345",
            "allowed_scopes": ["openid"],
        },
    )
    assert resp.status_code == 422, resp.text  # Pydantic validation error


@pytest.mark.asyncio
async def test_create_provider_validates_discovery(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    """On create, the OIDC discovery doc is fetched + validated."""
    admin, admin_key = await _make_user(db_session, "admin")
    org = await _make_org(db_session, admin)

    # Simulate SSRF rejection
    async def _mock_ssrf_reject(url: str, **kwargs) -> dict:
        from sessionfs.server.services.oidc_fetch import SsrfError
        raise SsrfError("Host resolves to internal IP")

    with patch(
        "sessionfs.server.routes.sso_admin.oidc_fetch_json",
        new=AsyncMock(side_effect=_mock_ssrf_reject),
    ):
        resp = await client.post(
            f"/api/v1/orgs/{org.id}/sso/provider",
            headers=_hdrs(admin_key),
            json={
                "display_name": "Bad IdP",
                "issuer": "https://10.0.0.1",
                "client_id": "client-123",
                "client_secret_ref": "env:SFS_OIDC_CLIENT_SECRET_SECRET",
                "allowed_scopes": ["openid"],
            },
        )
    assert resp.status_code == 400, resp.text
    assert "rejected" in resp.text.lower() or "internal" in resp.text.lower()


@pytest.mark.asyncio
async def test_create_provider_unreachable_issuer(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    """A network failure on discovery fetch returns 502."""
    admin, admin_key = await _make_user(db_session, "admin")
    org = await _make_org(db_session, admin)

    async def _mock_network_error(url: str, **kwargs) -> dict:
        raise OSError("Connection refused")

    with patch(
        "sessionfs.server.routes.sso_admin.oidc_fetch_json",
        new=AsyncMock(side_effect=_mock_network_error),
    ):
        resp = await client.post(
            f"/api/v1/orgs/{org.id}/sso/provider",
            headers=_hdrs(admin_key),
            json={
                "display_name": "Unreachable",
                "issuer": "https://unreachable.example.com",
                "client_id": "client-123",
                "client_secret_ref": "env:SFS_OIDC_CLIENT_SECRET_SECRET",
                "allowed_scopes": ["openid"],
            },
        )
    assert resp.status_code == 502, resp.text


@pytest.mark.asyncio
async def test_get_provider_returns_config(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    """GET returns the provider config with client_secret_ref (never plaintext)."""
    admin, admin_key = await _make_user(db_session, "admin")
    org = await _make_org(db_session, admin)

    with patch(
        "sessionfs.server.routes.sso_admin.oidc_fetch_json",
        new=AsyncMock(side_effect=_mock_oidc_fetch_json),
    ):
        await client.post(
            f"/api/v1/orgs/{org.id}/sso/provider",
            headers=_hdrs(admin_key),
            json={
                "display_name": "Acme Okta",
                "issuer": "https://acme.okta.com",
                "client_id": "client-123",
                "client_secret_ref": "env:SFS_OIDC_CLIENT_SECRET_SECRET",
                "allowed_scopes": ["openid", "email"],
            },
        )

    resp = await client.get(
        f"/api/v1/orgs/{org.id}/sso/provider",
        headers=_hdrs(admin_key),
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["client_secret_ref"] == "env:SFS_OIDC_CLIENT_SECRET_SECRET"
    assert "client_secret" not in body


@pytest.mark.asyncio
async def test_patch_provider_updates_fields(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    """PATCH updates provider fields; re-validates discovery if issuer changes."""
    admin, admin_key = await _make_user(db_session, "admin")
    org = await _make_org(db_session, admin)

    with patch(
        "sessionfs.server.routes.sso_admin.oidc_fetch_json",
        new=AsyncMock(side_effect=_mock_oidc_fetch_json),
    ):
        await client.post(
            f"/api/v1/orgs/{org.id}/sso/provider",
            headers=_hdrs(admin_key),
            json={
                "display_name": "Acme Okta",
                "issuer": "https://acme.okta.com",
                "client_id": "client-123",
                "client_secret_ref": "env:SFS_OIDC_CLIENT_SECRET_SECRET",
                "allowed_scopes": ["openid"],
            },
        )

    resp = await client.patch(
        f"/api/v1/orgs/{org.id}/sso/provider",
        headers=_hdrs(admin_key),
        json={"display_name": "Updated Name"},
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["display_name"] == "Updated Name"
    # unchanged fields preserved
    assert resp.json()["issuer"] == "https://acme.okta.com"


@pytest.mark.asyncio
async def test_create_second_provider_409(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    """Creating a second OIDC provider in the same org returns 409.
    The API is singular — one OIDC provider per org."""
    admin, admin_key = await _make_user(db_session, "admin")
    org = await _make_org(db_session, admin)

    with patch(
        "sessionfs.server.routes.sso_admin.oidc_fetch_json",
        new=AsyncMock(side_effect=_mock_oidc_fetch_json),
    ):
        # Create first provider
        r1 = await client.post(
            f"/api/v1/orgs/{org.id}/sso/provider",
            headers=_hdrs(admin_key),
            json={
                "display_name": "First IdP",
                "issuer": "https://first.example.com",
                "client_id": "c1",
                "client_secret_ref": "env:SFS_OIDC_CLIENT_SECRET_S1",
                "allowed_scopes": ["openid"],
            },
        )
        assert r1.status_code == 200

        # Create second provider → 409 (one per org)
        r2 = await client.post(
            f"/api/v1/orgs/{org.id}/sso/provider",
            headers=_hdrs(admin_key),
            json={
                "display_name": "Second IdP",
                "issuer": "https://second.example.com",
                "client_id": "c2",
                "client_secret_ref": "env:SFS_OIDC_CLIENT_SECRET_S2",
                "allowed_scopes": ["openid"],
            },
        )
    assert r2.status_code == 409, r2.text


@pytest.mark.asyncio
async def test_delete_provider(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    """DELETE removes the provider config."""
    admin, admin_key = await _make_user(db_session, "admin")
    org = await _make_org(db_session, admin)

    with patch(
        "sessionfs.server.routes.sso_admin.oidc_fetch_json",
        new=AsyncMock(side_effect=_mock_oidc_fetch_json),
    ):
        await client.post(
            f"/api/v1/orgs/{org.id}/sso/provider",
            headers=_hdrs(admin_key),
            json={
                "display_name": "Acme Okta",
                "issuer": "https://acme.okta.com",
                "client_id": "client-123",
                "client_secret_ref": "env:SFS_OIDC_CLIENT_SECRET_SECRET",
                "allowed_scopes": ["openid"],
            },
        )

    resp = await client.delete(
        f"/api/v1/orgs/{org.id}/sso/provider",
        headers=_hdrs(admin_key),
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["deleted"] is True

    # GET now returns 404
    resp2 = await client.get(
        f"/api/v1/orgs/{org.id}/sso/provider",
        headers=_hdrs(admin_key),
    )
    assert resp2.status_code == 404


# ---------------------------------------------------------------------------
# B. Domain verification
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_request_domain_returns_txt_token(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    """POST /domains returns a pending row with a TXT record token."""
    admin, admin_key = await _make_user(db_session, "admin")
    org = await _make_org(db_session, admin)

    resp = await client.post(
        f"/api/v1/orgs/{org.id}/sso/domains",
        headers=_hdrs(admin_key),
        json={"domain": "acme.com"},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["domain"] == "acme.com"
    assert body["status"] == "pending"
    assert body["verification_token"]
    assert body["txt_record"].startswith("sessionfs-verification=")
    assert body["txt_record"] == f"sessionfs-verification={body['verification_token']}"


@pytest.mark.asyncio
async def test_verify_domain_happy_path(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    """POST /domains/{id}/verify flips status to verified when DNS has the token."""
    admin, admin_key = await _make_user(db_session, "admin")
    org = await _make_org(db_session, admin)

    # Request verification
    r1 = await client.post(
        f"/api/v1/orgs/{org.id}/sso/domains",
        headers=_hdrs(admin_key),
        json={"domain": "acme.com"},
    )
    assert r1.status_code == 200
    dv = r1.json()
    token = dv["verification_token"]

    # Mock DNS to return the token
    async def _mock_dns(domain: str) -> list[str]:
        return ["some other record", f"sessionfs-verification={token}"]

    with patch("sessionfs.server.routes.sso_admin._resolve_txt", new=_mock_dns):
        r2 = await client.post(
            f"/api/v1/orgs/{org.id}/sso/domains/{dv['id']}/verify",
            headers=_hdrs(admin_key),
        )
    assert r2.status_code == 200, r2.text
    body = r2.json()
    assert body["status"] == "verified"
    assert body["verified_at"] is not None


@pytest.mark.asyncio
async def test_verify_domain_dns_miss(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    """POST /domains/{id}/verify with no matching TXT → status stays pending/failed."""
    admin, admin_key = await _make_user(db_session, "admin")
    org = await _make_org(db_session, admin)

    r1 = await client.post(
        f"/api/v1/orgs/{org.id}/sso/domains",
        headers=_hdrs(admin_key),
        json={"domain": "acme.com"},
    )
    assert r1.status_code == 200
    dv = r1.json()

    async def _mock_empty_dns(domain: str) -> list[str]:
        return ["v=spf1 -all"]

    # Default _resolve_txt returns [] → not verified.  But we'll use
    # an explicit mock to be sure.
    with patch("sessionfs.server.routes.sso_admin._resolve_txt", new=_mock_empty_dns):
        r2 = await client.post(
            f"/api/v1/orgs/{org.id}/sso/domains/{dv['id']}/verify",
            headers=_hdrs(admin_key),
        )
    assert r2.status_code == 200, r2.text
    body = r2.json()
    assert body["status"] == "failed"
    assert body["verified_at"] is None


@pytest.mark.asyncio
async def test_consumer_domain_denied(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    """gmail.com (and other consumer domains) → 400, never verifiable."""
    admin, admin_key = await _make_user(db_session, "admin")
    org = await _make_org(db_session, admin)

    for domain in ("gmail.com", "outlook.com", "yahoo.com"):
        resp = await client.post(
            f"/api/v1/orgs/{org.id}/sso/domains",
            headers=_hdrs(admin_key),
            json={"domain": domain},
        )
        assert resp.status_code == 400, f"{domain}: {resp.text}"
        assert "consumer" in resp.text.lower() or "cannot be verified" in resp.text.lower()


@pytest.mark.asyncio
async def test_second_org_cannot_verify_same_domain(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    """A verified domain is claimed by at most one org (partial-unique index)."""
    admin1, key1 = await _make_user(db_session, "admin1")
    org1 = await _make_org(db_session, admin1, name="Org 1")

    admin2, key2 = await _make_user(db_session, "admin2")
    org2 = await _make_org(db_session, admin2, name="Org 2")

    # Org 1 requests + verifies
    r1 = await client.post(
        f"/api/v1/orgs/{org1.id}/sso/domains",
        headers=_hdrs(key1),
        json={"domain": "acme.com"},
    )
    dv1 = r1.json()

    async def _mock_dns(domain: str) -> list[str]:
        return [f"sessionfs-verification={dv1['verification_token']}"]

    with patch("sessionfs.server.routes.sso_admin._resolve_txt", new=_mock_dns):
        await client.post(
            f"/api/v1/orgs/{org1.id}/sso/domains/{dv1['id']}/verify",
            headers=_hdrs(key1),
        )

    # Org 2 requests same domain
    r2 = await client.post(
        f"/api/v1/orgs/{org2.id}/sso/domains",
        headers=_hdrs(key2),
        json={"domain": "acme.com"},
    )
    # Should be rejected because domain is already verified by org1
    assert r2.status_code == 409, r2.text
    assert "already verified" in r2.text.lower()


@pytest.mark.asyncio
async def test_list_domains(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    """GET /domains lists all verification requests for the org."""
    admin, admin_key = await _make_user(db_session, "admin")
    org = await _make_org(db_session, admin)

    await client.post(
        f"/api/v1/orgs/{org.id}/sso/domains",
        headers=_hdrs(admin_key),
        json={"domain": "acme.com"},
    )
    await client.post(
        f"/api/v1/orgs/{org.id}/sso/domains",
        headers=_hdrs(admin_key),
        json={"domain": "example.org"},
    )

    resp = await client.get(
        f"/api/v1/orgs/{org.id}/sso/domains",
        headers=_hdrs(admin_key),
    )
    assert resp.status_code == 200
    body = resp.json()
    assert len(body) == 2
    domains = {d["domain"] for d in body}
    assert domains == {"acme.com", "example.org"}


@pytest.mark.asyncio
async def test_delete_domain(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    """DELETE /domains/{id} removes the verification request."""
    admin, admin_key = await _make_user(db_session, "admin")
    org = await _make_org(db_session, admin)

    r1 = await client.post(
        f"/api/v1/orgs/{org.id}/sso/domains",
        headers=_hdrs(admin_key),
        json={"domain": "acme.com"},
    )
    dv_id = r1.json()["id"]

    resp = await client.delete(
        f"/api/v1/orgs/{org.id}/sso/domains/{dv_id}",
        headers=_hdrs(admin_key),
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["deleted"] is True


# ---------------------------------------------------------------------------
# C. Authorization
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_non_member_404(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    """Cross-org isolation: a non-member of the org gets 404."""
    admin, _ = await _make_user(db_session, "admin")
    org = await _make_org(db_session, admin)
    eve, eve_key = await _make_user(db_session, "eve")

    resp = await client.get(
        f"/api/v1/orgs/{org.id}/sso/provider",
        headers=_hdrs(eve_key),
    )
    assert resp.status_code == 404


@pytest.mark.asyncio
async def test_member_not_admin_403(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    """A plain member (not admin/owner) gets 403."""
    admin, _ = await _make_user(db_session, "admin")
    org = await _make_org(db_session, admin)
    bob, bob_key = await _make_user(db_session, "bob")
    db_session.add(OrgMember(org_id=org.id, user_id=bob.id, role="member"))
    await db_session.commit()

    resp = await client.get(
        f"/api/v1/orgs/{org.id}/sso/provider",
        headers=_hdrs(bob_key),
    )
    assert resp.status_code == 403


@pytest.mark.asyncio
async def test_owner_allowed(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    """Owner can access SSO admin routes."""
    owner, owner_key = await _make_user(db_session, "owner")
    org = await _make_org(db_session, owner, owner=owner)  # owner is both admin and owner

    with patch(
        "sessionfs.server.routes.sso_admin.oidc_fetch_json",
        new=AsyncMock(side_effect=_mock_oidc_fetch_json),
    ):
        resp = await client.post(
            f"/api/v1/orgs/{org.id}/sso/provider",
            headers=_hdrs(owner_key),
            json={
                "display_name": "Owner's IdP",
                "issuer": "https://owner.example.com",
                "client_id": "client-owner",
                "client_secret_ref": "env:SFS_OIDC_CLIENT_SECRET_OWNER_SECRET",
                "allowed_scopes": ["openid"],
            },
        )
    assert resp.status_code == 200, resp.text


@pytest.mark.asyncio
async def test_admin_allowed(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    """Admin (non-owner) can access SSO admin routes."""
    owner, _ = await _make_user(db_session, "owner")
    org = await _make_org(db_session, owner, owner=owner)
    admin, admin_key = await _make_user(db_session, "admin2")
    db_session.add(OrgMember(org_id=org.id, user_id=admin.id, role="admin"))
    await db_session.commit()

    with patch(
        "sessionfs.server.routes.sso_admin.oidc_fetch_json",
        new=AsyncMock(side_effect=_mock_oidc_fetch_json),
    ):
        resp = await client.post(
            f"/api/v1/orgs/{org.id}/sso/provider",
            headers=_hdrs(admin_key),
            json={
                "display_name": "Admin's IdP",
                "issuer": "https://admin.example.com",
                "client_id": "client-admin",
                "client_secret_ref": "env:SFS_OIDC_CLIENT_SECRET_SECRET",
                "allowed_scopes": ["openid"],
            },
        )
    assert resp.status_code == 200, resp.text


# ---------------------------------------------------------------------------
# D. client_secret_ref scheme validation
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_patch_rejects_plaintext_secret_ref(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    """PATCH also rejects plaintext-looking secret_refs."""
    admin, admin_key = await _make_user(db_session, "admin")
    org = await _make_org(db_session, admin)

    with patch(
        "sessionfs.server.routes.sso_admin.oidc_fetch_json",
        new=AsyncMock(side_effect=_mock_oidc_fetch_json),
    ):
        await client.post(
            f"/api/v1/orgs/{org.id}/sso/provider",
            headers=_hdrs(admin_key),
            json={
                "display_name": "Test",
                "issuer": "https://test.example.com",
                "client_id": "c1",
                "client_secret_ref": "env:SFS_OIDC_CLIENT_SECRET_SECRET",
                "allowed_scopes": ["openid"],
            },
        )

    resp = await client.patch(
        f"/api/v1/orgs/{org.id}/sso/provider",
        headers=_hdrs(admin_key),
        json={"client_secret_ref": "this-looks-like-a-raw-secret"},
    )
    assert resp.status_code == 422, resp.text


@pytest.mark.asyncio
async def test_env_ref_allowed(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    """env:VAR_NAME is a valid secret_ref scheme."""
    admin, admin_key = await _make_user(db_session, "admin")
    org = await _make_org(db_session, admin)

    with patch(
        "sessionfs.server.routes.sso_admin.oidc_fetch_json",
        new=AsyncMock(side_effect=_mock_oidc_fetch_json),
    ):
        resp = await client.post(
            f"/api/v1/orgs/{org.id}/sso/provider",
            headers=_hdrs(admin_key),
            json={
                "display_name": "Test",
                "issuer": "https://test.example.com",
                "client_id": "c1",
                "client_secret_ref": "env:SFS_OIDC_CLIENT_SECRET_MY_OIDC_SECRET",
                "allowed_scopes": ["openid"],
            },
        )
    assert resp.status_code == 200, resp.text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "ref",
    [
        "env:SFS_GITHUB_APP_PRIVATE_KEY",
        "env:SFS_VERIFICATION_SECRET",
        "env:SFS_DATABASE_URL",
        "env:DATABASE_URL",
        "env:HOME",
        "env:SFS_OIDC_CLIENT_SECRET_",
        "env:sfs_oidc_client_secret_okta",
    ],
)
async def test_env_ref_naming_a_server_secret_is_refused(
    client: AsyncClient, db_session: AsyncSession, ref: str
) -> None:
    """An org admin can't point the client secret at the server's own env."""
    admin, admin_key = await _make_user(db_session, "admin")
    org = await _make_org(db_session, admin)

    with patch(
        "sessionfs.server.routes.sso_admin.oidc_fetch_json",
        new=AsyncMock(side_effect=_mock_oidc_fetch_json),
    ):
        resp = await client.post(
            f"/api/v1/orgs/{org.id}/sso/provider",
            headers=_hdrs(admin_key),
            json={
                "display_name": "Test",
                "issuer": "https://test.example.com",
                "client_id": "c1",
                "client_secret_ref": ref,
                "allowed_scopes": ["openid"],
            },
        )
    assert resp.status_code == 422, resp.text
    assert "SFS_OIDC_CLIENT_SECRET_" in resp.text


@pytest.mark.asyncio
async def test_env_ref_operator_allowlist(
    client: AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An operator can allow an existing variable name explicitly."""
    monkeypatch.setenv("SFS_OIDC_SECRET_ENV_ALLOWLIST", "OKTA_SMOKE_SECRET, OTHER")
    admin, admin_key = await _make_user(db_session, "admin")
    org = await _make_org(db_session, admin)

    with patch(
        "sessionfs.server.routes.sso_admin.oidc_fetch_json",
        new=AsyncMock(side_effect=_mock_oidc_fetch_json),
    ):
        resp = await client.post(
            f"/api/v1/orgs/{org.id}/sso/provider",
            headers=_hdrs(admin_key),
            json={
                "display_name": "Test",
                "issuer": "https://test.example.com",
                "client_id": "c1",
                "client_secret_ref": "env:OKTA_SMOKE_SECRET",
                "allowed_scopes": ["openid"],
            },
        )
    assert resp.status_code == 200, resp.text


def test_resolve_refuses_a_stored_disallowed_env_ref(monkeypatch: pytest.MonkeyPatch) -> None:
    """A ref saved before the rule existed is refused at login, without
    naming the variable or reading its value."""
    from fastapi import HTTPException

    from sessionfs.server.routes.auth_sso import _resolve_client_secret

    monkeypatch.setenv("SFS_VERIFICATION_SECRET", "do-not-send")
    with pytest.raises(HTTPException) as exc:
        _resolve_client_secret("env:SFS_VERIFICATION_SECRET")
    assert "SFS_VERIFICATION_SECRET" not in str(exc.value.detail)
    assert "do-not-send" not in str(exc.value.detail)

    monkeypatch.delenv("SFS_OIDC_CLIENT_SECRET_MISSING", raising=False)
    with pytest.raises(HTTPException) as exc:
        _resolve_client_secret("env:SFS_OIDC_CLIENT_SECRET_MISSING")
    assert "MISSING" not in str(exc.value.detail)

    monkeypatch.setenv("SFS_OIDC_CLIENT_SECRET_OKTA", "idp-secret")
    assert _resolve_client_secret("env:SFS_OIDC_CLIENT_SECRET_OKTA") == "idp-secret"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "ref",
    [
        "k8s:default/oidc-secret/client-secret",
        "projects/my-project/secrets/oidc-secret/versions/latest",
    ],
)
async def test_unresolved_ref_schemes_refused_on_save(
    client: AsyncClient, db_session: AsyncSession, ref: str
) -> None:
    """Shield-SR M3: k8s: and projects/ refs were never resolved (the ref
    string itself went to the IdP as the secret), so create and PATCH both
    refuse them with a clear env:-only message."""
    admin, admin_key = await _make_user(db_session, "admin")
    org = await _make_org(db_session, admin)

    with patch(
        "sessionfs.server.routes.sso_admin.oidc_fetch_json",
        new=AsyncMock(side_effect=_mock_oidc_fetch_json),
    ):
        resp = await client.post(
            f"/api/v1/orgs/{org.id}/sso/provider",
            headers=_hdrs(admin_key),
            json={
                "display_name": "Test",
                "issuer": "https://test.example.com",
                "client_id": "c1",
                "client_secret_ref": ref,
                "allowed_scopes": ["openid"],
            },
        )
        assert resp.status_code == 422, resp.text
        assert "Only env: references are supported" in resp.text

        ok = await client.post(
            f"/api/v1/orgs/{org.id}/sso/provider",
            headers=_hdrs(admin_key),
            json={
                "display_name": "Test",
                "issuer": "https://test.example.com",
                "client_id": "c1",
                "client_secret_ref": "env:SFS_OIDC_CLIENT_SECRET_SECRET",
                "allowed_scopes": ["openid"],
            },
        )
        assert ok.status_code == 200, ok.text
        patched = await client.patch(
            f"/api/v1/orgs/{org.id}/sso/provider",
            headers=_hdrs(admin_key),
            json={"client_secret_ref": ref},
        )
    assert patched.status_code == 422, patched.text
    assert "Only env: references are supported" in patched.text


@pytest.mark.parametrize(
    "ref",
    [
        "k8s:default/oidc-secret/client-secret",
        "projects/my-project/secrets/oidc-secret/versions/latest",
    ],
)
def test_resolve_refuses_a_stored_unresolved_ref_scheme(ref: str) -> None:
    """A k8s: / projects/ ref stored before 0.34.7 is refused at login with
    a 500 that never echoes the ref, instead of being sent to the IdP."""
    from fastapi import HTTPException

    from sessionfs.server.routes.auth_sso import _resolve_client_secret

    with pytest.raises(HTTPException) as exc:
        _resolve_client_secret(ref, "org_aaaa")
    assert exc.value.status_code == 500
    assert ref not in str(exc.value.detail)
    assert "oidc-secret" not in str(exc.value.detail)


# ---------------------------------------------------------------------------
# E. Idempotent domain re-request
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_duplicate_pending_domain_returns_existing(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    """Requesting the same domain twice returns the existing pending row."""
    admin, admin_key = await _make_user(db_session, "admin")
    org = await _make_org(db_session, admin)

    r1 = await client.post(
        f"/api/v1/orgs/{org.id}/sso/domains",
        headers=_hdrs(admin_key),
        json={"domain": "acme.com"},
    )
    assert r1.status_code == 200
    dv1 = r1.json()

    r2 = await client.post(
        f"/api/v1/orgs/{org.id}/sso/domains",
        headers=_hdrs(admin_key),
        json={"domain": "acme.com"},
    )
    assert r2.status_code == 200
    dv2 = r2.json()
    assert dv2["id"] == dv1["id"]
    assert dv2["verification_token"] == dv1["verification_token"]


# ---------------------------------------------------------------------------
# _resolve_txt real implementation (the production DNS path is otherwise
# mocked away by the endpoint tests — exercise it directly here).
# ---------------------------------------------------------------------------


class _FakeTxtRdata:
    def __init__(self, chunks: list[bytes]) -> None:
        self.strings = chunks


@pytest.mark.asyncio
async def test_resolve_txt_decodes_and_concatenates_chunks():
    import sessionfs.server.routes.sso_admin as mod

    async def _fake_resolve(domain, rtype):
        assert rtype == "TXT"
        return [
            _FakeTxtRdata([b"sessionfs-verification=", b"abc123"]),
            _FakeTxtRdata([b"v=spf1 -all"]),
        ]

    with patch("dns.asyncresolver.resolve", side_effect=_fake_resolve):
        out = await mod._resolve_txt("example.com")
    assert "sessionfs-verification=abc123" in out
    assert "v=spf1 -all" in out


@pytest.mark.asyncio
async def test_resolve_txt_fails_closed_on_dns_error():
    import sessionfs.server.routes.sso_admin as mod

    async def _boom(domain, rtype):
        raise Exception("NXDOMAIN")

    with patch("dns.asyncresolver.resolve", side_effect=_boom):
        out = await mod._resolve_txt("nope.invalid")
    assert out == []


@pytest.mark.asyncio
async def test_env_ref_bound_to_the_calling_org(
    client: AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """On a shared server one org's admin can't name another org's secret."""
    from sessionfs.server.services.oidc_secret_ref import org_env_token

    monkeypatch.delenv("SFS_OIDC_SECRET_ENV_ALLOWLIST", raising=False)
    admin, admin_key = await _make_user(db_session, "admin")
    org = await _make_org(db_session, admin)
    own = f"env:SFS_OIDC_CLIENT_SECRET_{org_env_token(org.id)}_OKTA"
    foreign = "env:SFS_OIDC_CLIENT_SECRET_ORG_0123456789ABCDEF"

    def body(ref: str) -> dict:
        return {
            "display_name": "Test",
            "issuer": "https://test.example.com",
            "client_id": "c1",
            "client_secret_ref": ref,
            "allowed_scopes": ["openid"],
        }

    with patch(
        "sessionfs.server.routes.sso_admin.oidc_fetch_json",
        new=AsyncMock(side_effect=_mock_oidc_fetch_json),
    ):
        bad = await client.post(
            f"/api/v1/orgs/{org.id}/sso/provider", headers=_hdrs(admin_key), json=body(foreign)
        )
        assert bad.status_code == 422, bad.text
        assert org_env_token(org.id) in bad.text
        ok = await client.post(
            f"/api/v1/orgs/{org.id}/sso/provider", headers=_hdrs(admin_key), json=body(own)
        )
        assert ok.status_code == 200, ok.text


def test_resolve_binds_env_ref_to_the_provider_org(monkeypatch: pytest.MonkeyPatch) -> None:
    from fastapi import HTTPException

    from sessionfs.server.routes.auth_sso import _resolve_client_secret

    monkeypatch.delenv("SFS_OIDC_SECRET_ENV_ALLOWLIST", raising=False)
    monkeypatch.setenv("SFS_OIDC_CLIENT_SECRET_ORG_AAAA", "a-secret")
    assert _resolve_client_secret("env:SFS_OIDC_CLIENT_SECRET_ORG_AAAA", "org_aaaa") == "a-secret"
    with pytest.raises(HTTPException):
        _resolve_client_secret("env:SFS_OIDC_CLIENT_SECRET_ORG_AAAA", "org_bbbb")
    # A prefix of another org's token is not that org's token.
    with pytest.raises(HTTPException):
        _resolve_client_secret("env:SFS_OIDC_CLIENT_SECRET_ORG_AAAA", "org_aaa")


# ---------------------------------------------------------------------------
# Shield-SR N1: org-scoped SFS_OIDC_SECRET_ENV_ALLOWLIST entries
# ---------------------------------------------------------------------------


def test_org_scoped_allowlist_entry_only_for_that_org(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from sessionfs.server.services.oidc_secret_ref import env_ref_name_allowed

    monkeypatch.setenv(
        "SFS_OIDC_SECRET_ENV_ALLOWLIST",
        "org_aaaa:OKTA_A_SECRET, SHARED_SECRET, :EMPTY_ORG, org_bbbb:",
    )
    # Scoped: only org_aaaa may name it.
    assert env_ref_name_allowed("OKTA_A_SECRET", "org_aaaa") is True
    assert env_ref_name_allowed("OKTA_A_SECRET", "org_bbbb") is False
    # Plain entries stay install-wide.
    assert env_ref_name_allowed("SHARED_SECRET", "org_aaaa") is True
    assert env_ref_name_allowed("SHARED_SECRET", "org_bbbb") is True
    # A scoped entry is never also an install-wide name, and malformed
    # scoped entries grant nothing.
    assert env_ref_name_allowed("org_aaaa:OKTA_A_SECRET", "org_bbbb") is False
    assert env_ref_name_allowed("EMPTY_ORG", "org_bbbb") is False
    assert env_ref_name_allowed("org_bbbb", "org_bbbb") is False


def test_resolve_honours_org_scoped_allowlist(monkeypatch: pytest.MonkeyPatch) -> None:
    from fastapi import HTTPException

    from sessionfs.server.routes.auth_sso import _resolve_client_secret

    monkeypatch.setenv("SFS_OIDC_SECRET_ENV_ALLOWLIST", "org_aaaa:OKTA_A_SECRET")
    monkeypatch.setenv("OKTA_A_SECRET", "a-secret")
    assert _resolve_client_secret("env:OKTA_A_SECRET", "org_aaaa") == "a-secret"
    with pytest.raises(HTTPException) as exc:
        _resolve_client_secret("env:OKTA_A_SECRET", "org_bbbb")
    assert "OKTA_A_SECRET" not in str(exc.value.detail)
    assert "a-secret" not in str(exc.value.detail)


@pytest.mark.asyncio
async def test_org_scoped_allowlist_on_save(
    client: AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Saving a provider: the scoped name is accepted for its own org and
    refused for another org."""
    admin, admin_key = await _make_user(db_session, "admin")
    org = await _make_org(db_session, admin)
    other_admin, other_key = await _make_user(db_session, "admin-other")
    other = await _make_org(db_session, other_admin)
    monkeypatch.setenv("SFS_OIDC_SECRET_ENV_ALLOWLIST", f"{org.id}:OKTA_SCOPED_SECRET")

    def body() -> dict:
        return {
            "display_name": "Test",
            "issuer": "https://test.example.com",
            "client_id": "c1",
            "client_secret_ref": "env:OKTA_SCOPED_SECRET",
            "allowed_scopes": ["openid"],
        }

    with patch(
        "sessionfs.server.routes.sso_admin.oidc_fetch_json",
        new=AsyncMock(side_effect=_mock_oidc_fetch_json),
    ):
        refused = await client.post(
            f"/api/v1/orgs/{other.id}/sso/provider", headers=_hdrs(other_key), json=body()
        )
        assert refused.status_code == 422, refused.text
        ok = await client.post(
            f"/api/v1/orgs/{org.id}/sso/provider", headers=_hdrs(admin_key), json=body()
        )
        assert ok.status_code == 200, ok.text
