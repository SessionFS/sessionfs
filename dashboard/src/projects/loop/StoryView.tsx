import { createContext, useContext, useEffect, useId, useState, type ReactNode } from 'react';
import { Link } from 'react-router-dom';
import { ChevronLeft } from 'lucide-react';
import RelativeDate from '../../components/RelativeDate';
import { Alert, Button, Card, Icon, Input } from '../../components/ui';
import type { LoopChild, Loop, Story } from '../../api/reviewLoop';
import { useDismissFinding, useStory } from '../../hooks/useReviewLoop';
import { errorMessage } from '../../utils/errorMessage';
import { safeHttpUrl } from '../../utils/url';
import { ApprovalsPanel } from '../../approvals/PendingApprovals';
import { ShareLinkDialog } from './ShareLinkDialog';
import { runHref } from './format';
import type { Tone } from './trail';
import {
  STATUS_LABEL,
  foldEntries,
  lastCleanIndex,
  prButtonLabel,
  stampOf,
  storyEntries,
  storyPr,
  storyStatus,
  stripSteps,
  type Entry,
  type Problem,
  type StoryStatus,
} from './storyModel';

/*
 * One change from the first version to the merge decision. Used signed in
 * (StoryView) and on the public share page (StoryPage with publicView): the
 * public page has no links into the app and never shows dollars (the server
 * leaves them out).
 */

const PILL = 'inline-flex h-6 items-center rounded-full px-2.5 text-xs font-semibold';
const STATUS_PILL: Record<StoryStatus, string> = {
  ready: 'bg-success/12 text-success',
  'out-of-budget': 'bg-warning/12 text-warning',
  stopped: 'bg-bg-sunken text-text-secondary',
  finished: 'bg-bg-sunken text-text-secondary',
  'in-progress': 'bg-brand/10 text-brand',
};
const BUTTON_LINK =
  'inline-flex items-center justify-center gap-2 rounded-lg bg-brand px-4 py-2 text-sm font-semibold text-text-on-brand outline-none transition-colors hover:bg-brand-hover focus-visible:shadow-[0_0_0_3px_var(--brand-glow)]';

/** The dot trail's colours at the strip and timeline size. */
const DOT: Record<Tone, string> = {
  ring: 'border-2 border-text-tertiary bg-surface',
  working: 'border-2 border-brand bg-surface motion-safe:animate-pulse',
  problems: 'bg-danger',
  clean: 'bg-success',
  'nothing-new': 'bg-text-tertiary',
  stopped: 'bg-warning',
};
const SUB_TONE = { danger: 'text-danger', success: 'text-success', muted: 'text-text-secondary' } as const;

function StepStrip({ story }: { story: Story }) {
  const steps = stripSteps(story.trail ?? []);
  if (steps.length === 0) return null;
  return (
    // Scrolls sideways on narrow screens; focusable so the keyboard can scroll it.
    <div className="w-full min-w-0 overflow-x-auto rounded-xl border border-border outline-none focus-visible:shadow-[0_0_0_3px_var(--brand-glow)]" tabIndex={0} role="group" aria-label="Steps so far">
      <ol aria-label="How this change went" className="m-0 flex min-w-max list-none gap-0 p-5 sm:min-w-0 sm:px-6" data-testid="story-strip">
        {story.trail_truncated && (
          <li className="flex w-10 flex-none items-start pt-0.5 text-sm text-text-tertiary" aria-label="Earlier steps left out">…</li>
        )}
        {steps.map((s, i) => (
          <li key={i} className="flex min-w-[104px] flex-1 flex-col gap-1" data-tone={s.tone}>
            <span aria-hidden="true" className="flex items-center">
              <span className={`box-border block size-3 flex-none rounded-full ${DOT[s.tone]}`} />
              {i < steps.length - 1 && <span className="mx-1.5 h-0.5 flex-1 rounded-full bg-border" />}
            </span>
            <span className="pr-2 text-sm font-semibold text-text-primary">{s.label}</span>
            {s.sub && <span className={`pr-2 text-sm leading-snug ${SUB_TONE[s.subTone]}`}>{s.sub}</span>}
            {s.at && <span className="text-xs text-text-tertiary">{stampOf(s.at)}</span>}
          </li>
        ))}
      </ol>
    </div>
  );
}

/** Who may mark a finding as not a real problem on this page (signed-in editors). */
const DismissContext = createContext<{ projectId: string; ticketId: string } | null>(null);

function ProblemBox({ p }: { p: Problem }) {
  const can = useContext(DismissContext);
  // Marked here a moment ago (with its id, for the 10-second Undo).
  const [local, setLocal] = useState<{ id: string; until: number } | null>(null);
  // An earlier dismissal undone on this page.
  const [restored, setRestored] = useState(false);
  const dismissed = (p.dismissed && !restored) || !!local;
  const harmful = (p.harmful || (restored && p.harmTag)) && !local;
  // A dismissed finding keeps its record but drops the alarm: neutral box,
  // and the dismissal noted in plain words.
  const box = harmful ? 'border-danger/30 bg-danger/10' : 'border-border bg-bg-sunken';
  return (
    <div className={`flex max-w-[760px] flex-col gap-1 rounded-lg border px-4 py-3 ${box}`} data-dismissed={dismissed ? 'true' : undefined}>
      <span className={`text-xs font-semibold ${harmful ? 'text-danger' : 'text-text-secondary'}`}>{p.label}</span>
      {p.text && <span className={`text-base leading-normal text-text-primary ${dismissed ? 'line-through decoration-text-tertiary' : ''}`}>{p.text}</span>}
      {p.where && <code className="break-all font-mono text-xs text-text-secondary">{p.where}</code>}
      {dismissed && !local && (
        <span className="flex flex-wrap items-center gap-2 text-sm text-text-secondary">
          A person marked this as not a real problem.
          {can && p.dismissalId && <UndoEarlier projectId={can.projectId} ticketId={can.ticketId} dismissalId={p.dismissalId} onDone={() => setRestored(true)} />}
        </span>
      )}
      {can && p.runId && p.findingIndex != null && (!p.dismissed || restored) && (
        <DismissControl
          projectId={can.projectId}
          ticketId={can.ticketId}
          runId={p.runId}
          findingIndex={p.findingIndex}
          local={local}
          onLocal={setLocal}
        />
      )}
    </div>
  );
}

function UndoEarlier({ projectId, ticketId, dismissalId, onDone }: { projectId: string; ticketId: string; dismissalId: string; onDone: () => void }) {
  const { undo } = useDismissFinding(projectId, ticketId);
  const [error, setError] = useState<string | null>(null);
  return (
    <>
      <Button
        variant="ghost"
        size="sm"
        loading={undo.isPending}
        onClick={() => {
          setError(null);
          undo.mutateAsync(dismissalId).then(onDone, (err: unknown) => setError(`That couldn't be undone: ${errorMessage(err)}`));
        }}
      >
        Undo
      </Button>
      {error && <span role="alert" className="text-danger">{error}</span>}
    </>
  );
}

function DismissControl({
  projectId,
  ticketId,
  runId,
  findingIndex,
  local,
  onLocal,
}: {
  projectId: string;
  ticketId: string;
  runId: string;
  findingIndex: number;
  local: { id: string; until: number } | null;
  onLocal: (v: { id: string; until: number } | null) => void;
}) {
  const { dismiss, undo } = useDismissFinding(projectId, ticketId);
  const [asking, setAsking] = useState(false);
  const [reason, setReason] = useState('');
  const [error, setError] = useState<string | null>(null);
  const [undoLive, setUndoLive] = useState(false);

  useEffect(() => {
    if (!local) return;
    const t = setTimeout(() => setUndoLive(false), Math.max(0, local.until - Date.now()));
    return () => clearTimeout(t);
  }, [local]);

  async function confirm() {
    setError(null);
    try {
      const r = await dismiss.mutateAsync({ run_id: runId, finding_index: findingIndex, ...(reason.trim() ? { reason: reason.trim() } : {}) });
      setAsking(false);
      onLocal({ id: r.id, until: Date.now() + 10_000 });
      setUndoLive(true);
    } catch (err) {
      setError(`That didn't go through: ${errorMessage(err)}`);
    }
  }
  async function revert() {
    if (!local) return;
    setError(null);
    try {
      await undo.mutateAsync(local.id);
      onLocal(null);
      setReason('');
    } catch (err) {
      setError(`That couldn't be undone: ${errorMessage(err)}`);
    }
  }

  if (local) {
    return (
      <div role="status" className="mt-1 flex flex-wrap items-center gap-2 text-sm text-text-secondary">
        Marked as not a real problem.
        {undoLive && (
          <Button variant="ghost" size="sm" onClick={() => void revert()} loading={undo.isPending}>
            Undo
          </Button>
        )}
        {error && <span role="alert" className="text-danger">{error}</span>}
      </div>
    );
  }
  if (!asking) {
    return (
      <button
        type="button"
        onClick={() => setAsking(true)}
        className="mt-1 w-fit rounded-sm text-sm text-text-secondary underline underline-offset-2 outline-none hover:text-text-primary focus-visible:shadow-[0_0_0_3px_var(--brand-glow)]"
      >
        Not a real problem
      </button>
    );
  }
  return (
    <form
      className="mt-2 flex flex-col gap-2"
      onSubmit={(e) => {
        e.preventDefault();
        void confirm();
      }}
    >
      <Input
        title="Why it isn't a real problem (optional)"
        value={reason}
        onChange={(e) => setReason(e.target.value)}
        maxLength={500}
        disabled={dismiss.isPending}
      />
      <p className="text-sm text-text-secondary">It stays in the record and stops counting as a problem stopped. Merge readiness doesn't change.</p>
      <div className="flex flex-wrap gap-2">
        <Button type="submit" size="sm" loading={dismiss.isPending}>Mark as not a real problem</Button>
        <Button type="button" size="sm" variant="secondary" onClick={() => setAsking(false)} disabled={dismiss.isPending}>
          Cancel
        </Button>
      </div>
      {error && <Alert variant="danger">{error}</Alert>}
    </form>
  );
}

function Row({ when, tone, last, children, testId }: { when: string; tone: Tone | 'decide' | 'fold'; last: boolean; children: ReactNode; testId?: string }) {
  const dot =
    tone === 'decide' ? 'bg-brand' : tone === 'fold' ? 'border-2 border-border-strong bg-surface' : DOT[tone];
  return (
    <li className="grid grid-cols-[18px_minmax(0,1fr)] gap-x-3 sm:grid-cols-[88px_32px_minmax(0,1fr)]" data-testid={testId}>
      <span className="hidden pt-1 text-right text-sm text-text-secondary sm:block">{when}</span>
      <span aria-hidden="true" className="flex flex-col items-center">
        <span className={`mt-1.5 box-border block size-2.5 flex-none rounded-full ${dot}`} />
        {!last && <span className="mt-1 w-px flex-1 bg-border" />}
      </span>
      <div className="flex min-w-0 flex-col gap-2 pb-6">
        {when && <span className="text-sm text-text-secondary sm:hidden">{when}</span>}
        {children}
      </div>
    </li>
  );
}

function EntryRow({ e, last, projectId, publicView, checkGreen }: { e: Entry; last: boolean; projectId: string; publicView: boolean; checkGreen: boolean }) {
  return (
    <Row when={stampOf(e.at)} tone={e.tone} last={last}>
      {e.sentence && <p className="text-md leading-relaxed text-text-primary">{e.sentence}</p>}
      {checkGreen && <p className="text-md leading-relaxed text-text-primary">The “SessionFS review loop” check on GitHub turned green.</p>}
      {e.problems.map((p, i) => (
        <ProblemBox key={i} p={p} />
      ))}
      {e.runId && !publicView && (
        <Link to={runHref(projectId, e.runId)} className="w-fit rounded-sm text-sm text-brand underline underline-offset-2 outline-none focus-visible:shadow-[0_0_0_3px_var(--brand-glow)]">
          See the agent run
        </Link>
      )}
    </Row>
  );
}

/** The timeline with the middle folded on long stories. */
export function StoryTimeline({
  story,
  projectId,
  ready,
  prUrl,
  prProvider,
  publicView = false,
}: {
  story: Story;
  projectId: string;
  /** The server's readiness for the exact commit: adds "You decide". */
  ready?: boolean;
  prUrl?: string | null;
  prProvider?: string | null;
  publicView?: boolean;
}) {
  const [open, setOpen] = useState(false);
  const foldId = useId();
  const entries = storyEntries(story);
  const clean = story.merge_check?.state === 'success' ? lastCleanIndex(entries) : -1;
  const { head, middle, tail } = foldEntries(entries);
  const decide = !!ready;
  if (entries.length === 0 && !decide) {
    return <p className="text-base text-text-secondary">Nothing recorded for this change yet.</p>;
  }
  const shown = open ? [...head, ...middle, ...tail] : [...head, ...tail];
  const rows: ReactNode[] = [];
  const total = shown.length + (middle.length ? 1 : 0) + (decide ? 1 : 0);
  let n = 0;
  const isLast = () => ++n === total;
  head.forEach((e) => rows.push(<EntryRow key={e.key} e={e} last={isLast()} projectId={projectId} publicView={publicView} checkGreen={entries.indexOf(e) === clean} />));
  if (middle.length) {
    const label = `${open ? 'Hide' : 'Show'} these ${middle.length} steps`;
    rows.push(
      <Row key="fold" when="" tone="fold" last={isLast()} testId="story-fold">
        {story.fold_summary && !open && <p className="text-md leading-relaxed text-text-secondary">{story.fold_summary}</p>}
        <Button variant="secondary" size="sm" className="w-fit" aria-expanded={open} aria-controls={foldId} onClick={() => setOpen((v) => !v)}>
          {label}
        </Button>
      </Row>,
    );
    if (open) middle.forEach((e) => rows.push(<EntryRow key={e.key} e={e} last={isLast()} projectId={projectId} publicView={publicView} checkGreen={entries.indexOf(e) === clean} />));
  }
  tail.forEach((e) => rows.push(<EntryRow key={e.key} e={e} last={isLast()} projectId={projectId} publicView={publicView} checkGreen={entries.indexOf(e) === clean} />));
  if (decide) {
    rows.push(
      <Row key="decide" when="Now" tone="decide" last={isLast()} testId="story-decide">
        <p className="text-md leading-relaxed text-text-primary">
          <strong className="font-semibold">You</strong> decide.
          {prUrl ? (prProvider === 'gitlab' ? ' Open the merge request on GitLab to merge it.' : ' Open the pull request on GitHub to merge it.') : ''}
        </p>
      </Row>,
    );
  }
  return (
    <ol id={foldId} className="m-0 list-none p-0" aria-label="What happened">
      {rows}
    </ol>
  );
}

/** Where this change shipped: PRs, releases and deployments (absent on older servers). */
export function ShippedContext({ story }: { story: Story }) {
  const prs = story.prs ?? [];
  const rels = story.releases ?? [];
  const deps = story.deployments ?? [];
  if (prs.length === 0 && rels.length === 0 && deps.length === 0) return null;
  return (
    <Card className="space-y-3 p-4" data-testid="story-shipped">
      <h3 className="text-md font-semibold text-text-primary">Where it shipped</h3>
      <dl className="grid gap-3 sm:grid-cols-3">
        {prs.length > 0 && (
          <div>
            <dt className="text-2xs uppercase tracking-[0.04em] text-text-tertiary">Pull requests</dt>
            <dd>
              <ul className="space-y-0.5 text-sm">
                {prs.map((p) => {
                  const href = safeHttpUrl(p.external_url);
                  const label = `${p.repo ?? p.provider}${p.number ? ` #${p.number}` : ''}${p.state ? ` (${p.state})` : ''}`;
                  return (
                    <li key={p.id}>
                      {href ? (
                        <a className="text-brand underline" href={href} target="_blank" rel="noopener noreferrer">
                          {label}<span className="sr-only"> (opens in a new tab)</span>
                        </a>
                      ) : (
                        <span className="text-text-secondary">{label}</span>
                      )}
                    </li>
                  );
                })}
              </ul>
            </dd>
          </div>
        )}
        {rels.length > 0 && (
          <div>
            <dt className="text-2xs uppercase tracking-[0.04em] text-text-tertiary">Releases</dt>
            <dd>
              <ul className="space-y-0.5 text-sm text-text-secondary">
                {rels.map((r) => (
                  <li key={r.version}>
                    <span className="font-mono text-text-primary">{r.version}</span>
                    {r.released_at && <> · <RelativeDate iso={r.released_at} /></>}
                  </li>
                ))}
              </ul>
            </dd>
          </div>
        )}
        {deps.length > 0 && (
          <div>
            <dt className="text-2xs uppercase tracking-[0.04em] text-text-tertiary">Deployments</dt>
            <dd>
              <ul className="space-y-0.5 text-sm text-text-secondary">
                {deps.map((d, i) => (
                  <li key={`${d.environment}-${i}`}>
                    {d.environment}
                    {d.deployed_at && <> · <RelativeDate iso={d.deployed_at} /></>}
                  </li>
                ))}
              </ul>
            </dd>
          </div>
        )}
      </dl>
    </Card>
  );
}

/** The page body, shared by the signed-in story and the public share page. */
export function StoryPage({
  story,
  child,
  projectId,
  publicView = false,
  titleLevel = 'h2',
  actions,
  extra,
  canDismiss = false,
}: {
  /** Editors may mark a finding as not a real problem (never on the public page). */
  canDismiss?: boolean;
  story: Story;
  child?: LoopChild | null;
  projectId: string;
  publicView?: boolean;
  titleLevel?: 'h1' | 'h2';
  /** Extra header actions (Share). */
  actions?: ReactNode;
  /** Shown between the strip and the timeline (approvals). */
  extra?: ReactNode;
}) {
  const titleId = useId();
  const status = storyStatus(story, child);
  const ready = status === 'ready';
  const pr = storyPr(story, child);
  const prUrl = pr ? safeHttpUrl(pr.url) : null;
  const Title = titleLevel;
  const Section = titleLevel === 'h1' ? 'h2' : 'h3';
  const dismiss = canDismiss && !publicView && projectId ? { projectId, ticketId: story.ticket_id } : null;
  return (
    <DismissContext.Provider value={dismiss}>
    <article aria-labelledby={titleId} className="flex min-w-0 flex-col gap-8" data-testid="story-page">
      <header className="flex flex-wrap items-start justify-between gap-4">
        <div className="min-w-0 flex-[999_1_560px]">
          {status && <span className={`${PILL} ${STATUS_PILL[status]}`}>{STATUS_LABEL[status]}</span>}
          <Title id={titleId} className="mb-2 mt-3 text-display text-text-primary">
            {story.title}
          </Title>
          {story.summary && <p className="max-w-[760px] text-md leading-relaxed text-text-secondary">{story.summary}</p>}
        </div>
        <div className="flex flex-wrap items-center gap-2.5">
          {actions}
          {ready && pr && prUrl && (
            <a href={prUrl} target="_blank" rel="noopener noreferrer" className={BUTTON_LINK}>
              {prButtonLabel(pr)}
              <span className="sr-only"> (opens in a new tab)</span>
            </a>
          )}
        </div>
      </header>
      <StepStrip story={story} />
      {extra}
      <section aria-labelledby={`${titleId}-what`} className="flex flex-col gap-2">
        <Section id={`${titleId}-what`} className="mb-2 !text-xl text-text-primary">What happened</Section>
        {story.history_truncated && (
          <p className="text-sm text-text-secondary">The oldest review comments are left out of this story.</p>
        )}
        <StoryTimeline story={story} projectId={projectId} ready={ready} prUrl={prUrl} prProvider={pr?.provider} publicView={publicView} />
      </section>
      <ShippedContext story={story} />
    </article>
    </DismissContext.Provider>
  );
}

/** One ticket's change, signed in. URL-addressable via ?story=<ticket id>. */
export function StoryView({
  projectId,
  ticketId,
  loops = [],
  onBack,
  canEdit = false,
}: {
  projectId: string;
  ticketId: string;
  loops?: Loop[];
  onBack: () => void;
  /** Editors may share the story through a public link. */
  canEdit?: boolean;
}) {
  const [sharing, setSharing] = useState(false);
  const child = loops.flatMap((l) => l.children).find((c) => c.ticket_id === ticketId) ?? null;
  const { data: story, isLoading, error } = useStory(projectId, ticketId);

  return (
    <div className="flex flex-col gap-6 px-1 py-2 sm:px-3 sm:py-4">
      <button
        type="button"
        onClick={onBack}
        className="flex w-fit items-center gap-1.5 rounded-sm text-base text-brand outline-none hover:underline focus-visible:shadow-[0_0_0_3px_var(--brand-glow)]"
      >
        <Icon icon={ChevronLeft} size={16} />
        Review Loop
      </button>
      {sharing && <ShareLinkDialog projectId={projectId} target={{ kind: 'story', ticketId }} onClose={() => setSharing(false)} />}
      {isLoading && <p className="text-text-tertiary">Loading the story…</p>}
      {error && <Alert variant="danger">Could not load this story: {errorMessage(error)}</Alert>}
      {story && (
        <StoryPage
          story={story}
          child={child}
          projectId={projectId}
          canDismiss={canEdit}
          actions={
            canEdit ? (
              <Button variant="secondary" onClick={() => setSharing(true)}>
                Share
              </Button>
            ) : null
          }
          extra={child ? <ApprovalsPanel approvals={child.approvals} warnings={child.warnings} /> : null}
        />
      )}
    </div>
  );
}
