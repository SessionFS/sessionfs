import { useState } from 'react';
import { Alert, Button, Card, TabPanel, Tabs } from '../../components/ui';
import type { ProjectContext } from '../../api/client';
import type { Loop } from '../../api/reviewLoop';
import { useLoopInsights, useLoops } from '../../hooks/useReviewLoop';
import { errorMessage } from '../../utils/errorMessage';
import { InsightsTab } from './InsightsTab';
import { WorkTab } from './WorkTab';
import { needsYouHeadline, sortWork } from './workModel';
import { StoryView } from './StoryView';
import { FirstVisit } from './FirstVisit';
import { useLoopSetup, useStickyFirstVisit } from './loopSetup';
import { plural, viewFromParam, type LoopView } from './format';
import { HowItWorksDialog } from './HowItWorks';
import { StartLoopDialog } from './StartLoopDialog';
import { planAllowsWorkflows } from '../workflows/TemplatesPanel';
import { StartWorkflowButton } from '../workflows/StartWorkflowButton';


export interface ReviewLoopTabProps {
  projectId: string;
  /** The project, for the first visit (repository, org) and the start dialog. */
  project?: ProjectContext | null;
  /** Open story (URL `story=`), or null for the page. */
  storyId: string | null;
  onOpenStory: (ticketId: string | null) => void;
  /** Editors may start loops, raise limits, close items and manage the checklist. */
  canEdit?: boolean;
  /** URL `view=`: `insights` is the Insights tab; anything else is Work
   *  (older links with `board` land on Work, `ship` on Insights). */
  view?: string | null;
  onChangeView?: (view: LoopView) => void;
  /** The project's plan tier; Team and above shows "Start workflow" to editors. */
  workflowTier?: string | null;
  /** Called after a workflow starts, so the page can show the board. */
  onWorkflowStarted?: () => void;
}


export function LoopEmptyState() {
  return (
    <Card className="p-8 text-center" data-testid="loop-empty">
      <p className="mb-1 text-md font-semibold text-text-primary">No loops yet</p>
      <p className="mx-auto max-w-xl text-sm text-text-tertiary">
        Start one on a ticket. An agent writes the change, a trusted reviewer checks it, and it repeats until the reviewer finds nothing. You merge.
      </p>
    </Card>
  );
}

/**
 * Review Loop. A first visit until the project is set up, then the page:
 * a header that says what a loop is, a way to start one, and Work / Insights.
 * Everything shown is a count of stored records; nothing is estimated.
 */
export default function ReviewLoopTab(props: ReviewLoopTabProps) {
  const { projectId, project, storyId, onOpenStory, canEdit = false } = props;
  const loops = useLoops(projectId);

  if (storyId) {
    return <StoryView key={storyId} projectId={projectId} ticketId={storyId} loops={loops.data ?? []} onBack={() => onOpenStory(null)} canEdit={canEdit} />;
  }

  if (loops.isLoading) return <p className="p-4 text-text-tertiary">Loading Review Loop…</p>;
  if (loops.error) {
    return <Alert variant="danger">Could not load Review Loop: {errorMessage(loops.error)}</Alert>;
  }

  const data = loops.data ?? [];
  const hasLoopWork = data.some((l) => l.children.length > 0);
  if (!hasLoopWork && project) return <SetupGate {...props} project={project} loops={data} />;
  return <LoopPage {...props} loops={data} />;
}

function SetupGate(props: ReviewLoopTabProps & { project: ProjectContext; loops: Loop[] }) {
  const { project, canEdit = false } = props;
  const [waiting, setWaiting] = useState(false);
  const [starting, setStarting] = useState(false);
  const setup = useLoopSetup(project, waiting);
  const show = useStickyFirstVisit(!setup.loading && !setup.complete);

  if (setup.loading && !show) return <p className="p-4 text-text-tertiary">Loading Review Loop…</p>;
  if (!show) return <LoopPage {...props} />;
  return (
    <>
      <FirstVisit
        project={project}
        setup={setup}
        waiting={waiting}
        onWait={() => setWaiting(true)}
        canEdit={canEdit}
        onStart={() => setStarting(true)}
      />
      <StartLoopDialog open={starting} onClose={() => setStarting(false)} projectId={project.id} project={project} loops={props.loops} />
    </>
  );
}

function LoopPage({
  projectId,
  project,
  canEdit = false,
  view = null,
  onChangeView,
  workflowTier = null,
  onWorkflowStarted,
  loops: data,
}: ReviewLoopTabProps & { loops: Loop[] }) {
  const insights = useLoopInsights(projectId);
  // The last 7 days, fixed for this visit so the query key stays stable.
  const [week] = useState(() => ({ from: new Date(Date.now() - 7 * 24 * 3600_000).toISOString() }));
  const weekInsights = useLoopInsights(projectId, week);
  const [howOpen, setHowOpen] = useState(false);
  const [starting, setStarting] = useState(false);
  const current = viewFromParam(view);
  const ins = insights.data;
  const hasWork = data.some((l) => l.children.length > 0);
  const sections = sortWork(data);
  const needsCount = sections.noProgress.length + sections.outOfBudget.length + sections.ready.length;
  const caughtWeek = weekInsights.data ? weekInsights.data.caught_total ?? weekInsights.data.caught.length : 0;

  return (
    <div className="flex flex-col gap-8 px-1 py-2 sm:px-3 sm:py-4">
      <section aria-labelledby="loop-page-title" className="flex flex-wrap items-end justify-between gap-4">
        <div className="min-w-0 flex-[999_1_520px]">
          <h2 id="loop-page-title" className="mb-1 text-display text-text-primary">
            Review Loop
          </h2>
          <p className="text-base text-text-secondary">
            An agent writes, a trusted reviewer checks, and it repeats until nothing is found. You merge.{' '}
            <button
              type="button"
              onClick={() => setHowOpen(true)}
              className="rounded-sm text-brand underline-offset-2 outline-none hover:underline focus-visible:shadow-[0_0_0_3px_var(--brand-glow)]"
            >
              How it works
            </button>
          </p>
          {hasWork && (
            <p className="mt-3 text-md leading-normal text-text-secondary" data-testid="loop-headline">
              {needsYouHeadline(needsCount)}
              {caughtWeek > 0 && (
                <>
                  {' '}This week reviewers caught <strong className="font-semibold text-danger">{plural(caughtWeek, 'real problem')}</strong> before they reached your code.
                </>
              )}
            </p>
          )}
        </div>
        <div className="flex flex-wrap items-center gap-2.5">
          {canEdit && planAllowsWorkflows(workflowTier) && (
            <StartWorkflowButton projectId={projectId} onStarted={onWorkflowStarted} />
          )}
          <Button
            onClick={() => setStarting(true)}
            disabled={!canEdit}
            disabledReason={canEdit ? undefined : 'Only people who can edit this project can start a loop.'}
          >
            Start a loop on a ticket
          </Button>
        </div>
      </section>

      <div className="flex flex-col gap-6">
        <Tabs
          bare
          idPrefix="loop-view"
          aria-label="Review Loop views"
          activeKey={current}
          onChange={(k) => onChangeView?.(k === 'insights' ? 'insights' : 'work')}
          tabs={[
            { key: 'work', label: 'Work' },
            { key: 'insights', label: 'Insights' },
          ]}
        />
        <TabPanel idPrefix="loop-view" tabKey={current} className="space-y-8 outline-none">
          {current === 'work' ? (
            hasWork ? (
              <>
                <WorkTab
                  projectId={projectId}
                  loops={data}
                  canEdit={canEdit}
                  caught={ins?.caught ?? []}
                  onShowInsights={() => onChangeView?.('insights')}
                />
              </>
            ) : (
              <LoopEmptyState />
            )
          ) : (
            <>
              <InsightsTab projectId={projectId} canEdit={canEdit} loops={data} ins={ins} error={insights.error} />
            </>
          )}
        </TabPanel>
      </div>

      <HowItWorksDialog open={howOpen} onClose={() => setHowOpen(false)} />
      <StartLoopDialog open={starting} onClose={() => setStarting(false)} projectId={projectId} project={project} loops={data} />
    </div>
  );
}
