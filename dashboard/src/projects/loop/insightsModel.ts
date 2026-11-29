import type { BudgetRecommendation, CaughtFinding, ChecklistItem, CostPoint, Harm, LearningClass } from '../../api/reviewLoop';
import { formatUsd, plural } from './format';

/*
 * Review Loop → Insights: the sentences on the Insights cards, from counts
 * the server recorded. Dollars only where the server sent them.
 */

const HARM_NOUN: Record<Exclude<Harm, 'none'>, [string, string]> = {
  'data-exposed': ['data exposure', 'data exposures'],
  'money-spent': ['money problem', 'money problems'],
  'wrong-actor': ['wrong-person problem', 'wrong-person problems'],
  crash: ['crash', 'crashes'],
  other: ['other problem', 'other problems'],
};
const HARM_ORDER: Exclude<Harm, 'none'>[] = ['data-exposed', 'money-spent', 'wrong-actor', 'crash', 'other'];

/** "3 data exposures, 1 money problem" — null when the list is partial or empty. */
export function harmBreakdown(caught: CaughtFinding[], total?: number): string | null {
  if (caught.length === 0) return null;
  if (total != null && total > caught.length) return null;
  const counts = new Map<string, number>();
  // Same rule as the server's "caught": any harm tag but none.
  for (const c of caught) if (c.harm && c.harm !== 'none') counts.set(c.harm, (counts.get(c.harm) ?? 0) + 1);
  const parts = HARM_ORDER.filter((h) => counts.has(h)).map((h) => {
    const n = counts.get(h)!;
    return `${n} ${HARM_NOUN[h][n === 1 ? 0 : 1]}`;
  });
  return parts.length ? parts.join(', ') : null;
}

/** "Reviewers raised 6 findings in all; a person dismissed 1 as not a real problem." */
export function raisedLine(raised?: number, dismissed?: number): string | null {
  if (raised == null) return null;
  const base = `Reviewers raised ${plural(raised, 'finding')} in all`;
  return dismissed && dismissed > 0 ? `${base}; a person dismissed ${dismissed} as not a real problem.` : `${base}.`;
}

/** "Writing and reviewing cost $4.18 in November. That is $0.84 for each real problem stopped." */
export function costLine(costUsd: number | undefined, stopped: number): { total: string; each: string | null } | null {
  if (costUsd == null) return null;
  return {
    total: formatUsd(costUsd),
    each: stopped > 0 ? formatUsd(costUsd / stopped) : null,
  };
}

export function monthName(d: Date): string {
  return d.toLocaleDateString('en', { month: 'long', timeZone: 'UTC' });
}

/** "2026-11" → "Nov" / "November". */
export function periodName(period: string, style: 'short' | 'long' = 'short'): string {
  const [y, m] = period.split('-').map(Number);
  if (!y || !m) return period;
  return new Date(Date.UTC(y, m - 1, 1)).toLocaleDateString('en', { month: style, timeZone: 'UTC' });
}

/* ── Cost of a finished change ── */

export interface CostTrendView {
  dollars: boolean;
  /** "$0.38", or a share for people who don't see dollars. */
  headline: string;
  /** "down from $1.40 in September" */
  compare: string | null;
  labels: string[];
  values: number[];
  description: string;
  /** "11 changes finished in November" (when the server counts them). */
  finishedLine: string | null;
}

export function costTrend(points: CostPoint[]): CostTrendView | null {
  if (points.length === 0) return null;
  const dollars = points.every((p) => p.cost_usd !== undefined);
  const values = points.map((p) => (dollars ? (p.cost_usd as number) : p.tokens));
  const first = points[0];
  const last = points[points.length - 1];
  const v0 = values[0];
  const v1 = values[values.length - 1];
  const dir = v1 < v0 ? 'down' : v1 > v0 ? 'up' : 'unchanged';
  const finishedLine =
    last.changes != null ? `${plural(last.changes, 'change')} finished in ${periodName(last.period, 'long')}` : null;
  if (dollars) {
    const labels = points.map((p, i) => `${periodName(p.period)} · ${formatUsd(values[i])}`);
    return {
      dollars,
      headline: formatUsd(v1),
      compare: points.length > 1 && dir !== 'unchanged' ? `${dir} from ${formatUsd(v0)} in ${periodName(first.period, 'long')}` : null,
      labels,
      values,
      description: `Cost per finished change: ${points.map((p, i) => `${periodName(p.period, 'long')} ${formatUsd(values[i])}`).join(', ')}`,
      finishedLine,
    };
  }
  // Without dollars: the change relative to the first month, never a token count.
  const pct = (v: number) => (v0 > 0 ? Math.round(((v - v0) / v0) * 100) : 0);
  const rel = (v: number) => (pct(v) === 0 ? 'same' : `${pct(v) > 0 ? '+' : '−'}${Math.abs(pct(v))}%`);
  return {
    dollars,
    headline: points.length > 1 ? (dir === 'unchanged' ? 'Unchanged' : `${dir === 'down' ? 'Down' : 'Up'} ${Math.abs(pct(v1))}%`) : periodName(last.period, 'long'),
    compare: points.length > 1 ? `since ${periodName(first.period, 'long')}` : null,
    labels: points.map((p, i) => (i === 0 ? periodName(p.period) : `${periodName(p.period)} · ${rel(values[i])}`)),
    values,
    description: `Cost per finished change compared with ${periodName(first.period, 'long')}: ${points
      .slice(1)
      .map((p, i) => `${periodName(p.period, 'long')} ${rel(values[i + 1])}`)
      .join(', ') || 'one month so far'}`,
    finishedLine,
  };
}

/* ── Your checklist ── */

export function weekIndex(series: LearningClass['series'], joined: string): number {
  const j = joined.slice(0, 10);
  let at = 0;
  series.forEach((s, i) => {
    if (s.week.slice(0, 10) <= j) at = i;
  });
  return at;
}

export type RuleHealth =
  | { kind: 'working'; text: string }
  | { kind: 'slipping'; text: string }
  | { kind: 'quiet'; text: string };

const shortDate = (iso: string) => new Date(iso).toLocaleDateString('en', { month: 'short', day: 'numeric', timeZone: 'UTC' });

/** Before/since counts from the rule's `effective_since`, from the learning series. */
export function ruleHealth(item: ChecklistItem, learning: LearningClass[]): RuleHealth {
  const since = item.effective_since ?? item.accepted_at;
  const c = learning.find((l) => l.class === item.slug);
  if (!c || !since) return { kind: 'quiet', text: 'Not caught in this period' };
  const at = weekIndex(c.series, since);
  const before = c.series.slice(0, at).reduce((n, s) => n + s.count, 0);
  const after = c.series.slice(at).reduce((n, s) => n + s.count, 0);
  if (after === 0) return { kind: 'working', text: `Working: ${plural(before, 'time')} before, 0 since ${shortDate(since)}` };
  return { kind: 'slipping', text: `Still slipping: ${plural(before, 'time')} before, ${after} since` };
}

/** "Caught 6 times in 4 tickets" — tickets only when every source run is known. */
export function caughtLine(item: ChecklistItem, caught: CaughtFinding[]): string {
  const times = `Caught ${plural(item.times_found, 'time')}`;
  const runs = (item.source_finding_refs ?? []).map((r) => r.run_id).filter((r): r is string => !!r);
  if (runs.length === 0) return times;
  const ticketByRun = new Map(caught.map((c) => [c.run_id, c.ticket_id]));
  if (!runs.every((r) => ticketByRun.has(r))) return times;
  const tickets = new Set(runs.map((r) => ticketByRun.get(r)));
  return `${times} in ${plural(tickets.size, 'ticket')}`;
}

/* ── Budget recommendation (Start a loop) ── */

export function recommendationCaption(rec: BudgetRecommendation | null | undefined): string | null {
  return rec ? `Recommended: enough for ${Math.round(rec.rounds_p75)} rounds` : null;
}

export function recommendationHint(rec: BudgetRecommendation | null | undefined): string | null {
  if (!rec) return null;
  const lo = Math.round(rec.rounds_p25);
  const hi = Math.round(rec.rounds_p75);
  const rounds = lo === hi ? plural(lo, 'review round') : `${lo}–${hi} review rounds`;
  const usd = rec.cost_usd_mean != null ? ` and ${formatUsd(rec.cost_usd_mean)} on average` : '';
  return `Your last ${rec.finished_count} changes took ${rounds}${usd}.`;
}
