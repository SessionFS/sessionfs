import { useEffect, useId, useState } from 'react';
import { Check, ChevronDown } from 'lucide-react';
import { Alert, Button, Icon, Input, Textarea } from '../../components/ui';
import type { ChecklistItem, LoopInsights } from '../../api/reviewLoop';
import {
  useChecklist,
  useDeclineChecklistItem,
  usePatchChecklistItem,
  useSeedChecklist,
  useLoopInsights,
} from '../../hooks/useReviewLoop';
import { errorMessage } from '../../utils/errorMessage';
import {
  caughtLine,
  costLine,
  costTrend,
  harmBreakdown,
  monthName,
  raisedLine,
  ruleHealth,
  weekIndex,
} from './insightsModel';
import { Caught, Scoreboard, Sparkline } from './Panels';
import { LoopBoard } from './LoopBoard';
import { ShipReports } from './ShipReport';
import type { Loop } from '../../api/reviewLoop';

/*
 * Review Loop → Insights: is the loop worth it? Counted from recorded runs
 * and reviews, never estimated. The older panels (what was caught, learning,
 * scoreboard, board, ship reports) follow below, unchanged.
 */

const UNDO_MS = 10_000;
const CARD = 'flex flex-col rounded-xl border border-border bg-surface p-5 sm:p-6';
const CARD_TITLE = '!text-base !font-medium text-text-secondary';
const LINK = 'w-fit rounded-sm text-brand underline underline-offset-2 outline-none focus-visible:shadow-[0_0_0_3px_var(--brand-glow)]';
const QUIET_LINK = 'rounded-sm text-sm outline-none underline-offset-2 hover:underline focus-visible:shadow-[0_0_0_3px_var(--brand-glow)]';

function monthStart(now = new Date()): Date {
  return new Date(Date.UTC(now.getUTCFullYear(), now.getUTCMonth(), 1));
}

/* ── Real problems stopped ── */

function StoppedCard({ projectId, onSeeEach }: { projectId: string; onSeeEach: () => void }) {
  const [range] = useState(() => ({ from: monthStart().toISOString() }));
  const month = monthName(monthStart());
  const ins = useLoopInsights(projectId, range).data;
  const stopped = ins ? ins.caught_total ?? ins.caught.length : null;
  const breakdown = ins ? harmBreakdown(ins.caught, ins.caught_total) : null;
  const raised = ins ? raisedLine(ins.findings_raised, ins.findings_dismissed) : null;
  // Loop writing + reviewing spend for the month (dollar viewers only).
  const cost = costLine(ins?.period_cost_usd, stopped ?? 0);
  return (
    <section aria-labelledby="insights-stopped" className={`${CARD} gap-2`} data-testid="insights-stopped">
      <h3 id="insights-stopped" className={CARD_TITLE}>Real problems stopped before merge</h3>
      <span className={`text-[2.5rem] font-semibold leading-tight tracking-tight ${stopped ? 'text-danger' : 'text-text-primary'}`}>
        {stopped ?? '–'}
      </span>
      {ins && (
        <p className="text-base leading-normal text-text-secondary">
          {breakdown ? `In ${month}: ${breakdown}. ` : stopped === 0 ? `None yet in ${month}. ` : ''}
          {raised}
        </p>
      )}
      {cost && (
        <p className="border-t border-border pt-3 text-base leading-normal text-text-secondary">
          Writing and reviewing cost <strong className="font-semibold text-text-primary">{cost.total}</strong> in {month}.
          {cost.each && (
            <>
              {' '}That is <strong className="font-semibold text-text-primary">{cost.each} for each real problem</strong> stopped.
            </>
          )}
        </p>
      )}
      {!!stopped && (
        <button type="button" onClick={onSeeEach} className={`${LINK} mt-auto pt-1 text-base`}>
          See each one, with the file and the fix
        </button>
      )}
    </section>
  );
}

/* ── Cost of a finished change ── */

function TrendSvg({ values, labels, description }: { values: number[]; labels: string[]; description: string }) {
  const W = 600;
  const top = 18;
  const base = 84;
  const max = Math.max(...values, 0);
  const min = Math.min(...values, 0);
  const span = max - min || 1;
  const xs = values.map((_, i) => (values.length === 1 ? W / 2 : 70 + (i * (W - 140)) / (values.length - 1)));
  const ys = values.map((v) => base - ((v - min) / span) * (base - top));
  const last = values.length - 1;
  return (
    <svg role="img" aria-label={description} viewBox={`0 0 ${W} 120`} className="h-auto w-full" fontFamily="var(--font-sans)">
      <line x1="40" y1="92" x2={W - 20} y2="92" style={{ stroke: 'var(--border)' }} />
      {values.length > 1 && (
        <polyline
          points={xs.map((x, i) => `${x},${ys[i]}`).join(' ')}
          fill="none"
          strokeWidth="2.5"
          strokeLinejoin="round"
          strokeLinecap="round"
          style={{ stroke: 'var(--brand)' }}
        />
      )}
      {xs.map((x, i) => (
        <circle key={i} cx={x} cy={ys[i]} r={i === last ? 5 : 4} style={{ fill: 'var(--brand)' }} />
      ))}
      {xs.map((x, i) => (
        <text
          key={`t${i}`}
          x={x}
          y="112"
          textAnchor="middle"
          fontSize="12"
          fontWeight={i === last ? 600 : 400}
          style={{ fill: i === last ? 'var(--text-primary)' : 'var(--text-secondary)' }}
        >
          {labels[i]}
        </text>
      ))}
    </svg>
  );
}

function CostCard({ projectId }: { projectId: string }) {
  // The last three calendar months, so the trend has a start and an end.
  const [range] = useState(() => {
    const now = new Date();
    return { from: new Date(Date.UTC(now.getUTCFullYear(), now.getUTCMonth() - 2, 1)).toISOString() };
  });
  const ins = useLoopInsights(projectId, range).data;
  const view = ins ? costTrend(ins.cost_per_accepted_change) : null;
  return (
    <section aria-labelledby="insights-cost" className={`${CARD} gap-3`} data-testid="insights-cost">
      <div className="flex flex-wrap items-baseline justify-between gap-2">
        <h3 id="insights-cost" className={CARD_TITLE}>Cost of a finished change</h3>
        {view?.finishedLine && <span className="text-sm text-text-secondary">{view.finishedLine}</span>}
      </div>
      {!view ? (
        <p className="text-base text-text-secondary">Appears once a change has been reviewed clean and finished.</p>
      ) : (
        <>
          <p className="text-md leading-normal text-text-primary">
            <strong className="text-[1.75rem] font-semibold tracking-tight">{view.headline}</strong>
            {view.compare && <>&nbsp; {view.compare}</>}
          </p>
          <TrendSvg values={view.values} labels={view.labels} description={view.description} />
        </>
      )}
      <p className="text-sm text-text-secondary">Every writing and review run, divided by changes a trusted reviewer found nothing in.</p>
    </section>
  );
}

/* ── Your checklist ── */

interface Result {
  message: string;
  undo?: () => Promise<unknown>;
  until: number;
}

function ResultRow({ message, onUndo, undoing }: { message: string; onUndo?: () => void; undoing: boolean }) {
  return (
    <div role="status" className="flex flex-wrap items-center justify-between gap-2.5 rounded-xl border border-border bg-bg-sunken px-5 py-3">
      <span className="flex items-start gap-2 text-base text-text-secondary">
        <Icon icon={Check} size={16} className="mt-0.5 flex-none text-success" />
        {message}
      </span>
      {onUndo && (
        <Button variant="ghost" size="sm" onClick={onUndo} loading={undoing}>
          Undo
        </Button>
      )}
    </div>
  );
}

function SuggestedRule({
  item,
  ins,
  canEdit,
  onResult,
  onSeeEach,
}: {
  item: ChecklistItem;
  ins: LoopInsights | undefined;
  canEdit: boolean;
  onResult: (r: Omit<Result, 'until'>) => void;
  onSeeEach: () => void;
}) {
  const projectId = item.project_id;
  const patch = usePatchChecklistItem(projectId);
  const decline = useDeclineChecklistItem(projectId);
  const [error, setError] = useState<string | null>(null);
  const titleId = useId();
  const busy = patch.isPending || decline.isPending;
  const noEdit = canEdit ? undefined : 'Only people who can edit this project can change the checklist.';

  async function add() {
    setError(null);
    try {
      await patch.mutateAsync({ itemId: item.id, status: 'active' });
      onResult({
        message: `Added “${item.title}”. It applies from the next run.`,
        undo: () => patch.mutateAsync({ itemId: item.id, status: 'proposed' }),
      });
    } catch (err) {
      setError(`It couldn't be added: ${errorMessage(err)}`);
    }
  }
  async function notUseful() {
    setError(null);
    try {
      await decline.mutateAsync({ itemId: item.id });
      onResult({
        message: 'Dismissed. It comes back only if reviewers keep catching it.',
        undo: () => decline.mutateAsync({ itemId: item.id, undo: true }),
      });
    } catch (err) {
      setError(`That didn't go through: ${errorMessage(err)}`);
    }
  }

  return (
    <article aria-labelledby={titleId} className="flex flex-col gap-2.5 rounded-xl border border-brand/30 bg-brand/5 px-5 py-4" data-testid="suggested-rule">
      <div className="flex flex-wrap items-center gap-2.5">
        <span className="inline-flex h-[22px] items-center rounded-full bg-brand/10 px-2.5 text-xs font-semibold text-brand">Suggested</span>
        <h4 id={titleId} className="text-md font-semibold text-text-primary">{item.title}</h4>
        <button type="button" onClick={onSeeEach} className={`${LINK} text-sm`}>
          {caughtLine(item, ins?.caught ?? [])}
        </button>
      </div>
      <p className="text-sm text-text-secondary">If you add it, every agent is told this, and every reviewer checks for it:</p>
      <blockquote className="m-0 rounded-r-lg border-l-[3px] border-brand/30 bg-surface px-3.5 py-2.5 text-base leading-relaxed text-text-primary">
        {item.check_text}
      </blockquote>
      <div className="flex flex-wrap gap-2">
        <Button onClick={() => void add()} disabled={!canEdit || busy} disabledReason={noEdit} loading={patch.isPending}>
          Add to checklist
        </Button>
        <Button variant="secondary" onClick={() => void notUseful()} disabled={!canEdit || busy} disabledReason={noEdit} loading={decline.isPending}>
          Not useful
        </Button>
      </div>
      {error && <Alert variant="danger">{error}</Alert>}
    </article>
  );
}

function RuleRow({
  item,
  ins,
  canEdit,
  first,
  onResult,
}: {
  item: ChecklistItem;
  ins: LoopInsights | undefined;
  canEdit: boolean;
  first: boolean;
  onResult: (r: Omit<Result, 'until'>) => void;
}) {
  const patch = usePatchChecklistItem(item.project_id);
  const [editing, setEditing] = useState(false);
  const [title, setTitle] = useState(item.title);
  const [text, setText] = useState(item.check_text);
  const [saved, setSaved] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const health = ruleHealth(item, ins?.learning ?? []);
  // The rule's weekly catches, with a mark where this wording started.
  const series = ins?.learning.find((l) => l.class === item.slug)?.series ?? [];
  const since = item.effective_since ?? item.accepted_at;
  const tone = health.kind === 'working' ? 'text-success' : health.kind === 'slipping' ? 'text-warning' : 'text-text-tertiary';

  async function save() {
    setError(null);
    const t = title.trim();
    const c = text.trim();
    if (!t || !c) {
      setError('Both the name and the instruction are needed.');
      return;
    }
    try {
      await patch.mutateAsync({ itemId: item.id, title: t, check_text: c });
      setEditing(false);
      setSaved(true);
    } catch (err) {
      setError(`It couldn't be saved: ${errorMessage(err)}`);
    }
  }
  async function remove() {
    setError(null);
    try {
      await patch.mutateAsync({ itemId: item.id, status: 'retired' });
      onResult({ message: `Removed “${item.title}”.`, undo: () => patch.mutateAsync({ itemId: item.id, status: 'active' }) });
    } catch (err) {
      setError(`It couldn't be removed: ${errorMessage(err)}`);
    }
  }

  return (
    <li className={`flex flex-col gap-2 px-5 py-4 ${first ? '' : 'border-t border-border'}`} data-rule={item.slug}>
      {editing ? (
        <form
          className="flex flex-col gap-3"
          onSubmit={(e) => {
            e.preventDefault();
            void save();
          }}
        >
          <Input title="Name" value={title} onChange={(e) => setTitle(e.target.value)} disabled={patch.isPending} />
          <Textarea title="What agents are told and reviewers check" value={text} onChange={(e) => setText(e.target.value)} rows={3} disabled={patch.isPending} />
          <p className="text-sm text-text-secondary">Saving makes a new version. Runs already under way keep the old wording.</p>
          <div className="flex flex-wrap gap-2">
            <Button type="submit" size="sm" loading={patch.isPending}>Save</Button>
            <Button
              type="button"
              size="sm"
              variant="secondary"
              disabled={patch.isPending}
              onClick={() => {
                setEditing(false);
                setTitle(item.title);
                setText(item.check_text);
                setError(null);
              }}
            >
              Cancel
            </Button>
          </div>
        </form>
      ) : (
        <div className="flex flex-wrap items-center justify-between gap-x-6 gap-y-2">
          <div className="min-w-0 flex-[999_1_420px]">
            <p className="text-md font-semibold text-text-primary">{item.title}</p>
            <p className="mt-0.5 text-sm text-text-secondary">{item.check_text}</p>
          </div>
          {series.length > 1 && (
            <span className="w-[160px] flex-none">
              <Sparkline
                series={series}
                marker={since ? weekIndex(series, since) : null}
                label={`${item.title}: ${health.text}`}
              />
            </span>
          )}
          <span className={`text-sm font-medium ${tone}`}>{health.text}</span>
          {canEdit && (
            <span className="flex gap-3.5">
              {health.kind === 'slipping' && (
                <button type="button" className={`${QUIET_LINK} text-brand`} onClick={() => { setSaved(false); setEditing(true); }}>
                  Reword<span className="sr-only">: {item.title}</span>
                </button>
              )}
              <button type="button" className={`${QUIET_LINK} text-text-secondary`} onClick={() => void remove()} disabled={patch.isPending}>
                Remove<span className="sr-only">: {item.title}</span>
              </button>
            </span>
          )}
        </div>
      )}
      {saved && !editing && (
        <p role="status" className="text-sm text-success">
          Reworded. It applies from the next run.
        </p>
      )}
      {error && <Alert variant="danger">{error}</Alert>}
    </li>
  );
}

function YourChecklist({ projectId, canEdit, onSeeEach }: { projectId: string; canEdit: boolean; onSeeEach: () => void }) {
  const list = useChecklist(projectId);
  const ins = useLoopInsights(projectId).data;
  const seed = useSeedChecklist(projectId);
  const [results, setResults] = useState<Record<string, Result>>({});
  const [undoing, setUndoing] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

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

  const addResult = (id: string) => (r: Omit<Result, 'until'>) =>
    setResults((prev) => ({ ...prev, [id]: { ...r, until: Date.now() + UNDO_MS } }));
  async function undo(id: string) {
    const r = results[id];
    if (!r?.undo) return;
    setUndoing(id);
    setError(null);
    try {
      await r.undo();
      setResults((prev) => {
        const next = { ...prev };
        delete next[id];
        return next;
      });
    } catch (err) {
      setError(`That couldn't be undone: ${errorMessage(err)}`);
    } finally {
      setUndoing(null);
    }
  }

  const items = list.data ?? [];
  const hidden = (i: ChecklistItem) => i.id in results;
  const suggested = items.filter((i) => i.status === 'proposed' && !hidden(i)).sort((a, b) => b.times_found - a.times_found);
  const active = items.filter((i) => i.status === 'active' && !hidden(i));

  return (
    <section aria-labelledby="insights-checklist" className="flex flex-col gap-3">
      <div>
        <h3 id="insights-checklist" className="mb-1.5 text-md font-semibold text-text-primary">Your checklist</h3>
        <p className="max-w-[680px] text-base leading-normal text-text-secondary">
          Mistakes every agent is told to avoid and every reviewer checks for, and whether each rule is working.
        </p>
      </div>
      {Object.entries(results).map(([id, r]) => (
        <ResultRow key={id} message={r.message} onUndo={r.undo ? () => void undo(id) : undefined} undoing={undoing === id} />
      ))}
      {error && <Alert variant="danger">{error}</Alert>}
      {suggested.map((item) => (
        <SuggestedRule key={item.id} item={item} ins={ins} canEdit={canEdit} onResult={addResult(item.id)} onSeeEach={onSeeEach} />
      ))}
      {active.length > 0 ? (
        <ul className="m-0 list-none overflow-hidden rounded-xl border border-border p-0" aria-label="Checklist rules">
          {active.map((item, i) => (
            <RuleRow key={`${item.id}-${item.version ?? 1}`} item={item} ins={ins} canEdit={canEdit} first={i === 0} onResult={addResult(item.id)} />
          ))}
        </ul>
      ) : (
        list.data && (
          <div className="flex flex-wrap items-center gap-3 rounded-xl border border-border px-5 py-4">
            <p className="text-base text-text-secondary">
              No rules yet. When reviewers keep catching the same mistake, it is suggested here.
            </p>
            {canEdit && items.length === 0 && (
              <Button size="sm" variant="secondary" onClick={() => seed.mutate()} loading={seed.isPending}>
                Start with the common rules
              </Button>
            )}
          </div>
        )
      )}
    </section>
  );
}

/** Insights: the three cards, workflow lanes when there are workflows, and the rest behind More detail. */
export function InsightsTab({
  projectId,
  canEdit,
  loops,
  ins,
  error,
}: {
  projectId: string;
  canEdit: boolean;
  loops: Loop[];
  ins: LoopInsights | undefined;
  error?: unknown;
}) {
  const [more, setMore] = useState(false);
  const moreId = useId();
  const seeEach = () => {
    setMore(true);
    // After the detail opens, bring the catches into view.
    requestAnimationFrame(() => {
      const section = document.getElementById('loop-caught')?.closest('section') as HTMLElement | null;
      if (!section) return;
      section.setAttribute('tabindex', '-1');
      section.scrollIntoView({ behavior: 'smooth', block: 'start' });
      section.focus({ preventScroll: true });
    });
  };
  // Step lanes live on the board; only workflow loops have them (Team and above).
  const workflowLoops = loops.filter((l) => l.workflow && l.children.length > 0);
  return (
    <div className="flex flex-col gap-8">
      <p className="text-base text-text-secondary">Is the loop worth it? Counted from recorded runs and reviews, never estimated.</p>
      <div className="grid grid-cols-1 gap-4 lg:grid-cols-[minmax(0,1fr)_minmax(0,2fr)]">
        <StoppedCard projectId={projectId} onSeeEach={seeEach} />
        <CostCard projectId={projectId} />
      </div>
      <YourChecklist projectId={projectId} canEdit={canEdit} onSeeEach={seeEach} />
      {workflowLoops.length > 0 && <LoopBoard projectId={projectId} loops={workflowLoops} />}
      <div className="flex flex-col gap-6 border-t border-border pt-5">
        <Button variant="ghost" className="w-fit" aria-expanded={more} aria-controls={moreId} onClick={() => setMore((v) => !v)}>
          <Icon
            icon={ChevronDown}
            size={16}
            className={`transition-transform duration-150 motion-reduce:transition-none ${more ? 'rotate-180' : ''}`}
          />
          {more ? 'Less detail' : 'More detail'}
        </Button>
        <div id={moreId} hidden={!more} className="flex flex-col gap-8">
          {more && (
            <>
              <Caught projectId={projectId} caught={ins?.caught ?? []} total={ins?.caught_total} />
              <Scoreboard rows={ins?.scoreboard ?? []} />
              <ShipReports projectId={projectId} canEdit={canEdit} />
            </>
          )}
        </div>
      </div>
      {!!error && (
        <p role="status" className="text-xs text-text-tertiary">
          The rollups could not be loaded: {errorMessage(error)}
        </p>
      )}
    </div>
  );
}
