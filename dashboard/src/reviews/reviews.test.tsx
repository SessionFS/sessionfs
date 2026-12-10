/**
 * Auto-reviewer P1 dashboard: the ticket Review button and dialog, the
 * /review-requests/:id page (each status, grouping, coverage, polling) and
 * Settings → Review runners (list, retire, empty state, recent reviews).
 */

import { act, render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { MemoryRouter, Route, Routes } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { ApiError, type ReviewRequestDetail, type ReviewRunner } from '../api/client';
import { axe } from '../test/axe';
import { RequestReviewButton } from './RequestReviewButton';
import ReviewRequestPage from './ReviewRequestPage';
import ReviewRunnersSection from './ReviewRunnersSection';
import { coverageReasonText, groupFindings, reasonText, statusText } from './reviewModel';

const { authState } = vi.hoisted(() => ({
  authState: { client: {} as Record<string, ReturnType<typeof vi.fn>> },
}));

vi.mock('../auth/AuthContext', () => ({
  useAuth: () => ({ auth: { client: authState.client } }),
}));
vi.mock('../hooks/useToast', () => ({ useToast: () => ({ addToast: vi.fn() }) }));

const SHA = 'a'.repeat(40);

function req(overrides: Partial<ReviewRequestDetail> = {}): ReviewRequestDetail {
  return {
    id: 'rr_1',
    project_id: 'proj_1',
    ticket_id: 'tk_1',
    provider: 'github',
    repo: 'acme/web',
    pr_number: 42,
    head_sha: SHA,
    base_sha: null,
    profile: 'default',
    instructions_version: 1,
    mode: 'draft_for_me',
    status: 'done',
    verdict: 'findings',
    findings_count: 3,
    error: null,
    created_at: new Date().toISOString(),
    updated_at: null,
    completed_at: null,
    budget_tokens: null,
    budget_seconds: null,
    lease_expires_at: null,
    superseded_by_id: null,
    findings: [
      { path: 'src/b.ts', line: 30, severity: 'low', class: 'style', message: 'Rename this.' },
      { path: 'src/a.ts', line: 12, severity: 'high', class: 'injection', message: '<a href="x">not a link</a>' },
      { path: 'src/a.ts', line: 3, severity: 'medium', class: null, message: 'Missing check.' },
    ],
    coverage: { reviewed_files: ['src/a.ts', 'src/b.ts'], skipped_files: [], incomplete: false, reason: null },
    input_tokens: 1200,
    output_tokens: 300,
    cache_read_tokens: null,
    cache_write_tokens: null,
    cost_usd: null,
    cost_basis: null,
    ...overrides,
  };
}

function runner(overrides: Partial<ReviewRunner> = {}): ReviewRunner {
  return {
    id: 'rn_1',
    name: 'laptop',
    kind: 'personal',
    project_ids: ['proj_1', 'proj_2'],
    status: 'active',
    last_seen_at: new Date(Date.now() - 120_000).toISOString(),
    created_at: new Date().toISOString(),
    retired_at: null,
    ...overrides,
  };
}

function apiError(status: number, code: string, message = 'x') {
  return new ApiError(status, JSON.stringify({ error: { code, message } }));
}

function renderAt(path: string, ui: React.ReactNode, routePath = '*') {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={qc}>
      <MemoryRouter initialEntries={[path]}>
        <Routes>
          <Route path={routePath} element={ui} />
          <Route path="/review-requests/:id" element={<div>review page for test</div>} />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  authState.client = {
    listPersonas: vi.fn().mockResolvedValue([
      { id: 'p1', project_id: 'proj_1', name: 'sentinel', role: 'Security reviewer', content: '', is_active: true },
      { id: 'p2', project_id: 'proj_1', name: 'old', role: 'Retired', content: '', is_active: false },
    ]),
    createReviewRequest: vi.fn().mockResolvedValue(req({ id: 'rr_new', status: 'queued' })),
    getReviewRequest: vi.fn().mockResolvedValue(req()),
    getTicketById: vi.fn().mockResolvedValue({ id: 'tk_1', title: 'Fix the login form', project_id: 'proj_1' }),
    listMyReviewRunners: vi.fn().mockResolvedValue({ runners: [runner()] }),
    retireReviewRunner: vi.fn().mockResolvedValue(undefined),
    listMyReviewRequests: vi.fn().mockResolvedValue({
      items: [req({ id: 'rr_9', status: 'queued' })],
      has_more: false,
      next_before: null,
      next_before_id: null,
    }),
  };
});

afterEach(() => {
  vi.useRealTimers();
});

describe('reviewModel', () => {
  it('groups findings by file, then line', () => {
    const groups = groupFindings(req().findings);
    expect(groups.map((g) => g.path)).toEqual(['src/a.ts', 'src/b.ts']);
    expect(groups[0].findings.map((f) => f.line)).toEqual([3, 12]);
  });

  it('describes every status in plain words', () => {
    expect(statusText({ status: 'queued', error: null })).toBe('Waiting for your runner');
    expect(statusText({ status: 'claimed', error: null })).toBe('Reviewing…');
    expect(statusText({ status: 'running', error: null })).toBe('Reviewing…');
    expect(statusText({ status: 'done', error: null })).toBe('Ready');
    expect(statusText({ status: 'failed', error: 'budget_seconds' })).toBe(
      "Couldn't finish: the review reached its time budget",
    );
    expect(statusText({ status: 'superseded', error: null })).toBe('Replaced by a newer commit');
  });

  it.each([
    ['repo_source_missing', 'your runner has no repository set up for this project'],
    ['head_unavailable', "your runner couldn't fetch the pull request's latest commit"],
    ['base_unavailable', "your runner couldn't fetch the base commit"],
    ['base_unknown', "the pull request's base branch isn't known, so only the last commit was reviewed"],
    ['dlp_blocked', 'your data protection policy blocked something in the change, so nothing was sent to the model'],
    ['dlp_policy_incomplete', "your data protection policy couldn't be applied in full, so nothing was sent to the model"],
    ['dlp_timeout', 'the data protection check took too long, so nothing more was sent to the model'],
    ['model_error:HTTPStatusError', 'the model call failed'],
    ['budget_tokens', 'the review reached its token budget'],
    ['finish_rejected', 'SessionFS refused the findings'],
    ['incomplete', "the review didn't cover the whole change"],
    ['runner_error:ValueError', 'your runner hit an unexpected error'],
  ])('maps the reason code %s to a sentence', (code, text) => {
    expect(reasonText(code)).toBe(text);
    expect(statusText({ status: 'failed', error: code })).toBe(`Couldn't finish: ${text}`);
  });

  it('never shows a raw unknown code', () => {
    const text = statusText({ status: 'failed', error: 'weird_new_code:Thing' });
    expect(text).toBe("Couldn't finish: something went wrong on your runner");
    expect(text).not.toContain('weird_new_code');
    expect(statusText({ status: 'expired', error: 'expired' })).toBe("Couldn't finish: no runner finished it in time");
    expect(statusText({ status: 'failed', error: null })).toBe("Couldn't finish");
  });

  it('never treats inherited object keys as reason codes', () => {
    for (const code of ['constructor', 'toString', '__proto__', 'hasOwnProperty']) {
      expect(reasonText(code)).toBe('something went wrong on your runner');
      expect(coverageReasonText(`${code}: something`)).toBe(`${code}: something`);
    }
    expect(reasonText('server_too_old')).toContain('0.34.0');
  });

  it('turns coded coverage notes into sentences', () => {
    expect(coverageReasonText('base_unknown: only the last commit was reviewed; token budget reached')).toBe(
      "The pull request's base branch isn't known, so only the last commit was reviewed; token budget reached",
    );
    expect(coverageReasonText(null)).toBeNull();
  });
});

describe('RequestReviewButton', () => {
  it('is unavailable with a reason on a cancelled ticket', () => {
    renderAt('/', <RequestReviewButton projectId="proj_1" ticket={{ id: 'tk_1', status: 'cancelled' }} />);
    expect(screen.getByRole('button', { name: /review/i })).toBeUnavailable();
    expect(screen.getByText(/this ticket is closed/i)).toBeInTheDocument();
  });

  it('creates a review with the chosen reviewer and opens it', async () => {
    const user = userEvent.setup();
    renderAt('/', <RequestReviewButton projectId="proj_1" ticket={{ id: 'tk_1', status: 'in_progress' }} />);
    await user.click(screen.getByRole('button', { name: 'Review' }));
    const dialog = await screen.findByRole('dialog');
    expect(await axe(dialog)).toHaveNoViolations();

    await user.click(within(dialog).getByRole('button', { name: /reviewer/i }));
    await user.click(await screen.findByRole('option', { name: /sentinel/ }));
    expect(screen.queryByRole('option', { name: /old/ })).not.toBeInTheDocument();
    await user.click(within(dialog).getByRole('button', { name: 'Start review' }));

    await waitFor(() =>
      expect(authState.client.createReviewRequest).toHaveBeenCalledWith('proj_1', { profile: 'sentinel', ticket_id: 'tk_1' }),
    );
    expect(await screen.findByText('review page for test')).toBeInTheDocument();
  });

  it('explains a ticket without a linked pull request', async () => {
    authState.client.createReviewRequest.mockRejectedValue(apiError(422, 'no_linked_pr'));
    const user = userEvent.setup();
    renderAt('/', <RequestReviewButton projectId="proj_1" ticket={{ id: 'tk_1', status: 'open' }} />);
    await user.click(screen.getByRole('button', { name: 'Review' }));
    await user.click(await screen.findByRole('button', { name: 'Start review' }));
    expect(await screen.findByText(/no linked pull request yet/i)).toBeInTheDocument();
    expect(screen.getByRole('dialog')).toBeInTheDocument();
  });
});

describe('ReviewRequestPage', () => {
  function renderPage() {
    return renderAt('/review-requests/rr_1', <ReviewRequestPage />, '/review-requests/:id');
  }

  it('shows the target, findings grouped by file and plain-text messages', async () => {
    const { container } = renderPage();
    expect(await screen.findByRole('heading', { level: 1, name: 'acme/web#42' })).toBeInTheDocument();
    expect(screen.getByText('aaaaaaa')).toBeInTheDocument();
    expect(await screen.findByRole('link', { name: 'Fix the login form' })).toHaveAttribute(
      'href',
      '/projects/proj_1?tab=work&sub=tickets&ticket=tk_1',
    );
    expect(screen.getByText('Ready')).toBeInTheDocument();
    expect(screen.getByText('3 findings')).toBeInTheDocument();
    expect(screen.getByText('Only you can see this review.')).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /post/i })).not.toBeInTheDocument();

    const files = screen.getAllByRole('heading', { level: 3 }).map((h) => h.textContent);
    expect(files).toEqual(['src/a.ts', 'src/b.ts']);
    // The message is text, never markup.
    expect(screen.getByText('<a href="x">not a link</a>')).toBeInTheDocument();
    expect(screen.queryByRole('link', { name: 'not a link' })).not.toBeInTheDocument();
    expect(screen.getByText(/1,500/)).toBeInTheDocument();
    expect(await axe(container)).toHaveNoViolations();
  });

  it('shows the incomplete alert with its reason and skipped files', async () => {
    authState.client.getReviewRequest.mockResolvedValue(
      req({
        verdict: 'incomplete',
        coverage: {
          reviewed_files: ['src/a.ts'],
          skipped_files: [{ path: 'vendor/big.js', reason: 'generated file' }],
          incomplete: true,
          reason: 'Token budget ran out',
        },
      }),
    );
    renderPage();
    expect(await screen.findByText('Incomplete')).toBeInTheDocument();
    expect(screen.getByText('Token budget ran out')).toBeInTheDocument();
    expect(screen.getByText('vendor/big.js')).toBeInTheDocument();
    expect(screen.getByText('generated file')).toBeInTheDocument();
    expect(screen.getByText(/1 file reviewed, 1 file skipped/)).toBeInTheDocument();
  });

  it.each([
    ['claimed', 'Reviewing…'],
    ['running', 'Reviewing…'],
    ['superseded', 'Replaced by a newer commit'],
  ])('describes status %s', async (status, text) => {
    authState.client.getReviewRequest.mockResolvedValue(req({ status, verdict: null, findings: [], coverage: null }));
    renderPage();
    expect(await screen.findByText(text)).toBeInTheDocument();
  });

  it('shows why a failed review could not finish', async () => {
    authState.client.getReviewRequest.mockResolvedValue(
      req({ status: 'failed', verdict: null, error: 'model_error:HTTPStatusError', findings: [], coverage: null }),
    );
    renderPage();
    expect(await screen.findAllByText("Couldn't finish: the model call failed")).not.toHaveLength(0);
    expect(screen.queryByText(/HTTPStatusError/)).toBeNull();
  });

  it('shows how to start a runner when queued for over a minute', async () => {
    authState.client.getReviewRequest.mockResolvedValue(
      req({ status: 'queued', verdict: null, findings: [], coverage: null, created_at: new Date(Date.now() - 120_000).toISOString() }),
    );
    renderPage();
    expect(await screen.findByText('Waiting for your runner')).toBeInTheDocument();
    expect(screen.getByText('sfs runner start')).toBeInTheDocument();
  });

  it('does not show the runner hint for a fresh queued review', async () => {
    authState.client.getReviewRequest.mockResolvedValue(req({ status: 'queued', verdict: null, findings: [], coverage: null }));
    renderPage();
    expect(await screen.findByText('Waiting for your runner')).toBeInTheDocument();
    expect(screen.queryByText('sfs runner start')).not.toBeInTheDocument();
  });

  it('polls while the review runs and stops once it is done', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    authState.client.getReviewRequest
      .mockResolvedValueOnce(req({ status: 'running', verdict: null, findings: [], coverage: null }))
      .mockResolvedValue(req());
    renderPage();
    expect(await screen.findByText('Reviewing…')).toBeInTheDocument();
    await act(async () => {
      await vi.advanceTimersByTimeAsync(5_100);
    });
    expect(await screen.findByText('Ready')).toBeInTheDocument();
    const calls = authState.client.getReviewRequest.mock.calls.length;
    await act(async () => {
      await vi.advanceTimersByTimeAsync(15_000);
    });
    expect(authState.client.getReviewRequest.mock.calls.length).toBe(calls);
  });

  it('says a missing review is missing', async () => {
    authState.client.getReviewRequest.mockRejectedValue(apiError(404, 'not_found'));
    renderPage();
    expect(await screen.findByText(/doesn't exist, or it isn't yours/)).toBeInTheDocument();
  });
});

describe('ReviewRunnersSection', () => {
  it('lists runners and recent reviews', async () => {
    const { container } = renderAt('/', <ReviewRunnersSection />);
    expect(await screen.findByText('laptop')).toBeInTheDocument();
    expect(screen.getByText('Active')).toBeInTheDocument();
    expect(screen.getByText(/2 projects/)).toBeInTheDocument();
    expect(screen.getByText(/one active runner/)).toBeInTheDocument();
    const link = await screen.findByRole('link', { name: /acme\/web#42/ });
    expect(link).toHaveAttribute('href', '/review-requests/rr_9');
    expect(await axe(container)).toHaveNoViolations();
  });

  it('retires a runner after confirming', async () => {
    const user = userEvent.setup();
    renderAt('/', <ReviewRunnersSection />);
    await user.click(await screen.findByRole('button', { name: 'Retire' }));
    const dialog = await screen.findByRole('dialog');
    expect(authState.client.retireReviewRunner).not.toHaveBeenCalled();
    await user.click(within(dialog).getByRole('button', { name: 'Retire runner' }));
    await waitFor(() => expect(authState.client.retireReviewRunner).toHaveBeenCalledWith('rn_1'));
    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument());
  });

  it('shows setup steps when there is no runner', async () => {
    authState.client.listMyReviewRunners.mockResolvedValue({ runners: [] });
    authState.client.listMyReviewRequests.mockResolvedValue({ items: [], has_more: false, next_before: null, next_before_id: null });
    renderAt('/', <ReviewRunnersSection />);
    expect(await screen.findByText(/don't have a runner yet/)).toBeInTheDocument();
    for (const cmd of ['pip install sessionfs', 'sfs auth login', 'sfs runner repo set <project> <path>', 'sfs runner start']) {
      expect(screen.getByText(cmd)).toBeInTheDocument();
    }
    expect(await screen.findByText(/No reviews yet/)).toBeInTheDocument();
  });
});
