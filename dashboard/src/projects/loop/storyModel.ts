import type { Harm, LoopChild, Story, StoryEvent, StoryPr, TrailStep } from '../../api/reviewLoop';
import { safeHttpUrl } from '../../utils/url';
import { HARM_LABEL, isHarmful, shortSha } from './format';
import { stepTone, type Tone } from './trail';

/*
 * The Story page: the step strip and the timeline, built from the server's
 * story. Every sentence shown is the server's own `sentence`, verbatim; the
 * page adds only labels (step names, harm labels) and layout.
 */

/* ── Status ── */

export type StoryStatus = 'ready' | 'out-of-budget' | 'stopped' | 'finished' | 'in-progress';
export const STATUS_LABEL: Record<StoryStatus, string> = {
  ready: 'Ready to merge',
  'out-of-budget': 'Out of budget',
  stopped: 'Stopped',
  finished: 'Finished',
  'in-progress': 'In progress',
};

/** From the loop child when we have it, else only what the story itself proves. */
export function storyStatus(story: Story, child?: LoopChild | null): StoryStatus | null {
  const merged = (story.prs ?? []).some((p) => p.merged_at) || story.events.some((e) => e.kind === 'merge');
  if (child) {
    if (child.item_status === 'stopped') return 'stopped';
    if (merged || ['done', 'closed', 'resolved'].includes(child.status)) return 'finished';
    if (child.needs_human) return 'out-of-budget';
    if (child.ready) return 'ready';
    return 'in-progress';
  }
  const last = story.trail?.[story.trail.length - 1];
  if (last?.kind === 'stopped') return 'stopped';
  if (merged) return 'finished';
  if (last?.kind === 'working') return 'in-progress';
  return null;
}

/** The PR to open: the child's own, else an unmerged linked one, else any linked one. */
export function storyPr(story: Story | undefined, child?: LoopChild | null): { provider: string; number: number | null; url: string } | null {
  const own = child?.pull_request;
  const ownUrl = safeHttpUrl(own?.url);
  if (own && ownUrl) return { provider: own.provider, number: own.number, url: ownUrl };
  // A server that sends the key is the authority: null means no pull request.
  if (child && child.pull_request !== undefined) return null;
  const linked = (story?.prs ?? []).filter((p: StoryPr) => safeHttpUrl(p.external_url));
  const pick = linked.find((p) => !p.merged_at) ?? linked[0];
  return pick ? { provider: pick.provider, number: pick.number, url: safeHttpUrl(pick.external_url)! } : null;
}

export function prButtonLabel(pr: { provider: string; number: number | null }): string {
  return pr.provider === 'gitlab'
    ? `Open merge request${pr.number != null ? ` !${pr.number}` : ''} on GitLab`
    : `Open pull request${pr.number != null ? ` #${pr.number}` : ''} on GitHub`;
}

/* ── Step strip ── */

export interface StripStep {
  label: string;
  sub: string;
  subTone: 'danger' | 'success' | 'muted';
  at: string | null;
  tone: Tone;
}

function money(raw: string | undefined): string | null {
  if (raw == null) return null;
  const n = Number(raw);
  return Number.isFinite(n) ? `$${n.toFixed(2)}` : null;
}

export function stripSteps(trail: TrailStep[]): StripStep[] {
  let reviews = 0;
  return trail.map((s) => {
    const tone = stepTone(s);
    const sha = shortSha(s.commit);
    switch (s.kind) {
      case 'write':
        return { label: 'Wrote it', sub: money(s.cost_usd) ?? (sha ? `Commit ${sha}` : ''), subTone: 'muted', at: s.at, tone };
      case 'fix':
        return { label: 'Fixed', sub: sha ? `Commit ${sha}` : '', subTone: 'muted', at: s.at, tone };
      case 'review': {
        reviews += 1;
        const sub =
          s.outcome === 'found_problems' ? 'Found problems' : s.outcome === 'found_nothing' ? 'Found nothing' : s.outcome === 'nothing_new' ? 'Nothing new' : '';
        const subTone = s.outcome === 'found_problems' ? 'danger' : s.outcome === 'found_nothing' ? 'success' : 'muted';
        return { label: `Review ${reviews}`, sub, subTone, at: s.at, tone };
      }
      case 'stopped':
        return { label: 'Stopped', sub: '', subTone: 'muted', at: s.at, tone };
      case 'working': {
        const sub = s.working_role === 'reviewer' ? 'Reviewing' : s.working_role === 'implementer' ? 'Writing' : '';
        return { label: 'Working now', sub, subTone: 'muted', at: s.at, tone };
      }
      default:
        return { label: 'Step', sub: '', subTone: 'muted', at: s.at, tone };
    }
  });
}

/** "Oct 28 09:40" in the viewer's time zone. */
export function stampOf(iso: string | null | undefined): string {
  if (!iso) return '';
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return '';
  const day = d.toLocaleDateString(undefined, { month: 'short', day: 'numeric' });
  const time = d.toLocaleTimeString(undefined, { hour: '2-digit', minute: '2-digit', hour12: false });
  return `${day} ${time}`;
}

/* ── Timeline ── */

export interface Problem {
  label: string;
  harmful: boolean;
  text: string;
  where: string | null;
  /** A person marked it as not a real problem. */
  dismissed: boolean;
  /** Which finding of which run, for marking it not a real problem. */
  runId: string | null;
  findingIndex: number | null;
  /** The dismissal behind `dismissed`, for undoing it later. */
  dismissalId: string | null;
  /** Its harm tag is a real harm, whether or not it was dismissed. */
  harmTag: boolean;
}

export interface Entry {
  key: string;
  kind: StoryEvent['kind'];
  at: string | null;
  /** The server's sentence, verbatim. */
  sentence: string;
  tone: Tone;
  runId: string | null;
  round: number | null;
  problems: Problem[];
}

function problemOf(e: StoryEvent, findingIndex: number | null): Problem {
  const harm = (e.harm ?? null) as Harm | null;
  return {
    label: harm && harm !== 'none' && HARM_LABEL[harm] ? HARM_LABEL[harm] : 'Problem',
    harmful: isHarmful(harm) && !e.dismissed,
    text: e.title ?? '',
    where: e.file ? `${e.file}${e.line ? `:${e.line}` : ''}` : null,
    dismissed: e.dismissed === true,
    runId: e.run_id ?? null,
    // The server's index when it sends one; else the position we counted.
    findingIndex: e.finding_index ?? findingIndex,
    dismissalId: e.dismissal_id ?? null,
    harmTag: isHarmful(harm),
  };
}

/**
 * The timeline: one entry per event the server wrote a sentence for, with
 * each review's findings attached to it as problem boxes. Review entries take
 * their colour from the trail's review steps, in order.
 */
export function storyEntries(story: Story): Entry[] {
  // A finding's index within its run, in the order the server listed them
  // (the server keeps each run's findings in their recorded order).
  const findingIndex = new Map<StoryEvent, number>();
  const perRun = new Map<string, number>();
  for (const e of story.events) {
    if (e.kind !== 'finding' || !e.run_id) continue;
    const n = perRun.get(e.run_id) ?? 0;
    findingIndex.set(e, n);
    perRun.set(e.run_id, n + 1);
  }
  const events = [...story.events].sort((a, b) => (a.at ?? '').localeCompare(b.at ?? ''));
  const reviews = (story.trail ?? []).filter((s) => s.kind === 'review');
  let reviewIndex = 0;
  const entries: Entry[] = [];
  events.forEach((e, i) => {
    if (!e.sentence) return;
    let tone: Tone = e.kind === 'merge' ? 'clean' : 'ring';
    if (e.kind === 'round') {
      const step = reviews[reviewIndex++];
      tone = step ? stepTone(step) : 'nothing-new';
    }
    entries.push({
      key: `${e.kind}-${e.at}-${i}`,
      kind: e.kind,
      at: e.at,
      sentence: e.sentence,
      tone,
      runId: e.kind === 'run' ? e.run_id ?? null : null,
      round: e.round ?? null,
      problems: [],
    });
  });

  const seen = new Set<string>();
  events.forEach((e, i) => {
    if (e.kind !== 'finding') return;
    const id = `${e.round ?? ''}|${e.title ?? ''}|${e.file ?? ''}|${e.line ?? ''}`;
    if (seen.has(id)) return;
    seen.add(id);
    const p = problemOf(e, findingIndex.get(e) ?? null);
    // The review round that raised it, else the closest earlier entry.
    let host = e.round != null ? entries.find((x) => x.kind === 'round' && x.round === e.round) : undefined;
    if (!host) {
      const before = entries.filter((x) => (x.at ?? '') <= (e.at ?? ''));
      host = before[before.length - 1];
    }
    if (host) host.problems.push(p);
    else
      entries.push({ key: `finding-${e.at}-${i}`, kind: 'finding', at: e.at, sentence: '', tone: p.harmful ? 'problems' : 'ring', runId: null, round: e.round ?? null, problems: [p] });
  });
  entries.sort((a, b) => (a.at ?? '').localeCompare(b.at ?? ''));
  return entries;
}

/**
 * Long stories show the first 3 entries (the start, the first version and the
 * first review with its problems) and the last one; the middle (2 or more)
 * folds. Matches the server's `fold_summary`, which describes rows 3 to the
 * second-to-last.
 */
export function foldEntries(entries: Entry[]): { head: Entry[]; middle: Entry[]; tail: Entry[] } {
  if (entries.length < 6) return { head: entries, middle: [], tail: [] };
  return { head: entries.slice(0, 3), middle: entries.slice(3, -1), tail: entries.slice(-1) };
}

/** The index of the last clean review entry, for the check line. */
export function lastCleanIndex(entries: Entry[]): number {
  for (let i = entries.length - 1; i >= 0; i--) if (entries[i].kind === 'round' && entries[i].tone === 'clean') return i;
  return -1;
}
