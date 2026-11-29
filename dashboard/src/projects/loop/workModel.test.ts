import { describe, expect, it } from 'vitest';
import type { LoopChild, TrailStep } from '../../api/reviewLoop';
import { workLoops } from './fixtures';
import {
  capsHit,
  lastRoundLine,
  needsYouHeadline,
  noProgressLead,
  nowSentence,
  openProblem,
  outOfBudgetTitle,
  planRaise,
  roundsAndCost,
  sortWork,
  spendLine,
} from './workModel';

const children = (usd = true) => workLoops(usd)[0].children;
const parked = (usd = true) => children(usd)[0];
const step = (kind: TrailStep['kind'], outcome: TrailStep['outcome'] = null): TrailStep => ({ kind, outcome, commit: null, at: '2026-11-29T10:00:00Z', tokens: null });
const withTrail = (trail: TrailStep[]): LoopChild => ({ ...children()[2], trail });

describe('sortWork', () => {
  it('puts each child in one section', () => {
    const s = sortWork(workLoops());
    const ids = (k: keyof typeof s) => s[k].map((i) => i.child.ticket_id);
    expect(ids('outOfBudget')).toEqual(['tk_child2']);
    expect(ids('ready')).toEqual(['tk_child1']);
    expect(ids('noProgress')).toEqual(['tk_child4']);
    expect(ids('inProgress')).toEqual(['tk_child3']);
    expect(ids('stopped')).toEqual(['tk_child5']);
    expect(ids('finishedThisWeek')).toEqual(['tk_child6']);
  });
  it('moves a ready change whose pull request merged to finished', () => {
    const l = workLoops();
    l[0].children[1] = { ...l[0].children[1], pull_request: { provider: 'github', number: 14, url: 'https://github.com/a/b/pull/14', state: 'merged' } };
    const s = sortWork(l);
    expect(s.ready).toHaveLength(0);
    expect(s.finishedThisWeek.map((i) => i.child.ticket_id)).toContain('tk_child1');
  });

  it('leaves out work finished more than a week ago and cancelled tickets', () => {
    const l = workLoops();
    const later = Date.now() + 8 * 24 * 3600_000;
    expect(sortWork(l, later).finishedThisWeek).toHaveLength(0);
    l[0].children[2] = { ...l[0].children[2], status: 'cancelled' };
    expect(sortWork(l).inProgress.map((i) => i.child.ticket_id)).toEqual([]);
  });
});

describe('no change yet', () => {
  it('reads the spend in dollars when sent, else tokens', () => {
    expect(noProgressLead(children()[3])).toBe('deepseek-v4 has spent $0.41 on');
    expect(noProgressLead(children(false)[3])).toBe('deepseek-v4 has spent 220k tokens on');
    expect(noProgressLead(children()[2])).toBeNull();
  });
});

describe('headline', () => {
  it('counts what needs a person', () => {
    expect(needsYouHeadline(0)).toBe('Nothing needs you right now.');
    expect(needsYouHeadline(1)).toBe('1 thing needs you.');
    expect(needsYouHeadline(2)).toBe('2 things need you.');
  });
});

describe('out of budget', () => {
  it('says how many problems are open', () => {
    expect(outOfBudgetTitle(parked())).toEqual({ lead: 'Expose spend endpoint', rest: ' ran out of budget with 2 problems open' });
    const none = { ...parked(), budget_projection: null, harmful_open: 0 };
    expect(outOfBudgetTitle(none).rest).toBe(' ran out of budget');
  });

  it('raises the hit caps by the suggestion, from what was spent, with an exact undo', () => {
    const plan = planRaise(parked())!;
    expect(plan.patch).toEqual({ token_budget: 410_000 + 300_000, cost_budget_usd: 1.92 });
    expect(plan.undo).toEqual({ token_budget: 400_000, cost_budget_usd: 1.1 });
    expect(plan.usdLabel).toBe('$0.80');
    expect(plan.tokensLabel).toBe('300k tokens');
  });

  it('never sends a dollar cap for people who cannot see dollars', () => {
    const plan = planRaise(parked(false))!;
    expect(plan.patch).toEqual({ token_budget: 710_000 });
    expect(plan.usdLabel).toBeNull();
  });

  it('asks a person to choose when there is no projection, no suggestion, or a round cap', () => {
    expect(planRaise({ ...parked(), budget_projection: null })).toBeNull();
    expect(planRaise({ ...parked(), budget_projection: { ...parked().budget_projection!, suggested_add_tokens: null, suggested_add_usd: null } })).toBeNull();
    const rounds = { ...parked(), budget: { ...parked().budget, max_rounds: 2 }, round: 2 };
    expect(capsHit(rounds).rounds).toBe(true);
    expect(planRaise(rounds)).toBeNull();
  });

  it('describes the last round only from the projection', () => {
    expect(lastRoundLine(parked())).toBe('The last round fixed 1 problem for $0.40.');
    expect(lastRoundLine(parked(false))).toBe('The last round fixed 1 problem.');
    expect(lastRoundLine({ ...parked(), budget_projection: null })).toBeNull();
  });

  it('turns a finding into a harm label, plain text and file:line', () => {
    expect(openProblem({ severity: 'HIGH', text: '`src/routes/keys.py:88` any org member can read the org key (harm: data-exposed)', harm: 'data-exposed' })).toEqual({
      label: 'Data exposed',
      harmful: true,
      text: 'Any org member can read the org key',
      where: 'src/routes/keys.py:88',
    });
    expect(openProblem({ severity: 'LOW', text: 'Naming nit', harm: null })).toEqual({ label: 'Low', harmful: false, text: 'Naming nit', where: null });
  });
});

describe('ready and in progress', () => {
  it('shows rounds and dollars only when present', () => {
    expect(roundsAndCost(children()[1])).toBe('3 review rounds, $0.66.');
    expect(roundsAndCost(children(false)[1])).toBe('3 review rounds.');
  });

  it('reads what is happening now from the trail', () => {
    expect(nowSentence(withTrail([]))).toBe('Waiting for a runner to pick it up.');
    expect(nowSentence(withTrail([step('working')]))).toBe('The agent is writing the change. No review yet.');
    expect(nowSentence(withTrail([step('write'), step('working')]))).toBe('Review round 1 is under way.');
    expect(nowSentence(withTrail([step('write'), step('review', 'found_problems'), step('fix'), step('working')]))).toBe('Review round 2 is under way.');
    expect(nowSentence(withTrail([step('write'), step('review', 'found_problems'), step('working')]))).toBe('The agent is fixing what review round 1 found.');
    expect(nowSentence(withTrail([step('write'), step('review', 'found_problems')]))).toBe('Review round 1 found problems. Waiting for the fix.');
    expect(nowSentence(withTrail([step('write')]))).toBe('Waiting for review round 1.');
    // The server's working role wins over the guess from the order.
    const working = (role: string): TrailStep => ({ ...step('working'), working_role: role });
    expect(nowSentence(withTrail([step('write'), step('review', 'found_problems'), working('reviewer')]))).toBe('Review round 2 is under way.');
    expect(nowSentence(withTrail([step('write'), working('implementer')]))).toBe('The agent is writing the change. No review yet.');
    expect(nowSentence(withTrail([step('write'), step('review', 'found_problems'), step('fix'), working('implementer')]))).toBe('The agent is working on the change.');
  });

  it('shows dollars of the dollar budget, else the share of budget, never a token count', () => {
    expect(spendLine(children()[2])).toMatchObject({ text: '$0.52 of $1.10', pct: 48 });
    const noUsd = spendLine(children(false)[2]);
    expect(noUsd.text).toBe('48% of budget used');
    expect(noUsd.text).not.toMatch(/token/);
    expect(noUsd.tokens).toBe('190k of 400k tokens');
    expect(spendLine({ ...children(false)[2], budget: {} }).text).toBe('');
  });
});
