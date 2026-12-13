import { useId } from 'react';
import { Check } from 'lucide-react';
import { Link } from 'react-router-dom';
import { Button, Icon } from '../../components/ui';
import type { ProjectContext } from '../../api/client';
import { useToast } from '../../hooks/useToast';
import { DOCS_REVIEWER_URL, DOCS_RUNNER_URL } from './format';
import { runnerCommand, type SetupKey, type SetupState } from './loopSetup';
import { HowItWorksDiagram, Promises } from './HowItWorks';

/**
 * Review Loop → first visit. Shown until the project has a connected
 * repository and a trusted reviewer (loopSetup.ts reads those). The review
 * runner is an optional extra step: it only drafts reviews a person accepts.
 */

const COPY: Record<SetupKey, { title: string; text: string; action: string }> = {
  repo: {
    title: 'Connect the repository',
    text: 'So the loop can see pull requests and mark them ready on GitHub.',
    action: 'Connect GitHub',
  },
  reviewer: {
    title: 'Choose who reviews',
    text: 'Pick an agent you trust to check work. It can never review code it wrote itself.',
    action: 'Choose a reviewer',
  },
  runner: {
    title: 'Review pull requests on your machine',
    text: 'The review runner reviews pull requests on your machine or CI with your own model key. Its reviews are drafts a person accepts; only a trusted reviewer can mark work ready.',
    action: 'Show me the command',
  },
};

const ACTION_LINK =
  'inline-flex items-center justify-center gap-2 rounded-lg border border-border bg-surface px-3 py-1.5 text-xs font-semibold text-text-secondary transition-colors hover:border-border-strong hover:bg-bg-elevated outline-none focus-visible:shadow-[0_0_0_3px_var(--brand-glow)]';


function RunnerCommand({ projectId }: { projectId: string }) {
  const { addToast } = useToast();
  const command = runnerCommand(projectId);
  async function copy() {
    try {
      await navigator.clipboard.writeText(command);
      addToast('success', 'Command copied');
    } catch {
      addToast('error', 'Could not copy. Select the text and copy it instead.');
    }
  }
  return (
    <div className="flex min-w-0 items-stretch overflow-hidden rounded-lg border border-code-well-border bg-code-well-bg">
      <pre
        className="m-0 min-w-0 flex-1 overflow-x-auto whitespace-pre px-3.5 py-2.5 font-mono text-sm leading-5 text-code-well-fg"
        tabIndex={0}
        role="group"
        aria-label="Runner command"
      >
        {command}
      </pre>
      <button
        type="button"
        onClick={() => void copy()}
        aria-label="Copy the runner command"
        className="shrink-0 border-l border-code-well-control-border bg-code-well-control-bg px-3 text-xs font-medium text-code-well-control-fg outline-none transition-colors hover:text-code-well-fg focus-visible:shadow-[inset_0_0_0_2px_var(--brand-glow)]"
      >
        Copy
      </button>
    </div>
  );
}

export interface FirstVisitProps {
  project: ProjectContext;
  setup: SetupState;
  waiting: boolean;
  onWait: () => void;
  canEdit: boolean;
  onStart: () => void;
}

export function FirstVisit({ project, setup, waiting, onWait, canEdit, onStart }: FirstVisitProps) {
  const introId = useId();
  const howId = useId();
  const setupId = useId();
  const required = setup.steps.filter((s) => !s.optional);
  const left = required.filter((s) => !s.done);
  const doneCount = required.length - left.length;
  const runnerWaiting = waiting && setup.steps.some((s) => s.key === 'runner' && !s.done);
  const progress = left.length === 0
    ? `All set. You can start a loop on any ticket.${runnerWaiting ? ' Waiting for your runner.' : ''}`
    : `${doneCount} of ${required.length} done.${runnerWaiting ? ' Waiting for your runner.' : ''}`;
  const why = left.length ? `First: ${COPY[left[0].key].title.toLowerCase()}.` : !canEdit ? 'Only people who can edit this project can start a loop.' : '';
  const settingsHref = `/projects/${encodeURIComponent(project.id)}?tab=settings`;

  return (
    <div className="mx-auto flex max-w-[1040px] flex-col gap-10 px-2 py-6 sm:px-4 sm:py-8" data-testid="loop-first-visit">
      <section aria-labelledby={introId} className="flex max-w-[760px] flex-col gap-3">
        <h2 id={introId} className="text-display text-text-primary">
          Let agents finish a change. You only merge it.
        </h2>
        <p className="text-lg leading-relaxed text-text-secondary">
          A Review Loop gives a ticket to an agent, has a different agent review the work, and repeats until the reviewer finds nothing. Problems are caught before they reach your code, and you are asked only when a decision is yours.
        </p>
      </section>

      <section aria-labelledby={howId} className="flex flex-col gap-4">
        <h3 id={howId} className="!text-xl text-text-primary">How it works</h3>
        <HowItWorksDiagram />
        <Promises />
      </section>

      <section aria-labelledby={setupId} className="flex flex-col gap-3.5">
        <div>
          <h3 id={setupId} className="mb-1.5 !text-xl text-text-primary">Set up once, about 5 minutes</h3>
          <p className="text-base text-text-secondary" role="status">
            {setup.loading ? 'Checking your setup…' : progress}
          </p>
        </div>
        <ol className="m-0 list-none overflow-hidden rounded-xl border border-border p-0">
          {setup.steps.map((s, i) => {
            const c = COPY[s.key];
            const isWaiting = s.key === 'runner' && !s.done && waiting;
            return (
              <li
                key={s.key}
                data-step={s.key}
                data-done={s.done ? 'true' : 'false'}
                className={`flex flex-wrap items-center gap-x-5 gap-y-3 px-4 py-4 sm:px-6 ${i === 0 ? '' : 'border-t border-border'}`}
              >
                <span
                  aria-hidden="true"
                  className={`inline-flex size-7 flex-none items-center justify-center rounded-full text-sm font-semibold ${
                    s.done ? 'bg-success/12 text-success' : s.optional ? 'bg-surface-active text-text-tertiary' : 'bg-brand/10 text-brand'
                  }`}
                >
                  {s.done ? <Icon icon={Check} size={14} /> : i + 1}
                </span>
                <div className="min-w-0 flex-[999_1_420px]">
                  <p className="text-md font-semibold text-text-primary">
                    {c.title}
                    {s.optional && <span className="ml-2 text-sm font-medium text-text-tertiary">Optional</span>}
                    <span className="sr-only">{s.done ? ' (done)' : s.optional ? ' (not set up)' : ' (not done yet)'}</span>
                  </p>
                  <p className="mt-0.5 text-base leading-normal text-text-secondary">{c.text}</p>
                  {s.unknown && <p className="mt-1 text-sm text-text-tertiary">{s.unknown}</p>}
                </div>
                {s.done && <span className="text-sm font-semibold text-success">{s.doneText}</span>}
                {!s.done && !isWaiting && s.key === 'repo' && (
                  <Link to={settingsHref} className={ACTION_LINK}>
                    {c.action}
                  </Link>
                )}
                {!s.done && !isWaiting && s.key === 'reviewer' && (
                  <a href={DOCS_REVIEWER_URL} target="_blank" rel="noopener noreferrer" className={ACTION_LINK}>
                    {c.action}
                    <span className="sr-only"> (opens in a new tab)</span>
                  </a>
                )}
                {!s.done && !isWaiting && s.key === 'runner' && (
                  <Button size="sm" variant="secondary" onClick={onWait}>
                    {c.action}
                  </Button>
                )}
                {isWaiting && (
                  <div className="flex min-w-0 flex-[1_1_100%] flex-col gap-2 sm:pl-12">
                    <RunnerCommand projectId={project.id} />
                    <p className="text-sm text-text-secondary">
                      Run it on your machine or add it to CI. Waiting for your runner to check in…
                    </p>
                    <p className="text-sm text-text-tertiary">
                      Sign in first with <code className="font-mono">sfs auth login</code>. See{' '}
                      <a className="text-brand underline underline-offset-2" href={DOCS_RUNNER_URL} target="_blank" rel="noopener noreferrer">
                        Review runner<span className="sr-only"> (opens in a new tab)</span>
                      </a>{' '}
                      for model keys and CI.
                    </p>
                  </div>
                )}
              </li>
            );
          })}
        </ol>
        <div className="flex flex-wrap items-center gap-x-4 gap-y-3 pt-1">
          <Button onClick={onStart} disabled={left.length > 0 || !canEdit} disabledReason={why || undefined}>
            Start your first loop
          </Button>
          {why && <span className="text-sm text-text-secondary" aria-hidden="true">{why}</span>}
        </div>
        <p className="text-sm text-text-secondary">
          Your code never leaves your machine or your CI. SessionFS keeps the record of each round, not the code.
        </p>
      </section>
    </div>
  );
}
