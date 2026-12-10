/**
 * Fixture data for the auto-reviewer pages (visual harness). Ids are passed
 * in so the review links point at a ticket the harness already serves.
 */
import type { ReviewRequestDetail, ReviewRequestSummary, ReviewRunner } from '../api/client';

export const REVIEW_ID = 'rr_fixture01';
export const REVIEW_QUEUED_ID = 'rr_fixture02';
export const REVIEW_INCOMPLETE_ID = 'rr_fixture03';

const SHA = '3f9c2a1b7d4e5f60718293a4b5c6d7e8f9012345';
const CREATED = '2026-11-30T10:00:00Z';

export function reviewDetail(projectId: string, ticketId: string): ReviewRequestDetail {
  return {
    id: REVIEW_ID,
    project_id: projectId,
    ticket_id: ticketId,
    provider: 'github',
    repo: 'acme/widgets',
    pr_number: 218,
    head_sha: SHA,
    base_sha: null,
    profile: 'sentinel',
    instructions_version: 3,
    mode: 'draft_for_me',
    status: 'done',
    verdict: 'findings',
    findings_count: 4,
    error: null,
    created_at: CREATED,
    updated_at: '2026-11-30T10:04:00Z',
    completed_at: '2026-11-30T10:04:00Z',
    budget_tokens: null,
    budget_seconds: null,
    lease_expires_at: null,
    superseded_by_id: null,
    findings: [
      {
        path: 'src/server/routes/checkout.ts',
        line: 88,
        severity: 'high',
        class: 'authz',
        message:
          'The order id comes from the request body and is used without checking that the order belongs to the caller, so any signed-in user can complete another customer\'s checkout.',
      },
      {
        path: 'src/server/routes/checkout.ts',
        line: 41,
        severity: 'medium',
        class: 'error-handling',
        message: 'A failed payment call is logged and then treated as success.',
      },
      {
        path: 'src/web/CheckoutForm.tsx',
        line: 12,
        severity: 'low',
        class: null,
        message: 'The submit button stays enabled while the request is in flight, so a double click sends two orders.',
      },
      {
        path: 'src/web/CheckoutForm.tsx',
        line: 140,
        severity: 'info',
        class: 'style',
        message: 'This helper duplicates formatPrice in src/web/money.ts.',
      },
    ],
    coverage: {
      reviewed_files: ['src/server/routes/checkout.ts', 'src/web/CheckoutForm.tsx', 'src/web/money.ts'],
      skipped_files: [{ path: 'src/generated/api-types.ts', reason: 'Generated file' }],
      incomplete: false,
      reason: null,
    },
    input_tokens: 48210,
    output_tokens: 2140,
    cache_read_tokens: 12000,
    cache_write_tokens: null,
    cost_usd: '0.214500',
    cost_basis: 'reported',
  };
}

export function reviewQueued(projectId: string, ticketId: string): ReviewRequestDetail {
  return {
    ...reviewDetail(projectId, ticketId),
    id: REVIEW_QUEUED_ID,
    status: 'queued',
    verdict: null,
    findings_count: null,
    findings: [],
    coverage: null,
    input_tokens: null,
    output_tokens: null,
    cache_read_tokens: null,
    cost_usd: null,
    cost_basis: null,
    completed_at: null,
  };
}

export function reviewIncomplete(projectId: string, ticketId: string): ReviewRequestDetail {
  const base = reviewDetail(projectId, ticketId);
  return {
    ...base,
    id: REVIEW_INCOMPLETE_ID,
    verdict: 'incomplete',
    findings_count: 1,
    findings: base.findings.slice(0, 1),
    coverage: {
      reviewed_files: ['src/server/routes/checkout.ts'],
      skipped_files: [
        { path: 'src/web/CheckoutForm.tsx', reason: 'Token budget reached before this file' },
        { path: 'src/generated/api-types.ts', reason: 'Generated file' },
      ],
      incomplete: true,
      reason: 'The token budget ran out after one of three files.',
    },
  };
}

export function reviewSummaries(projectId: string, ticketId: string): ReviewRequestSummary[] {
  return [reviewQueued(projectId, ticketId), reviewDetail(projectId, ticketId), reviewIncomplete(projectId, ticketId)];
}

export const reviewRunners: ReviewRunner[] = [
  {
    id: 'rn_fixture01',
    name: 'work-laptop',
    kind: 'personal',
    project_ids: ['proj_fixture01', 'proj_fixture02'],
    status: 'active',
    last_seen_at: '2026-11-30T10:05:00Z',
    created_at: '2026-11-20T09:00:00Z',
    retired_at: null,
  },
  {
    id: 'rn_fixture00',
    name: 'old-desktop',
    kind: 'personal',
    project_ids: [],
    status: 'retired',
    last_seen_at: '2026-11-10T18:00:00Z',
    created_at: '2026-11-01T09:00:00Z',
    retired_at: '2026-11-20T08:59:00Z',
  },
];
