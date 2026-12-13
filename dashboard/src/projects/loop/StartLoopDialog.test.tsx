import { render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { StartLoopDialog } from './StartLoopDialog';
import { BUDGETS, loopBody, startErrorText, writerErrorText } from './startLoop';
import { ApiError, type ProjectContext } from '../../api/client';
import type { Loop } from '../../api/reviewLoop';
import { axe } from '../../test/axe';

const { setupHooks, toast, tickets, personas, assign } = vi.hoisted(() => ({
  setupHooks: {
    useMyRunners: vi.fn(),
    useTrustedReviewers: vi.fn(),
    useTrustedReviewerNames: vi.fn(),
    useDollarsVisible: vi.fn(),
    useStartLoop: vi.fn(),
  },
  toast: { addToast: vi.fn() },
  tickets: { value: [] as unknown[] },
  personas: { value: [] as unknown[] },
  assign: { mutateAsync: vi.fn(), isPending: false },
}));
vi.mock('../../hooks/useLoopSetup', () => setupHooks);
const { insights } = vi.hoisted(() => ({ insights: { value: null as unknown } }));
vi.mock('../../hooks/useReviewLoop', () => ({
  useLoopInsights: () => ({ data: { caught: [], cost_per_accepted_change: [], learning: [], budget_recommendation: insights.value }, isLoading: false, error: null }),
}));
vi.mock('../../hooks/useToast', () => ({ useToast: () => toast }));
vi.mock('../../hooks/usePersonas', () => ({ usePersonas: () => ({ data: personas.value, isLoading: false, error: null }) }));
vi.mock('../../hooks/useTickets', () => ({
  useTickets: () => ({ data: tickets.value, isLoading: false, error: null }),
  useUpdateTicket: () => assign,
}));

const ok = (data: unknown) => ({ data, isLoading: false, error: null });

const project = { id: 'proj_1', org_id: 'org_1', name: 'Acme Widgets', repos: [] } as unknown as ProjectContext;
const ticket = (id: string, title: string, over: Record<string, unknown> = {}) => ({
  id, title, kind: 'issue', status: 'open', description: `About ${title}`,
  acceptance_criteria: ['Emails are masked', 'Exports still open', 'Admins see the full value', 'Tests cover it'], ...over,
});
const persona = (name: string) => ({ id: `p_${name}`, name, is_active: true, project_id: 'proj_1', role: '', content: '', specializations: [], version: 1, created_by: 'u' });
const trusted = (persona: string) => ({ id: `tr_${persona}`, org_id: 'org_1', project_id: null, user_id: null, service_key_id: 'sk', reviewer_persona: persona, is_active: true, created_by_user_id: 'u', created_at: '2026-11-01T00:00:00Z', revoked_at: null });

let start: { mutateAsync: ReturnType<typeof vi.fn>; isPending: boolean };

function setup(opts: { dollars?: boolean; trusted?: unknown; loops?: Loop[] } = {}) {
  tickets.value = [
    ticket('tk_mask', 'Mask emails in data exports'),
    ticket('tk_done', 'Already shipped', { status: 'done' }),
    ticket('tk_inloop', 'Expose spend endpoint'),
    ticket('tk_task', 'Fix the CSV export', { kind: 'task' }),
    ticket('tk_busy', 'Someone is on this', { kind: 'task', status: 'in_progress' }),
  ];
  personas.value = [persona('deepseek-v4'), persona('codex-reviewer'), persona('helper-bot')];
  start = { mutateAsync: vi.fn().mockResolvedValue({ loop_id: 'tk_mask', tickets: [{ id: 'tk_child', title: 'Mask emails in data exports', brief_markdown: '' }], queue_id: 'wq_1', reviewer: { persona: 'codex-reviewer', trusted: true, setup_hint: null } }), isPending: false };
  setupHooks.useStartLoop.mockReturnValue(start);
  setupHooks.useDollarsVisible.mockReturnValue({ dollars: opts.dollars ?? true, isLoading: false });
  setupHooks.useMyRunners.mockReturnValue(ok({ runners: [{ id: 'rr', owner_user_id: 'u', name: 'ola-macbook', kind: 'local', project_ids: ['proj_1'], status: 'active', last_seen_at: new Date().toISOString(), created_at: null, retired_at: null }] }));
  setupHooks.useTrustedReviewers.mockReturnValue(
    opts.trusted instanceof Error ? { data: undefined, error: opts.trusted, isLoading: false } : ok(opts.trusted ?? [trusted('codex-reviewer')]),
  );
  const rows = opts.trusted instanceof Error ? null : ((opts.trusted ?? [trusted('codex-reviewer')]) as { reviewer_persona: string }[]);
  setupHooks.useTrustedReviewerNames.mockReturnValue(
    rows ? ok(rows.map((r) => ({ persona: r.reviewer_persona, scope: 'org' }))) : { data: undefined, error: new Error('down'), isLoading: false },
  );
  assign.mutateAsync.mockResolvedValue({});
}

const loopsInUse = [{ id: 'tk_inloop', title: 'Expose spend endpoint', children: [] }] as unknown as Loop[];

function renderDialog(onClose = vi.fn(), loops: Loop[] = loopsInUse) {
  const utils = render(<StartLoopDialog open onClose={onClose} projectId="proj_1" project={project} loops={loops} />);
  return { ...utils, onClose, dialog: screen.getByRole('dialog', { name: 'Start a Review Loop' }) };
}

async function pickTicket(name: RegExp | string) {
  await userEvent.click(screen.getByRole('button', { name: /Ticket/ }));
  await userEvent.click(screen.getByRole('option', { name: name }));
}

beforeEach(() => {
  vi.clearAllMocks();
  insights.value = null;
});

describe('Start a loop dialog', () => {
  it('keeps the plain captions until there are 5 finished loops', () => {
    setup();
    renderDialog();
    expect(screen.getByText('Most changes')).toBeInTheDocument();
    expect(screen.getByText('If it runs out, it stops and asks you.')).toBeInTheDocument();
  });

  it('recommends from the project\'s finished loops, with dollars only when visible', () => {
    insights.value = { finished_count: 11, rounds_p25: 2, rounds_p75: 3, tokens_p50: 300_000, tokens_p80: 380_000, cost_usd_mean: 0.38, cost_usd_p80: 0.6 };
    setup();
    const { unmount } = renderDialog();
    expect(screen.getByText('Recommended: enough for 3 rounds')).toBeInTheDocument();
    expect(screen.getByText('Your last 11 changes took 2–3 review rounds and $0.38 on average. If it runs out, it stops and asks you.')).toBeInTheDocument();
    unmount();
    insights.value = { finished_count: 11, rounds_p25: 2.6, rounds_p75: 3.2, tokens_p50: 1, tokens_p80: 1 };
    setup({ dollars: false });
    renderDialog();
    expect(screen.getByText('Your last 11 changes took 3 review rounds. If it runs out, it stops and asks you.')).toBeInTheDocument();
  });

  it('offers only open issues that are not already in a loop', async () => {
    setup();
    renderDialog();
    await userEvent.click(screen.getByRole('button', { name: /Ticket/ }));
    const options = screen.getAllByRole('option').map((o) => o.textContent);
    expect(options.join(' | ')).toContain('Mask emails in data exports');
    expect(options.join(' | ')).toContain('4 acceptance criteria');
    expect(options.join(' | ')).not.toContain('Already shipped');
    expect(options.join(' | ')).not.toContain('Expose spend endpoint');
    expect(options.join(' | ')).toContain('Fix the CSV export');
    expect(options.join(' | ')).not.toContain('Someone is on this');
    expect(screen.getByRole('group', { name: 'Tasks' })).toBeInTheDocument();
  });

  it('limits reviewers to the trusted list and never the writer', async () => {
    setup({ trusted: [trusted('codex-reviewer'), trusted('deepseek-v4')] });
    renderDialog();
    expect(screen.getByText('Only reviewers on your trusted list are offered, and never the same agent that writes.')).toBeInTheDocument();
    // Defaults: the first trusted reviewer, the first other agent writes.
    expect(screen.getByRole('button', { name: /Who reviews it/ })).toHaveTextContent('codex-reviewer');
    expect(screen.getByRole('button', { name: /Who writes it/ })).toHaveTextContent('deepseek-v4');
    await userEvent.click(screen.getByRole('button', { name: /Who reviews it/ }));
    expect(screen.getAllByRole('option').map((o) => o.textContent)).toEqual(['codex-reviewer']);
  });

  it('says so and offers every agent when the trusted list is not readable', () => {
    setup({ trusted: new Error('forbidden') });
    renderDialog();
    expect(screen.getByText(/Your trusted list isn't visible to you, so every agent is offered/)).toBeInTheDocument();
  });

  it('shows budgets in dollars with tokens in a tooltip for dollar-visible callers', async () => {
    setup({ dollars: true });
    renderDialog();
    const group = screen.getByRole('group', { name: 'Budget' });
    expect(within(group).getByRole('radio', { name: /Medium/ })).toBeChecked();
    expect(within(group).getByText('Up to $0.55')).toBeInTheDocument();
    expect(within(group).getByText('Up to $1.10')).toBeInTheDocument();
    expect(within(group).getByText('Up to $2.20')).toBeInTheDocument();
    await userEvent.hover(within(group).getByText('Up to $2.20'));
    expect(await screen.findByRole('tooltip')).toHaveTextContent('800k tokens');
    expect(screen.getByText(/if it needs more than \$1\.10\./)).toBeInTheDocument();
  });

  it('shows tokens as the main figure for everyone else, never dollars', async () => {
    setup({ dollars: false });
    const { dialog } = renderDialog();
    expect(within(dialog).getByText('Up to 400k tokens')).toBeInTheDocument();
    expect(dialog.textContent).not.toMatch(/\$\d/);
    await userEvent.click(within(dialog).getByRole('radio', { name: /Large/ }));
    expect(screen.getByText(/if it needs more than 800k tokens\./)).toBeInTheDocument();
  });

  it('names the runner, writer and reviewer in What happens next', () => {
    setup();
    renderDialog();
    expect(screen.getByText('Your agents pick it up when they next run. Your runner on ola-macbook drafts a review of the pull request.')).toBeInTheDocument();
    expect(screen.getByText('deepseek-v4 writes the change on a new branch and opens a pull request.')).toBeInTheDocument();
    expect(screen.getByText('codex-reviewer checks it. Problems go back to deepseek-v4 to fix.')).toBeInTheDocument();
  });

  it('asks for a ticket before starting and moves focus to it', async () => {
    setup();
    renderDialog();
    await userEvent.click(screen.getByRole('button', { name: 'Start the loop' }));
    expect(screen.getByText('Choose a ticket.')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: /Ticket/ })).toHaveFocus();
    expect(start.mutateAsync).not.toHaveBeenCalled();
  });

  it('starts the loop on the ticket with its brief, budget and reviewer, then hands it to the writer', async () => {
    setup({ dollars: true });
    const { onClose } = renderDialog();
    await pickTicket(/Mask emails in data exports/);
    await userEvent.click(screen.getByRole('radio', { name: /Large/ }));
    await userEvent.click(screen.getByRole('button', { name: 'Start the loop' }));
    expect(start.mutateAsync).toHaveBeenCalledWith({
      from_ticket_id: 'tk_mask',
      tickets: [
        {
          title: 'Mask emails in data exports',
          description: 'About Mask emails in data exports',
          acceptance_criteria: ['Emails are masked', 'Exports still open', 'Admins see the full value', 'Tests cover it'],
        },
      ],
      reviewer_persona: 'codex-reviewer',
      implementer_persona: 'deepseek-v4',
      token_budget: 800_000,
      cost_budget_usd: 2.2,
    });
    // The writer goes in the start request; there is no second call.
    expect(assign.mutateAsync).not.toHaveBeenCalled();
    await waitFor(() => expect(toast.addToast).toHaveBeenCalledWith('success', 'Loop started on Mask emails in data exports.'));
    expect(onClose).toHaveBeenCalled();
  });

  it('sends no dollar cap for callers who can not see dollars', async () => {
    setup({ dollars: false });
    renderDialog();
    await pickTicket(/Mask emails/);
    await userEvent.click(screen.getByRole('button', { name: 'Start the loop' }));
    const body = start.mutateAsync.mock.calls[0][0];
    expect(body.token_budget).toBe(400_000);
    expect(body).not.toHaveProperty('cost_budget_usd');
  });

  it('shows a refusal in plain words, focused, and keeps the dialog open', async () => {
    setup();
    start.mutateAsync.mockRejectedValue(new ApiError(409, JSON.stringify({ detail: "Ticket 'tk_mask' is already a review loop." })));
    const { onClose } = renderDialog();
    await pickTicket(/Mask emails/);
    await userEvent.click(screen.getByRole('button', { name: 'Start the loop' }));
    const alert = await screen.findByText('This ticket already has a loop. Pick another ticket.');
    expect(alert).toBeInTheDocument();
    expect(screen.queryByText(/tk_mask/)).not.toBeInTheDocument();
    await waitFor(() => expect(alert.closest('[tabindex="-1"]')).toHaveFocus());
    expect(onClose).not.toHaveBeenCalled();
    expect(assign.mutateAsync).not.toHaveBeenCalled();
  });

  it('warns when the reviewer is not trusted yet', async () => {
    setup({ trusted: new Error('forbidden') });
    start.mutateAsync.mockResolvedValue({ loop_id: 'tk_mask', tickets: [{ id: 'tk_child', title: 't', brief_markdown: '' }], queue_id: 'wq', reviewer: { persona: 'codex-reviewer', trusted: false, setup_hint: 'x' } });
    renderDialog();
    await pickTicket(/Mask emails/);
    await userEvent.click(screen.getByRole('button', { name: /Who reviews it/ }));
    await userEvent.click(screen.getByRole('option', { name: 'codex-reviewer' }));
    await userEvent.click(screen.getByRole('button', { name: 'Start the loop' }));
    await waitFor(() => expect(toast.addToast).toHaveBeenCalledWith('warning', expect.stringContaining("isn't on your trusted list yet")));
  });

  it('closes on Cancel', async () => {
    setup();
    const { onClose } = renderDialog();
    await userEvent.click(screen.getByRole('button', { name: 'Cancel' }));
    expect(onClose).toHaveBeenCalled();
  });

  it('has no axe violations', async () => {
    setup();
    const { container } = renderDialog();
    expect(await axe(container)).toHaveNoViolations();
  });
});

describe('start loop helpers', () => {
  it('caps the brief to what the server accepts', () => {
    const long = { id: 'tk', title: 'x'.repeat(300), description: 'd', acceptance_criteria: Array.from({ length: 60 }, () => 'c'.repeat(1200)) };
    const body = loopBody({ ticket: long, reviewer: 'r', budget: BUDGETS[0], dollars: false });
    const spec = body.tickets[0] as { title: string; acceptance_criteria: string[] };
    expect(spec.title).toHaveLength(200);
    expect(spec.acceptance_criteria).toHaveLength(50);
    expect(spec.acceptance_criteria[0]).toHaveLength(1000);
    expect(body.token_budget).toBe(200_000);
    expect(body).not.toHaveProperty('implementer_persona');
  });

  it('adopts a task under a loop named after it, with the writer', () => {
    const body = loopBody({ ticket: { id: 'tk_t', kind: 'task', title: 'Fix the export', description: 'd', acceptance_criteria: [] }, reviewer: 'r', writer: 'w', budget: BUDGETS[1], dollars: true });
    expect(body).toEqual({ title: 'Fix the export', tickets: [{ existing_ticket_id: 'tk_t' }], reviewer_persona: 'r', implementer_persona: 'w', token_budget: 400_000, cost_budget_usd: 1.1 });
  });

  it('puts writer refusals on the writer field', () => {
    expect(writerErrorText(new ApiError(422, JSON.stringify({ detail: { error: 'same_agent', message: 'The writer and the reviewer must be different agents.' } })))).toBe('The writer and the reviewer must be different agents.');
    expect(writerErrorText(new ApiError(422, JSON.stringify({ detail: { error: 'implementer_not_found', message: 'x' } })))).toMatch(/isn't active in this project/);
    expect(writerErrorText(new ApiError(409, '{"detail":"already"}'))).toBeNull();
  });

  it('turns refusals into sentences without ids', () => {
    expect(startErrorText(new ApiError(403, JSON.stringify({ detail: 'cost_budget_usd requires org owner/admin standing' })))).toBe('Only an org owner or admin can set a dollar budget.');
    expect(startErrorText(new ApiError(404, '{"detail":"Loop not found"}'))).toMatch(/can't be found/);
    expect(startErrorText(new ApiError(422, '{"detail":"from_ticket_id must reference an issue"}'))).toMatch(/can't start a loop as it is/);
    // A plain server sentence (adopting a task) is shown as it is.
    expect(startErrorText(new ApiError(422, '{"detail":"A ticket already being worked cannot be adopted."}'))).toBe('A ticket already being worked cannot be adopted.');
    expect(startErrorText(new Error('network'))).toBe("The loop couldn't be started. Try again in a moment.");
  });
});
