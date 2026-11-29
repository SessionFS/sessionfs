import { act, render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { InsightsTab } from './InsightsTab';
import { releaseList, shipReport } from './fixtures';
import { insights, insightsChecklist } from './fixtures';
import { caughtLine, costTrend, harmBreakdown, raisedLine, ruleHealth } from './insightsModel';
import type { LoopInsights } from '../../api/reviewLoop';
import { axe } from '../../test/axe';

const { hooks, m } = vi.hoisted(() => {
  const mut = () => ({ mutate: vi.fn(), mutateAsync: vi.fn(), isPending: false, error: null });
  const m = { patch: mut(), decline: mut(), seed: mut() };
  return {
    m,
    hooks: {
      useLoopInsights: vi.fn(),
      useReleases: vi.fn(),
      useShipReport: vi.fn(),
      useChecklist: vi.fn(),
      usePatchChecklistItem: vi.fn(() => m.patch),
      useDeclineChecklistItem: vi.fn(() => m.decline),
      useSeedChecklist: vi.fn(() => m.seed),
    },
  };
});
vi.mock('../../hooks/useReviewLoop', () => hooks);

const ok = (data: unknown) => ({ data, isLoading: false, error: null });

function setup(opts: { usd?: boolean; ins?: Partial<LoopInsights>; list?: unknown } = {}) {
  const usd = opts.usd ?? true;
  hooks.useLoopInsights.mockReturnValue(ok({ ...insights(usd), ...opts.ins }));
  hooks.useReleases.mockReturnValue(ok(releaseList()));
  hooks.useShipReport.mockReturnValue(ok(shipReport(usd)));
  hooks.useChecklist.mockReturnValue(ok(opts.list ?? insightsChecklist()));
  m.patch.mutateAsync.mockResolvedValue({});
  m.decline.mutateAsync.mockResolvedValue({});
}

function renderTop(canEdit = true) {
  return render(
    <main>
      <MemoryRouter>
        <InsightsTab projectId="proj_fixture01" canEdit={canEdit} loops={[]} ins={hooks.useLoopInsights().data} />
      </MemoryRouter>
    </main>,
  );
}

beforeEach(() => {
  vi.clearAllMocks();
  setup();
});
afterEach(() => vi.useRealTimers());

describe('real problems stopped', () => {
  it('counts, breaks down by harm, and shows what reviewers raised and dismissed', () => {
    renderTop();
    const card = screen.getByTestId('insights-stopped');
    expect(within(card).getByText('3')).toHaveClass('text-danger');
    expect(card).toHaveTextContent(/In \w+: 1 data exposure, 1 money problem, 1 other problem\./);
    expect(card).toHaveTextContent('Reviewers raised 6 findings in all; a person dismissed 1 as not a real problem.');
    expect(card).toHaveTextContent(/Writing and reviewing cost \$4\.18 in \w+\. That is \$1\.39 for each real problem stopped\./);
  });

  it('leaves out the dismissed clause at zero and the cost sentence without dollars', () => {
    setup({ usd: false, ins: { findings_dismissed: 0 } });
    renderTop();
    const card = screen.getByTestId('insights-stopped');
    expect(card).toHaveTextContent('Reviewers raised 6 findings in all.');
    expect(card).not.toHaveTextContent('dismissed');
    expect(card.textContent).not.toMatch(/\$|cost/);
  });
});

describe('cost of a finished change', () => {
  it('shows the latest cost, the change, and an accessible chart', () => {
    renderTop();
    const card = screen.getByTestId('insights-cost');
    expect(card).toHaveTextContent('$0.38');
    expect(card).toHaveTextContent('down from $1.40 in September');
    expect(card).toHaveTextContent('11 changes finished in October');
    expect(within(card).getByRole('img', { name: 'Cost per finished change: September $1.40, October $0.38' })).toBeInTheDocument();
  });

  it('shows only the change, never dollars or tokens, for everyone else', () => {
    setup({ usd: false });
    renderTop();
    const card = screen.getByTestId('insights-cost');
    expect(card).toHaveTextContent('Down 72%');
    expect(card).toHaveTextContent('since September');
    expect(card.textContent).not.toMatch(/\$|token/);
  });
});

describe('your checklist', () => {
  it('quotes the suggested rule with where it was caught', () => {
    renderTop();
    const card = screen.getByTestId('suggested-rule');
    expect(within(card).getByRole('heading', { name: 'Charge once, even on retry' })).toBeInTheDocument();
    expect(within(card).getByText('Record usage once, after the provider call succeeds, so a retry never charges twice.').tagName).toBe('BLOCKQUOTE');
    expect(within(card).getByRole('button', { name: 'Caught 4 times in 1 ticket' })).toBeInTheDocument();
  });

  it('adds a suggestion, collapses to the result, and undoes back to suggested', async () => {
    renderTop();
    await userEvent.click(screen.getByRole('button', { name: 'Add to checklist' }));
    expect(m.patch.mutateAsync).toHaveBeenCalledWith({ itemId: 'lci_s1', status: 'active' });
    expect(screen.queryByTestId('suggested-rule')).not.toBeInTheDocument();
    expect(screen.getByRole('status')).toHaveTextContent('Added “Charge once, even on retry”. It applies from the next run.');
    await userEvent.click(screen.getByRole('button', { name: 'Undo' }));
    expect(m.patch.mutateAsync).toHaveBeenLastCalledWith({ itemId: 'lci_s1', status: 'proposed' });
    await waitFor(() => expect(screen.getByTestId('suggested-rule')).toBeInTheDocument());
  });

  it('marks a suggestion not useful and restores it on Undo', async () => {
    renderTop();
    await userEvent.click(screen.getByRole('button', { name: 'Not useful' }));
    expect(m.decline.mutateAsync).toHaveBeenCalledWith({ itemId: 'lci_s1' });
    expect(screen.getByRole('status')).toHaveTextContent('Dismissed. It comes back only if reviewers keep catching it.');
    await userEvent.click(screen.getByRole('button', { name: 'Undo' }));
    expect(m.decline.mutateAsync).toHaveBeenLastCalledWith({ itemId: 'lci_s1', undo: true });
  });

  it('drops the Undo after 10 seconds', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    const user = userEvent.setup({ advanceTimers: vi.advanceTimersByTime });
    renderTop();
    await user.click(screen.getByRole('button', { name: 'Not useful' }));
    await act(async () => {
      vi.advanceTimersByTime(9_000);
    });
    expect(screen.getByRole('button', { name: 'Undo' })).toBeInTheDocument();
    await act(async () => {
      vi.advanceTimersByTime(1_500);
    });
    expect(screen.queryByRole('button', { name: 'Undo' })).not.toBeInTheDocument();
  });

  it('says whether each rule is working', () => {
    renderTop();
    const rules = screen.getByRole('list', { name: 'Checklist rules' });
    expect(within(rules).getByText('Working: 3 times before, 0 since Oct 14')).toHaveClass('text-success');
    expect(within(rules).getByText('Still slipping: 6 times before, 1 since')).toHaveClass('text-warning');
    // Reword is offered where the rule is still slipping.
    expect(within(rules).getAllByRole('button', { name: /^Reword/ })).toHaveLength(1);
  });

  it('rewords a rule as a new version', async () => {
    renderTop();
    await userEvent.click(screen.getByRole('button', { name: 'Reword: Recheck access after slow steps' }));
    const field = screen.getByRole('textbox', { name: 'What agents are told and reviewers check' });
    await userEvent.clear(field);
    await userEvent.type(field, 'Check access again after every await.');
    await userEvent.click(screen.getByRole('button', { name: 'Save' }));
    expect(m.patch.mutateAsync).toHaveBeenCalledWith({ itemId: 'lci_a2', title: 'Recheck access after slow steps', check_text: 'Check access again after every await.' });
    expect(await screen.findByText('Reworded. It applies from the next run.')).toBeInTheDocument();
  });

  it('removes a rule with Undo', async () => {
    renderTop();
    await userEvent.click(screen.getByRole('button', { name: 'Remove: Same 404 for every miss' }));
    expect(m.patch.mutateAsync).toHaveBeenCalledWith({ itemId: 'lci_a1', status: 'retired' });
    expect(screen.getByRole('status')).toHaveTextContent('Removed “Same 404 for every miss”.');
    await userEvent.click(screen.getByRole('button', { name: 'Undo' }));
    expect(m.patch.mutateAsync).toHaveBeenLastCalledWith({ itemId: 'lci_a1', status: 'active' });
  });

  it('lets only editors change the checklist', () => {
    renderTop(false);
    expect(screen.getByRole('button', { name: 'Add to checklist' })).toBeUnavailable();
    expect(screen.queryByRole('button', { name: /^Remove/ })).not.toBeInTheDocument();
  });

  it('offers the common rules when the checklist is empty', async () => {
    setup({ list: [] });
    renderTop();
    expect(screen.getByText(/No rules yet/)).toBeInTheDocument();
    await userEvent.click(screen.getByRole('button', { name: 'Start with the common rules' }));
    expect(m.seed.mutate).toHaveBeenCalled();
  });

  it('has no axe violations', async () => {
    const { container } = renderTop();
    expect(await axe(container)).toHaveNoViolations();
  });
});

describe('more detail', () => {
  it('keeps the catches, scoreboard and ship reports folded until asked', async () => {
    renderTop();
    const toggle = screen.getByRole('button', { name: 'More detail' });
    expect(toggle).toHaveAttribute('aria-expanded', 'false');
    expect(screen.queryByRole('region', { name: 'What the loop caught' })).not.toBeInTheDocument();
    await userEvent.click(toggle);
    expect(screen.getByRole('button', { name: 'Less detail' })).toHaveAttribute('aria-expanded', 'true');
    expect(screen.getByRole('region', { name: 'What the loop caught' })).toBeInTheDocument();
    expect(screen.getByRole('heading', { name: 'Model scoreboard' })).toBeInTheDocument();
  });

  it('opens the detail from "See each one"', async () => {
    renderTop();
    await userEvent.click(screen.getByRole('button', { name: 'See each one, with the file and the fix' }));
    expect(screen.getByRole('region', { name: 'What the loop caught' })).toBeInTheDocument();
  });

  it('shows each rule\'s weekly catches with the date it started applying', () => {
    renderTop();
    expect(screen.getByRole('img', { name: 'Recheck access after slow steps: Still slipping: 6 times before, 1 since' })).toBeInTheDocument();
  });
});

describe('insights model', () => {
  it('breaks down harm only when the list is complete', () => {
    expect(harmBreakdown(insights().caught, 3)).toBe('1 data exposure, 1 money problem, 1 other problem');
    expect(harmBreakdown(insights().caught, 250)).toBeNull();
    expect(raisedLine(undefined, 1)).toBeNull();
  });
  it('rules without findings in the period read quietly', () => {
    expect(ruleHealth(insightsChecklist()[1], []).kind).toBe('quiet');
  });
  it('names tickets only when every source run is known', () => {
    const item = { ...insightsChecklist()[0], source_finding_refs: [{ run_id: 'run_unknown' }] };
    expect(caughtLine(item, insights().caught)).toBe('Caught 4 times');
  });
  it('builds no trend from no points', () => {
    expect(costTrend([])).toBeNull();
  });
});
