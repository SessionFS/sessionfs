"""Configurable session-helper settings and custom instructions.

Configuration lives in ``helper_configs`` (migration 095): one row per org and
one per user, apart from the key rows so deleting or rotating a key never
touches it. ``settings`` is JSON-as-Text holding only the keys the owner set
explicitly; ``effective_settings`` always returns a fully-resolved
``HelperModelSettings`` (defaults for anything unset).

The org row additionally carries ceilings (``ceiling_max_output_tokens``,
``ceiling_max_tool_steps`` and one per per-question limit) that cap the org's
own settings on the org-key path. A caller's personal key is governed solely by their own settings. The
validation bounds below are the absolute hard caps and apply on every path.

Instructions: which blocks apply to a turn is decided by
``applicable_instructions`` (see its docstring). Instructions are delimited in
the system prompt by ``<org-instructions>`` / ``<personal-instructions>`` tags;
saving text that contains those tags is refused, and the prompt builder also
neutralises any tag-like sequence (defence in depth).
"""

from __future__ import annotations

import json
import re
import unicodedata
from dataclasses import dataclass
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from sessionfs.server.db.models import HelperConfig, OrgMember, User
from sessionfs.server.helper.keys import ResolvedLLM

# Absolute hard caps (256..32000 output tokens, 1..20 tool rounds). They apply
# to every path — personal and org.
_HARD_MAX_OUTPUT_TOKENS = 32_000
_HARD_MAX_TOOL_STEPS = 20

# Per-question limits (GitHub #143).  ``max_tool_steps`` counts model ROUNDS,
# each of which may run several tool calls in parallel (8 rounds x 8 calls
# allowed 64 calls in one question), so the total number of tool calls is
# capped separately.
_HARD_MAX_TOOL_CALLS = 100
_HARD_MAX_TOOL_FAILURES = 10
# The limit is checked before running tools against roughly twice the first
# request (that request plus at least as much again), and the first request
# alone can reach ~46k tokens: fixed rules, instructions, group context, every
# tool schema and up to 24k tokens of history.  Below this floor a question
# could stop before running a single tool.
_MIN_INPUT_TOKENS = 100_000
# The API still accepts values down to the older 10,000 floor (narrowing it
# would break /api/v1 clients); anything below _MIN_INPUT_TOKENS is raised to
# it when saved and when read.
_ACCEPTED_MIN_INPUT_TOKENS = 10_000
_INPUT_TOKEN_KEYS = ("max_input_tokens", "ceiling_max_input_tokens")
_HARD_MAX_INPUT_TOKENS = 1_000_000
DEFAULT_MAX_TOOL_CALLS = 25
DEFAULT_MAX_CONSECUTIVE_TOOL_FAILURES = 3
DEFAULT_MAX_INPUT_TOKENS = 150_000

MAX_ORG_INSTRUCTIONS_CHARS = 4000
MAX_PERSONAL_INSTRUCTIONS_CHARS = 2000

# Strict ints: a JSON ``true`` is not a token count.
OutputTokens = Annotated[int, Field(strict=True, ge=256, le=_HARD_MAX_OUTPUT_TOKENS)]
ToolSteps = Annotated[int, Field(strict=True, ge=1, le=_HARD_MAX_TOOL_STEPS)]
ToolCalls = Annotated[int, Field(strict=True, ge=1, le=_HARD_MAX_TOOL_CALLS)]
ToolFailures = Annotated[int, Field(strict=True, ge=1, le=_HARD_MAX_TOOL_FAILURES)]
InputTokens = Annotated[
    int, Field(strict=True, ge=_ACCEPTED_MIN_INPUT_TOKENS, le=_HARD_MAX_INPUT_TOKENS)
]
Temperature = Annotated[float, Field(ge=0, le=2)]
TopP = Annotated[float, Field(ge=0, le=1)]
ReasoningEffort = Literal["off", "low", "medium", "high"]
AnswerStyle = Literal["concise", "detailed"]
# ``strict``: answers name the tool results each factual sentence relies on
# and sentences without a source are flagged; ``off``: the older
# marker-only checks.
Grounding = Literal["strict", "off"]

# Each ceiling caps the setting named after it (``ceiling_<field>``).
_CEILING_FIELDS = (
    "ceiling_max_output_tokens",
    "ceiling_max_tool_steps",
    "ceiling_max_tool_calls",
    "ceiling_max_consecutive_tool_failures",
    "ceiling_max_input_tokens",
)


class HelperModelSettings(BaseModel):
    """Sampling / loop settings for one helper turn, fully resolved.

    ``temperature`` defaults to ``0`` (deterministic); ``None`` means "let the
    provider pick". ``top_p`` / ``reasoning_effort`` default to ``None`` (not
    sent). ``max_tool_steps`` counts tool ROUNDS: the model can always answer
    after its last allowed round.

    Per-question limits: ``max_tool_calls`` caps the tool calls one question
    may run across every round, ``max_consecutive_tool_failures`` stops the
    question after that many failed tool calls in a row, and
    ``max_input_tokens`` caps the input tokens summed over every model call
    of one question.
    """

    model_config = ConfigDict(extra="ignore")

    max_output_tokens: OutputTokens = 4096
    temperature: Temperature | None = 0
    top_p: TopP | None = None
    max_tool_steps: ToolSteps = 8
    reasoning_effort: ReasoningEffort | None = None
    answer_style: AnswerStyle = "concise"
    grounding: Grounding = "strict"
    max_tool_calls: ToolCalls = DEFAULT_MAX_TOOL_CALLS
    max_consecutive_tool_failures: ToolFailures = DEFAULT_MAX_CONSECUTIVE_TOOL_FAILURES
    max_input_tokens: InputTokens = DEFAULT_MAX_INPUT_TOKENS


class OrgHelperSettings(HelperModelSettings):
    """Org helper settings: the model settings plus the org-only ceilings."""

    ceiling_max_output_tokens: OutputTokens | None = None
    ceiling_max_tool_steps: ToolSteps | None = None
    ceiling_max_tool_calls: ToolCalls | None = None
    ceiling_max_consecutive_tool_failures: ToolFailures | None = None
    ceiling_max_input_tokens: InputTokens | None = None


class HelperSettingsPatch(BaseModel):
    """A partial settings update: omitted keys keep their stored value.

    An explicit ``null`` resets a key: ``max_output_tokens``,
    ``max_tool_steps``, ``answer_style``, ``grounding`` and the per-question
    limits go back to their defaults; for
    ``temperature``, ``top_p`` and ``reasoning_effort`` ``null`` is itself the
    value (provider default / not sent).
    """

    model_config = ConfigDict(extra="forbid")

    max_output_tokens: OutputTokens | None = None
    temperature: Temperature | None = None
    top_p: TopP | None = None
    max_tool_steps: ToolSteps | None = None
    reasoning_effort: ReasoningEffort | None = None
    answer_style: AnswerStyle | None = None
    grounding: Grounding | None = None
    max_tool_calls: ToolCalls | None = None
    max_consecutive_tool_failures: ToolFailures | None = None
    max_input_tokens: InputTokens | None = None


class OrgHelperSettingsPatch(HelperSettingsPatch):
    """Org partial update; ``null`` on a ceiling removes the ceiling."""

    ceiling_max_output_tokens: OutputTokens | None = None
    ceiling_max_tool_steps: ToolSteps | None = None
    ceiling_max_tool_calls: ToolCalls | None = None
    ceiling_max_consecutive_tool_failures: ToolFailures | None = None
    ceiling_max_input_tokens: InputTokens | None = None


# Keys whose ``None`` is a meaningful stored value (rather than "reset").
_NULLABLE_VALUE_KEYS = frozenset(
    {"temperature", "top_p", "reasoning_effort", *_CEILING_FIELDS}
)


def loads_settings(raw: str | None, *, as_stored: bool = False) -> dict[str, Any]:
    """The stored explicit-settings dict (malformed JSON reads as empty).

    Input limits saved under the older, lower floor read as the current
    floor, so neither the read views nor a later merge-and-validate on PUT
    fails on them. ``as_stored`` keeps them as saved (audit snapshots).
    """
    if not raw:
        return {}
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    if not isinstance(value, dict):
        return {}
    return value if as_stored else _raise_input_floor(value)


def _raise_input_floor(settings: dict[str, Any]) -> dict[str, Any]:
    for key in _INPUT_TOKEN_KEYS:
        limit = settings.get(key)
        if type(limit) is int and limit < _MIN_INPUT_TOKENS:
            settings[key] = _MIN_INPUT_TOKENS
    return settings


def merge_settings(stored: dict[str, Any], patch: HelperSettingsPatch) -> dict[str, Any]:
    """Merge a partial update into the stored explicit settings, per key."""
    merged = dict(stored)
    for key in patch.model_fields_set:
        value = getattr(patch, key)
        if value is None and key not in _NULLABLE_VALUE_KEYS:
            merged.pop(key, None)
        else:
            merged[key] = value
    return _raise_input_floor(merged)


async def load_org_config(db: AsyncSession, org_id: str | None) -> HelperConfig | None:
    if not org_id:
        return None
    return (
        await db.execute(select(HelperConfig).where(HelperConfig.org_id == org_id))
    ).scalar_one_or_none()


async def load_user_config(db: AsyncSession, user_id: str) -> HelperConfig | None:
    return (
        await db.execute(select(HelperConfig).where(HelperConfig.user_id == user_id))
    ).scalar_one_or_none()


def _settings_of(config: HelperConfig | None) -> dict[str, Any]:
    return loads_settings(config.settings if config is not None else None)


def org_settings_view(config: HelperConfig | None) -> OrgHelperSettings:
    """The org's stored settings with defaults filled in."""
    return OrgHelperSettings.model_validate(_settings_of(config))


def user_settings_view(config: HelperConfig | None) -> HelperModelSettings:
    """The caller's stored settings with defaults filled in."""
    return HelperModelSettings.model_validate(_settings_of(config))


def org_effective(config: HelperConfig | None) -> HelperModelSettings:
    """Org settings capped by the org's own ceilings."""
    org = org_settings_view(config)
    for ceiling_field in _CEILING_FIELDS:
        ceiling = getattr(org, ceiling_field)
        if ceiling is not None:
            field = ceiling_field.removeprefix("ceiling_")
            setattr(org, field, min(getattr(org, field), ceiling))
    return HelperModelSettings(**org.model_dump(exclude=set(_CEILING_FIELDS)))


def effective_settings(
    resolved_key: ResolvedLLM,
    org_config: HelperConfig | None,
    user_config: HelperConfig | None,
) -> HelperModelSettings:
    """Resolve the effective helper settings for a turn.

    A user-key turn uses the caller's personal settings. An org-key turn uses
    the key org's settings, capped by that org's ceilings. The validation
    bounds are the absolute hard caps on every path.
    """
    if resolved_key.key_source == "user":
        return user_settings_view(user_config)
    return org_effective(org_config)


# ---------------------------------------------------------------------------
# Instructions
# ---------------------------------------------------------------------------

# Anything that looks like one of the prompt's delimiter tags, opening or
# closing, with any spacing / case / attributes.
# Linear patterns (they also run over uploaded transcripts and chat
# threads): no two whitespace quantifiers compete, the tail is bounded and
# stops at the next ``<``, and an unclosed tag start is defanged too.
_DELIMITER_RE = re.compile(
    r"<\s*(?:/\s*)?(?:org|personal)[\s_-]*instructions\b[^<>]{0,256}>?", re.IGNORECASE
)


# The helper's ``<group-context>`` block delimiter.  Kept separate from the
# instruction delimiters above: instruction text rejects those tags outright,
# while compiled group context is neutralised in place.
_GROUP_CONTEXT_DELIMITER_RE = re.compile(
    r"<\s*(?:/\s*)?group[\s_-]*context\b[^<>]{0,256}>?", re.IGNORECASE
)


def _fold_tag_text(text: str) -> str:
    """NFKC-fold then strip Unicode format (Cf) characters before matching.

    Fullwidth ``＜/group-context＞`` folds to ``</group-context>`` and a
    zero-width space injected between the words no longer breaks the run, so
    delimiter tags hidden with either trick are still defanged.
    """
    folded = unicodedata.normalize("NFKC", text or "")
    return "".join(ch for ch in folded if unicodedata.category(ch) != "Cf")


def contains_delimiter(text: str) -> bool:
    return bool(_DELIMITER_RE.search(text))


def _defang(pattern: re.Pattern[str], text: str) -> str:
    # Fold only to find hidden tags: text without one is returned exactly as
    # written, so non-ASCII instructions (ZWNJ, superscripts, ligatures) reach
    # the model unchanged.
    folded = _fold_tag_text(text)
    if not pattern.search(folded):
        return text or ""
    return pattern.sub("[tag removed]", folded)


def neutralize_delimiters(text: str) -> str:
    """Defang delimiter-like tags so instruction text can't close its block."""
    return _defang(_DELIMITER_RE, text)


def neutralize_group_context_delimiters(text: str) -> str:
    """Defang ``<group-context>`` tags so compiled text can't close its block."""
    return _defang(_GROUP_CONTEXT_DELIMITER_RE, text)


@dataclass(frozen=True)
class ApplicableInstructions:
    org: tuple[str, ...] = ()
    personal: str | None = None


async def _is_member(db: AsyncSession, user_id: str, org_id: str) -> bool:
    row = (
        await db.execute(
            select(OrgMember.id).where(
                OrgMember.org_id == org_id, OrgMember.user_id == user_id
            )
        )
    ).first()
    return row is not None


async def applicable_instructions(
    db: AsyncSession,
    user: User,
    resolved: ResolvedLLM,
    scope_org_id: str | None,
    user_config: HelperConfig | None = None,
) -> ApplicableInstructions:
    """Which custom instructions apply to a turn.

    - Org instructions apply from the org whose key the turn uses, and from
      the org that owns the conversation's scope (its project, or the
      sessions' projects), whichever key is used. The same org is applied
      once.
    - Instructions from an org the caller is not an active member of are
      never applied.
    - The caller's personal instructions always apply, after the org block.
    """
    candidates: list[str] = []
    if resolved.key_source == "org" and resolved.key_org_id:
        candidates.append(resolved.key_org_id)
    if scope_org_id and scope_org_id not in candidates:
        candidates.append(scope_org_id)

    org_texts: list[str] = []
    for org_id in candidates:
        if not await _is_member(db, user.id, org_id):
            continue
        config = await load_org_config(db, org_id)
        if config is not None and config.instructions:
            org_texts.append(config.instructions)

    if user_config is None:
        user_config = await load_user_config(db, user.id)
    personal = user_config.instructions if user_config is not None else None
    return ApplicableInstructions(org=tuple(org_texts), personal=personal or None)
