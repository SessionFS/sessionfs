import { useId, useState } from 'react';
import { Link } from 'react-router-dom';
import { Server } from 'lucide-react';
import type { ReviewRunner } from '../api/client';
import CopyButton from '../components/CopyButton';
import RelativeDate from '../components/RelativeDate';
import { Alert, Badge, Button, Card, Dialog, DialogFooter, DialogHeader, Icon } from '../components/ui';
import { useToast } from '../hooks/useToast';
import { errorMessage } from '../utils/errorMessage';
import { shortSha, statusText, statusVariant, targetLabel, verdictText } from './reviewModel';
import { useMyReviewRequests, useMyReviewRunners, useRetireReviewRunner } from './useReviews';

const SETUP_STEPS: { text: string; command: string }[] = [
  { text: 'Install the SessionFS command line tool', command: 'pip install sessionfs' },
  { text: 'Sign in', command: 'sfs auth login' },
  { text: 'Tell the runner where each project is checked out', command: 'sfs runner repo set <project> <path>' },
  { text: 'Start the runner', command: 'sfs runner start' },
];

/** Settings → Review runners: my runners, setup steps and recent reviews. */
export default function ReviewRunnersSection() {
  return (
    <div className="space-y-6">
      <RunnersCard />
      <RecentReviewsCard />
    </div>
  );
}

function RunnersCard() {
  const { data: runners, isLoading, error } = useMyReviewRunners();
  const [retiring, setRetiring] = useState<ReviewRunner | null>(null);
  const active = (runners ?? []).filter((r) => r.status === 'active');
  const retired = (runners ?? []).filter((r) => r.status !== 'active');

  return (
    <Card level="elevated" className="p-5">
      <h2 className="mb-2 text-lg font-semibold text-text-primary">Review runners</h2>
      <p className="mb-4 text-sm text-text-tertiary">
        A runner reviews pull requests on your own machine with your own model key. Your code never leaves it; only
        findings come back. You can have one active runner at a time, and the Community edition allows one active
        runner for the whole installation.
      </p>

      {isLoading ? (
        <p className="text-sm text-text-tertiary" role="status">
          Loading runners…
        </p>
      ) : error ? (
        <Alert variant="danger">{errorMessage(error, "Couldn't load your runners.")}</Alert>
      ) : active.length === 0 && retired.length === 0 ? (
        <EmptyRunners />
      ) : (
        <div className="space-y-4">
          {active.length === 0 && (
            <Alert variant="info">You have no active runner. Start one to have reviews picked up.</Alert>
          )}
          <ul className="divide-y divide-border rounded-md border border-border">
            {[...active, ...retired].map((r) => (
              <li key={r.id} className="flex flex-wrap items-center gap-x-3 gap-y-2 px-3 py-2.5">
                <div className="min-w-0 flex-1">
                  <div className="flex flex-wrap items-center gap-2">
                    <span className="font-medium text-text-primary [overflow-wrap:anywhere]">{r.name || 'Runner'}</span>
                    <Badge
                      variant={r.status === 'active' ? 'success' : 'default'}
                      label={r.status === 'active' ? 'Active' : 'Retired'}
                      tint
                    />
                  </div>
                  <p className="mt-0.5 text-xs text-text-tertiary">
                    {r.last_seen_at ? (
                      <>
                        Last seen <RelativeDate iso={r.last_seen_at} />
                      </>
                    ) : (
                      'Not seen yet'
                    )}
                    {' · '}
                    {projectsText(r.project_ids?.length ?? 0)}
                  </p>
                </div>
                {r.status === 'active' && (
                  <Button size="sm" variant="secondary" onClick={() => setRetiring(r)}>
                    Retire
                  </Button>
                )}
              </li>
            ))}
          </ul>
          {active.length === 0 && <SetupSteps />}
        </div>
      )}

      {retiring && <RetireDialog runner={retiring} onClose={() => setRetiring(null)} />}
    </Card>
  );
}

function projectsText(n: number): string {
  if (n === 0) return 'no projects';
  return n === 1 ? '1 project' : `${n} projects`;
}

function EmptyRunners() {
  return (
    <div className="space-y-4">
      <div className="flex items-center gap-3 text-sm text-text-secondary">
        <span className="inline-flex h-10 w-10 shrink-0 items-center justify-center rounded-full bg-surface-active">
          <Icon icon={Server} size={20} />
        </span>
        You don't have a runner yet. Set one up in four steps:
      </div>
      <SetupSteps />
    </div>
  );
}

function SetupSteps() {
  return (
    <ol className="space-y-2.5 text-sm">
      {SETUP_STEPS.map((s, i) => (
        <li key={s.command} className="flex flex-col gap-1">
          <span className="text-text-secondary">
            {i + 1}. {s.text}
          </span>
          <span className="flex flex-wrap items-center gap-2">
            <code className="rounded bg-bg-tertiary px-2 py-1 font-mono text-xs text-text-primary [overflow-wrap:anywhere]">
              {s.command}
            </code>
            <CopyButton text={s.command} />
          </span>
        </li>
      ))}
    </ol>
  );
}

function RetireDialog({ runner, onClose }: { runner: ReviewRunner; onClose: () => void }) {
  const titleId = useId();
  const retire = useRetireReviewRunner();
  const { addToast } = useToast();

  async function confirm() {
    try {
      await retire.mutateAsync(runner.id);
      addToast('success', 'Runner retired');
      onClose();
    } catch {
      // Shown below.
    }
  }

  return (
    <Dialog open onClose={() => !retire.isPending && onClose()} titleId={titleId} className="max-w-md">
      <DialogHeader titleId={titleId}>Retire this runner?</DialogHeader>
      <p className="text-sm text-text-secondary">
        It stops picking up reviews. Any review it is working on goes back to the queue for your next runner. You can
        start a new runner at any time.
      </p>
      {retire.isError && (
        <Alert variant="danger" className="mt-3">
          {errorMessage(retire.error, "Couldn't retire the runner.")}
        </Alert>
      )}
      <DialogFooter>
        <Button variant="ghost" onClick={onClose} disabled={retire.isPending}>
          Cancel
        </Button>
        <Button variant="danger" loading={retire.isPending} onClick={() => void confirm()}>
          Retire runner
        </Button>
      </DialogFooter>
    </Dialog>
  );
}

function RecentReviewsCard() {
  const { data, isLoading, error } = useMyReviewRequests(20);
  const items = data?.items ?? [];
  return (
    <Card level="elevated" className="p-5">
      <h2 className="mb-2 text-lg font-semibold text-text-primary">Recent reviews</h2>
      <p className="mb-3 text-sm text-text-tertiary">Reviews you asked for. Only you can see them.</p>
      {isLoading ? (
        <p className="text-sm text-text-tertiary" role="status">
          Loading reviews…
        </p>
      ) : error ? (
        <Alert variant="danger">{errorMessage(error, "Couldn't load your reviews.")}</Alert>
      ) : items.length === 0 ? (
        <p className="text-sm text-text-secondary">
          No reviews yet. Open a ticket with a linked pull request and choose Review.
        </p>
      ) : (
        <ul className="divide-y divide-border rounded-md border border-border">
          {items.map((r) => {
            const verdict = r.status === 'done' ? verdictText(r.verdict, r.findings_count) : null;
            return (
              <li key={r.id}>
                <Link
                  to={`/review-requests/${encodeURIComponent(r.id)}`}
                  className="flex flex-wrap items-center gap-x-3 gap-y-1 px-3 py-2.5 hover:bg-surface-hover outline-none focus-visible:shadow-[0_0_0_3px_var(--brand-glow)]"
                >
                  <span className="min-w-0 flex-1">
                    <span className="block text-sm text-text-primary [overflow-wrap:anywhere]">
                      {targetLabel(r)}
                      {r.head_sha && <span className="font-mono text-text-tertiary"> at {shortSha(r.head_sha)}</span>}
                    </span>
                    <span className="block text-xs text-text-tertiary">
                      <RelativeDate iso={r.created_at} />
                      {verdict && ` · ${verdict}`}
                    </span>
                  </span>
                  <Badge variant={statusVariant(r.status)} label={statusText(r)} tint />
                </Link>
              </li>
            );
          })}
        </ul>
      )}
    </Card>
  );
}
