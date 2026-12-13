import { render, screen, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter } from 'react-router-dom';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import ReviewLoopTab from './ReviewLoopTab';
import { deriveSetup } from './loopSetup';
import { loops as loopFixture, insights } from './fixtures';
import type { ProjectContext } from '../../api/client';
import type { ReviewRunner, TrustedReviewer } from '../../api/reviewLoop';
import { axe } from '../../test/axe';

const { loopHooks, setupHooks, toast } = vi.hoisted(() => ({
  loopHooks: {
    useLoops: vi.fn(),
    useLoopInsights: vi.fn(),
    useStory: vi.fn(),
    useTicketSpend: vi.fn(),
    useChecklist: vi.fn(),
    useUpdateLoop: vi.fn(),
    useCloseLoopItem: vi.fn(),
    useSeedChecklist: vi.fn(),
    usePatchChecklistItem: vi.fn(),
    useReleases: vi.fn(),
    useShipReport: vi.fn(),
    useStopLoopItem: vi.fn(),
    useKeepGoing: vi.fn(() => ({ mutate: vi.fn(), mutateAsync: vi.fn().mockResolvedValue(undefined), isPending: false, error: null })),
    useProjectSpend: vi.fn(() => ({ data: { totals: { runs: 9, input_tokens: 1, output_tokens: 1, cache_read_tokens: 0, cache_write_tokens: 0, tokens_on_plans: 0, cost_usd: 4.18 }, groups: [] }, isLoading: false, error: null })),
    useDeclineChecklistItem: vi.fn(() => ({ mutate: vi.fn(), mutateAsync: vi.fn().mockResolvedValue({}), isPending: false, error: null })),
    useDismissFinding: vi.fn(() => ({ dismiss: { mutateAsync: vi.fn().mockResolvedValue({ id: 'fd_1' }), isPending: false }, undo: { mutateAsync: vi.fn().mockResolvedValue(undefined), isPending: false } })),
    useResumeLoopItem: vi.fn(),
  },
  setupHooks: {
    useMyRunners: vi.fn(),
    useTrustedReviewers: vi.fn(),
    useTrustedReviewerNames: vi.fn(),
    useDollarsVisible: vi.fn(),
    useStartLoop: vi.fn(),
  },
  toast: { addToast: vi.fn() },
}));
vi.mock('../../hooks/useReviewLoop', () => loopHooks);
vi.mock('../../hooks/useLoopSetup', () => setupHooks);
vi.mock('../../hooks/useToast', () => ({ useToast: () => toast }));
vi.mock('../../hooks/usePersonas', () => ({ usePersonas: () => ({ data: [], isLoading: false, error: null }) }));
vi.mock('../../hooks/useTickets', () => ({
  useTickets: () => ({ data: [], isLoading: false, error: null }),
  useUpdateTicket: () => ({ mutateAsync: vi.fn(), isPending: false }),
  useTicketReviewState: () => ({ data: { ticket_id: 't', review_state: null }, isLoading: false, error: null }),
}));

const ok = (data: unknown) => ({ data, isLoading: false, error: null });
const idle = () => ({ mutate: vi.fn(), mutateAsync: vi.fn(), isPending: false, error: null });
const NOW = Date.parse('2026-11-29T12:00:00Z');

function project(over: Partial<ProjectContext> = {}): ProjectContext {
  return {
    id: 'proj_1',
    name: 'Acme Widgets',
    git_remote_normalized: 'acme/widgets',
    context_document: '',
    owner_id: 'user_1',
    org_id: 'org_1',
    created_at: '2026-01-01T00:00:00Z',
    updated_at: '2026-01-01T00:00:00Z',
    repos: [
      {
        id: 'repo_1', project_id: 'proj_1', git_remote_normalized: 'acme/widgets', is_primary: true, verified: true,
        verification_method: 'github_app', provider: 'github', provider_repo_id: '1', added_by_user_id: 'user_1', created_at: '2026-01-01T00:00:00Z',
      },
    ],
    ...over,
  };
}
const trustedRow = (over: Partial<TrustedReviewer> = {}): TrustedReviewer => ({
  id: 'tr_1', org_id: 'org_1', project_id: null, user_id: null, service_key_id: 'sk_1', reviewer_persona: 'codex-reviewer',
  is_active: true, created_by_user_id: 'user_1', created_at: '2026-11-01T00:00:00Z', revoked_at: null, ...over,
});
const runner = (over: Partial<ReviewRunner> = {}): ReviewRunner => ({
  id: 'rr_1', owner_user_id: 'user_1', name: 'ola-macbook', kind: 'local', project_ids: ['proj_1'], status: 'active',
  last_seen_at: new Date(Date.now() - 60_000).toISOString(), created_at: '2026-11-01T00:00:00Z', retired_at: null, ...over,
});

function setup(opts: { trusted?: TrustedReviewer[] | Error; runners?: ReviewRunner[]; loops?: unknown } = {}) {
  loopHooks.useLoops.mockReturnValue(ok(opts.loops ?? []));
  loopHooks.useLoopInsights.mockReturnValue(ok({ caught: [], cost_per_accepted_change: [], learning: [] }));
  loopHooks.useChecklist.mockReturnValue(ok([]));
  for (const k of ['useUpdateLoop', 'useCloseLoopItem', 'useSeedChecklist', 'usePatchChecklistItem', 'useStopLoopItem', 'useResumeLoopItem'] as const) loopHooks[k].mockReturnValue(idle());
  loopHooks.useStory.mockReturnValue(ok(undefined));
  loopHooks.useReleases.mockReturnValue(ok({ project_id: 'proj_1', releases: [] }));
  loopHooks.useShipReport.mockReturnValue(ok(undefined));
  const t = opts.trusted ?? [];
  setupHooks.useTrustedReviewers.mockReturnValue(
    t instanceof Error ? { data: undefined, error: t, isLoading: false } : ok(t),
  );
  setupHooks.useTrustedReviewerNames.mockReturnValue(
    t instanceof Error
      ? { data: undefined, error: t, isLoading: false }
      : ok([...new Set(t.filter((r) => r.is_active && (r.project_id === null || r.project_id === 'proj_1')).map((r) => r.reviewer_persona))].map((persona) => ({ persona, scope: 'org' }))),
  );
  setupHooks.useMyRunners.mockReturnValue(ok({ runners: opts.runners ?? [] }));
  setupHooks.useDollarsVisible.mockReturnValue({ dollars: true, isLoading: false });
  setupHooks.useStartLoop.mockReturnValue(idle());
}

function renderTab(p: ProjectContext = project(), canEdit = true) {
  return render(
    <MemoryRouter>
      <main>
        <ReviewLoopTab projectId="proj_1" project={p} storyId={null} onOpenStory={vi.fn()} canEdit={canEdit} />
      </main>
    </MemoryRouter>,
  );
}

beforeEach(() => vi.clearAllMocks());

describe('deriveSetup', () => {
  const idleQ = { isLoading: false };
  it('needs a GitHub-connected repository', () => {
    const s = deriveSetup({ project: project(), trusted: { ...idleQ, data: [] }, runners: { ...idleQ, data: { runners: [] } }, now: NOW });
    expect(s.steps[0]).toMatchObject({ key: 'repo', done: true, doneText: 'acme/widgets connected' });
    const attested = project({ repos: [{ ...project().repos![0], verification_method: 'owner_attested' }] });
    expect(deriveSetup({ project: attested, trusted: { ...idleQ, data: [] }, runners: { ...idleQ, data: { runners: [] } } }).steps[0].done).toBe(false);
  });

  it('counts only trusted reviewers for this project or org-wide, and active ones', () => {
    const rows = [
      trustedRow({ reviewer_persona: 'codex-reviewer' }),
      trustedRow({ id: 'tr_2', org_id: null, project_id: 'proj_other', reviewer_persona: 'elsewhere' }),
      trustedRow({ id: 'tr_3', org_id: null, project_id: 'proj_1', reviewer_persona: 'security-reviewer' }),
      trustedRow({ id: 'tr_4', is_active: false, reviewer_persona: 'gone' }),
    ];
    const s = deriveSetup({ project: project(), trusted: { ...idleQ, data: rows }, runners: { ...idleQ, data: { runners: [] } } });
    expect(s.trustedPersonas).toEqual(['codex-reviewer', 'security-reviewer']);
    expect(s.steps[1]).toMatchObject({ done: true, doneText: 'codex-reviewer and security-reviewer are trusted' });
  });

  it('treats an unreadable trusted list as not done and says why', () => {
    const forbidden = deriveSetup({ project: project(), trusted: { ...idleQ, error: new Error('403') }, runners: { ...idleQ, data: { runners: [] } } });
    expect(forbidden.steps[1].done).toBe(false);
    expect(forbidden.steps[1].unknown).toMatch(/Only an org owner or admin can see the trusted list/);
    const personal = deriveSetup({ project: project({ org_id: null }), trusted: { ...idleQ }, runners: { ...idleQ, data: { runners: [] } } });
    expect(personal.steps[1].unknown).toMatch(/personal project/);
  });

  it('is complete with a repository and a trusted reviewer; the runner is optional', () => {
    const s = deriveSetup({ project: project(), trusted: { ...idleQ, data: [trustedRow()] }, runners: { ...idleQ, data: { runners: [] } }, now: NOW });
    expect(s.steps.map((x) => [x.key, !!x.optional])).toEqual([['repo', false], ['reviewer', false], ['runner', true]]);
    expect(s.steps[2].done).toBe(false);
    expect(s.complete).toBe(true);
    const noReviewer = deriveSetup({ project: project(), trusted: { ...idleQ, data: [] }, runners: { ...idleQ, data: { runners: [runner()] } }, now: NOW });
    expect(noReviewer.steps[2].done).toBe(true);
    expect(noReviewer.complete).toBe(false);
    const runnersDown = deriveSetup({ project: project(), trusted: { ...idleQ, data: [trustedRow()] }, runners: { ...idleQ, error: new Error('x') }, now: NOW });
    expect(runnersDown.complete).toBe(true);
  });

  it('marks the runner done only for an active runner of mine on this project that has checked in', () => {
    const r = (rs: ReviewRunner[]) => deriveSetup({ project: project(), trusted: { ...idleQ, data: [] }, runners: { ...idleQ, data: { runners: rs } }, now: NOW });
    expect(r([runner({ last_seen_at: null })]).steps[2].done).toBe(false);
    expect(r([runner({ project_ids: ['proj_other'] })]).steps[2].done).toBe(false);
    expect(r([runner({ status: 'retired' })]).steps[2].done).toBe(false);
    expect(r([runner({ last_seen_at: new Date(NOW - 60_000).toISOString() })]).steps[2].doneText).toBe('Runner on ola-macbook is online');
    expect(r([runner({ last_seen_at: new Date(NOW - 3 * 3600_000).toISOString() })]).steps[2].doneText).toBe('Runner on ola-macbook checked in 3 hours ago');
    const failed = deriveSetup({ project: project(), trusted: { ...idleQ, data: [] }, runners: { ...idleQ, error: new Error('x') } });
    expect(failed.steps[2]).toMatchObject({ done: false, unknown: "Your runners couldn't be checked just now." });
  });
});

describe('first visit', () => {
  it('shows until setup is done, with the next step named', async () => {
    setup();
    const { container } = renderTab();
    const page = screen.getByTestId('loop-first-visit');
    expect(within(page).getByRole('heading', { name: 'Let agents finish a change. You only merge it.' })).toBeInTheDocument();
    expect(within(page).getAllByRole("img", { name: /An agent writes the change. A different agent reviews it./ }).length).toBe(2);
    expect(screen.getByText('1 of 2 done.')).toBeInTheDocument();
    expect(screen.getByText('acme/widgets connected')).toBeInTheDocument();
    const start = screen.getByRole('button', { name: 'Start your first loop' });
    expect(start).toBeUnavailable();
    expect(start).toHaveAccessibleDescription('First: choose who reviews.');
    // The Work / Insights page isn't shown yet.
    expect(screen.queryByRole('tab', { name: 'Work' })).not.toBeInTheDocument();
    expect(await axe(container)).toHaveNoViolations();
  });

  it('links to the repository settings and the reviewer docs', () => {
    setup({ trusted: [] });
    renderTab(project({ repos: [] }));
    expect(screen.getByRole('link', { name: 'Connect GitHub' })).toHaveAttribute('href', '/projects/proj_1?tab=settings');
    expect(screen.getByRole('link', { name: /Choose a reviewer/ })).toHaveAttribute('href', expect.stringContaining('sessionfs.dev/review-loop/'));
  });

  it('offers the runner as an optional draft-review step, waits for the check-in by polling, and never offers a fake check-in', async () => {
    setup({ trusted: [] });
    renderTab();
    const step = screen.getByText('Review pull requests on your machine').closest('li')!;
    expect(step).toHaveTextContent('Optional');
    expect(step).toHaveTextContent(/drafts a person accepts/);
    expect(setupHooks.useMyRunners).toHaveBeenLastCalledWith(false);
    await userEvent.click(screen.getByRole('button', { name: 'Show me the command' }));
    expect(screen.getByRole('group', { name: 'Runner command' })).toHaveTextContent('sfs runner start --project proj_1');
    expect(screen.getByRole('button', { name: 'Copy the runner command' })).toBeInTheDocument();
    expect(screen.getByText(/Waiting for your runner to check in…/)).toBeInTheDocument();
    expect(screen.getByText('1 of 2 done. Waiting for your runner.')).toBeInTheDocument();
    expect(screen.getByRole('link', { name: /Review runner/ })).toHaveAttribute('href', expect.stringContaining('review-runner'));
    expect(screen.queryByText(/arrives with the next release/)).not.toBeInTheDocument();
    expect(screen.queryByText(/simulate/i)).not.toBeInTheDocument();
    expect(setupHooks.useMyRunners).toHaveBeenLastCalledWith(5_000);
  });

  it('reads the trusted names every member can see, and falls back to the org list', () => {
    setup({ trusted: [trustedRow()] });
    setupHooks.useTrustedReviewerNames.mockReturnValue({ data: undefined, error: new Error('down'), isLoading: false });
    renderTab(project({ repos: [] }));
    expect(setupHooks.useTrustedReviewers).toHaveBeenLastCalledWith('org_1');
    expect(screen.getByText('codex-reviewer is trusted')).toBeInTheDocument();
  });

  it('does not ask the org route while the names route works', () => {
    setup({ trusted: [trustedRow({ reviewer_persona: 'security-reviewer' })] });
    renderTab(project({ repos: [] }));
    expect(setupHooks.useTrustedReviewers).toHaveBeenLastCalledWith(null);
    expect(screen.getByText('security-reviewer is trusted')).toBeInTheDocument();
  });

  it('says plainly when the trusted list can not be read', () => {
    setup({ trusted: new Error('forbidden') });
    renderTab();
    expect(screen.getByText(/Only an org owner or admin can see the trusted list/)).toBeInTheDocument();
  });

  it('stays up once the last required step lands, reading All set with the start button enabled', async () => {
    setup({ trusted: [], runners: [runner()] });
    const view = renderTab();
    setupHooks.useTrustedReviewerNames.mockReturnValue(ok([{ persona: 'codex-reviewer', scope: 'org' }]));
    view.rerender(
      <MemoryRouter>
        <main>
          <ReviewLoopTab projectId="proj_1" project={project()} storyId={null} onOpenStory={vi.fn()} canEdit />
        </main>
      </MemoryRouter>,
    );
    expect(screen.getByText('All set. You can start a loop on any ticket.')).toBeInTheDocument();
    expect(screen.getByText('Runner on ola-macbook is online')).toBeInTheDocument();
    const start = screen.getByRole('button', { name: 'Start your first loop' });
    expect(start).not.toBeUnavailable();
    await userEvent.click(start);
    expect(screen.getByRole('dialog', { name: 'Start a Review Loop' })).toBeInTheDocument();
  });

  it('is skipped when setup is already done, without waiting for a runner', () => {
    setup({ trusted: [trustedRow()] });
    renderTab();
    expect(screen.queryByTestId('loop-first-visit')).not.toBeInTheDocument();
    expect(screen.getByRole('tab', { name: 'Work' })).toHaveAttribute('aria-selected', 'true');
    expect(screen.getByTestId('loop-empty')).toBeInTheDocument();
  });

  it('is skipped once the project has loops, whatever the setup signals say', () => {
    setup({ loops: loopFixture() });
    loopHooks.useLoopInsights.mockReturnValue(ok(insights()));
    renderTab();
    expect(screen.queryByTestId('loop-first-visit')).not.toBeInTheDocument();
    expect(screen.getByRole('heading', { name: 'Review Loop' })).toBeInTheDocument();
  });
});

describe('page header', () => {
  it('explains the loop, opens How it works, and gates starting on edit rights', async () => {
    setup({ trusted: [trustedRow()], runners: [runner()] });
    renderTab(project(), false);
    expect(screen.getByText(/An agent writes, a trusted reviewer checks, and it repeats until nothing is found. You merge./)).toBeInTheDocument();
    const start = screen.getByRole('button', { name: 'Start a loop on a ticket' });
    expect(start).toBeUnavailable();
    expect(start).toHaveAccessibleDescription('Only people who can edit this project can start a loop.');
    await userEvent.click(screen.getByRole('button', { name: 'How it works' }));
    const dlg = screen.getByRole('dialog', { name: 'How it works' });
    expect(within(dlg).getAllByRole('img', { name: /A different agent reviews it/ }).length).toBeGreaterThan(0);
    expect(within(dlg).getByText("It can't approve itself")).toBeInTheDocument();
    await userEvent.click(within(dlg).getByRole('button', { name: 'Close' }));
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
  });
});
