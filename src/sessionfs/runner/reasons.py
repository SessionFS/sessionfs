"""Plain sentences for the review runner's and server's reason codes.

Must match ``REASON_TEXT`` in dashboard/src/reviews/reviewModel.ts word for
word (tests/unit/test_runner_loop.py checks it), so the terminal and the
dashboard say the same thing. Unknown codes get a generic sentence; the raw
code is never shown.
"""

from __future__ import annotations

import re

REASON_TEXT: dict[str, str] = {
    "incomplete": "the review didn't cover the whole change",
    "expired": "no runner finished it in time",
    "repo_source_missing": "your runner has no repository set up for this project",
    "head_unavailable": "your runner couldn't fetch the pull request's latest commit",
    "base_unavailable": "your runner couldn't fetch the base commit",
    "base_unknown": "the pull request's base branch isn't known, so only the last commit was reviewed",
    "merge_base_unknown": "the base branch's shared history couldn't be found, so the change was compared with the base directly",
    "invalid_head_sha": "the pull request's latest commit couldn't be read",
    "invalid_base_sha": "the base commit couldn't be read",
    "invalid_base_ref": "the base branch name couldn't be used",
    "invalid_source": "your runner's repository address isn't one it can use",
    "git_failed": "git failed on your runner",
    "git_timeout": "git took too long on your runner",
    "git_unavailable": "git isn't installed on your runner",
    "git_too_old": "git on your runner is too old",
    "prepare_timeout": "fetching the commits took too long on your runner",
    "cancelled": "your runner lost its claim on the review",
    "server_too_old": "SessionFS needs to be updated (0.34.0 or newer) for the runner to review",
    "dlp_blocked": "your data protection policy blocked something in the change, so nothing was sent to the model",
    "dlp_policy_incomplete": "your data protection policy couldn't be applied in full, so nothing was sent to the model",
    "dlp_timeout": "the data protection check took too long, so nothing more was sent to the model",
    "model_error": "the model call failed",
    "malformed_output": "the model's answer wasn't a usable review",
    "budget_tokens": "the review reached its token budget",
    "budget_seconds": "the review reached its time budget",
    "finish_rejected": "SessionFS refused the findings",
    "runner_error": "your runner hit an unexpected error",
}

GENERIC = "something went wrong on your runner"
_CODE_RE = re.compile(r"^([a-z][a-z_]*)(?::|$)")


def reason_text(code: str | None) -> str | None:
    """A plain sentence for a reason code; never the raw code."""
    if not code:
        return None
    key = code.split(":", 1)[0].strip()
    return REASON_TEXT.get(key, GENERIC)


def _capitalize(text: str) -> str:
    return text[:1].upper() + text[1:]


def coverage_reason_text(reason: str | None) -> str | None:
    """The coverage note with any "code: detail" part turned into a sentence."""
    if not reason:
        return None
    parts = []
    for part in reason.split("; "):
        m = _CODE_RE.match(part.strip())
        if m and m.group(1) in REASON_TEXT:
            parts.append(_capitalize(REASON_TEXT[m.group(1)]))
        else:
            parts.append(part)
    return "; ".join(parts)
