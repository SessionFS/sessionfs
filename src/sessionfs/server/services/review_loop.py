"""Review Loop rollups (Review Loop R3, Brief E2) — read-only service layer.

Three surfaces over agent-run findings (JSON), trusted verdict comments and
tickets, all pure reads over the existing 0.29.1 schema (no migration):

- ``loop_report``      — per review round: findings by harm, how many were
  known checklist classes vs. brand-new, how many were design-stage, and the
  tokens (and, for dollar-visible callers, dollars) the round cost.
- ``loop_insights``    — caught findings (harmful AND fixed), tokens/dollars
  per accepted change by month, and learning series per checklist class.
- ``ticket_story``     — an ordered event stream (brief → run → round →
  finding → fix → verdict → merge) for the ticket page.

Dollar figures mirror ``agent_spend``: only ``reported``/``estimated`` cost
bases contribute dollars, and the route decides whether to serialize them
(the service always computes them; the route drops the key for non-admins).
"""

from __future__ import annotations

import json
import math
from datetime import datetime, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from sqlalchemy import case, func, select
from sqlalchemy.orm import aliased
from sqlalchemy.ext.asyncio import AsyncSession

from sessionfs.server.db.models import (
    AgentRun,
    LoopChecklistItem,
    LoopFindingDismissal,
    MergeCheckPost,
    Deployment,
    PullRequest,
    Release,
    ReleasePr,
    ReleaseTicket,
    Ticket,
    TicketComment,
    TicketPrLink,
    WorkQueueItem,
)
from sessionfs.server.services.review_state import (
    VERDICT_CLEAN,
    compute_review_state,
    load_review_comments,
    load_trusted_review_comments_by_ticket,
)

# Same split as agent_spend: only reported/estimated cost bases have dollars.
_DOLLAR_COST_BASES: tuple[str, ...] = ("reported", "estimated")
_COST_USD_SCALE = 6  # Numeric(12, 6)


def _as_utc(dt: datetime) -> datetime:
    """Normalise a naive/aware datetime to an aware UTC one (SQLite drops tz)."""
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _iso(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    return _as_utc(dt).isoformat()


def _decode_findings(value: str | None) -> list[dict[str, Any]]:
    try:
        findings = json.loads(value) if value else []
        if not isinstance(findings, list):
            findings = []
    except (ValueError, TypeError):
        findings = []
    return [f for f in findings if isinstance(f, dict)]


def _total_tokens(run: AgentRun) -> int:
    return (
        (run.input_tokens or 0)
        + (run.output_tokens or 0)
        + (run.cache_read_tokens or 0)
        + (run.cache_write_tokens or 0)
    )


def _dollar_cost(run: AgentRun) -> Decimal:
    if run.cost_basis in _DOLLAR_COST_BASES and run.cost_usd is not None:
        return run.cost_usd
    return Decimal("0")


def _round_int(value: Any) -> int | None:
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


# ── trail / story / budget projection (Review Loop redesign, part B) ──

_IMPL_ROLES = ("implementer", "ui-implementer")
_REVIEWER_ROLES = ("reviewer", "design-reviewer", "security-reviewer")
_FINISHED_RUN_STATUSES = ("passed", "failed", "errored")
_ACTIVE_RUN_STATUSES = ("queued", "running")

_TRAIL_CAP = 50
_TOKEN_ROUND_UP = 10_000
_MONEY_ROUND_UP = Decimal("0.10")

_MONEY_PLACES = Decimal("0.000001")
_MONEY_CENT = Decimal("0.01")

_HARM_PHRASES = {
    "data-exposed": "that would expose data",
    "money-spent": "that would cost money",
    "wrong-actor": "that would let the wrong person in",
    "crash": "that would crash",
}

_NUMBER_WORDS = {
    0: "no",
    1: "one",
    2: "two",
    3: "three",
    4: "four",
    5: "five",
    6: "six",
    7: "seven",
    8: "eight",
    9: "nine",
    10: "ten",
    11: "eleven",
    12: "twelve",
    13: "thirteen",
    14: "fourteen",
    15: "fifteen",
    16: "sixteen",
    17: "seventeen",
    18: "eighteen",
    19: "nineteen",
}


def _money_str(value: Decimal) -> str:
    """Exact six-place decimal string for the trail's ``cost_usd``."""
    return format(value.quantize(_MONEY_PLACES), "f")


def _money_display(value: Decimal) -> str:
    """Human dollars (two places) for sentences and the story summary."""
    return format(value.quantize(_MONEY_CENT, rounding=ROUND_HALF_UP), "f")


def _short_sha(sha: str | None) -> str | None:
    if not sha:
        return None
    return sha[:7]


def _run_at(run: AgentRun) -> datetime:
    ts = run.occurred_at or run.created_at
    if ts is None:
        return datetime.min.replace(tzinfo=timezone.utc)
    return _as_utc(ts)


def _harm_phrase(harm: str | None) -> str | None:
    return _HARM_PHRASES.get(harm)


def _number_word(n: int) -> str:
    return _NUMBER_WORDS.get(n, str(n))


def _problem_finding(finding: Any) -> bool:
    """A finding counts as a "problem" for trail/outcome/projection when it
    carries a harm tag or is HIGH/CRITICAL (an untagged MEDIUM is not)."""
    if getattr(finding, "harm", None) is not None:
        return finding.harm != "none"
    return getattr(finding, "severity", None) in ("HIGH", "CRITICAL")


def _reviewer_run_totals(
    runs: list[AgentRun],
) -> tuple[dict[int, int], dict[int, Decimal]]:
    """Reviewer-role run tokens (and dollars), keyed by ``review_round``."""
    tokens_by_round: dict[int, int] = {}
    cost_by_round: dict[int, Decimal] = {}
    for run in runs:
        if (run.role or "").lower() in _REVIEWER_ROLES and run.review_round is not None:
            rnd = int(run.review_round)
            tokens_by_round[rnd] = tokens_by_round.get(rnd, 0) + _total_tokens(run)
            cost_by_round[rnd] = cost_by_round.get(rnd, Decimal("0")) + _dollar_cost(run)
    return tokens_by_round, cost_by_round


def _round_analysis(state: Any) -> tuple[dict[int, str], dict[int, list[Any]]]:
    """Per review round: outcome + the NEW problems that round raised.

    ``found_nothing`` is a trusted STRICT VERIFIED-CLEAN round (review_state's
    own trust rules, never the comment text alone). A round ``found_problems``
    when it raised at least one problem not raised in any earlier round.
    ``nothing_new`` is any other round (only repeats or low findings).
    """
    problems_by_round: dict[int, list[Any]] = {}
    for f in list(state.open_findings) + list(state.closed_findings):
        if _problem_finding(f):
            problems_by_round.setdefault(f.round, []).append(f)
    seen: set[tuple[str, str]] = set()
    outcomes: dict[int, str] = {}
    new_by_round: dict[int, list[Any]] = {}
    for rnd in state.rounds:
        if rnd.is_strict_verified_clean:
            outcomes[rnd.round] = "found_nothing"
            new_by_round[rnd.round] = []
            continue
        probs = problems_by_round.get(rnd.round, [])
        new_probs = [f for f in probs if (f.severity, f.text) not in seen]
        for f in probs:
            seen.add((f.severity, f.text))
        new_by_round[rnd.round] = new_probs
        outcomes[rnd.round] = "found_problems" if new_probs else "nothing_new"
    return outcomes, new_by_round


def _round_outcomes(state: Any) -> dict[int, str]:
    return _round_analysis(state)[0]


def build_trail(
    *,
    runs: list[AgentRun],
    state: Any | None,
    comments: list[dict],
    item_status: str | None,
    stopped_at: datetime | None,
    show_dollars: bool,
) -> dict[str, Any]:
    """The loop child's trail (Review Loop redesign §1).

    One function shared by the loop list/detail rollup and the ticket story.
    Steps are oldest-first, capped at 50 with the newest kept; a ``working``
    step (a queued/running run, at most one) and a ``stopped`` step (queue
    item status) are appended at the end.
    """
    meta_by_id = {c.get("id"): c.get("reviewed_commit") for c in comments}
    reviewer_tokens, reviewer_cost = _reviewer_run_totals(runs)
    outcomes = _round_outcomes(state) if state is not None else {}

    ordered: list[tuple[datetime, dict[str, Any]]] = []
    finished_impl = 0
    for run in runs:
        if (run.role or "").lower() in _IMPL_ROLES and run.status in _FINISHED_RUN_STATUSES:
            finished_impl += 1
            step: dict[str, Any] = {
                "kind": "write" if finished_impl == 1 else "fix",
                "outcome": None,
                "commit": run.head_sha,
                "at": _iso(run.occurred_at or run.created_at),
                "tokens": _total_tokens(run),
            }
            if show_dollars:
                step["cost_usd"] = _money_str(_dollar_cost(run))
            ordered.append((_run_at(run), step))

    if state is not None:
        for rnd in state.rounds:
            step = {
                "kind": "review",
                "outcome": outcomes.get(rnd.round, "nothing_new"),
                "commit": meta_by_id.get(rnd.comment_id),
                "at": _iso(rnd.timestamp),
                "tokens": reviewer_tokens.get(rnd.round),
            }
            if show_dollars:
                step["cost_usd"] = _money_str(reviewer_cost.get(rnd.round, Decimal("0")))
            ordered.append((_as_utc(rnd.timestamp), step))

    ordered.sort(key=lambda item: item[0])
    steps: list[dict[str, Any]] = [step for _, step in ordered]

    for run in reversed(runs):
        if run.status in _ACTIVE_RUN_STATUSES:
            role = (run.role or "").lower()
            if role in _IMPL_ROLES:
                working_role = "writer"
            elif role in _REVIEWER_ROLES:
                working_role = "reviewer"
            else:
                working_role = None
            step = {
                "kind": "working",
                "outcome": None,
                "commit": run.head_sha,
                "at": _iso(run.occurred_at or run.created_at),
                "tokens": _total_tokens(run),
                "working_role": working_role,
            }
            if show_dollars:
                step["cost_usd"] = _money_str(_dollar_cost(run))
            steps.append(step)
            break

    if item_status == "stopped":
        steps.append(
            {
                "kind": "stopped",
                "outcome": None,
                "commit": None,
                "at": _iso(stopped_at),
                "tokens": None,
            }
        )

    truncated = len(steps) > _TRAIL_CAP
    if truncated:
        steps = steps[-_TRAIL_CAP:]
    return {"trail": steps, "trail_truncated": truncated}


def build_budget_projection(
    *,
    runs: list[AgentRun],
    state: Any | None,
    show_dollars: bool,
) -> dict[str, Any] | None:
    """Per-child budget projection (Review Loop redesign §2), or None until at
    least one review round has finished after a fix.

    "Last round" is the most recent fix run plus the review round that
    followed it. ``last_round_problems_fixed`` counts problems that were open
    right before that fix and that the following review no longer raises (a
    problem is identified by severity + text; re-raising it keeps it open).
    """
    if state is None or not state.rounds:
        return None

    reviewer_tokens, reviewer_cost = _reviewer_run_totals(runs)

    problems = [
        f
        for f in list(state.open_findings) + list(state.closed_findings)
        if _problem_finding(f)
    ]
    raised_by_round: dict[int, set[tuple[str, str]]] = {}
    for f in problems:
        raised_by_round.setdefault(f.round, set()).add((f.severity, f.text))

    fixes = [
        r
        for r in runs
        if (r.role or "").lower() in _IMPL_ROLES
        and r.status in _FINISHED_RUN_STATUSES
    ]
    fixes = fixes[1:]  # the first finished implementer run is the "write".

    chosen: tuple[AgentRun, Any, int] | None = None
    for fix in fixes:
        fix_at = _run_at(fix)
        prev_rnd = None
        next_rnd = None
        for rnd in state.rounds:
            if rnd.timestamp <= fix_at:
                prev_rnd = rnd
            else:
                next_rnd = rnd
                break
        if next_rnd is None:
            continue
        open_before: set[tuple[str, str]] = set()
        if prev_rnd is not None:
            open_before = {
                (f.severity, f.text)
                for f in problems
                if f.round <= prev_rnd.round
                and (f.closed_round is None or f.closed_round > prev_rnd.round)
            }
        raised_next = raised_by_round.get(next_rnd.round, set())
        fixed = len(open_before - raised_next)
        chosen = (fix, next_rnd, fixed)
    if chosen is None:
        return None

    fix, next_rnd, fixed = chosen
    tokens = _total_tokens(fix) + reviewer_tokens.get(next_rnd.round, 0)
    cost = _dollar_cost(fix) + reviewer_cost.get(next_rnd.round, Decimal("0"))
    # Problems still open now = the distinct problems the review round after
    # the fix still raises (a problem it no longer raises was fixed).
    open_problems = len(raised_by_round.get(next_rnd.round, set()))

    out: dict[str, Any] = {
        "last_round_tokens": tokens,
        "last_round_problems_fixed": fixed,
        "open_problems": open_problems,
        "suggested_add_tokens": None,
    }
    if show_dollars:
        out["last_round_cost_usd"] = round(float(cost), _COST_USD_SCALE)
        out["suggested_add_usd"] = None

    if fixed:
        ratio = -(-open_problems // fixed)
        out["suggested_add_tokens"] = -(-(ratio * tokens) // _TOKEN_ROUND_UP) * _TOKEN_ROUND_UP
        if show_dollars:
            suggested = math.ceil(ratio * cost / _MONEY_ROUND_UP) * _MONEY_ROUND_UP
            out["suggested_add_usd"] = round(float(suggested), _COST_USD_SCALE)
    return out


# ── plain-sentence story ───────────────────────────────────────────


def _impl_name(run: AgentRun) -> str:
    return run.model or "the implementer"


def _write_sentence(run: AgentRun, show_dollars: bool) -> str:
    name = _impl_name(run)
    cost = f" (${_money_display(_dollar_cost(run))})" if show_dollars else ""
    return f"{name} wrote the first version{cost}."


def _fix_sentence(run: AgentRun) -> str:
    name = _impl_name(run)
    sha = _short_sha(run.head_sha)
    if sha:
        return f"{name} fixed it in commit {sha}."
    return f"{name} fixed it."


def _review_sentence(
    *,
    outcome: str,
    reviewer: str | None,
    commit: str | None,
    problems: list[Any],
) -> str:
    """One sentence for a review round (no dollars — the examples carry none)."""
    name = reviewer or "the reviewer"
    if outcome == "found_nothing":
        sha = _short_sha(commit)
        if sha:
            return f"{name} checked commit {sha} and found nothing."
        return f"{name} checked it and found nothing."
    if outcome == "found_problems":
        if len(problems) == 1:
            phrase = _harm_phrase(getattr(problems[0], "harm", None))
            if phrase:
                return f"{name} reviewed it and found one problem {phrase}."
            return f"{name} reviewed it and found a problem."
        return f"{name} reviewed it and found {_number_word(len(problems))} problems."
    return f"{name} reviewed it and found nothing new."


def _story_loop_config(raw: str | None) -> dict[str, Any]:
    if not raw:
        return {}
    try:
        loaded = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    return loaded if isinstance(loaded, dict) else {}


def _brief_sentence(config: dict[str, Any], show_dollars: bool) -> str:
    """The loop start, from the loop's config (budget per the dollar rule)."""
    cost = config.get("cost_budget_usd")
    tokens = config.get("token_budget")
    if show_dollars and cost is not None:
        try:
            budget = f"a ${_money_display(Decimal(str(cost)))} budget"
        except (ArithmeticError, ValueError):
            budget = ""
    elif tokens is not None:
        try:
            budget = f"a {int(tokens):,}-token budget"
        except (TypeError, ValueError):
            budget = ""
    else:
        budget = ""
    if budget:
        return f"The Review Loop started on this ticket with {budget}."
    return "The Review Loop started on this ticket."


def _fold_summary(events: list[dict[str, Any]]) -> str | None:
    """One sentence for the folded middle of the story, or None when short.

    The story shows the first three sentence rows (the loop start, the first
    version and the first review) and the last one; this describes the rows
    in between from their kinds, never from free text.
    """
    rows = [e for e in events if e.get("sentence")]
    if len(rows) < 6:
        return None
    middle = rows[3:-1]
    phrases: list[str] = []
    for e in middle:
        sentence = e["sentence"]
        if e["kind"] == "run":
            phrase = "the agent fixed it again" if phrases and "fixed" in phrases[-1] else "the agent fixed it"
        elif e["kind"] == "round":
            if "found nothing new" in sentence:
                phrase = "the reviewer found nothing new"
            elif "found nothing" in sentence:
                phrase = "the reviewer found nothing"
            else:
                phrase = "the reviewer found more problems"
        else:
            continue
        if not phrases or phrases[-1] != phrase:
            phrases.append(phrase)
    if not phrases:
        return None
    if len(phrases) == 1:
        body = phrases[0]
    else:
        body = ", ".join(phrases[:-1]) + " and " + phrases[-1]
    return f"Then {body}."


def _story_summary(
    *,
    state: Any | None,
    stopped: bool,
    total_cost: Decimal,
    show_dollars: bool,
) -> str:
    """The ticket story's one-or-two-sentence summary (deterministic)."""
    if stopped:
        return "The loop was stopped. Nothing was merged."
    if state is not None and state.rounds and state.rounds[-1].is_strict_verified_clean:
        n = len(state.rounds)
        parts = [
            f"After {n} review round{'s' if n != 1 else ''} the reviewer found "
            "nothing on the commit in the pull request."
        ]
        caught = sum(1 for f in state.closed_findings if _problem_finding(f))
        if caught == 1:
            parts.append("One real problem was caught and fixed on the way.")
        elif caught > 1:
            parts.append(
                f"{_number_word(caught).capitalize()} real problems were caught "
                "and fixed on the way."
            )
        if show_dollars:
            parts.append(f"Total cost ${_money_display(total_cost)}.")
        return " ".join(parts)
    if state is not None and any(_problem_finding(f) for f in state.open_findings):
        base = "The reviewer found problems that are still open."
    else:
        base = "The loop is still in progress."
    if show_dollars:
        base = f"{base} Total cost ${_money_display(total_cost)}."
    return base


# ── budget recommendation ──────────────────────────────────────────


def _percentile(values: list[float], p: float) -> float:
    """Linear-interpolated percentile (the common ``numpy`` default)."""
    if not values:
        return 0.0
    ordered = sorted(values)
    n = len(ordered)
    if n == 1:
        return ordered[0]
    rank = p * (n - 1)
    lo = int(rank)
    hi = lo + 1
    if hi >= n:
        return ordered[-1]
    frac = rank - lo
    return ordered[lo] + (ordered[hi] - ordered[lo]) * frac


_RECOMMENDATION_MAX_CHILDREN = 500


async def _budget_recommendation(
    db: AsyncSession,
    *,
    project_id: str,
    to_dt: datetime,
    show_dollars: bool,
) -> dict[str, Any] | None:
    """Project budget recommendation (Review Loop redesign §3).

    Over loop children that finished (a trusted strict VERIFIED-CLEAN bound to
    their final commit) in the last 90 days, summarize the total implementer +
    reviewer tokens and dollars. Null until at least 5 such children exist.
    """
    since = to_dt - timedelta(days=90)
    loop_ids = list(
        (
            await db.execute(
                select(Ticket.id).where(
                    Ticket.project_id == project_id,
                    Ticket.loop_config.isnot(None),
                )
            )
        )
        .scalars()
        .all()
    )
    if not loop_ids:
        return None
    # Only children with a trusted verdict inside the window can have
    # finished in it; bound the candidate set (newest first) before loading
    # their runs and full verdict history.
    child_ids = list(
        (
            await db.execute(
                select(TicketComment.ticket_id)
                .join(Ticket, Ticket.id == TicketComment.ticket_id)
                .where(
                    Ticket.parent_ticket_id.in_(loop_ids),
                    TicketComment.verdict_trusted.is_(True),
                    TicketComment.created_at >= since,
                    TicketComment.created_at <= to_dt,
                )
                .group_by(TicketComment.ticket_id)
                .order_by(func.max(TicketComment.created_at).desc())
                .limit(_RECOMMENDATION_MAX_CHILDREN)
            )
        )
        .scalars()
        .all()
    )
    if len(child_ids) < 5:
        return None

    runs = list(
        (
            await db.execute(
                select(AgentRun)
                .where(AgentRun.ticket_id.in_(child_ids))
                .order_by(
                    func.coalesce(AgentRun.occurred_at, AgentRun.created_at),
                    AgentRun.id,
                )
            )
        )
        .scalars()
        .all()
    )
    runs_by_ticket: dict[str, list[AgentRun]] = {}
    for r in runs:
        runs_by_ticket.setdefault(r.ticket_id or "", []).append(r)

    comment_rows = list(
        (
            await db.execute(
                select(TicketComment)
                .where(
                    TicketComment.ticket_id.in_(child_ids),
                    TicketComment.verdict_trusted.is_(True),
                )
                .order_by(TicketComment.created_at, TicketComment.id)
            )
        )
        .scalars()
        .all()
    )
    comments_by_ticket: dict[str, list[dict]] = {}
    reviewed_by_comment: dict[str, str | None] = {}
    for c in comment_rows:
        comments_by_ticket.setdefault(c.ticket_id, []).append(
            {
                "id": c.id,
                "author_persona": c.author_persona,
                "content": c.content,
                "created_at": c.created_at,
                "verdict_trusted": c.verdict_trusted,
            }
        )
        reviewed_by_comment[c.id] = c.reviewed_commit

    rounds_counts: list[float] = []
    tokens_list: list[float] = []
    cost_list: list[float] = []
    for ticket_id in child_ids:
        ticket_runs = runs_by_ticket.get(ticket_id, [])
        impl_runs = [
            r
            for r in ticket_runs
            if (r.role or "").lower() in _IMPL_ROLES
            and r.status in _FINISHED_RUN_STATUSES
            and r.head_sha
        ]
        if not impl_runs:
            continue
        final_sha = impl_runs[-1].head_sha
        state = compute_review_state(comments_by_ticket.get(ticket_id, []))
        if state is None:
            continue
        finished = False
        for rnd in state.rounds:
            if not rnd.is_strict_verified_clean:
                continue
            if reviewed_by_comment.get(rnd.comment_id) != final_sha:
                continue
            if since <= _as_utc(rnd.timestamp) <= to_dt:
                finished = True
                break
        if not finished:
            continue

        relevant = [
            r
            for r in ticket_runs
            if (r.role or "").lower() in _IMPL_ROLES or (r.role or "").lower() in _REVIEWER_ROLES
        ]
        rounds_counts.append(float(len(state.rounds)))
        tokens_list.append(float(sum(_total_tokens(r) for r in relevant)))
        cost_list.append(float(sum(_dollar_cost(r) for r in relevant)))

    finished_count = len(rounds_counts)
    if finished_count < 5:
        return None

    out: dict[str, Any] = {
        "finished_count": finished_count,
        "rounds_p25": round(_percentile(rounds_counts, 0.25), 2),
        "rounds_p75": round(_percentile(rounds_counts, 0.75), 2),
        "tokens_p50": round(_percentile(tokens_list, 0.50), 2),
        "tokens_p80": round(_percentile(tokens_list, 0.80), 2),
    }
    if show_dollars:
        out["cost_usd_mean"] = round(sum(cost_list) / finished_count, _COST_USD_SCALE)
        out["cost_usd_p80"] = round(_percentile(cost_list, 0.80), _COST_USD_SCALE)
    return out


# ── loop report ────────────────────────────────────────────────────

_STAGE_ORDER = {"design": 0, "code": 1}


def _new_round(round_no: int, stage: Any) -> dict[str, Any]:
    return {
        "round": round_no,
        "stage": stage,
        "findings_by_harm": {},
        "checklist_class_count": 0,
        "new_class_count": 0,
        "design_stage_count": 0,
        "tokens": 0,
        "cost_usd": Decimal("0"),
    }


def _accumulate(agg: dict[str, Any], finding: dict[str, Any]) -> None:
    harm = finding.get("harm")
    if harm is not None:
        key = str(harm)
        agg["findings_by_harm"][key] = agg["findings_by_harm"].get(key, 0) + 1
    cls = finding.get("class")
    if cls is not None:
        if cls == "new":
            agg["new_class_count"] += 1
        else:
            agg["checklist_class_count"] += 1
    if finding.get("stage") == "design":
        agg["design_stage_count"] += 1


async def loop_report(
    db: AsyncSession, *, project_id: str, ticket_id: str, show_dollars: bool
) -> dict[str, Any]:
    """Per-round rollup for one ticket.

    Each run with a ``round`` on at least one finding contributes its tokens
    (and dollars) to its *primary* round — the first (round, stage) key seen
    in its findings — which is the documented approximation for attributing
    a review run's cost to a single round.
    """
    runs = (
        (
            await db.execute(
                select(AgentRun)
                .where(AgentRun.project_id == project_id, AgentRun.ticket_id == ticket_id)
                .order_by(AgentRun.created_at, AgentRun.id)
            )
        )
        .scalars()
        .all()
    )

    rounds: dict[tuple[int, Any], dict[str, Any]] = {}
    for run in runs:
        tokens = _total_tokens(run)
        dollars = _dollar_cost(run)
        primary: tuple[int, Any] | None = None
        for finding in _decode_findings(run.findings):
            round_no = _round_int(finding.get("round"))
            if round_no is None:
                continue
            stage = finding.get("stage")
            key = (round_no, stage)
            if primary is None:
                primary = key
            _accumulate(rounds.setdefault(key, _new_round(round_no, stage)), finding)
        if primary is not None:
            rounds[primary]["tokens"] += tokens
            rounds[primary]["cost_usd"] += dollars

    ordered = sorted(
        rounds.values(),
        key=lambda r: (r["round"], _STAGE_ORDER.get(r["stage"], 2), r["stage"] or ""),
    )
    for agg in ordered:
        agg["tokens"] = int(agg["tokens"])
        if show_dollars:
            agg["cost_usd"] = round(float(agg["cost_usd"]), _COST_USD_SCALE)
        else:
            agg.pop("cost_usd", None)
    return {"rounds": ordered}


# ── loop insights ──────────────────────────────────────────────────


def decode_findings(value: str | None) -> list[dict[str, Any]]:
    """Public alias of the findings decoder (For You's proof card)."""
    return _decode_findings(value)


def is_caught(finding: dict[str, Any]) -> bool:
    """A "caught" finding: harmful (harm set and not ``none``) AND fixed.

    The one rule behind ``loop_insights.caught`` and the For You proof card.
    """
    fixed = finding.get("status") == "fixed" or finding.get("fixed_in_sha") is not None
    return finding.get("harm") not in (None, "none") and fixed


def _caught(run: Any, finding: dict[str, Any]) -> dict[str, Any]:
    return {
        "finding": str(finding.get("title") or finding.get("text") or ""),
        "ticket_id": run.ticket_id,
        "run_id": run.id,
        "harm": str(finding.get("harm")),
        "class": str(finding.get("class") or ""),
        "file": finding.get("file"),
        "line": finding.get("line"),
        "fixed_in_sha": finding.get("fixed_in_sha"),
    }


def _iso_monday(dt: datetime) -> str:
    d = _as_utc(dt).date()
    return (d - timedelta(days=d.weekday())).isoformat()


def _weekly_series(
    counts: dict[str, int], from_dt: datetime, to_dt: datetime
) -> list[dict[str, Any]]:
    """Zero-filled weekly buckets from the week of ``from_dt`` through ``to_dt``."""
    start = (_as_utc(from_dt).date() - timedelta(days=_as_utc(from_dt).date().weekday()))
    end = (_as_utc(to_dt).date() - timedelta(days=_as_utc(to_dt).date().weekday()))
    series: list[dict[str, Any]] = []
    cur = start
    while cur <= end:
        key = cur.isoformat()
        series.append({"week": key, "count": counts.get(key, 0)})
        cur += timedelta(days=7)
    return series


async def _load_checklist_items(
    db: AsyncSession, project_id: str
) -> dict[str, dict[str, Any]]:
    """Return ``{slug: {title, joined_at}}`` for ACTIVE checklist items.

    ``joined_at`` is the item's ``effective_since`` (the moment it became
    active, or its last reword), falling back to ``accepted_at`` for items
    that predate rewording.
    """
    rows = (
        await db.execute(
            select(
                LoopChecklistItem.slug,
                LoopChecklistItem.title,
                LoopChecklistItem.effective_since,
                LoopChecklistItem.accepted_at,
            ).where(
                LoopChecklistItem.project_id == project_id,
                LoopChecklistItem.status == "active",
            )
        )
    ).all()
    return {
        str(slug): {
            "title": str(title),
            "joined_at": _iso(effective_since or accepted_at),
        }
        for slug, title, effective_since, accepted_at in rows
    }


async def _cost_per_accepted_change(
    db: AsyncSession,
    *,
    project_id: str,
    from_dt: datetime,
    to_dt: datetime,
    show_dollars: bool,
) -> list[dict[str, Any]]:
    """Tokens (and dollars) per accepted change, bucketed by resolve month.

    Numerator: tokens/dollars of every run on a ticket that reached ``done``
    that month (runs from any time — the window filters tickets, not runs).
    Denominator: the number of those tickets. A ``done`` ticket with no runs
    still counts in the denominator (LEFT JOIN), so the rate is honest.
    """
    token_expr = (
        func.coalesce(AgentRun.input_tokens, 0)
        + func.coalesce(AgentRun.output_tokens, 0)
        + func.coalesce(AgentRun.cache_read_tokens, 0)
        + func.coalesce(AgentRun.cache_write_tokens, 0)
    )
    stmt = (
        select(
            func.extract("year", Ticket.resolved_at).label("year"),
            func.extract("month", Ticket.resolved_at).label("month"),
            func.count(func.distinct(Ticket.id)).label("tickets"),
            func.coalesce(func.sum(token_expr), 0).label("tokens"),
            func.coalesce(
                func.sum(
                    case(
                        (AgentRun.cost_basis.in_(_DOLLAR_COST_BASES), AgentRun.cost_usd),
                        else_=0,
                    )
                ),
                0,
            ).label("cost_usd"),
        )
        .select_from(Ticket)
        .outerjoin(
            AgentRun,
            (AgentRun.ticket_id == Ticket.id) & (AgentRun.project_id == Ticket.project_id),
        )
        .where(
            Ticket.project_id == project_id,
            Ticket.status == "done",
            Ticket.resolved_at.is_not(None),
            Ticket.resolved_at >= from_dt,
            Ticket.resolved_at < to_dt,
        )
        .group_by("year", "month")
        .order_by("year", "month")
    )
    rows = (await db.execute(stmt)).all()

    points: list[dict[str, Any]] = []
    for row in rows:
        tickets = int(row.tickets or 0)
        tokens = int(row.tokens or 0)
        point: dict[str, Any] = {
            "period": f"{int(row.year)}-{int(row.month):02d}",
            "changes": tickets,
            "tokens": round(tokens / tickets, 2) if tickets else 0.0,
        }
        if show_dollars:
            cost = float(row.cost_usd or 0)
            point["cost_usd"] = round(cost / tickets, _COST_USD_SCALE) if tickets else 0.0
        points.append(point)
    return points


async def _scoreboard(
    db: AsyncSession,
    *,
    project_id: str,
    from_dt: datetime,
    to_dt: datetime,
    show_dollars: bool,
) -> list[dict[str, Any]]:
    """Model scoreboard: one row per (implementer, reviewer) model pair.

    Rows cover ``done`` tickets resolved in the window (the same "accepted
    change" denominator as ``_cost_per_accepted_change``). Per ticket the
    implementer/reviewer model is the most recent run with that role; a
    missing role/model groups under ``null``. ``avg_rounds_to_clean`` is the
    mean number of trusted rounds to the first ``VERIFIED-CLEAN`` (tickets
    that never reached clean are excluded from the mean but still count as
    accepted changes). Two fixed-size queries (runs + comments) — no N+1.
    """
    done_ids = list(
        (
            await db.execute(
                select(Ticket.id).where(
                    Ticket.project_id == project_id,
                    Ticket.status == "done",
                    Ticket.resolved_at.is_not(None),
                    Ticket.resolved_at >= from_dt,
                    Ticket.resolved_at < to_dt,
                )
            )
        )
        .scalars()
        .all()
    )
    if not done_ids:
        return []

    runs = list(
        (
            await db.execute(
                select(AgentRun)
                .where(
                    AgentRun.project_id == project_id,
                    AgentRun.ticket_id.in_(done_ids),
                )
                .order_by(AgentRun.created_at, AgentRun.id)
            )
        )
        .scalars()
        .all()
    )

    impl_by_ticket: dict[str, str | None] = {}
    rev_by_ticket: dict[str, str | None] = {}
    harmful_by_ticket: dict[str, int] = {}
    tokens_by_ticket: dict[str, int] = {}
    dollars_by_ticket: dict[str, Decimal] = {}
    for run in runs:
        ticket_id = run.ticket_id or ""
        role = (run.role or "").lower()
        if role in ("implementer", "ui-implementer") and run.model:
            impl_by_ticket[ticket_id] = run.model
        elif role in ("reviewer", "design-reviewer", "security-reviewer") and run.model:
            rev_by_ticket[ticket_id] = run.model
        tokens_by_ticket[ticket_id] = (
            tokens_by_ticket.get(ticket_id, 0) + _total_tokens(run)
        )
        dollars_by_ticket[ticket_id] = (
            dollars_by_ticket.get(ticket_id, Decimal("0")) + _dollar_cost(run)
        )
        for finding in _decode_findings(run.findings):
            if finding.get("harm") not in (None, "none"):
                harmful_by_ticket[ticket_id] = harmful_by_ticket.get(ticket_id, 0) + 1

    # Trusted rounds → rounds-to-first-clean, per ticket.
    # Trusted verdicts only, capped per ticket (was unbounded).
    comments_by_ticket = await load_trusted_review_comments_by_ticket(db, done_ids)
    rounds_by_ticket: dict[str, int | None] = {}
    for ticket_id, crows in comments_by_ticket.items():
        state = compute_review_state(crows)
        clean_at: int | None = None
        if state is not None:
            for index, rnd in enumerate(state.rounds):
                if rnd.verdict == VERDICT_CLEAN:
                    clean_at = index + 1
                    break
        rounds_by_ticket[ticket_id] = clean_at

    groups: dict[tuple[str | None, str | None], dict[str, Any]] = {}
    for ticket_id in done_ids:
        key = (impl_by_ticket.get(ticket_id), rev_by_ticket.get(ticket_id))
        g = groups.setdefault(
            key,
            {
                "implementer_model": key[0],
                "reviewer_model": key[1],
                "accepted_changes": 0,
                "harmful_findings": 0,
                "clean_tickets": 0,
                "clean_rounds": 0,
                "tokens": 0,
                "cost_usd": Decimal("0"),
            },
        )
        g["accepted_changes"] += 1
        g["harmful_findings"] += harmful_by_ticket.get(ticket_id, 0)
        g["tokens"] += tokens_by_ticket.get(ticket_id, 0)
        g["cost_usd"] += dollars_by_ticket.get(ticket_id, Decimal("0"))
        if rounds_by_ticket.get(ticket_id) is not None:
            g["clean_tickets"] += 1
            g["clean_rounds"] += rounds_by_ticket[ticket_id]

    rows: list[dict[str, Any]] = []
    for key in sorted(groups, key=lambda k: (str(k[0]), str(k[1]))):
        g = groups[key]
        accepted = g["accepted_changes"]
        row: dict[str, Any] = {
            "implementer_model": g["implementer_model"],
            "reviewer_model": g["reviewer_model"],
            "accepted_changes": accepted,
            "harmful_findings_per_accepted_change": (
                round(g["harmful_findings"] / accepted, 2) if accepted else 0.0
            ),
            "avg_rounds_to_clean": (
                round(g["clean_rounds"] / g["clean_tickets"], 2)
                if g["clean_tickets"]
                else None
            ),
            "cost_per_accepted_change": {
                "tokens": round(g["tokens"] / accepted, 2) if accepted else 0.0,
            },
        }
        if show_dollars:
            row["cost_per_accepted_change"]["cost_usd"] = (
                round(float(g["cost_usd"]) / accepted, _COST_USD_SCALE)
                if accepted
                else 0.0
            )
        rows.append(row)
    return rows


async def loop_insights(
    db: AsyncSession,
    *,
    project_id: str,
    from_dt: datetime,
    to_dt: datetime,
    show_dollars: bool,
) -> dict[str, Any]:
    """Project-wide insights: caught findings, cost per change, learning."""
    # Only the columns the rollup reads — the full ORM entity drags in every
    # token/cost column for no reason.
    runs = (
        await db.execute(
            select(
                AgentRun.id,
                AgentRun.ticket_id,
                AgentRun.occurred_at,
                AgentRun.created_at,
                AgentRun.findings,
            )
            .where(
                AgentRun.project_id == project_id,
                func.coalesce(AgentRun.occurred_at, AgentRun.created_at) >= from_dt,
                func.coalesce(AgentRun.occurred_at, AgentRun.created_at) < to_dt,
            )
            .order_by(
                func.coalesce(AgentRun.occurred_at, AgentRun.created_at), AgentRun.id
            )
        )
    ).all()

    # Dismissals keyed by (run_id, finding_index) across the period's runs so
    # ``caught`` can exclude a dismissed finding and ``findings_dismissed``
    # can count it. A dismissal is a person's "not a real problem" — it never
    # changes readiness/verdicts, only these counts.
    run_ids = [run.id for run in runs]
    dismissed_keys: set[tuple[str, int]] = set()
    if run_ids:
        dismissal_rows = (
            await db.execute(
                select(
                    LoopFindingDismissal.run_id,
                    LoopFindingDismissal.finding_index,
                ).where(LoopFindingDismissal.run_id.in_(run_ids))
            )
        ).all()
        dismissed_keys = {
            (str(r.run_id), int(r.finding_index)) for r in dismissal_rows
        }

    caught_all: list[dict[str, Any]] = []
    learning_weeks: dict[str, dict[str, int]] = {}
    findings_raised = 0
    findings_dismissed = 0
    for run in runs:
        at = run.occurred_at or run.created_at
        week = _iso_monday(at)
        for index, finding in enumerate(_decode_findings(run.findings)):
            findings_raised += 1
            is_dismissed = (run.id, index) in dismissed_keys
            if is_dismissed:
                findings_dismissed += 1
            if is_caught(finding) and not is_dismissed:
                # A dismissed finding is never "caught" — the person said it
                # was not a real problem, so it is not a problem stopped.
                caught_all.append(_caught(run, finding))
            cls = finding.get("class")
            if cls is not None and str(cls) != "new":
                bucket = learning_weeks.setdefault(str(cls), {})
                bucket[week] = bucket.get(week, 0) + 1

    # `caught_all` is ascending (oldest first), so the most recent 100 is the
    # tail; `caught_total` keeps the full count so the cap never hides scale.
    caught_total = len(caught_all)
    caught = caught_all[-100:]

    cost = await _cost_per_accepted_change(
        db, project_id=project_id, from_dt=from_dt, to_dt=to_dt, show_dollars=show_dollars
    )

    scoreboard = await _scoreboard(
        db,
        project_id=project_id,
        from_dt=from_dt,
        to_dt=to_dt,
        show_dollars=show_dollars,
    )

    checklist = await _load_checklist_items(db, project_id)
    learning: list[dict[str, Any]] = []
    for cls in sorted(learning_weeks):
        item = checklist.get(cls)
        learning.append(
            {
                "class": cls,
                "title": item["title"] if item else cls,
                "joined_at": item["joined_at"] if item else None,
                "series": _weekly_series(learning_weeks[cls], from_dt, to_dt),
            }
        )

    budget_recommendation = await _budget_recommendation(
        db, project_id=project_id, to_dt=to_dt, show_dollars=show_dollars
    )

    period_spend = await _loop_period_spend(
        db, project_id=project_id, from_dt=from_dt, to_dt=to_dt
    )

    out: dict[str, Any] = {
        "caught": caught,
        "caught_total": caught_total,
        "findings_raised": findings_raised,
        "findings_dismissed": findings_dismissed,
        "cost_per_accepted_change": cost,
        "learning": learning,
        "scoreboard": scoreboard,
        "budget_recommendation": budget_recommendation,
        "period_tokens": period_spend["tokens"],
    }
    if show_dollars:
        out["period_cost_usd"] = round(period_spend["cost_usd"], _COST_USD_SCALE)
    return out


async def _loop_period_spend(
    db: AsyncSession, *, project_id: str, from_dt: datetime, to_dt: datetime
) -> dict[str, Any]:
    """Tokens and dollars of writing and reviewing runs on review-loop
    children in the period: what "cost for each real problem stopped" divides.

    Only runs whose ticket's parent is a loop (``loop_config`` set) and whose
    role is an implementer or reviewer role count; other agent runs in the
    project (helpers, ad-hoc runs) are not loop spend.
    """
    parent = aliased(Ticket)
    child = aliased(Ticket)
    token_expr = (
        func.coalesce(AgentRun.input_tokens, 0)
        + func.coalesce(AgentRun.output_tokens, 0)
        + func.coalesce(AgentRun.cache_read_tokens, 0)
        + func.coalesce(AgentRun.cache_write_tokens, 0)
    )
    when = func.coalesce(AgentRun.occurred_at, AgentRun.created_at)
    row = (
        await db.execute(
            select(
                func.coalesce(func.sum(token_expr), 0).label("tokens"),
                func.coalesce(
                    func.sum(
                        case(
                            (AgentRun.cost_basis.in_(_DOLLAR_COST_BASES), AgentRun.cost_usd),
                            else_=0,
                        )
                    ),
                    0,
                ).label("cost_usd"),
            )
            .select_from(AgentRun)
            .join(child, child.id == AgentRun.ticket_id)
            .join(parent, parent.id == child.parent_ticket_id)
            .where(
                AgentRun.project_id == project_id,
                child.project_id == project_id,
                parent.loop_config.is_not(None),
                func.lower(AgentRun.role).in_(_IMPL_ROLES + _REVIEWER_ROLES),
                when >= from_dt,
                when < to_dt,
            )
        )
    ).one()
    return {"tokens": int(row.tokens or 0), "cost_usd": float(row.cost_usd or 0)}


# ── ticket story ───────────────────────────────────────────────────

_KIND_ORDER = {
    "brief": 0,
    "run": 1,
    "round": 2,
    "finding": 3,
    "fix": 4,
    "verdict": 5,
    "merge": 6,
}


async def ticket_story(
    db: AsyncSession, *, project_id: str, ticket: Ticket, show_dollars: bool
) -> dict[str, Any]:
    """Ordered event stream for a ticket's loop history."""
    loop_config: dict[str, Any] = {}
    queue_id: str | None = None
    if ticket.parent_ticket_id:
        parent_config_raw = await db.scalar(
            select(Ticket.loop_config).where(
                Ticket.id == ticket.parent_ticket_id,
                Ticket.project_id == project_id,
            )
        )
        loop_config = _story_loop_config(parent_config_raw)
        queue_id = loop_config.get("queue_id")
    brief_event: dict[str, Any] = {
        "kind": "brief",
        "at": _iso(ticket.created_at),
        "title": ticket.title,
    }
    if loop_config:
        brief_event["sentence"] = _brief_sentence(loop_config, show_dollars)
    events: list[dict[str, Any]] = [brief_event]

    runs = (
        (
            await db.execute(
                select(AgentRun)
                .where(AgentRun.project_id == project_id, AgentRun.ticket_id == ticket.id)
                .order_by(AgentRun.created_at, AgentRun.id)
            )
        )
        .scalars()
        .all()
    )
    total_cost = sum((_dollar_cost(run) for run in runs), Decimal("0"))
    finished_impl = 0

    # Dismissals keyed by (run_id, finding_index) so a story finding can carry
    # ``dismissed`` / ``dismissed_at``. Read-only flags — never used by
    # readiness or review state.
    run_ids = [run.id for run in runs]
    dismissals_by_key: dict[tuple[str, int], LoopFindingDismissal] = {}
    if run_ids:
        dismissal_rows = (
            await db.execute(
                select(LoopFindingDismissal).where(
                    LoopFindingDismissal.run_id.in_(run_ids)
                )
            )
        ).scalars().all()
        dismissals_by_key = {
            (d.run_id, d.finding_index): d for d in dismissal_rows
        }

    for run in runs:
        at = _iso(run.occurred_at or run.created_at)
        event: dict[str, Any] = {
            "kind": "run",
            "at": at,
            "run_id": run.id,
            "role": run.role,
            "tokens": _total_tokens(run),
        }
        if run.result_summary:
            event["title"] = run.result_summary
        if (run.role or "").lower() in _IMPL_ROLES and run.status in _FINISHED_RUN_STATUSES:
            finished_impl += 1
            event["sentence"] = (
                _write_sentence(run, show_dollars)
                if finished_impl == 1
                else _fix_sentence(run)
            )
        if show_dollars:
            event["cost_usd"] = round(float(_dollar_cost(run)), _COST_USD_SCALE)
        events.append(event)

        for index, finding in enumerate(_decode_findings(run.findings)):
            title = str(finding.get("title") or finding.get("text") or "")
            round_no = _round_int(finding.get("round"))
            dismissal = dismissals_by_key.get((run.id, index))
            finding_event: dict[str, Any] = {
                "kind": "finding",
                "at": at,
                "run_id": run.id,
                "round": round_no,
                "harm": finding.get("harm"),
                "class": finding.get("class"),
                "file": finding.get("file"),
                "line": finding.get("line"),
                "title": title,
                "finding_index": index,
            }
            if dismissal is not None:
                finding_event["dismissed"] = True
                finding_event["dismissed_at"] = _iso(dismissal.created_at)
                finding_event["dismissal_id"] = dismissal.id
            events.append(finding_event)
            if (
                finding.get("status") == "fixed"
                or finding.get("fixed_in_sha") is not None
            ):
                events.append(
                    {
                        "kind": "fix",
                        "at": at,
                        "run_id": run.id,
                        "round": round_no,
                        "harm": finding.get("harm"),
                        "class": finding.get("class"),
                        "sha": finding.get("fixed_in_sha"),
                        "title": title,
                    }
                )

    # Review rounds + trusted verdicts from the comment thread (oldest
    # REVIEW_HISTORY_CAP comments; an overflow is reported, not hidden).
    comments, history_truncated = await load_review_comments(db, ticket.id)
    meta_by_id = {
        c["id"]: {
            "author_persona": c["author_persona"],
            "reviewed_commit": c["reviewed_commit"],
        }
        for c in comments
    }
    state = compute_review_state(comments)
    outcomes: dict[int, str] = {}
    new_by_round: dict[int, list[Any]] = {}
    if state is not None:
        outcomes, new_by_round = _round_analysis(state)
        for rnd in state.rounds:
            meta = meta_by_id.get(rnd.comment_id, {})
            events.append(
                {
                    "kind": "round",
                    "at": _iso(rnd.timestamp),
                    "round": rnd.round,
                    "title": rnd.verdict,
                    "reviewer": meta.get("author_persona"),
                    "sentence": _review_sentence(
                        outcome=outcomes.get(rnd.round, "nothing_new"),
                        reviewer=meta.get("author_persona"),
                        commit=meta.get("reviewed_commit"),
                        problems=new_by_round.get(rnd.round, []),
                    ),
                }
            )
            if rnd.verdict == VERDICT_CLEAN:
                events.append(
                    {
                        "kind": "verdict",
                        "at": _iso(rnd.timestamp),
                        "reviewer": meta.get("author_persona"),
                        "sha": meta.get("reviewed_commit"),
                        "title": rnd.verdict,
                    }
                )

    if ticket.resolved_at is not None:
        events.append(
            {
                "kind": "merge",
                "at": _iso(ticket.resolved_at),
                "title": "Merged",
                "sentence": "The change was merged.",
            }
        )

    events.sort(key=lambda e: (e["at"] or "", _KIND_ORDER.get(e["kind"], 99)))

    # Shipped context (track F1): PRs linked to this ticket, the releases that
    # carried them (via PRs or a direct release → ticket link), and where those
    # releases deployed. Fixed-size queries only.
    pr_ids = list(
        (
            await db.execute(
                select(TicketPrLink.pr_id).where(TicketPrLink.ticket_id == ticket.id)
            )
        )
        .scalars()
        .all()
    )
    prs: list[dict[str, Any]] = []
    releases_out: list[dict[str, Any]] = []
    deployments_out: list[dict[str, Any]] = []
    if pr_ids:
        pr_rows = list(
            (
                await db.execute(
                    select(PullRequest)
                    .where(
                        PullRequest.project_id == project_id,
                        PullRequest.id.in_(pr_ids),
                    )
                    .order_by(PullRequest.created_at, PullRequest.id)
                )
            )
            .scalars()
            .all()
        )
        prs = [
            {
                "id": p.id,
                "provider": p.provider,
                "repo": p.repo,
                "number": p.number,
                "title": p.title,
                "state": p.state,
                "branch": p.branch,
                "head_sha": p.head_sha,
                "merged_at": _iso(p.merged_at),
                "merge_commit_sha": p.merge_commit_sha,
                "external_url": p.external_url,
            }
            for p in pr_rows
        ]

    # A release reached by a PR link or by a direct link both count; load the
    # union in one query (a ticket can be linked both ways without duplicating).
    release_ids = set(
        (
            await db.execute(
                select(ReleasePr.release_id).where(ReleasePr.pr_id.in_(pr_ids))
            )
        )
        .scalars()
        .all()
        if pr_ids
        else []
    )
    release_ids |= set(
        (
            await db.execute(
                select(ReleaseTicket.release_id).where(
                    ReleaseTicket.ticket_id == ticket.id
                )
            )
        )
        .scalars()
        .all()
    )
    if release_ids:
        rel_rows = list(
            (
                await db.execute(
                    select(Release)
                    .where(
                        Release.project_id == project_id,
                        Release.id.in_(list(release_ids)),
                    )
                    .order_by(Release.released_at, Release.id)
                )
            )
            .scalars()
            .all()
        )
        releases_out = [
            {"version": r.version, "released_at": _iso(r.released_at)}
            for r in rel_rows
        ]
        dep_rows = list(
            (
                await db.execute(
                    select(Deployment)
                    .where(Deployment.release_id.in_([r.id for r in rel_rows]))
                    .order_by(Deployment.deployed_at, Deployment.id)
                )
            )
            .scalars()
            .all()
        )
        deployments_out = [
            {
                "environment": d.environment,
                "deployed_at": _iso(d.deployed_at),
                "source": d.source,
            }
            for d in dep_rows
        ]

    # The loop child's queue item (if any) — only its status is needed here:
    # ``stopped`` turns into a trailing trail step and a stopped-loop summary.
    item_status: str | None = None
    stopped_at: datetime | None = None
    item_row = None
    if queue_id:
        item_row = (
            await db.execute(
                select(WorkQueueItem.item_status, WorkQueueItem.stopped_at).where(
                    WorkQueueItem.work_queue_id == queue_id,
                    WorkQueueItem.ticket_id == ticket.id,
                )
            )
        ).first()
    if item_row is not None:
        item_status = item_row.item_status
        stopped_at = item_row.stopped_at

    trail = build_trail(
        runs=runs,
        state=state,
        comments=comments,
        item_status=item_status,
        stopped_at=stopped_at,
        show_dollars=show_dollars,
    )
    summary = _story_summary(
        state=state,
        stopped=item_status == "stopped",
        total_cost=total_cost,
        show_dollars=show_dollars,
    )
    writer = next(
        (
            _impl_name(r)
            for r in runs
            if (r.role or "").lower() in _IMPL_ROLES and r.model
        ),
        None,
    )
    reviewer = next(
        (
            meta_by_id.get(rnd.comment_id, {}).get("author_persona")
            for rnd in (state.rounds if state is not None else [])
            if meta_by_id.get(rnd.comment_id, {}).get("author_persona")
        ),
        None,
    )
    if writer and reviewer and item_status != "stopped":
        summary = f"{writer} wrote it and {reviewer} reviewed it. {summary}"
    fold_summary = _fold_summary(events)

    merge_check: dict[str, Any] | None = None
    newest_pr = next(
        (pr for pr in reversed(prs) if pr.get("head_sha")), None
    )
    if newest_pr is not None:
        posted_state = await db.scalar(
            select(MergeCheckPost.posted_state).where(
                MergeCheckPost.project_id == project_id,
                MergeCheckPost.provider == newest_pr["provider"],
                MergeCheckPost.repo == newest_pr["repo"],
                MergeCheckPost.head_sha == newest_pr["head_sha"],
            )
        )
        if posted_state:
            merge_check = {"state": posted_state}

    return {
        "ticket_id": ticket.id,
        "title": ticket.title,
        "events": events,
        "trail": trail["trail"],
        "trail_truncated": trail["trail_truncated"],
        "summary": summary,
        "fold_summary": fold_summary,
        "merge_check": merge_check,
        "prs": prs,
        "releases": releases_out,
        "deployments": deployments_out,
        "history_truncated": history_truncated,
    }
