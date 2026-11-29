import type { Harm, Loop, LoopBudgetPatch, LoopChild, TrailStep } from '../../api/reviewLoop';
import { formatTokens, formatUsd, HARM_LABEL, isHarmful, plural } from './format';

/*
 * Review Loop → Work: which card each loop child belongs on, and the plain
 * sentences on those cards. Pure, so every rule is tested on its own. Only
 * what the server recorded is shown; nothing here is estimated.
 */

export interface WorkItem {
  loop: Loop;
  child: LoopChild;
}
export interface WorkSections {
  /** The writer keeps spending without a new commit. */
  noProgress: WorkItem[];
  outOfBudget: WorkItem[];
  ready: WorkItem[];
  inProgress: WorkItem[];
  stopped: WorkItem[];
  finishedThisWeek: WorkItem[];
}

const FINISHED = new Set(['done', 'closed', 'resolved']);
const GONE = new Set(['cancelled', 'dismissed']);
const WEEK_MS = 7 * 24 * 3600_000;

export function lastStepAt(child: LoopChild): string | null {
  const steps = child.trail ?? [];
  for (let i = steps.length - 1; i >= 0; i--) if (steps[i].at) return steps[i].at;
  return null;
}

/** Each child lands in exactly one section. */
export function sortWork(loops: Loop[], now: number = Date.now()): WorkSections {
  const out: WorkSections = { noProgress: [], outOfBudget: [], ready: [], inProgress: [], stopped: [], finishedThisWeek: [] };
  for (const loop of loops) {
    for (const child of loop.children) {
      const item = { loop, child };
      if (GONE.has(child.status)) continue;
      if (child.item_status === 'stopped') out.stopped.push(item);
      else if (FINISHED.has(child.status) || child.pull_request?.state === 'merged') {
        const at = Date.parse(lastStepAt(child) ?? '');
        if (!Number.isNaN(at) && now - at <= WEEK_MS) out.finishedThisWeek.push(item);
      } else if (child.needs_human) out.outOfBudget.push(item);
      else if (child.no_progress) out.noProgress.push(item);
      else if (child.ready) out.ready.push(item);
      else out.inProgress.push(item);
    }
  }
  return out;
}

export function needsYouHeadline(count: number): string {
  if (count === 0) return 'Nothing needs you right now.';
  return count === 1 ? '1 thing needs you.' : `${count} things need you.`;
}

/** Whether this caller's responses carry dollars. */
export const hasDollars = (child: LoopChild) => child.cost_usd !== undefined;

/* ── No change yet ── */

/** "deepseek-v4 has spent $0.41 on" — dollars when sent, else tokens. Title follows. */
export function noProgressLead(child: LoopChild): string | null {
  const np = child.no_progress;
  if (!np) return null;
  const spent = np.cost_usd_since_change != null ? formatUsd(np.cost_usd_since_change) : `${formatTokens(np.tokens_since_change)} tokens`;
  return `${np.writer || 'The agent'} has spent ${spent} on`;
}

/* ── Out of budget ── */

export function outOfBudgetTitle(child: LoopChild): { lead: string; rest: string } {
  const open = child.budget_projection?.open_problems ?? child.harmful_open;
  return {
    lead: child.title,
    rest: open > 0 ? ` ran out of budget with ${plural(open, 'problem')} open` : ' ran out of budget',
  };
}

/** Which caps the child has hit, from the recorded spend. */
export function capsHit(child: LoopChild): { tokens: boolean; cost: boolean; rounds: boolean } {
  const b = child.budget;
  return {
    tokens: b.tokens != null && child.tokens >= b.tokens,
    cost: b.cost_usd != null && child.cost_usd != null && child.cost_usd >= b.cost_usd,
    rounds: b.max_rounds != null && child.round >= b.max_rounds,
  };
}

export interface RaisePlan {
  /** What to send to PATCH …/loops/{id}. */
  patch: LoopBudgetPatch;
  /** The same keys at their current values, for Undo. */
  undo: LoopBudgetPatch;
  /** "$0.80" for dollar viewers, null otherwise. */
  usdLabel: string | null;
  /** Shown in a tooltip only. */
  tokensLabel: string | null;
}

const round2 = (n: number) => Math.round(n * 100) / 100;

/**
 * Raise the loop by the server's suggestion, from what has been spent. Null
 * when there is no suggestion for a cap that was hit (or a round cap was hit):
 * then a person picks the new limits in the Raise limit dialog.
 */
export function planRaise(child: LoopChild): RaisePlan | null {
  const p = child.budget_projection;
  if (!p) return null;
  const hit = capsHit(child);
  if (hit.rounds) return null;
  const b = child.budget;
  const patch: LoopBudgetPatch = {};
  const undo: LoopBudgetPatch = {};
  if (b.tokens != null) {
    if (p.suggested_add_tokens == null) {
      if (hit.tokens) return null;
    } else {
      patch.token_budget = Math.max(b.tokens, child.tokens) + p.suggested_add_tokens;
      undo.token_budget = b.tokens;
    }
  }
  if (b.cost_usd != null && child.cost_usd != null) {
    if (p.suggested_add_usd == null) {
      if (hit.cost) return null;
    } else {
      patch.cost_budget_usd = round2(Math.max(b.cost_usd, child.cost_usd) + p.suggested_add_usd);
      undo.cost_budget_usd = b.cost_usd;
    }
  }
  if (Object.keys(patch).length === 0) return null;
  return {
    patch,
    undo,
    usdLabel: p.suggested_add_usd != null ? formatUsd(p.suggested_add_usd) : null,
    tokensLabel: p.suggested_add_tokens != null ? `${formatTokens(p.suggested_add_tokens)} tokens` : null,
  };
}

/** "The last round fixed 1 problem for $0.40." (cost only for dollar viewers). */
export function lastRoundLine(child: LoopChild): string | null {
  const p = child.budget_projection;
  if (!p) return null;
  const fixed = plural(p.last_round_problems_fixed, 'problem');
  return p.last_round_cost_usd != null
    ? `The last round fixed ${fixed} for ${formatUsd(p.last_round_cost_usd)}.`
    : `The last round fixed ${fixed}.`;
}

export interface OpenProblem {
  label: string;
  harmful: boolean;
  text: string;
  where: string | null;
}

const FILE_LINE = /`?([\w@./-]+\.[A-Za-z0-9]+:\d+)`?/;
const HARM_TAG = /\(?\bharm\s*:\s*[\w-]+\)?/gi;

/** A review finding as a card row: harm label, plain text, file:line. */
export function openProblem(f: { severity: string; text: string; harm?: string | null }): OpenProblem {
  const m = f.text.match(FILE_LINE);
  let text = f.text.replace(HARM_TAG, '');
  if (m) text = text.replace(m[0], '');
  text = text.replace(/\s+/g, ' ').replace(/^[\s:—–\-,.]+|[\s:—–\-,]+$/g, '').trim();
  const harm = (f.harm ?? null) as Harm | null;
  const harmful = isHarmful(harm);
  const sev = f.severity ? f.severity[0].toUpperCase() + f.severity.slice(1).toLowerCase() : 'Problem';
  return {
    label: harm && HARM_LABEL[harm] && harm !== 'none' ? HARM_LABEL[harm] : sev,
    harmful,
    text: text ? text[0].toUpperCase() + text.slice(1) : f.text,
    where: m ? m[1] : null,
  };
}

/* ── Ready to merge ── */

export function roundsAndCost(child: LoopChild): string {
  const rounds = plural(child.round, 'review round');
  return child.cost_usd != null ? `${rounds}, ${formatUsd(child.cost_usd)}.` : `${rounds}.`;
}

/* ── In progress ── */

const isReview = (s: TrailStep) => s.kind === 'review';

/** What is happening now, read from the trail. */
export function nowSentence(child: LoopChild): string {
  const steps = child.trail ?? [];
  if (steps.length === 0) return 'Waiting for a runner to pick it up.';
  const reviews = steps.filter(isReview).length;
  const last = steps[steps.length - 1];
  const done = last.kind === 'working' ? steps.slice(0, -1) : steps;
  const prev = done[done.length - 1];
  if (last.kind === 'working') {
    // Newer servers say who is running; older ones leave it to the order.
    if (last.working_role === 'reviewer') return `Review round ${reviews + 1} is under way.`;
    if (last.working_role === 'implementer') {
      if (reviews === 0) return 'The agent is writing the change. No review yet.';
      if (prev?.kind === 'review' && prev.outcome === 'found_problems') return `The agent is fixing what review round ${reviews} found.`;
      return 'The agent is working on the change.';
    }
    if (reviews === 0 && (!prev || prev.kind !== 'write')) return 'The agent is writing the change. No review yet.';
    if (!prev || prev.kind === 'write' || prev.kind === 'fix') return `Review round ${reviews + 1} is under way.`;
    if (prev.outcome === 'found_problems') return `The agent is fixing what review round ${reviews} found.`;
    return `Work is under way after review round ${reviews}.`;
  }
  if (last.kind === 'review' && last.outcome === 'found_problems') return `Review round ${reviews} found problems. Waiting for the fix.`;
  if (last.kind === 'write' || last.kind === 'fix') return `Waiting for review round ${reviews + 1}.`;
  return `Review round ${reviews} is done. Waiting for the next step.`;
}

export interface Spend {
  text: string;
  /** 0–100 when a cap is set, else null (no bar). */
  pct: number | null;
  /** Tokens, for a tooltip. */
  tokens: string;
}

/** "$0.52 of $1.10", or the share of budget for people who don't see dollars. */
export function spendLine(child: LoopChild): Spend {
  const b = child.budget;
  const pcts: number[] = [];
  if (b.tokens) pcts.push((child.tokens / b.tokens) * 100);
  if (b.cost_usd && child.cost_usd != null) pcts.push((child.cost_usd / b.cost_usd) * 100);
  const pct = pcts.length ? Math.min(100, Math.round(Math.max(...pcts))) : null;
  const tokens = b.tokens ? `${formatTokens(child.tokens)} of ${formatTokens(b.tokens)} tokens` : `${formatTokens(child.tokens)} tokens`;
  let text: string;
  if (child.cost_usd != null && b.cost_usd) text = `${formatUsd(child.cost_usd)} of ${formatUsd(b.cost_usd)}`;
  else if (child.cost_usd != null) text = pct != null ? `${formatUsd(child.cost_usd)} spent, ${pct}% of budget` : `${formatUsd(child.cost_usd)} spent`;
  else text = pct != null ? `${pct}% of budget used` : '';
  return { text, pct, tokens };
}
