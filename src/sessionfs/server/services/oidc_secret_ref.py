"""Which environment variables an SSO provider's ``client_secret_ref`` may name.

An org admin configures ``client_secret_ref`` and the server sends the value it
resolves to the provider's token endpoint, a host the admin chooses. An
``env:`` ref that could name any variable would let an admin send the API's own
secrets (database URL, signing keys, GitHub App key) to a server they control.
So an ``env:`` ref may only name a variable meant for this purpose:

- ``SFS_OIDC_CLIENT_SECRET_<NAME>`` (``<NAME>`` is 1-64 of ``A-Z 0-9 _``),
  and when the org is known, ``<NAME>`` must start with that org's own token
  (``org_9e39b81833e6fdd5`` → ``ORG_9E39B81833E6FDD5``), so one org's admin
  can't name another org's client secret on a shared server; or
- a name the operator lists in ``SFS_OIDC_SECRET_ENV_ALLOWLIST`` (comma
  separated exact names), for installs that already use another name.

Checked when a provider is saved and again every time the secret is resolved,
so a ref stored before this rule existed can't be used either.
"""

from __future__ import annotations

import os
import re

ENV_PREFIX = "env:"
_DEFAULT_ENV_NAME_RE = re.compile(r"^SFS_OIDC_CLIENT_SECRET_[A-Z0-9_]{1,64}$")
_ALLOWLIST_ENV = "SFS_OIDC_SECRET_ENV_ALLOWLIST"

ENV_REF_RULE = (
    "An env: client secret reference must name a variable called "
    "SFS_OIDC_CLIENT_SECRET_<NAME> (letters, digits and underscores), or one "
    "your operator lists in SFS_OIDC_SECRET_ENV_ALLOWLIST."
)


def org_env_token(org_id: str) -> str:
    """The org's token in a client secret variable name."""
    return re.sub(r"[^A-Z0-9]", "_", org_id.upper())


def org_env_ref_rule(org_id: str) -> str:
    return (
        "An env: client secret reference must name a variable called "
        f"SFS_OIDC_CLIENT_SECRET_{org_env_token(org_id)} (optionally followed "
        "by _ and more letters, digits or underscores), or one your operator "
        "lists in SFS_OIDC_SECRET_ENV_ALLOWLIST."
    )


def _operator_allowlist() -> frozenset[str]:
    raw = os.environ.get(_ALLOWLIST_ENV, "")
    return frozenset(n.strip() for n in raw.split(",") if n.strip())


def env_ref_name_allowed(name: str, org_id: str | None = None) -> bool:
    """True if an ``env:`` client secret ref (of ``org_id``'s provider, when
    given) may name ``name``."""
    if name in _operator_allowlist():
        return True
    if not _DEFAULT_ENV_NAME_RE.fullmatch(name):
        return False
    if org_id is None:
        return True
    base = f"SFS_OIDC_CLIENT_SECRET_{org_env_token(org_id)}"
    return name == base or name.startswith(base + "_")


def env_ref_allowed(ref: str, org_id: str | None = None) -> bool:
    """True unless ``ref`` is an ``env:`` ref naming a variable it may not."""
    if not ref.startswith(ENV_PREFIX):
        return True
    return env_ref_name_allowed(ref[len(ENV_PREFIX):], org_id)
