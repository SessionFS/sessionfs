import { ApiError, type Ticket } from '../../api/client';
import type { LoopCreateBody } from '../../api/reviewLoop';

/* The Start a loop dialog's budgets, request body and error sentences. */

export type BudgetKey = 's' | 'm' | 'l';
export interface BudgetOption {
  key: BudgetKey;
  name: string;
  tokens: number;
  usd: number;
  fit: string;
}
export const BUDGETS: BudgetOption[] = [
  { key: 's', name: 'Small', tokens: 200_000, usd: 0.55, fit: 'A small fix' },
  { key: 'm', name: 'Medium', tokens: 400_000, usd: 1.1, fit: 'Most changes' },
  { key: 'l', name: 'Large', tokens: 800_000, usd: 2.2, fit: 'A big or risky change' },
];
export const usd = (n: number) => `$${n.toFixed(2)}`;
export const tokensText = (n: number) => `${Math.round(n / 1000)}k tokens`;

/** Ticket states a loop can still start on. */
export const OPEN_STATES = new Set(['open', 'suggested', 'in_progress', 'blocked', 'review']);

/**
 * The start request. An issue becomes the loop, with one change built from
 * its own text (server caps applied); a task is adopted as the change, under
 * a loop named after it.
 */
export function loopBody(args: {
  ticket: Pick<Ticket, 'id' | 'title' | 'description' | 'acceptance_criteria'> & { kind?: string };
  reviewer: string;
  writer?: string | null;
  budget: BudgetOption;
  dollars: boolean;
}): LoopCreateBody {
  const { ticket, reviewer, writer, budget, dollars } = args;
  const body: LoopCreateBody =
    ticket.kind === 'task'
      ? {
          title: ticket.title.slice(0, 200),
          tickets: [{ existing_ticket_id: ticket.id }],
          reviewer_persona: reviewer,
          token_budget: budget.tokens,
        }
      : {
          from_ticket_id: ticket.id,
          tickets: [
            {
              title: ticket.title.slice(0, 200),
              description: (ticket.description ?? '').slice(0, 20_000),
              acceptance_criteria: (ticket.acceptance_criteria ?? []).slice(0, 50).map((c) => c.slice(0, 1000)),
            },
          ],
          reviewer_persona: reviewer,
          token_budget: budget.tokens,
        };
  if (writer) body.implementer_persona = writer;
  // A dollar cap only for callers allowed to see (and so set) dollars.
  if (dollars) body.cost_budget_usd = budget.usd;
  return body;
}

/** A refusal about the writer, for the writer field; null for anything else. */
export function writerErrorText(err: unknown): string | null {
  if (!(err instanceof ApiError)) return null;
  const text = `${err.code ?? ''} ${err.message} ${err.raw}`;
  if (/same_agent/.test(text)) return 'The writer and the reviewer must be different agents.';
  if (/implementer_not_found/.test(text)) return "That agent isn't active in this project. Pick another writer.";
  return null;
}

/** The server's refusal as a plain sentence, without ids. */
export function startErrorText(err: unknown): string {
  if (err instanceof ApiError) {
    const text = `${err.code ?? ''} ${err.message}`;
    if (err.status === 409) return 'This ticket already has a loop. Pick another ticket.';
    if (err.status === 404) return "That ticket can't be found any more. Pick another one.";
    if (err.status === 403 && /upgrade|plan/i.test(text)) return "Review loops aren't included in this project's plan.";
    if (err.status === 403 && /cost_budget/i.test(text)) return 'Only an org owner or admin can set a dollar budget.';
    if (err.status === 403) return "You don't have permission to start a loop in this project.";
    if (err.status === 422) {
      // The server's own refusal when it is a plain sentence (adopting a task).
      const plain = err.message && !/[_{}[\]]|tk_|\bbody\b|\bfield\b/.test(err.message) && /[.!]$/.test(err.message.trim());
      return plain ? err.message.trim() : "This ticket can't start a loop as it is. Check its title and acceptance criteria.";
    }
  }
  return "The loop couldn't be started. Try again in a moment.";
}
