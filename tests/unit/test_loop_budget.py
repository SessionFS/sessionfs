"""Unit tests for review-loop budget status (Review Loop R3, Brief D2).

The cost-budget hit phrase must not leak a dollar amount to non-admin
watchers; token and round figures are fine. The no-progress counting
(redesign item 8) is tested here too: it is pure, so the edge cases
(no head, same head, a new head resetting the window, a still-running
run counting toward the window) stay in this file.
"""

from __future__ import annotations

from decimal import Decimal

from sessionfs.server.db.models import AgentRun
from sessionfs.server.services.loop_budget import (
    BudgetConfig,
    BudgetStatus,
    implementer_progress,
    no_progress_acknowledged,
    no_progress_threshold,
)


def _status(**kwargs) -> BudgetStatus:
    config = BudgetConfig(
        token_budget=kwargs.pop("token_budget", None),
        cost_budget_usd=kwargs.pop("cost_budget_usd", None),
        max_review_rounds=kwargs.pop("max_review_rounds", None),
    )
    return BudgetStatus(config=config, **kwargs)


def _run(
    *,
    role: str = "implementer",
    head: str | None = None,
    tokens: int = 0,
    persona: str = "writer",
    cost: str | None = None,
    cost_basis: str | None = "reported",
) -> AgentRun:
    return AgentRun(
        role=role,
        head_sha=head,
        input_tokens=tokens,
        persona_name=persona,
        cost_usd=Decimal(cost) if cost is not None else None,
        cost_basis=cost_basis,
    )


def test_cost_limit_summary_has_no_dollar_figure():
    status = _status(cost_budget_usd=12.50, cost_usd_used=Decimal("13"))
    assert status.cost_exceeded is True
    assert status.limit_summary() == "a cost budget"
    assert "$" not in status.limit_summary()
    assert "12.50" not in status.limit_summary()


def test_token_limit_summary_keeps_figure():
    status = _status(token_budget=1000, tokens_used=1000)
    assert status.token_exceeded is True
    assert status.limit_summary() == "token budget of 1,000"


def test_round_limit_summary_keeps_figure():
    status = _status(max_review_rounds=3, rounds_used=3)
    assert status.rounds_exceeded is True
    assert status.limit_summary() == "review-round cap of 3"


def test_token_limit_reported_before_cost():
    status = _status(
        token_budget=1000,
        tokens_used=1000,
        cost_budget_usd=12.50,
        cost_usd_used=Decimal("13"),
    )
    assert status.limit_summary() == "token budget of 1,000"


# ── no-progress counting (redesign item 8) ────────────────────────


def test_no_progress_threshold_floor_and_no_budget():
    assert no_progress_threshold(None) == 200_000
    assert no_progress_threshold(0) == 50_000
    assert no_progress_threshold(100_000) == 50_000
    assert no_progress_threshold(199_999) == 50_000
    assert no_progress_threshold(200_000) == 50_000
    assert no_progress_threshold(400_000) == 100_000


def test_progress_no_head_counts_everything_and_has_no_change_head():
    runs = [_run(tokens=100), _run(tokens=50)]
    progress = implementer_progress(runs)
    assert progress.tokens_since_change == 150
    assert progress.last_change_head_sha is None
    assert progress.writer == "writer"


def test_progress_same_head_counts_together_without_reset():
    runs = [
        _run(head="abc", tokens=100),
        _run(head="abc", tokens=50),
    ]
    progress = implementer_progress(runs)
    assert progress.tokens_since_change == 150
    assert progress.last_change_head_sha == "abc"


def test_progress_new_head_resets_window():
    runs = [
        _run(head="abc", tokens=100),
        _run(head="abc", tokens=50),
        _run(head="def", tokens=30),
    ]
    progress = implementer_progress(runs)
    assert progress.tokens_since_change == 30
    assert progress.last_change_head_sha == "def"


def test_progress_running_run_counts_toward_window():
    # A still-running implementer run has no head yet; it must still count.
    runs = [
        _run(head="abc", tokens=100),
        _run(head=None, tokens=25),
    ]
    progress = implementer_progress(runs)
    assert progress.tokens_since_change == 125
    assert progress.last_change_head_sha == "abc"


def test_progress_reviewer_runs_do_not_count():
    runs = [
        _run(role="reviewer", head="abc", tokens=999),
        _run(head="abc", tokens=10),
    ]
    progress = implementer_progress(runs)
    assert progress.tokens_since_change == 10
    assert progress.writer == "writer"


def test_progress_tokens_before_first_change_are_discarded():
    # Spend before the first push is not "since a change" — the first push
    # starts the window at zero.
    runs = [
        _run(head=None, tokens=500),
        _run(head="abc", tokens=10),
    ]
    progress = implementer_progress(runs)
    assert progress.tokens_since_change == 10
    assert progress.last_change_head_sha == "abc"


def test_progress_cost_counts_only_reported_and_estimated():
    runs = [
        _run(head="abc", tokens=100, cost="1.00", cost_basis="reported"),
        _run(head="abc", tokens=50, cost="2.00", cost_basis="estimated"),
        _run(head="abc", tokens=10, cost="9.00", cost_basis="plan"),
    ]
    progress = implementer_progress(runs)
    assert progress.cost_usd_since_change == Decimal("3.00")


def test_progress_writer_is_latest_implementer_persona():
    runs = [
        _run(head="abc", tokens=10, persona="first"),
        _run(head="abc", tokens=10, persona="second"),
    ]
    progress = implementer_progress(runs)
    assert progress.writer == "second"


def test_acknowledgement_needs_a_stored_token_value():
    progress = implementer_progress([_run(head="abc", tokens=50_000)])
    assert not no_progress_acknowledged(
        progress, progress_ack_tokens=None, progress_ack_head_sha="abc", threshold=50_000
    )


def test_acknowledgement_silences_below_ack_plus_threshold():
    progress = implementer_progress([_run(head="abc", tokens=50_000)])
    assert no_progress_acknowledged(
        progress, progress_ack_tokens=50_000, progress_ack_head_sha="abc", threshold=50_000
    )


def test_acknowledgement_returns_after_another_threshold():
    # Acked at 50,000; the warning comes back only once spending passes
    # ack (50,000) + threshold (50,000) = 100,000.
    at_ack = implementer_progress([_run(head="abc", tokens=50_000)])
    assert no_progress_acknowledged(
        at_ack, progress_ack_tokens=50_000, progress_ack_head_sha="abc", threshold=50_000
    )
    still_below = implementer_progress([_run(head="abc", tokens=99_999)])
    assert no_progress_acknowledged(
        still_below, progress_ack_tokens=50_000, progress_ack_head_sha="abc", threshold=50_000
    )
    re_triggered = implementer_progress([_run(head="abc", tokens=100_000)])
    assert not no_progress_acknowledged(
        re_triggered, progress_ack_tokens=50_000, progress_ack_head_sha="abc", threshold=50_000
    )


def test_acknowledgement_is_invalid_after_a_new_change():
    # A new head commit invalidates the acknowledgement: the stored head no
    # longer matches the current last change.
    progress = implementer_progress([_run(head="def", tokens=1)])
    assert not no_progress_acknowledged(
        progress, progress_ack_tokens=50_000, progress_ack_head_sha="abc", threshold=50_000
    )
