"""Branch-name validation shared by the server and the review runner.

Deliberately stricter than ``git check-ref-format``: only the characters
real branch names use, so a stored name can be put into a refspec
(``+refs/heads/<name>:…``) without any quoting concerns.
"""

from __future__ import annotations

import re

_BRANCH_RE = re.compile(r"^[A-Za-z0-9._/-]{1,200}$")


def valid_branch_name(name: object) -> bool:
    """A conservative branch name (the part after ``refs/heads/``)."""
    if not isinstance(name, str) or not _BRANCH_RE.match(name):
        return False
    if name.startswith(("-", "/", ".")) or name.endswith(("/", ".", ".lock")):
        return False
    return not any(bad in name for bad in ("..", "//", "/.", "@{"))


def clean_branch_name(value: object) -> str | None:
    """``value`` stripped (and a leading ``refs/heads/`` dropped) when it is a
    valid branch name, else None."""
    if not isinstance(value, str):
        return None
    value = value.strip()
    if value.startswith("refs/heads/"):
        value = value[len("refs/heads/"):]
    return value if valid_branch_name(value) else None
