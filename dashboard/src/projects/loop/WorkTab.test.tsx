import { act, cleanup, render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { WorkTab } from './WorkTab';
import { checklist, insights, parkedReviewState, story, workLoops } from './fixtures';
import type { Loop } from '../../api/reviewLoop';
import { axe } from '../../test/axe';

const { hooks } = vi.hoisted(() => ({
  hooks: {
    useChecklist: vi.fn(),
    useUpdateLoop: vi.fn(),
    useStopLoopItem: vi.fn(),
    useKeepGoing: vi.fn(),
    useResumeLoopItem: vi.fn(),
    useStory: vi.fn(),
  },
}));
vi.mock('../../hooks/useReviewLoop', () => hooks);
vi.mock('../../hooks/useTickets', () => ({
  useTicketReviewState: (_p: string, ticketId: string) => ({
    data: ticketId === 'tk_child2' ? parkedReviewState() : { ticket_id: ticketId, review_state: null },
    isLoading: false,
    error: null,
  }),
}));

const ok = (data: unknown) => ({ data, isLoading: false, error: null });
const mutation = (value: unknown = {}) => ({ mutate: vi.fn(), mutateAsync: vi.fn().mockResolvedValue(value), isPending: false, error: null });
const STOP_MESSAGE = 'Loop stopped. The ticket and the branch are kept, and the ticket is now assigned to you. Nothing was merged.';

let update: ReturnType<typeof mutation>;
let stop: ReturnType<typeof mutation>;
let keep: ReturnType<typeof mutation>;
let resume: ReturnType<typeof mutation>;

function setup(opts: { proposed?: boolean } = {}) {
  update = mutation();
  stop = mutation({ message: STOP_MESSAGE });
  resume = mutation({ message: 'Loop resumed.' });
  hooks.useUpdateLoop.mockReturnValue(update);
  hooks.useStopLoopItem.mockReturnValue(stop);
  keep = mutation(undefined);
  hooks.useKeepGoing.mockReturnValue(keep);
  hooks.useResumeLoopItem.mockReturnValue(resume);
  hooks.useStory.mockReturnValue(ok({ ...story(), prs: [{ ...story().prs![0], number: 14, merged_at: null, state: 'open', external_url: 'https://github.com/acme/app/pull/14' }] }));
  hooks.useChecklist.mockReturnValue(ok(opts.proposed === false ? [] : checklist()));
}

function cleanupAndRender(loops: Loop[]) {
  cleanup();
  return renderWork(loops);
}

function renderWork(loops: Loop[] = workLoops(), canEdit = true, onShowInsights = vi.fn()) {
  const utils = render(
    <MemoryRouter>
      <main>
        <WorkTab projectId="proj_1" loops={loops} canEdit={canEdit} caught={insights().caught} onShowInsights={onShowInsights} />
      </main>
    </MemoryRouter>,
  );
  return { ...utils, onShowInsights };
}

beforeEach(() => {
  vi.clearAllMocks();
  setup();
});
afterEach(() => vi.useRealTimers());

describe('out of budget card', () => {
  it('names the change, its open problems and the last round', () => {
    renderWork();
    const card = screen.getByTestId('card-out-of-budget');
    expect(within(card).getByText('Out of budget')).toBeInTheDocument();
    expect(within(card).getByRole('heading')).toHaveTextContent('Expose spend endpoint ran out of budget with 2 problems open');
    expect(within(card).getByRole('link', { name: 'Expose spend endpoint' })).toHaveAttribute('href', '/projects/proj_1?tab=work&sub=loop&story=tk_child2');
    expect(within(card).getByRole('img', { name: 'Written, review found problems, fixed, review found problems' })).toBeInTheDocument();
    const problems = within(card).getByRole('list', { name: 'Open problems' });
    expect(within(problems).getByText('Data exposed')).toBeInTheDocument();
    expect(within(problems).getByText('Any org member can read the org key')).toBeInTheDocument();
    expect(within(problems).getByText('src/routes/keys.py:88')).toBeInTheDocument();
    expect(within(problems).getByText('Money spent')).toBeInTheDocument();
    expect(within(card).getByText('The last round fixed 1 problem for $0.40.')).toBeInTheDocument();
  });

  it('adds the suggested budget, collapses to a result, and undoes back to the old caps', async () => {
    renderWork();
    await userEvent.click(screen.getByRole('button', { name: /Add \$0\.80 and continue/ }));
    expect(update.mutateAsync).toHaveBeenCalledWith({ loopId: 'tk_parent', body: { token_budget: 710_000, cost_budget_usd: 1.92 } });
    expect(screen.queryByTestId('card-out-of-budget')).not.toBeInTheDocument();
    const result = screen.getByRole('status');
    expect(result).toHaveTextContent('Expose spend endpoint. Added $0.80. The agent picks it up on its next run.');
    await userEvent.click(within(result).getByRole('button', { name: 'Undo' }));
    expect(update.mutateAsync).toHaveBeenLastCalledWith({ loopId: 'tk_parent', body: { token_budget: 400_000, cost_budget_usd: 1.1 } });
    await waitFor(() => expect(screen.getByTestId('card-out-of-budget')).toBeInTheDocument());
  });

  it('stops the loop with the server sentence and undoes with resume', async () => {
    renderWork();
    await userEvent.click(within(screen.getByTestId('card-out-of-budget')).getByRole('button', { name: /Stop the loop/ }));
    expect(stop.mutateAsync).toHaveBeenCalledWith({ loopId: 'tk_parent', ticketId: 'tk_child2' });
    expect(screen.getByRole('status')).toHaveTextContent(STOP_MESSAGE);
    await userEvent.click(screen.getByRole('button', { name: 'Undo' }));
    expect(resume.mutateAsync).toHaveBeenCalledWith({ loopId: 'tk_parent', ticketId: 'tk_child2' });
  });

  it('drops the Undo after 10 seconds', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    const user = userEvent.setup({ advanceTimers: vi.advanceTimersByTime });
    renderWork();
    await user.click(within(screen.getByTestId('card-out-of-budget')).getByRole('button', { name: /Stop the loop/ }));
    expect(screen.getByRole('button', { name: 'Undo' })).toBeInTheDocument();
    await act(async () => {
      vi.advanceTimersByTime(9_000);
    });
    expect(screen.getByRole('button', { name: 'Undo' })).toBeInTheDocument();
    await act(async () => {
      vi.advanceTimersByTime(1_500);
    });
    expect(screen.queryByRole('button', { name: 'Undo' })).not.toBeInTheDocument();
  });

  it('opens the Raise limit dialog when there is no projection', async () => {
    const l = workLoops();
    l[0].children[0] = { ...l[0].children[0], budget_projection: null };
    renderWork(l);
    expect(screen.queryByText(/The last round fixed/)).not.toBeInTheDocument();
    await userEvent.click(screen.getByRole('button', { name: /Add budget and continue/ }));
    expect(screen.getByRole('dialog', { name: 'Raise limit' })).toBeInTheDocument();
    expect(update.mutateAsync).not.toHaveBeenCalled();
  });

  it('shows a refusal in the card', async () => {
    stop.mutateAsync.mockRejectedValue(new Error('This loop item is already done or stopped'));
    renderWork();
    await userEvent.click(within(screen.getByTestId('card-out-of-budget')).getByRole('button', { name: /Stop the loop/ }));
    expect(await screen.findByText(/The loop couldn't be stopped/)).toBeInTheDocument();
    expect(screen.getByTestId('card-out-of-budget')).toBeInTheDocument();
  });

  it('leaves out dollars for people who cannot see them', () => {
    const { container } = renderWork(workLoops(false));
    expect(screen.getByRole('button', { name: /Add budget and continue/ })).toBeInTheDocument();
    expect(screen.getByText('The last round fixed 1 problem.')).toBeInTheDocument();
    expect(container.textContent).not.toMatch(/\$\d/);
  });

  it('lets only editors act', () => {
    renderWork(workLoops(), false);
    expect(screen.getByRole('button', { name: /Add \$0\.80/ })).toBeUnavailable();
    expect(within(screen.getByTestId('card-out-of-budget')).getByRole('button', { name: /Stop the loop/ })).toBeUnavailable();
  });
});

describe('no change yet card', () => {
  it('says the writer has spent without a change, in dollars when sent', () => {
    renderWork();
    const card = screen.getByTestId('card-no-progress');
    expect(within(card).getByText('No change yet')).toBeInTheDocument();
    expect(within(card).getByRole('heading')).toHaveTextContent("deepseek-v4 has spent $0.41 on Mask emails in data exports and hasn't written a change yet.");
    expect(within(card).getByRole('img', { name: 'Working now' })).toBeInTheDocument();
  });

  it('uses tokens for people who cannot see dollars', () => {
    renderWork(workLoops(false));
    expect(screen.getByTestId('card-no-progress')).toHaveTextContent('deepseek-v4 has spent 220k tokens on Mask emails in data exports');
  });

  it('keeps going, and undoes it', async () => {
    renderWork();
    await userEvent.click(within(screen.getByTestId('card-no-progress')).getByRole('button', { name: /Keep going/ }));
    expect(keep.mutateAsync).toHaveBeenCalledWith({ loopId: 'tk_parent', ticketId: 'tk_child4' });
    expect(screen.queryByTestId('card-no-progress')).not.toBeInTheDocument();
    expect(screen.getByRole('status')).toHaveTextContent('It keeps going. You hear again only if it spends as much again without a change.');
    await userEvent.click(screen.getByRole('button', { name: 'Undo' }));
    expect(keep.mutateAsync).toHaveBeenLastCalledWith({ loopId: 'tk_parent', ticketId: 'tk_child4', undo: true });
  });

  it('stops the loop, and undoes with resume', async () => {
    renderWork();
    await userEvent.click(within(screen.getByTestId('card-no-progress')).getByRole('button', { name: /Stop the loop/ }));
    expect(stop.mutateAsync).toHaveBeenCalledWith({ loopId: 'tk_parent', ticketId: 'tk_child4' });
    await userEvent.click(screen.getByRole('button', { name: 'Undo' }));
    expect(resume.mutateAsync).toHaveBeenCalledWith({ loopId: 'tk_parent', ticketId: 'tk_child4' });
  });

  it('lets only editors act', () => {
    renderWork(workLoops(), false);
    const card = screen.getByTestId('card-no-progress');
    expect(within(card).getByRole('button', { name: /Keep going/ })).toBeUnavailable();
    expect(within(card).getByRole('button', { name: /Stop the loop/ })).toBeUnavailable();
  });
});

describe('ready to merge card', () => {
  it('explains the trust and links the pull request and the story (older server, read from the story)', async () => {
    const l = workLoops();
    const { pull_request: _p, reviewer_persona: _r, merge_check: _m, ...older } = l[0].children[1];
    l[0].children[1] = older;
    renderWork(l);
    expect(hooks.useStory).toHaveBeenCalledWith('proj_1', 'tk_child1');
    const card = screen.getByTestId('card-ready');
    expect(within(card).getByRole('heading')).toHaveTextContent('Record token usage per run is ready to merge');
    expect(card).toHaveTextContent('Clean on 3f9a2c1, the commit in the pull request.');
    expect(card).toHaveTextContent('Checked by codex-reviewer, which is on your trusted list and did not write this code.');
    // Not claimed until the server reports the check.
    expect(card).not.toHaveTextContent('check is green');
    expect(card).toHaveTextContent('3 review rounds, $0.66.');
    const pr = within(card).getByRole('link', { name: /Open pull request #14 on GitHub/ });
    expect(pr).toHaveAttribute('href', 'https://github.com/acme/app/pull/14');
    expect(within(card).getByRole('link', { name: /Read what happened/ })).toHaveAttribute('href', '/projects/proj_1?tab=work&sub=loop&story=tk_child1');
    pr.addEventListener('click', (e) => e.preventDefault());
    await userEvent.click(pr);
    expect(card).toHaveTextContent('Opened on GitHub. This stays here until the merge lands, then moves to finished.');
    expect(within(card).getByRole('link', { name: /Open it again/ })).toHaveAttribute('href', 'https://github.com/acme/app/pull/14');
  });

  it('uses the child\'s own pull request, reviewer and check state when the server sends them', () => {
    const l = workLoops();
    l[0].children[1] = {
      ...l[0].children[1],
      pull_request: { provider: 'github', number: 21, url: 'https://github.com/acme/app/pull/21', state: 'open' },
      reviewer_persona: 'security-reviewer',
      merge_check: { state: 'success' },
    };
    renderWork(l);
    expect(hooks.useStory).toHaveBeenCalledWith('proj_1', null);
    const card = screen.getByTestId('card-ready');
    expect(within(card).getByRole('link', { name: /Open pull request #21 on GitHub/ })).toHaveAttribute('href', 'https://github.com/acme/app/pull/21');
    expect(card).toHaveTextContent('Checked by security-reviewer');
    expect(card).toHaveTextContent('On GitHub the “SessionFS review loop” check is green.');
    l[0].children[1] = { ...l[0].children[1], merge_check: { state: 'pending' } };
    cleanupAndRender(l);
    expect(screen.getByTestId('card-ready')).not.toHaveTextContent('check is green');
  });

  it('says so when no pull request is linked', () => {
    const l = workLoops();
    l[0].children[1] = { ...l[0].children[1], pull_request: null, merge_check: null };
    renderWork(l);
    const card = screen.getByTestId('card-ready');
    expect(card).toHaveTextContent('No pull request is linked yet.');
    expect(card).toHaveTextContent('Clean on 3f9a2c1, the latest commit.');
    expect(card).not.toHaveTextContent('check is green');
  });
});

describe('in progress, stopped and finished', () => {
  it('lists running work with what is happening and spend of budget', () => {
    renderWork();
    const section = screen.getByRole('region', { name: 'In progress' });
    expect(within(section).getByText('Review round 2 is under way.')).toBeInTheDocument();
    expect(within(section).getByText('$0.52 of $1.10')).toBeInTheDocument();
    expect(within(section).getByRole('progressbar', { name: 'Budget used: Add rate limiting to the webhook endpoints' })).toHaveAttribute('aria-valuenow', '48');
  });

  it('says who stopped it only when the server says it was you', () => {
    const l = workLoops();
    l[0].children[4] = { ...l[0].children[4], stopped_by_you: false };
    renderWork(l);
    expect(screen.queryByText(/Stopped by you/)).not.toBeInTheDocument();
    l[0].children[4] = { ...l[0].children[4], stopped_by_you: true };
    cleanupAndRender(l);
    expect(screen.getByText(/Stopped by you/)).toBeInTheDocument();
  });

  it('resumes a stopped change from its quiet row', async () => {
    renderWork();
    await userEvent.click(screen.getByRole('button', { name: 'Resume: Rename the export flag' }));
    expect(resume.mutateAsync).toHaveBeenCalledWith({ loopId: 'tk_parent', ticketId: 'tk_child5' });
  });

  it('shows what finished this week on request', async () => {
    renderWork();
    const toggle = screen.getByRole('button', { name: '1 finished this week' });
    expect(toggle).toHaveAttribute('aria-expanded', 'false');
    await userEvent.click(toggle);
    expect(within(screen.getByRole('list', { name: 'Finished this week' })).getByText('Fix the flaky retry test')).toBeInTheDocument();
  });

  it('points to Insights only while a checklist rule is suggested', async () => {
    const { onShowInsights, unmount } = renderWork();
    await userEvent.click(screen.getByRole('button', { name: 'See the suggested checklist rule' }));
    expect(onShowInsights).toHaveBeenCalled();
    unmount();
    setup({ proposed: false });
    renderWork();
    expect(screen.queryByText(/Reviewers keep catching one mistake/)).not.toBeInTheDocument();
  });

  it('says plainly when nothing needs you or is in progress', () => {
    const l = workLoops();
    l[0].children = l[0].children.slice(5);
    renderWork(l);
    expect(screen.getByText(/Nothing needs you right now/)).toBeInTheDocument();
    expect(screen.getByText('Nothing is in progress.')).toBeInTheDocument();
  });

  it('has no axe violations', async () => {
    const { container } = renderWork();
    expect(await axe(container)).toHaveNoViolations();
  });
});
