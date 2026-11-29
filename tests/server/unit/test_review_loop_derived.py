"""Review Loop redesign part B — unit tests for the derived read-only helpers.

Covers ``build_trail`` (every kind and outcome and the 50-step cap),
``build_budget_projection`` (null-until-fix, problems-fixed and the
suggested-add rounding), and the deterministic sentence templates
(write / fix / review / summary), including no-dollars, zero problems,
many problems and a stopped loop.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import pytest

from sessionfs.server.services.review_loop import (
    _fix_sentence,
    _review_sentence,
    _story_summary,
    _write_sentence,
    build_budget_projection,
    build_trail,
)
from sessionfs.server.services.review_state import (
    VERDICT_CHANGES,
    VERDICT_CLEAN,
    ReviewFinding,
    ReviewRound,
    ReviewState,
)

_T0 = datetime(2026, 11, 1, 12, 0, tzinfo=timezone.utc)


def _run(
    *,
    role: str = "implementer",
    status: str = "passed",
    head_sha: str | None = None,
    at: datetime | None = None,
    cost_basis: str = "reported",
    cost_usd: Decimal | None = None,
    tokens: int = 0,
    model: str | None = None,
    review_round: int | None = None,
) -> Any:
    return SimpleNamespace(
        role=role,
        status=status,
        head_sha=head_sha,
        occurred_at=at,
        created_at=at,
        cost_basis=cost_basis,
        cost_usd=cost_usd,
        input_tokens=tokens,
        output_tokens=0,
        cache_read_tokens=0,
        cache_write_tokens=0,
        model=model,
        review_round=review_round,
    )


def _round(
    round_no: int,
    *,
    verdict: str = VERDICT_CHANGES,
    raw_verdict: str | None = None,
    at: datetime | None = None,
    comment_id: str | None = None,
) -> ReviewRound:
    return ReviewRound(
        round=round_no,
        verdict=verdict,
        raw_verdict=raw_verdict if raw_verdict is not None else verdict,
        comment_id=comment_id or f"tc_{round_no}",
        timestamp=at or _T0 + timedelta(hours=round_no),
        findings_raised=0,
    )


def _finding(
    round_no: int,
    *,
    severity: str = "HIGH",
    text: str = "a problem",
    harm: str | None = "money-spent",
    closed_round: int | None = None,
    comment_id: str | None = None,
) -> ReviewFinding:
    return ReviewFinding(
        severity=severity,
        text=text,
        round=round_no,
        raised_at=_T0 + timedelta(hours=round_no),
        raised_comment_id=comment_id or f"tc_{round_no}",
        closed_round=closed_round,
        harm=harm,
    )


def _state(
    rounds: list[ReviewRound],
    open_findings: list[ReviewFinding] | None = None,
    closed_findings: list[ReviewFinding] | None = None,
) -> ReviewState:
    return ReviewState(
        rounds=rounds,
        open_findings=open_findings or [],
        closed_findings=closed_findings or [],
    )


# ── trail ─────────────────────────────────────────────────────────


def test_trail_interleaves_write_review_fix_review_chronologically():
    t1 = _T0
    t2 = _T0 + timedelta(hours=1)
    t3 = _T0 + timedelta(hours=2)
    t4 = _T0 + timedelta(hours=3)

    write = _run(
        head_sha="a" * 40, at=t1, tokens=100,
        cost_usd=Decimal("0.330000"), model="deepseek-v4",
    )
    fix = _run(head_sha="b" * 40, at=t3, tokens=80, cost_usd=Decimal("0.100000"))
    reviewer1 = _run(
        role="reviewer", at=t2, tokens=50,
        cost_usd=Decimal("0.050000"), review_round=1,
    )
    reviewer2 = _run(
        role="reviewer", at=t4, tokens=20,
        cost_usd=Decimal("0.020000"), review_round=2,
    )
    runs = [write, reviewer1, fix, reviewer2]

    r1 = _round(1, verdict=VERDICT_CHANGES, at=t2, comment_id="c1")
    r2 = _round(2, verdict=VERDICT_CLEAN, raw_verdict="VERIFIED-CLEAN", at=t4, comment_id="c2")
    state = _state(
        [r1, r2],
        open_findings=[],
        closed_findings=[_finding(1, text="sql", harm="money-spent", closed_round=2)],
    )
    comments = [
        {"id": "c1", "reviewed_commit": "a" * 40},
        {"id": "c2", "reviewed_commit": "b" * 40},
    ]

    out = build_trail(
        runs=runs, state=state, comments=comments,
        item_status=None, stopped_at=None, show_dollars=True,
    )
    trail = out["trail"]
    assert out["trail_truncated"] is False
    assert [s["kind"] for s in trail] == ["write", "review", "fix", "review"]

    write_step, rev1, fix_step, rev2 = trail
    assert write_step == {
        "kind": "write", "outcome": None, "commit": "a" * 40,
        "at": t1.isoformat(), "tokens": 100, "cost_usd": "0.330000",
    }
    assert rev1["outcome"] == "found_problems"
    assert rev1["commit"] == "a" * 40
    assert rev1["tokens"] == 50
    assert rev1["cost_usd"] == "0.050000"
    assert fix_step["kind"] == "fix"
    assert fix_step["commit"] == "b" * 40
    assert rev2["outcome"] == "found_nothing"
    assert rev2["tokens"] == 20


def test_trail_dollar_keys_absent_when_not_visible():
    runs = [_run(head_sha="a" * 40, at=_T0, tokens=10, cost_usd=Decimal("1.000000"))]
    out = build_trail(
        runs=runs, state=None, comments=[],
        item_status=None, stopped_at=None, show_dollars=False,
    )
    step = out["trail"][0]
    assert step["tokens"] == 10
    assert "cost_usd" not in step


def test_trail_working_and_stopped_are_appended_at_the_end():
    write = _run(head_sha="a" * 40, at=_T0, tokens=1)
    working = _run(role="reviewer", status="running", at=_T0 + timedelta(hours=1), tokens=2)
    runs = [write, working]
    out = build_trail(
        runs=runs, state=None, comments=[],
        item_status="stopped", stopped_at=_T0 + timedelta(hours=2),
        show_dollars=False,
    )
    kinds = [s["kind"] for s in out["trail"]]
    assert kinds == ["write", "working", "stopped"]
    assert out["trail"][-1]["tokens"] is None
    assert out["trail"][-1]["at"] == (_T0 + timedelta(hours=2)).isoformat()


def test_trail_cap_keeps_newest_50_and_flags_truncation():
    runs = [
        _run(head_sha=f"{i:040x}", at=_T0 + timedelta(minutes=i), tokens=1)
        for i in range(60)
    ]
    out = build_trail(
        runs=runs, state=None, comments=[],
        item_status=None, stopped_at=None, show_dollars=False,
    )
    assert out["trail_truncated"] is True
    assert len(out["trail"]) == 50
    # The first (oldest) 10 steps — one write then nine fixes — are dropped.
    assert out["trail"][0]["kind"] == "fix"


def test_trail_outcomes_found_problems_nothing_new_and_strict_clean():
    t1 = _T0
    t2 = _T0 + timedelta(hours=1)
    t3 = _T0 + timedelta(hours=2)
    # R1 raises a new problem -> found_problems.
    r1 = _round(1, verdict=VERDICT_CHANGES, at=t1, comment_id="c1")
    # R2 re-raises the same problem only -> nothing_new.
    r2 = _round(2, verdict=VERDICT_CHANGES, at=t2, comment_id="c2")
    # R3 is a strict VERIFIED-CLEAN -> found_nothing.
    r3 = _round(3, verdict=VERDICT_CLEAN, raw_verdict="VERIFIED-CLEAN", at=t3, comment_id="c3")

    state = _state(
        [r1, r2, r3],
        open_findings=[],
        closed_findings=[
            _finding(1, text="sql injection", harm="money-spent", comment_id="c1", closed_round=3),
            _finding(2, text="sql injection", harm="money-spent", comment_id="c2", closed_round=3),
        ],
    )
    comments = [{"id": "c1"}, {"id": "c2"}, {"id": "c3"}]
    out = build_trail(
        runs=[_run(role="reviewer", at=t1, review_round=1)],
        state=state, comments=comments,
        item_status=None, stopped_at=None, show_dollars=False,
    )
    outcomes = [s["outcome"] for s in out["trail"]]
    assert outcomes == ["found_problems", "nothing_new", "found_nothing"]


def test_trail_alias_approved_is_not_strict_clean():
    # APPROVED folds to VERIFIED-CLEAN for display but must NOT be
    # "found_nothing" — the strict seam only honours the literal phrase.
    r1 = _round(1, verdict=VERDICT_CLEAN, raw_verdict="APPROVED", at=_T0, comment_id="c1")
    state = _state([r1], open_findings=[], closed_findings=[])
    out = build_trail(
        runs=[], state=state, comments=[{"id": "c1"}],
        item_status=None, stopped_at=None, show_dollars=False,
    )
    assert out["trail"][0]["outcome"] == "nothing_new"


def test_trail_no_state_yields_only_write_and_fix():
    runs = [
        _run(head_sha="a" * 40, at=_T0, tokens=1),
        _run(head_sha="b" * 40, at=_T0 + timedelta(hours=1), tokens=1),
    ]
    out = build_trail(
        runs=runs, state=None, comments=[],
        item_status=None, stopped_at=None, show_dollars=False,
    )
    assert [s["kind"] for s in out["trail"]] == ["write", "fix"]


# ── budget projection ─────────────────────────────────────────────


def test_budget_projection_null_without_a_review_after_a_fix():
    # Only a write (no fix yet): nothing to project from.
    runs = [_run(head_sha="a" * 40, at=_T0, tokens=100)]
    r1 = _round(1, verdict=VERDICT_CHANGES, at=_T0 + timedelta(hours=1))
    state = _state([r1], open_findings=[_finding(1)])
    assert build_budget_projection(runs=runs, state=state, show_dollars=True) is None


def test_budget_projection_counts_problems_fixed_and_suggests_add():
    t1 = _T0
    t2 = _T0 + timedelta(hours=1)
    t3 = _T0 + timedelta(hours=2)
    t4 = _T0 + timedelta(hours=3)

    write = _run(head_sha="a" * 40, at=t1, tokens=1000)
    fix = _run(head_sha="b" * 40, at=t3, tokens=12000, cost_usd=Decimal("0.250000"))
    reviewer2 = _run(
        role="reviewer", at=t4, tokens=4000,
        cost_usd=Decimal("0.100000"), review_round=2,
    )
    runs = [write, fix, reviewer2]

    r1 = _round(1, verdict=VERDICT_CHANGES, at=t2, comment_id="c1")
    r2 = _round(2, verdict=VERDICT_CHANGES, at=t4, comment_id="c2")
    # R1 raised two problems; R2 re-raises only p2 -> p1 was fixed, p2 open.
    state = _state(
        [r1, r2],
        open_findings=[
            _finding(1, text="p1", harm="crash", comment_id="c1"),
            _finding(1, text="p2", harm="data-exposed", comment_id="c1"),
            _finding(2, text="p2", harm="data-exposed", comment_id="c2"),
        ],
        closed_findings=[],
    )
    proj = build_budget_projection(runs=runs, state=state, show_dollars=True)
    assert proj is not None
    assert proj["last_round_problems_fixed"] == 1
    assert proj["open_problems"] == 1
    # tokens = fix (12000) + reviewer round 2 (4000) = 16000.
    assert proj["last_round_tokens"] == 16000
    # ratio = ceil(1/1) = 1 -> add 16000 -> round up to 20000 tokens.
    assert proj["suggested_add_tokens"] == 20000
    # cost = 0.25 + 0.10 = 0.35 -> round up to next $0.10 = $0.40.
    assert proj["last_round_cost_usd"] == pytest.approx(0.35, abs=1e-6)
    assert proj["suggested_add_usd"] == pytest.approx(0.40, abs=1e-6)


def test_budget_projection_suggested_add_scales_with_open_problems():
    t2 = _T0 + timedelta(hours=1)
    t3 = _T0 + timedelta(hours=2)
    t4 = _T0 + timedelta(hours=3)

    write = _run(head_sha="a" * 40, at=_T0)
    fix = _run(head_sha="b" * 40, at=t3, tokens=6000, cost_usd=Decimal("0.200000"))
    reviewer2 = _run(
        role="reviewer", at=t4, tokens=1000,
        cost_usd=Decimal("0.050000"), review_round=2,
    )
    runs = [write, fix, reviewer2]

    r1 = _round(1, verdict=VERDICT_CHANGES, at=t2, comment_id="c1")
    r2 = _round(2, verdict=VERDICT_CHANGES, at=t4, comment_id="c2")
    # R1 raised p0 and p1; R2 drops p0 (fixed) and adds p2 -> one fixed, two open.
    state = _state(
        [r1, r2],
        open_findings=[
            _finding(1, text="p0", harm="crash", comment_id="c1"),
            _finding(1, text="p1", harm="crash", comment_id="c1"),
            _finding(2, text="p1", harm="crash", comment_id="c2"),
            _finding(2, text="p2", harm="money-spent", comment_id="c2"),
        ],
        closed_findings=[],
    )
    proj = build_budget_projection(runs=runs, state=state, show_dollars=True)
    assert proj is not None
    assert proj["last_round_problems_fixed"] == 1
    assert proj["open_problems"] == 2
    # tokens = fix (6000) + reviewer round 2 (1000) = 7000.
    assert proj["last_round_tokens"] == 7000
    # ratio = ceil(2/1) = 2 -> add 14000 -> round up to next 10000 = 20000.
    assert proj["suggested_add_tokens"] == 20000
    # cost = 0.20 + 0.05 = 0.25 -> * 2 = 0.50 -> round up to next $0.10 = $0.50.
    assert proj["last_round_cost_usd"] == pytest.approx(0.25, abs=1e-6)
    assert proj["suggested_add_usd"] == pytest.approx(0.50, abs=1e-6)


def test_budget_projection_suggested_null_when_nothing_fixed():
    t2 = _T0 + timedelta(hours=1)
    t3 = _T0 + timedelta(hours=2)
    t4 = _T0 + timedelta(hours=3)

    write = _run(head_sha="a" * 40, at=_T0)
    fix = _run(head_sha="b" * 40, at=t3, tokens=5000)
    runs = [write, fix]

    r1 = _round(1, verdict=VERDICT_CHANGES, at=t2, comment_id="c1")
    r2 = _round(2, verdict=VERDICT_CHANGES, at=t4, comment_id="c2")
    # Nothing was open before the fix (round 1 raised nothing), so fixed == 0.
    state = _state(
        [r1, r2],
        open_findings=[_finding(2, text="p", harm="crash", comment_id="c2")],
        closed_findings=[],
    )
    proj = build_budget_projection(runs=runs, state=state, show_dollars=True)
    assert proj is not None
    assert proj["last_round_problems_fixed"] == 0
    assert proj["suggested_add_tokens"] is None
    assert proj["suggested_add_usd"] is None


def test_budget_projection_omits_dollar_keys_when_not_visible():
    t2 = _T0 + timedelta(hours=1)
    t3 = _T0 + timedelta(hours=2)
    t4 = _T0 + timedelta(hours=3)
    write = _run(head_sha="a" * 40, at=_T0)
    fix = _run(head_sha="b" * 40, at=t3, tokens=5000)
    r1 = _round(1, verdict=VERDICT_CHANGES, at=t2)
    r2 = _round(2, verdict=VERDICT_CHANGES, at=t4)
    state = _state([r1, r2], open_findings=[_finding(2)], closed_findings=[])
    proj = build_budget_projection(runs=[write, fix], state=state, show_dollars=False)
    assert proj is not None
    assert "last_round_cost_usd" not in proj
    assert "suggested_add_usd" not in proj
    assert proj["suggested_add_tokens"] is None


# ── sentence templates ────────────────────────────────────────────


def test_write_sentence_with_and_without_dollars():
    run = _run(model="deepseek-v4", cost_usd=Decimal("0.330000"))
    assert _write_sentence(run, show_dollars=True) == "deepseek-v4 wrote the first version ($0.33)."
    assert _write_sentence(run, show_dollars=False) == "deepseek-v4 wrote the first version."


def test_write_sentence_falls_back_to_generic_implementer():
    run = _run(model=None, cost_usd=Decimal("0"))
    assert _write_sentence(run, show_dollars=False) == "the implementer wrote the first version."


def test_fix_sentence_uses_short_sha():
    assert _fix_sentence(_run(head_sha="abc1234" + "0" * 33)) == (
        "the implementer fixed it in commit abc1234."
    )
    assert _fix_sentence(_run(head_sha=None)) == "the implementer fixed it."


def test_review_sentence_found_nothing():
    sent = _review_sentence(
        outcome="found_nothing", reviewer="codex-reviewer",
        commit="3f9a2c1" + "0" * 33, problems=[],
    )
    assert sent == "codex-reviewer checked commit 3f9a2c1 and found nothing."


def test_review_sentence_found_nothing_without_commit():
    sent = _review_sentence(
        outcome="found_nothing", reviewer="codex-reviewer", commit=None, problems=[]
    )
    assert sent == "codex-reviewer checked it and found nothing."


def test_review_sentence_single_problem_with_known_harm():
    f = _finding(1, text="sql", harm="money-spent")
    sent = _review_sentence(
        outcome="found_problems", reviewer="codex-reviewer", commit=None, problems=[f]
    )
    assert sent == "codex-reviewer reviewed it and found one problem that would cost money."


def test_review_sentence_single_problem_unknown_harm():
    f = _finding(1, text="sql", harm="other")
    sent = _review_sentence(
        outcome="found_problems", reviewer="codex-reviewer", commit=None, problems=[f]
    )
    assert sent == "codex-reviewer reviewed it and found a problem."


def test_review_sentence_many_problems():
    problems = [_finding(1, text="a", harm="crash"), _finding(1, text="b", harm="crash")]
    sent = _review_sentence(
        outcome="found_problems", reviewer="codex-reviewer", commit=None, problems=problems
    )
    assert sent == "codex-reviewer reviewed it and found two problems."


def test_review_sentence_nothing_new():
    sent = _review_sentence(
        outcome="nothing_new", reviewer="codex-reviewer", commit=None, problems=[]
    )
    assert sent == "codex-reviewer reviewed it and found nothing new."


# ── story summary ─────────────────────────────────────────────────


def test_summary_clean_one_problem_with_dollars():
    r1 = _round(1, verdict=VERDICT_CHANGES)
    r2 = _round(2, verdict=VERDICT_CHANGES)
    r3 = _round(3, verdict=VERDICT_CLEAN, raw_verdict="VERIFIED-CLEAN")
    state = _state(
        [r1, r2, r3],
        open_findings=[],
        closed_findings=[_finding(1, text="x", harm="money-spent", closed_round=3)],
    )
    summary = _story_summary(
        state=state, stopped=False, total_cost=Decimal("0.66"), show_dollars=True
    )
    assert summary == (
        "After 3 review rounds the reviewer found nothing on the commit in the "
        "pull request. One real problem was caught and fixed on the way. "
        "Total cost $0.66."
    )


def test_summary_clean_many_problems_and_no_dollars():
    r1 = _round(1, verdict=VERDICT_CHANGES)
    r2 = _round(2, verdict=VERDICT_CLEAN, raw_verdict="VERIFIED-CLEAN")
    state = _state(
        [r1, r2],
        open_findings=[],
        closed_findings=[
            _finding(1, text="a", harm="crash", closed_round=2),
            _finding(1, text="b", harm="crash", closed_round=2),
        ],
    )
    summary = _story_summary(
        state=state, stopped=False, total_cost=Decimal("1.00"), show_dollars=False
    )
    assert summary == (
        "After 2 review rounds the reviewer found nothing on the commit in the "
        "pull request. Two real problems were caught and fixed on the way."
    )
    assert "Total cost" not in summary


def test_summary_stopped_loop():
    summary = _story_summary(
        state=None, stopped=True, total_cost=Decimal("0"), show_dollars=True
    )
    assert summary == "The loop was stopped. Nothing was merged."


def test_summary_still_open_problems():
    r1 = _round(1, verdict=VERDICT_CHANGES)
    state = _state([r1], open_findings=[_finding(1, text="x", harm="crash")])
    summary = _story_summary(
        state=state, stopped=False, total_cost=Decimal("0.20"), show_dollars=True
    )
    assert summary == "The reviewer found problems that are still open. Total cost $0.20."


def test_summary_in_progress_no_dollars():
    r1 = _round(1, verdict=VERDICT_CHANGES)
    state = _state([r1], open_findings=[])
    summary = _story_summary(
        state=state, stopped=False, total_cost=Decimal("0.20"), show_dollars=False
    )
    assert summary == "The loop is still in progress."
