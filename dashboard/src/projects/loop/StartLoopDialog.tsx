import { useId, useMemo, useRef, useState, type FormEvent } from 'react';
import { Alert, Button, Combobox, Dialog, Select, Tooltip, type ComboboxOption } from '../../components/ui';
import type { Loop } from '../../api/reviewLoop';
import { usePersonas } from '../../hooks/usePersonas';
import { useTickets } from '../../hooks/useTickets';
import { useDollarsVisible, useMyRunners, useStartLoop, useTrustedReviewerNames, useTrustedReviewers } from '../../hooks/useLoopSetup';
import { useToast } from '../../hooks/useToast';
import { checkedInRunner, resolveTrusted } from './loopSetup';
import { recommendationCaption, recommendationHint } from './insightsModel';
import { useLoopInsights } from '../../hooks/useReviewLoop';
import { BUDGETS, OPEN_STATES, loopBody, startErrorText, tokensText, usd, writerErrorText, type BudgetKey } from './startLoop';
import type { ProjectContext } from '../../api/client';

/**
 * Start a Review Loop on a ticket: who writes, who reviews (trusted only),
 * and a budget. Calls POST /projects/{id}/loops, adopting the chosen issue
 * as the loop, then hands the new change to the chosen writer.
 */

export interface StartLoopDialogProps {
  open: boolean;
  onClose: () => void;
  projectId: string;
  project?: ProjectContext | null;
  /** Loops already on the project; their tickets aren't offered. */
  loops: Loop[];
  initialTicketId?: string | null;
  onStarted?: (loopId: string) => void;
}

export function StartLoopDialog(props: StartLoopDialogProps) {
  if (!props.open) return null;
  return <StartLoopForm {...props} />;
}

function StartLoopForm({ open, onClose, projectId, project, loops, initialTicketId, onStarted }: StartLoopDialogProps) {
  const titleId = useId();
  const descId = useId();
  const { addToast } = useToast();

  // Issues become the loop; open tasks are adopted as its change.
  const tickets = useTickets(projectId);
  const personas = usePersonas(projectId);
  const names = useTrustedReviewerNames(projectId);
  // The org route (owners and admins) only if the names route fails.
  const trusted = useTrustedReviewers(names.error ? project?.org_id : null);
  const runners = useMyRunners();
  const { dollars } = useDollarsVisible(projectId);
  // From the project's finished loops; null until there are 5 (then today's text stays).
  const rec = useLoopInsights(projectId).data?.budget_recommendation ?? null;
  const recCaption = recommendationCaption(rec);
  const recHint = recommendationHint(rec);
  const start = useStartLoop(projectId);

  const inLoop = useMemo(() => {
    const ids = new Set<string>();
    for (const l of loops) {
      ids.add(l.id);
      for (const c of l.children) ids.add(c.ticket_id);
    }
    return ids;
  }, [loops]);
  const candidates = useMemo(
    () =>
      (tickets.data ?? [])
        .filter((t) => {
          if (inLoop.has(t.id) || !OPEN_STATES.has(t.status)) return false;
          if (t.kind === 'issue') return true;
          // A task someone is already working on can't be adopted.
          return t.kind === 'task' && t.status !== 'in_progress' && !(t.parent_ticket_id && inLoop.has(t.parent_ticket_id));
        })
        .sort((a, b) => (a.kind === b.kind ? 0 : a.kind === 'issue' ? -1 : 1)),
    [tickets.data, inLoop],
  );
  const ticketOptions: ComboboxOption[] = candidates.map((t) => {
    const n = t.acceptance_criteria?.length ?? 0;
    return {
      value: t.id,
      label: t.title,
      description: n ? `${n} acceptance ${n === 1 ? 'criterion' : 'criteria'}` : 'No acceptance criteria yet',
      group: t.kind === 'issue' ? 'Issues' : 'Tasks',
    };
  });

  const agentNames = useMemo(
    () => [...new Set((personas.data ?? []).filter((p) => p.is_active).map((p) => p.name))].sort((a, b) => a.localeCompare(b)),
    [personas.data],
  );
  // When the list can't be read at all, every agent is offered with a note.
  const view = resolveTrusted(project ?? ({ id: projectId, org_id: null } as ProjectContext), names, trusted);
  const trustedKnown = view.personas !== null;
  const trustedNames = useMemo(() => view.personas ?? [], [view.personas]);
  const reviewerPool = trustedKnown ? trustedNames : agentNames;

  const [ticketId, setTicketId] = useState<string>(initialTicketId ?? '');
  const [reviewer, setReviewer] = useState<string>('');
  const [writer, setWriter] = useState<string>('');
  const [budgetKey, setBudgetKey] = useState<BudgetKey>('m');
  const [errors, setErrors] = useState<{ ticket?: string; reviewer?: string; writer?: string }>({});
  const [submitError, setSubmitError] = useState<string | null>(null);
  const errorRef = useRef<HTMLDivElement>(null);

  // Defaults once the lists arrive: the first trusted reviewer, and the
  // first other agent as the writer. Never the same agent for both.
  const reviewerValue = reviewer || reviewerPool[0] || '';
  const writerPool = agentNames.filter((n) => n !== reviewerValue);
  const writerValue = writer && writer !== reviewerValue ? writer : writerPool[0] || '';
  const reviewerOptions = reviewerPool.filter((n) => n !== writerValue || reviewerPool.length === 1).map((n) => ({ value: n, label: n }));
  const writerOptions = writerPool.map((n) => ({ value: n, label: n }));

  const budget = BUDGETS.find((b) => b.key === budgetKey)!;
  const chosen = dollars ? usd(budget.usd) : tokensText(budget.tokens);
  const runner = runners.data ? checkedInRunner(projectId, runners.data.runners) : null;
  const ticket = candidates.find((t) => t.id === ticketId) ?? null;
  const pending = start.isPending;

  function focusFirstInvalid(which: 'ticket' | 'writer' | 'reviewer') {
    const el = document.getElementById(`${titleId}-${which}`);
    el?.focus();
  }

  async function submit(e: FormEvent) {
    e.preventDefault();
    if (pending) return;
    const next: typeof errors = {};
    if (!ticket) next.ticket = 'Choose a ticket.';
    if (!writerValue && agentNames.length > 0) next.writer = 'Choose who writes it.';
    if (!reviewerValue) next.reviewer = trustedKnown ? 'No reviewer is on your trusted list yet.' : 'Choose who reviews it.';
    else if (reviewerValue === writerValue) next.reviewer = "The reviewer can't be the agent that writes.";
    setErrors(next);
    setSubmitError(null);
    const first = (['ticket', 'writer', 'reviewer'] as const).find((k) => next[k]);
    if (first) {
      focusFirstInvalid(first);
      return;
    }
    let created;
    try {
      created = await start.mutateAsync(loopBody({ ticket: ticket!, reviewer: reviewerValue, writer: writerValue || null, budget, dollars }));
    } catch (err) {
      const writerError = writerErrorText(err);
      if (writerError) {
        setErrors((p) => ({ ...p, writer: writerError }));
        focusFirstInvalid('writer');
        return;
      }
      setSubmitError(startErrorText(err));
      requestAnimationFrame(() => errorRef.current?.focus());
      return;
    }
    addToast('success', `Loop started on ${ticket!.title}.`);
    if (!created.reviewer.trusted) {
      addToast('warning', `${reviewerValue} isn't on your trusted list yet, so its review can't finish the loop until an org admin adds it.`);
    }
    onStarted?.(created.loop_id);
    onClose();
  }

  const reviewerHint = trustedKnown
    ? 'Only reviewers on your trusted list are offered, and never the same agent that writes.'
    : "Your trusted list isn't visible to you, so every agent is offered. Only a reviewer on the trusted list can finish the loop, and never the agent that writes.";

  return (
    <Dialog open={open} onClose={pending ? () => undefined : onClose} titleId={titleId} className="max-h-[calc(100dvh-2rem)] !max-w-[640px] overflow-y-auto !p-0">
      <form onSubmit={(e) => void submit(e)} noValidate aria-describedby={descId}>
        <div className="px-5 pt-6 sm:px-7">
          <h2 id={titleId} className="mb-1.5 !text-xl text-text-primary">Start a Review Loop</h2>
          <p id={descId} className="text-base leading-normal text-text-secondary">
            An agent works on the ticket and a reviewer checks each version until it finds nothing. You decide what happens at the end.
          </p>
        </div>

        <div className="flex flex-col gap-5 px-5 py-6 sm:px-7">
          <div>
            <Combobox
              id={`${titleId}-ticket`}
              title="Ticket"
              value={ticketId}
              onValueChange={(v) => {
                setTicketId(v);
                setErrors((p) => ({ ...p, ticket: undefined }));
              }}
              options={ticketOptions}
              placeholder="Choose a ticket"
              searchPlaceholder="Search tickets"
              loading={tickets.isLoading}
              disabled={pending}
              error={errors.ticket}
              emptyMessage={
                tickets.error
                  ? "Tickets couldn't be loaded."
                  : 'No open ticket is free for a loop. Create one on the Tickets tab first.'
              }
              noMatchesMessage={(q) => `No open ticket matches “${q}”.`}
              hint="The agent works from the ticket's description and acceptance criteria, so clear criteria mean fewer rounds."
            />
          </div>

          <div>
            <div className="grid grid-cols-1 gap-4 sm:grid-cols-2">
              {agentNames.length > 0 || personas.isLoading ? (
                <Select
                  id={`${titleId}-writer`}
                  title="Who writes it"
                  value={writerValue}
                  onValueChange={(v) => {
                    setWriter(v);
                    setErrors((p) => ({ ...p, writer: undefined }));
                  }}
                  options={writerOptions}
                  placeholder={personas.isLoading ? 'Loading agents…' : 'Choose an agent'}
                  disabled={pending || personas.isLoading}
                  error={errors.writer}
                />
              ) : (
                <div>
                  <p className="mb-2 text-base font-semibold text-text-primary">Who writes it</p>
                  <p className="text-sm text-text-secondary">
                    Whichever agent picks it up. Add agents on the Agents tab to choose one.
                  </p>
                </div>
              )}
              <Select
                id={`${titleId}-reviewer`}
                title="Who reviews it"
                value={reviewerValue}
                onValueChange={(v) => {
                  setReviewer(v);
                  if (v === writerValue) setWriter('');
                  setErrors((p) => ({ ...p, reviewer: undefined }));
                }}
                options={reviewerOptions}
                placeholder={view.loading || personas.isLoading ? 'Loading…' : trustedKnown ? 'No trusted reviewer yet' : 'Choose an agent'}
                disabled={pending || reviewerOptions.length === 0}
                error={errors.reviewer}
              />
            </div>
            <p className="mt-1.5 text-sm leading-normal text-text-secondary">{reviewerHint}</p>
          </div>

          <fieldset className="m-0 min-w-0 border-0 p-0">
            <legend className="mb-2 p-0 text-base font-semibold text-text-primary">Budget</legend>
            <div className="grid grid-cols-1 gap-2.5 sm:grid-cols-3">
              {BUDGETS.map((b) => {
                const main = dollars ? `Up to ${usd(b.usd)}` : `Up to ${tokensText(b.tokens)}`;
                return (
                  <label
                    key={b.key}
                    data-budget={b.key}
                    className="relative flex cursor-pointer flex-col gap-0.5 rounded-lg border border-border-control bg-surface px-3.5 py-3 transition-colors hover:bg-surface-hover has-[:checked]:border-brand has-[:checked]:bg-brand/10 has-[:checked]:shadow-[inset_0_0_0_1px_var(--brand)] has-[:focus-visible]:shadow-[0_0_0_3px_var(--brand-glow)] has-[:disabled]:cursor-not-allowed has-[:disabled]:opacity-60"
                  >
                    <input
                      type="radio"
                      name={`${titleId}-budget`}
                      value={b.key}
                      checked={budgetKey === b.key}
                      onChange={() => setBudgetKey(b.key)}
                      disabled={pending}
                      className="sr-only"
                    />
                    <span className="text-base font-semibold text-text-primary">{b.name}</span>
                    {dollars ? (
                      <Tooltip content={tokensText(b.tokens)} describe={false}>
                        <span className="w-fit text-sm text-text-secondary">
                          {main}
                          <span className="sr-only">, {tokensText(b.tokens)}</span>
                        </span>
                      </Tooltip>
                    ) : (
                      <span className="text-sm text-text-secondary">{main}</span>
                    )}
                    <span className="text-xs text-text-tertiary">{b.key === 'm' && recCaption ? recCaption : b.fit}</span>
                  </label>
                );
              })}
            </div>
            <p className="mt-1.5 text-sm leading-normal text-text-secondary">
              {recHint ? `${recHint} ` : ''}If it runs out, it stops and asks you.
            </p>
          </fieldset>

          <div className="rounded-lg bg-bg-sunken px-4 py-4 sm:px-[18px]">
            <p className="mb-2 text-base font-semibold text-text-primary">What happens next</p>
            <ol className="m-0 list-decimal pl-5 text-base leading-[1.7] text-text-secondary">
              <li>
                {runner ? `Your agents pick it up when they next run. Your runner on ${runner.name} drafts a review of the pull request.` : 'Your agents pick it up when they next run.'}
              </li>
              <li>{writerValue || 'An agent'} writes the change on a new branch and opens a pull request.</li>
              <li>
                {reviewerValue || 'The reviewer'} checks it. Problems go back to {writerValue || 'the agent'} to fix.
              </li>
              <li>You hear from us only when it is ready to merge, or if it needs more than {chosen}.</li>
            </ol>
          </div>

          {submitError && (
            <div ref={errorRef} tabIndex={-1} className="outline-none">
              <Alert variant="danger">{submitError}</Alert>
            </div>
          )}
        </div>

        <div className="border-t border-border px-5 py-4 sm:px-7">
          <div className="flex flex-wrap justify-end gap-2.5">
            <Button type="button" variant="secondary" onClick={onClose} disabled={pending}>
              Cancel
            </Button>
            <Button type="submit" loading={pending}>
              Start the loop
            </Button>
          </div>
        </div>
      </form>
    </Dialog>
  );
}
