import { useEffect, useId, useState, type ReactNode } from 'react';
import { Link } from 'react-router-dom';
import { Check, ShieldCheck } from 'lucide-react';
import { Alert, Button, Icon, Tooltip } from '../../components/ui';
import type { CaughtFinding, LoopChild } from '../../api/reviewLoop';
import { prButtonLabel, storyPr } from './storyModel';
import { useChecklist, useKeepGoing, useResumeLoopItem, useStopLoopItem, useStory, useUpdateLoop } from '../../hooks/useReviewLoop';
import { useTicketReviewState } from '../../hooks/useTickets';
import { errorMessage } from '../../utils/errorMessage';
import { DotTrail } from './DotTrail';
import { RaiseLimitDialog } from './LoopActions';
import { plural, shortSha, storyHref, timeAgo } from './format';
import {
  lastRoundLine,
  lastStepAt,
  noProgressLead,
  nowSentence,
  openProblem,
  outOfBudgetTitle,
  planRaise,
  roundsAndCost,
  sortWork,
  spendLine,
  type WorkItem,
} from './workModel';

/**
 * Review Loop → Work. Only real decisions sit at the top (out of budget,
 * ready to merge); everything else is a quiet list. Every action collapses
 * its card to a result sentence with Undo for 10 seconds.
 */

const UNDO_MS = 10_000;

interface Result {
  title: string;
  message: string;
  undo?: () => Promise<unknown>;
  until: number;
}

const CARD = 'flex flex-col gap-3.5 rounded-xl border border-border bg-surface p-5 sm:p-6';
const H2 = '!text-xl text-text-primary';
const PILL = 'inline-flex h-6 items-center rounded-full px-2.5 text-xs font-semibold';
const LINK = 'text-brand underline underline-offset-2 outline-none focus-visible:shadow-[0_0_0_3px_var(--brand-glow)] rounded-sm';
const BUTTON_LINK =
  'inline-flex items-center justify-center gap-2 rounded-lg px-4 py-2 text-sm font-semibold outline-none transition-colors focus-visible:shadow-[0_0_0_3px_var(--brand-glow)]';

function ResultRow({ result, onUndo, undoing }: { result: Result; onUndo?: () => void; undoing: boolean }) {
  return (
    <div className="flex flex-wrap items-center justify-between gap-3 rounded-xl border border-border bg-bg-sunken px-5 py-3.5 sm:px-6" role="status">
      <p className="flex items-start gap-2.5 text-base text-text-secondary">
        <Icon icon={Check} size={16} className="mt-0.5 flex-none text-success" />
        <span>
          <strong className="font-semibold text-text-primary">{result.title}.</strong> {result.message}
        </span>
      </p>
      {onUndo && (
        <Button variant="ghost" size="sm" onClick={onUndo} loading={undoing}>
          Undo
        </Button>
      )}
    </div>
  );
}

/* ── Out of budget ── */

function OpenProblems({ projectId, child }: { projectId: string; child: LoopChild }) {
  const state = useTicketReviewState(projectId, child.ticket_id);
  const open = state.data?.review_state?.open_findings ?? [];
  if (open.length === 0) return null;
  const shown = open.slice(0, 3).map(openProblem);
  return (
    <ul className="m-0 flex list-none flex-col gap-2 p-0" aria-label="Open problems">
      {shown.map((p, i) => (
        <li
          key={i}
          className={`flex flex-wrap items-center gap-x-2.5 gap-y-1 rounded-lg px-3 py-2.5 ${p.harmful ? 'bg-danger/10' : 'bg-bg-sunken'}`}
        >
          <span className={`text-xs font-semibold ${p.harmful ? 'text-danger' : 'text-text-secondary'}`}>{p.label}</span>
          <span className="min-w-0 text-base text-text-primary">{p.text}</span>
          {p.where && <code className="break-all font-mono text-xs text-text-secondary">{p.where}</code>}
        </li>
      ))}
      {open.length > shown.length && (
        <li className="text-sm text-text-secondary">and {plural(open.length - shown.length, 'more problem')}</li>
      )}
    </ul>
  );
}

function OutOfBudgetCard({
  projectId,
  item,
  canEdit,
  onResult,
  onChooseBudget,
}: {
  projectId: string;
  item: WorkItem;
  canEdit: boolean;
  onResult: (r: Omit<Result, 'until'>) => void;
  /** No suggestion to apply: a person picks the new limits. */
  onChooseBudget: () => void;
}) {
  const { loop, child } = item;
  const titleId = useId();
  const update = useUpdateLoop(projectId);
  const stop = useStopLoopItem(projectId);
  const [error, setError] = useState<string | null>(null);
  const plan = planRaise(child);
  const title = outOfBudgetTitle(child);
  const when = timeAgo(lastStepAt(child));
  const line = lastRoundLine(child);
  const busy = update.isPending || stop.isPending;
  const noEdit = canEdit ? undefined : 'Only people who can edit this project can change a loop.';

  async function raise() {
    if (!plan) {
      onChooseBudget();
      return;
    }
    setError(null);
    try {
      await update.mutateAsync({ loopId: loop.id, body: plan.patch });
      onResult({
        title: child.title,
        message: `${plan.usdLabel ? `Added ${plan.usdLabel}.` : 'Added budget.'} The agent picks it up on its next run.`,
        undo: () => update.mutateAsync({ loopId: loop.id, body: plan.undo }),
      });
    } catch (err) {
      setError(`The budget couldn't be raised: ${errorMessage(err)}`);
    }
  }
  async function stopLoop() {
    setError(null);
    try {
      const res = await stop.mutateAsync({ loopId: loop.id, ticketId: child.ticket_id });
      onResult({ title: child.title, message: res.message, undo: undefined });
    } catch (err) {
      setError(`The loop couldn't be stopped: ${errorMessage(err)}`);
    }
  }

  const addLabel = plan?.usdLabel ? `Add ${plan.usdLabel} and continue` : 'Add budget and continue';
  const addButton = (
    <Button onClick={() => void raise()} disabled={!canEdit || busy} disabledReason={noEdit} loading={update.isPending}>
      {addLabel}
      <span className="sr-only">: {child.title}</span>
    </Button>
  );

  return (
    <article aria-labelledby={titleId} className={CARD} data-testid="card-out-of-budget">
      <div className="flex flex-wrap items-center gap-x-3.5 gap-y-2.5">
        <span className={`${PILL} bg-warning/12 text-warning`}>Out of budget</span>
        <DotTrail steps={child.trail} truncated={child.trail_truncated} />
        {when && <span className="text-sm text-text-secondary">{when}</span>}
      </div>
      <h4 id={titleId} className="text-lg font-semibold leading-snug text-text-primary">
        <Link to={storyHref(projectId, child.ticket_id)} className="rounded-sm text-text-primary outline-none hover:underline focus-visible:shadow-[0_0_0_3px_var(--brand-glow)]">
          {title.lead}
        </Link>
        {title.rest}
      </h4>
      <OpenProblems projectId={projectId} child={child} />
      <div className="flex flex-wrap items-center gap-x-4 gap-y-2.5 pt-0.5">
        {plan?.tokensLabel && !plan.usdLabel ? (
          <Tooltip content={`Adds ${plan.tokensLabel}`}>{addButton}</Tooltip>
        ) : (
          addButton
        )}
        <Button variant="secondary" onClick={() => void stopLoop()} disabled={!canEdit || busy} disabledReason={noEdit} loading={stop.isPending}>
          Stop the loop<span className="sr-only">: {child.title}</span>
        </Button>
        {line && <span className="text-sm text-text-secondary">{line}</span>}
      </div>
      {error && <Alert variant="danger">{error}</Alert>}
    </article>
  );
}

/* ── No change yet ── */

function NoProgressCard({
  projectId,
  item,
  canEdit,
  onResult,
}: {
  projectId: string;
  item: WorkItem;
  canEdit: boolean;
  onResult: (r: Omit<Result, 'until'>) => void;
}) {
  const { loop, child } = item;
  const titleId = useId();
  const stop = useStopLoopItem(projectId);
  const keep = useKeepGoing(projectId);
  const [error, setError] = useState<string | null>(null);
  const lead = noProgressLead(child);
  const when = timeAgo(lastStepAt(child));
  const busy = stop.isPending || keep.isPending;
  const noEdit = canEdit ? undefined : 'Only people who can edit this project can change a loop.';
  const ids = { loopId: loop.id, ticketId: child.ticket_id };

  async function stopLoop() {
    setError(null);
    try {
      const res = await stop.mutateAsync(ids);
      onResult({ title: child.title, message: res.message, undo: undefined });
    } catch (err) {
      setError(`The loop couldn't be stopped: ${errorMessage(err)}`);
    }
  }
  async function keepGoing() {
    setError(null);
    try {
      await keep.mutateAsync(ids);
      onResult({
        title: child.title,
        message: 'It keeps going. You hear again only if it spends as much again without a change.',
        undo: () => keep.mutateAsync({ ...ids, undo: true }),
      });
    } catch (err) {
      setError(`That didn't go through: ${errorMessage(err)}`);
    }
  }

  return (
    <article aria-labelledby={titleId} className={CARD} data-testid="card-no-progress">
      <div className="flex flex-wrap items-center gap-x-3.5 gap-y-2.5">
        <span className={`${PILL} bg-warning/12 text-warning`}>No change yet</span>
        <DotTrail steps={child.trail} truncated={child.trail_truncated} />
        {when && <span className="text-sm text-text-secondary">{when}</span>}
      </div>
      <h4 id={titleId} className="text-lg font-semibold leading-snug text-text-primary">
        {lead}{' '}
        <Link to={storyHref(projectId, child.ticket_id)} className="rounded-sm text-text-primary underline decoration-border-strong underline-offset-4 outline-none hover:decoration-text-primary focus-visible:shadow-[0_0_0_3px_var(--brand-glow)]">
          {child.title}
        </Link>{' '}
        and hasn't written a change yet.
      </h4>
      <div className="flex flex-wrap items-center gap-x-4 gap-y-2.5 pt-0.5">
        <Button variant="secondary" onClick={() => void stopLoop()} disabled={!canEdit || busy} disabledReason={noEdit} loading={stop.isPending}>
          Stop the loop<span className="sr-only">: {child.title}</span>
        </Button>
        <Button variant="secondary" onClick={() => void keepGoing()} disabled={!canEdit || busy} disabledReason={noEdit} loading={keep.isPending}>
          Keep going<span className="sr-only">: {child.title}</span>
        </Button>
      </div>
      {error && <Alert variant="danger">{error}</Alert>}
    </article>
  );
}

/* ── Ready to merge ── */

function ReadyCard({ projectId, item, caught }: { projectId: string; item: WorkItem; caught: number }) {
  const { child } = item;
  const titleId = useId();
  // The child carries its PR, reviewer and check state; only an older server
  // (no `pull_request` key at all) needs the story read for them.
  const needStory = child.pull_request === undefined;
  const story = useStory(projectId, needStory ? child.ticket_id : null);
  const [opened, setOpened] = useState(false);
  const pr = storyPr(story.data, child);
  const verdicts = (story.data?.events ?? []).filter((e) => e.kind === 'verdict' && e.reviewer);
  const reviewer = child.reviewer_persona ?? (verdicts.length ? verdicts[verdicts.length - 1].reviewer : null);
  const sha = shortSha(child.verdict?.reviewed_commit ?? child.head_sha);
  const onGithub = pr?.provider === 'github';
  // Only what the server says the check did; never assumed from readiness.
  const checkGreen = onGithub && child.merge_check?.state === 'success';
  const prLabel = pr ? prButtonLabel(pr) : null;
  const when = timeAgo(child.verdict?.at ?? lastStepAt(child));

  return (
    <article aria-labelledby={titleId} className={CARD} data-testid="card-ready">
      <div className="flex flex-wrap items-center gap-x-3.5 gap-y-2.5">
        <span className={`${PILL} bg-success/12 text-success`}>Ready to merge</span>
        <DotTrail steps={child.trail} truncated={child.trail_truncated} />
        {when && <span className="text-sm text-text-secondary">{when}</span>}
      </div>
      <h4 id={titleId} className="text-lg font-semibold leading-snug text-text-primary">
        <Link to={storyHref(projectId, child.ticket_id)} className="rounded-sm text-text-primary outline-none hover:underline focus-visible:shadow-[0_0_0_3px_var(--brand-glow)]">
          {child.title}
        </Link>{' '}
        is ready to merge
      </h4>
      <p className="flex max-w-[760px] items-start gap-2.5 text-base leading-relaxed text-text-secondary">
        <Icon icon={ShieldCheck} size={16} className="mt-1 flex-none text-success" />
        <span>
          <strong className="font-semibold text-text-primary">
            Clean on <code className="font-mono text-xs">{sha}</code>, {pr ? 'the commit in the pull request' : 'the latest commit'}.
          </strong>{' '}
          Checked by {reviewer ?? 'a reviewer'}, which is on your trusted list and did not write this code.
          {checkGreen && <> On GitHub the “SessionFS review loop” check is green.</>}
        </span>
      </p>
      <p className="max-w-[760px] text-base leading-relaxed text-text-secondary">
        {caught > 0 && <>On the way reviewers caught {plural(caught, 'real problem')}, and the agent fixed {caught === 1 ? 'it' : 'them'}. </>}
        {roundsAndCost(child)}
      </p>
      {!opened ? (
        <div className="flex flex-wrap gap-2.5 pt-0.5">
          {pr && prLabel && (
            <a
              href={pr.url}
              target="_blank"
              rel="noopener noreferrer"
              onClick={() => setOpened(true)}
              className={`${BUTTON_LINK} bg-brand text-text-on-brand hover:bg-brand-hover`}
            >
              {prLabel}
              <span className="sr-only"> (opens in a new tab)</span>
            </a>
          )}
          <Link to={storyHref(projectId, child.ticket_id)} className={`${BUTTON_LINK} border border-border bg-surface text-text-secondary hover:border-border-strong hover:bg-bg-elevated`}>
            Read what happened<span className="sr-only">: {child.title}</span>
          </Link>
          {!pr && !(needStory && story.isLoading) && <span className="self-center text-sm text-text-secondary">No pull request is linked yet.</span>}
        </div>
      ) : (
        <p className="rounded-lg bg-bg-sunken px-3.5 py-2.5 text-base text-text-secondary" role="status">
          Opened on {onGithub ? 'GitHub' : 'GitLab'}. This stays here until the merge lands, then moves to finished.{' '}
          <a href={pr!.url} target="_blank" rel="noopener noreferrer" className={LINK}>
            Open it again<span className="sr-only"> (opens in a new tab)</span>
          </a>
        </p>
      )}
    </article>
  );
}

/* ── In progress, stopped and finished rows ── */

function ProgressRow({ projectId, item, first }: { projectId: string; item: WorkItem; first: boolean }) {
  const { child } = item;
  const spend = spendLine(child);
  return (
    <li className={`flex flex-wrap items-center justify-between gap-x-6 gap-y-2 px-4 py-4 hover:bg-surface-hover sm:px-6 ${first ? '' : 'border-t border-border'}`}>
      <div className="flex min-w-0 flex-[999_1_420px] flex-col gap-1.5">
        <Link to={storyHref(projectId, child.ticket_id)} className="rounded-sm text-md font-semibold text-text-primary outline-none hover:underline focus-visible:shadow-[0_0_0_3px_var(--brand-glow)]">
          {child.title}
        </Link>
        <span className="flex flex-wrap items-center gap-x-3 gap-y-2">
          <DotTrail steps={child.trail} truncated={child.trail_truncated} />
          <span className="text-base text-text-secondary">{nowSentence(child)}</span>
        </span>
      </div>
      {(spend.text || spend.pct != null) && (
        <span className="flex min-w-[120px] flex-col items-start gap-1.5 sm:items-end">
          {spend.text && (
            <Tooltip content={spend.tokens} describe={false}>
              <span className="text-sm text-text-secondary">{spend.text}</span>
            </Tooltip>
          )}
          {spend.pct != null && (
            <span
              role="progressbar"
              aria-label={`Budget used: ${child.title}`}
              aria-valuemin={0}
              aria-valuemax={100}
              aria-valuenow={spend.pct}
              className="block h-1 w-[120px] overflow-hidden rounded-full bg-border"
            >
              <span className="block h-full bg-brand" style={{ width: `${spend.pct}%` }} />
            </span>
          )}
        </span>
      )}
    </li>
  );
}

function QuietRow({ projectId, child, first, children }: { projectId: string; child: LoopChild; first: boolean; children: ReactNode }) {
  return (
    <li className={`flex flex-wrap items-center justify-between gap-x-4 gap-y-1.5 px-4 py-3 sm:px-6 ${first ? '' : 'border-t border-border'}`}>
      <span className="flex min-w-0 flex-wrap items-center gap-x-3 gap-y-1.5">
        <Link to={storyHref(projectId, child.ticket_id)} className="rounded-sm text-base text-text-secondary outline-none hover:underline focus-visible:shadow-[0_0_0_3px_var(--brand-glow)]">
          {child.title}
        </Link>
        <DotTrail steps={child.trail} truncated={child.trail_truncated} />
      </span>
      {children}
    </li>
  );
}

function StoppedRow({ projectId, item, first, canEdit }: { projectId: string; item: WorkItem; first: boolean; canEdit: boolean }) {
  const resume = useResumeLoopItem(projectId);
  const [error, setError] = useState<string | null>(null);
  async function go() {
    setError(null);
    try {
      await resume.mutateAsync({ loopId: item.loop.id, ticketId: item.child.ticket_id });
    } catch (err) {
      setError(`It couldn't be resumed: ${errorMessage(err)}`);
    }
  }
  return (
    <QuietRow projectId={projectId} child={item.child} first={first}>
      <span className="flex items-center gap-2 text-sm text-text-tertiary">
        {item.child.stopped_by_you ? 'Stopped by you ·' : 'Stopped ·'}
        <Button
          variant="ghost"
          size="sm"
          onClick={() => void go()}
          loading={resume.isPending}
          disabled={!canEdit}
          disabledReason={canEdit ? undefined : 'Only people who can edit this project can resume a loop.'}
        >
          Resume<span className="sr-only">: {item.child.title}</span>
        </Button>
        {error && <span role="alert" className="text-danger">{error}</span>}
      </span>
    </QuietRow>
  );
}

/* ── The tab ── */

export interface WorkTabProps {
  projectId: string;
  loops: WorkItem['loop'][];
  canEdit: boolean;
  /** Harmful problems caught and fixed, for the ready cards. */
  caught?: CaughtFinding[];
  onShowInsights: () => void;
}

export function WorkTab({ projectId, loops, canEdit, caught = [], onShowInsights }: WorkTabProps) {
  const sections = sortWork(loops);
  const [results, setResults] = useState<Record<string, Result>>({});
  const [undoing, setUndoing] = useState<string | null>(null);
  const [undoError, setUndoError] = useState<string | null>(null);
  const [showFinished, setShowFinished] = useState(false);
  const [raising, setRaising] = useState<WorkItem | null>(null);
  const proposed = (useChecklist(projectId).data ?? []).some((i) => i.status === 'proposed');

  // A result keeps its Undo for 10 seconds, then the item shows where it now belongs.
  useEffect(() => {
    const ids = Object.keys(results);
    if (ids.length === 0) return;
    const next = Math.min(...ids.map((id) => results[id].until));
    const t = setTimeout(() => {
      const now = Date.now();
      setResults((r) => Object.fromEntries(Object.entries(r).filter(([, v]) => v.until > now)));
    }, Math.max(0, next - Date.now()));
    return () => clearTimeout(t);
  }, [results]);

  const resume = useResumeLoopItem(projectId);
  const addResult = (item: WorkItem) => (r: Omit<Result, 'until'>) => {
    const undo = r.undo ?? (() => resume.mutateAsync({ loopId: item.loop.id, ticketId: item.child.ticket_id }));
    setResults((prev) => ({ ...prev, [item.child.ticket_id]: { ...r, undo, until: Date.now() + UNDO_MS } }));
  };
  async function undo(id: string) {
    const r = results[id];
    if (!r?.undo) return;
    setUndoing(id);
    setUndoError(null);
    try {
      await r.undo();
      setResults((prev) => {
        const next = { ...prev };
        delete next[id];
        return next;
      });
    } catch (err) {
      setUndoError(`That couldn't be undone: ${errorMessage(err)}`);
    } finally {
      setUndoing(null);
    }
  }

  const withResult = Object.keys(results);
  const live = (items: WorkItem[]) => items.filter((i) => !withResult.includes(i.child.ticket_id));
  const noProgress = live(sections.noProgress);
  const outOfBudget = live(sections.outOfBudget);
  const ready = live(sections.ready);
  const inProgress = live(sections.inProgress);
  const stopped = live(sections.stopped);
  const caughtFor = (ticketId: string) => caught.filter((c) => c.ticket_id === ticketId).length;
  const finished = sections.finishedThisWeek;

  return (
    <div className="flex flex-col gap-9">
      <section aria-labelledby="work-needs-you" className="flex flex-col gap-3.5">
        <h3 id="work-needs-you" className={H2}>Needs you</h3>
        {withResult.map((id) => (
          <ResultRow key={id} result={results[id]} onUndo={results[id].undo ? () => void undo(id) : undefined} undoing={undoing === id} />
        ))}
        {undoError && <Alert variant="danger">{undoError}</Alert>}
        {noProgress.map((item) => (
          <NoProgressCard key={item.child.ticket_id} projectId={projectId} item={item} canEdit={canEdit} onResult={addResult(item)} />
        ))}
        {outOfBudget.map((item) => (
          <OutOfBudgetCard key={item.child.ticket_id} projectId={projectId} item={item} canEdit={canEdit} onResult={addResult(item)} onChooseBudget={() => setRaising(item)} />
        ))}
        {ready.map((item) => (
          <ReadyCard key={item.child.ticket_id} projectId={projectId} item={item} caught={caughtFor(item.child.ticket_id)} />
        ))}
        {noProgress.length + outOfBudget.length + ready.length + withResult.length === 0 && (
          <p className="text-base text-text-secondary">Nothing needs you right now. You hear from us when a change is ready to merge or needs more budget.</p>
        )}
      </section>

      <section aria-labelledby="work-in-progress" className="flex flex-col gap-3.5">
        <div className="flex flex-wrap items-baseline justify-between gap-2.5">
          <h3 id="work-in-progress" className={H2}>In progress</h3>
          {finished.length > 0 && (
            <button type="button" className={`${LINK} text-base`} aria-expanded={showFinished} onClick={() => setShowFinished((v) => !v)}>
              {finished.length} finished this week
            </button>
          )}
        </div>
        {inProgress.length + stopped.length > 0 ? (
          <ul className="m-0 list-none overflow-hidden rounded-xl border border-border p-0">
            {inProgress.map((item, i) => (
              <ProgressRow key={item.child.ticket_id} projectId={projectId} item={item} first={i === 0} />
            ))}
            {stopped.map((item, i) => (
              <StoppedRow key={item.child.ticket_id} projectId={projectId} item={item} first={inProgress.length === 0 && i === 0} canEdit={canEdit} />
            ))}
          </ul>
        ) : (
          <p className="text-base text-text-secondary">Nothing is in progress.</p>
        )}
        {showFinished && finished.length > 0 && (
          <ul className="m-0 list-none overflow-hidden rounded-xl border border-border p-0" aria-label="Finished this week">
            {finished.map((item, i) => (
              <QuietRow key={item.child.ticket_id} projectId={projectId} child={item.child} first={i === 0}>
                <span className="text-sm text-text-tertiary">{roundsAndCost(item.child)}</span>
              </QuietRow>
            ))}
          </ul>
        )}
        {proposed && (
          <p className="text-base text-text-secondary">
            Reviewers keep catching one mistake.{' '}
            <button type="button" className={LINK} onClick={onShowInsights}>
              See the suggested checklist rule
            </button>
          </p>
        )}
      </section>
      {raising && <RaiseLimitDialog projectId={projectId} loop={raising.loop} child={raising.child} onClose={() => setRaising(null)} />}
    </div>
  );
}
