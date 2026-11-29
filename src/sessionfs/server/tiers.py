"""Tier definitions and feature gating."""

from __future__ import annotations

from enum import Enum


class Tier(str, Enum):
    FREE = "free"
    STARTER = "starter"
    PRO = "pro"
    TEAM = "team"
    ENTERPRISE = "enterprise"


TIER_ORDER = {
    Tier.FREE: 0,
    Tier.STARTER: 1,
    Tier.PRO: 2,
    Tier.TEAM: 3,
    Tier.ENTERPRISE: 4,
}

TIER_FEATURES: dict[Tier, dict] = {
    Tier.FREE: {
        # 0.29.10 — agents, tickets and agent runs are on every plan.
        "features": {"meetings", "agent_personas", "agent_tickets", "agent_runs", "review_requests"},
        "storage_bytes": 0,
        "description": "Capture + resume + local search only",
    },
    Tier.STARTER: {
        "features": {
            "cloud_sync",
            "mcp_local",
            "dashboard",
            "bookmarks_cloud",
            "aliases_cloud",
            "judge_manual",
            "summary_deterministic",
            "oidc_sso",
            "marketplace_access",
            "meetings",
            "agent_personas",
            "agent_tickets",
            "agent_runs",
            "review_requests",
        },
        "storage_bytes": 500 * 1024 * 1024,  # 500 MB
        "description": "Cloud sync + dashboard + manual judge",
    },
    Tier.PRO: {
        "features": {
            "cloud_sync",
            "autosync",
            "mcp_local",
            "mcp_remote",
            "dashboard",
            "bookmarks_cloud",
            "aliases_cloud",
            "judge_manual",
            "judge_auto",
            "auto_audit",
            "summary_deterministic",
            "summary_narrative",
            "handoff",
            "pr_comments",
            "mr_comments",
            "project_context",
            "dlp_secrets",
            "custom_base_url",
            "agent_personas",
            "agent_tickets",
            "agent_runs",
            "review_requests",
            "oidc_sso",
            "marketplace_access",
            "meetings",
        },
        "storage_bytes": 2 * 1024 * 1024 * 1024,  # 2 GB
        "description": "Everything including DLP and auto-audit",
    },
    Tier.TEAM: {
        "features": {
            "cloud_sync",
            "autosync",
            "mcp_local",
            "mcp_remote",
            "dashboard",
            "bookmarks_cloud",
            "aliases_cloud",
            "judge_manual",
            "judge_auto",
            "auto_audit",
            "summary_deterministic",
            "summary_narrative",
            "handoff",
            "pr_comments",
            "mr_comments",
            "project_context",
            "dlp_secrets",
            "custom_base_url",
            "team_management",
            "shared_storage_pool",
            "org_settings",
            "agent_personas",
            "agent_tickets",
            "agent_runs",
            "review_requests",
            # Review loops, merge checks and loop share links: Team+ on the
            # hosted cloud; the Community edition adds review_loop to its
            # keyless Pro floor (COMMUNITY_EDITION_FEATURES).
            "review_loop",
            # Workflow templates and release/deployment tracking (incl. per-org
            # delivery webhooks) stay Team+ in every edition.
            "workflow_templates",
            "release_tracking",
            # Evaluations + model/dataset lineage writes (GitHub #121/#122).
            "evaluations",
            "team_handoff",
            "oidc_sso",
            "marketplace_access",
            "team_skill_library",
            "project_groups",
            "meetings",
        },
        "storage_bytes": 1024 * 1024 * 1024,  # 1 GB per user
        "description": "Pro + team management",
    },
    Tier.ENTERPRISE: {
        "features": {
            "cloud_sync",
            "autosync",
            "mcp_local",
            "mcp_remote",
            "dashboard",
            "bookmarks_cloud",
            "aliases_cloud",
            "judge_manual",
            "judge_auto",
            "auto_audit",
            "summary_deterministic",
            "summary_narrative",
            "handoff",
            "pr_comments",
            "mr_comments",
            "project_context",
            "dlp_secrets",
            "custom_base_url",
            "team_management",
            "shared_storage_pool",
            "org_settings",
            "agent_personas",
            "agent_tickets",
            "agent_runs",
            "review_requests",
            # Review loops, merge checks and loop share links: Team+ on the
            # hosted cloud; the Community edition adds review_loop to its
            # keyless Pro floor (COMMUNITY_EDITION_FEATURES).
            "review_loop",
            # Workflow templates and release/deployment tracking (incl. per-org
            # delivery webhooks) stay Team+ in every edition.
            "workflow_templates",
            "release_tracking",
            # Evaluations + model/dataset lineage writes (GitHub #121/#122).
            "evaluations",
            "team_handoff",
            "dlp_hipaa",
            "security_dashboard",
            "policy_engine",
            "saml_sso",
            "oidc_sso",
            "compliance_exports",
            "audit_retention_6yr",
            "breach_notifications",
            "custom_patterns",
            "marketplace_access",
            "team_skill_library",
            "skills_policy",
            "session_helper",
            "jira_integration",
            "confluence_integration",
            "project_groups",
            "meetings",
            # 0.29.6 — approval policies (GitHub #123), Enterprise only.
            "approval_policies",
        },
        "storage_bytes": 0,  # Unlimited (self-hosted)
        "description": "Self-hosted + HIPAA + governance",
    },
}


# Features the Community edition adds on top of its keyless Pro floor
# (CEO 2026-11-29: the basic review loop is Community). The hosted cloud and
# licensed installs run the Enterprise edition, where Pro stays as listed.
COMMUNITY_EDITION_FEATURES = frozenset({"review_loop"})


def get_features_for_tier(tier: Tier | str) -> set[str]:
    """Get all features available for a tier.

    In the Community edition every resolved plan is Pro (tier_gate's keyless
    floor), and Pro also gets ``COMMUNITY_EDITION_FEATURES``.
    """
    features = _base_features_for_tier(tier)
    if features is not None and _is_pro(tier) and _community_edition():
        return features | COMMUNITY_EDITION_FEATURES
    return features if features is not None else set()


def _is_pro(tier: Tier | str) -> bool:
    return tier == Tier.PRO or tier == Tier.PRO.value


def _community_edition() -> bool:
    # Imported lazily: tier_gate imports this module at load time.
    from sessionfs.server.tier_gate import get_edition

    return get_edition() == "community"


def _base_features_for_tier(tier: Tier | str) -> set[str] | None:
    if isinstance(tier, str):
        try:
            tier = Tier(tier)
        except ValueError:
            # Handle legacy 'admin' tier — treat as enterprise
            if tier == "admin":
                tier = Tier.ENTERPRISE
            else:
                return None
    return set(TIER_FEATURES[tier]["features"])


# Tiers that get the paid per-session sync caps (every plan above Free).
SYNC_PAID_TIERS = frozenset({Tier.STARTER, Tier.PRO, Tier.TEAM, Tier.ENTERPRISE})


def get_storage_limit(tier: Tier | str) -> int:
    """Get storage limit in bytes for a tier."""
    if isinstance(tier, str):
        try:
            tier = Tier(tier)
        except ValueError:
            if tier == "admin":
                return 0  # Unlimited
            return 0
    return TIER_FEATURES[tier]["storage_bytes"]


def get_minimum_tier_for_feature(feature: str) -> str:
    """Return the lowest tier that includes a given feature."""
    for tier in (Tier.FREE, Tier.STARTER, Tier.PRO, Tier.TEAM, Tier.ENTERPRISE):
        if feature in TIER_FEATURES[tier]["features"]:
            return tier.value
    return "enterprise"


def format_bytes(n: int) -> str:
    """Human-readable byte count."""
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(n) < 1024:
            return f"{n:.1f} {unit}" if unit != "B" else f"{n} {unit}"
        n //= 1024
    return f"{n} PB"
