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
  separated), for installs that already use another name. An entry
  ``org_<id>:NAME`` lets only that org name ``NAME``; a plain ``NAME`` entry
  lets EVERY org on the install name it, so plain entries are for
  single-company installs, not shared servers.

Only ``env:`` refs are supported. ``k8s:`` and ``projects/`` (Secret Manager)
refs were once accepted on save but never resolved: the server sent the ref
string itself to the provider as the client secret. They are refused on save
and at login (``UNSUPPORTED_REF_PREFIXES``).

Checked when a provider is saved and again every time the secret is resolved,
so a ref stored before this rule existed can't be used either.
"""

from __future__ import annotations

import os
import re

ENV_PREFIX = "env:"
_DEFAULT_ENV_NAME_RE = re.compile(r"^SFS_OIDC_CLIENT_SECRET_[A-Z0-9_]{1,64}$")
_ALLOWLIST_ENV = "SFS_OIDC_SECRET_ENV_ALLOWLIST"

# Ref schemes that used to pass the save check but were never resolved.
UNSUPPORTED_REF_PREFIXES: tuple[str, ...] = ("k8s:", "projects/")

SECRET_REF_SCHEME_RULE = (
    "client_secret_ref must be an env: reference "
    "(env:SFS_OIDC_CLIENT_SECRET_<NAME>). Only env: references are supported; "
    "k8s: and projects/ references are not. Never send a plaintext secret."
)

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


def _operator_allowlist() -> tuple[frozenset[str], frozenset[tuple[str, str]]]:
    """(install-wide names, (org_id, name) pairs) from the operator's list.

    ``org_<id>:NAME`` is org-scoped; anything else without a ``:`` is an
    install-wide name. A malformed scoped entry (empty org or name) is
    ignored rather than widened to install-wide."""
    raw = os.environ.get(_ALLOWLIST_ENV, "")
    names: set[str] = set()
    scoped: set[tuple[str, str]] = set()
    for entry in raw.split(","):
        entry = entry.strip()
        if not entry:
            continue
        if ":" in entry:
            org_part, _, name_part = entry.partition(":")
            org_part, name_part = org_part.strip(), name_part.strip()
            if org_part and name_part:
                scoped.add((org_part, name_part))
            continue
        names.add(entry)
    return frozenset(names), frozenset(scoped)


def env_ref_name_allowed(name: str, org_id: str | None = None) -> bool:
    """True if an ``env:`` client secret ref (of ``org_id``'s provider, when
    given) may name ``name``.

    ``org_id=None`` is only the shape pre-check on the request model: an
    org-scoped allowlist name passes there, and the route re-checks it with
    the real org before saving (as login does before resolving)."""
    names, scoped = _operator_allowlist()
    if name in names:
        return True
    if org_id is None:
        if any(n == name for _, n in scoped):
            return True
    elif (org_id, name) in scoped:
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


def ref_scheme_supported(ref: str) -> bool:
    """True only for an ``env:`` ref (the one scheme the server resolves)."""
    return ref.startswith(ENV_PREFIX)


def ref_scheme_unsupported(ref: str) -> bool:
    """True for a ``k8s:`` / ``projects/`` ref, which is never resolved."""
    return ref.startswith(UNSUPPORTED_REF_PREFIXES)
