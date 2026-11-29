import type { ChecklistItem, Loop, LoopInsights, NeedsYouResponse, ReleaseList, ReviewRunner, ScoreboardRow, ShareLink, ShipReport, Story, TrailStep, TrustedReviewer } from '../../api/reviewLoop';

export const loops = (withUsd = true): Loop[] => [
  {
    id: 'tk_parent',
    title: 'Spend tracking for agent runs',
    children: [
      {
        ticket_id: 'tk_child1',
        title: 'Record token usage per run',
        status: 'in_review',
        branch: 'feat/usage',
        head_sha: '3f9a2c1d44',
        round: 3,
        harmful_open: 0,
        findings_by_harm: {},
        rounds: [
          { round: 1, harmful: 3 },
          { round: 2, harmful: 1 },
          { round: 3, harmful: 0 },
        ],
        tokens: 240_000,
        ...(withUsd ? { cost_usd: 1.4 } : {}),
        budget: { tokens: 400_000, ...(withUsd ? { cost_usd: 5 } : {}), max_rounds: 5 },
        needs_human: null,
        ready: true,
        verdict: { reviewer: 'codex-reviewer', reviewed_commit: '3f9a2c1d44aa', at: '2026-10-29T10:00:00Z' },
        not_ready_reasons: [],
      },
      {
        ticket_id: 'tk_child2',
        title: 'Expose spend endpoint',
        status: 'in_progress',
        branch: 'feat/spend-api',
        head_sha: '9b8e7d6c55',
        round: 2,
        harmful_open: 2,
        findings_by_harm: { 'data-exposed': 2 },
        rounds: [
          { round: 1, harmful: 4 },
          { round: 2, harmful: 2 },
        ],
        tokens: 410_000,
        ...(withUsd ? { cost_usd: 3.2 } : {}),
        budget: { tokens: 400_000, ...(withUsd ? { cost_usd: 5 } : {}), max_rounds: 3 },
        needs_human: 'token budget hit (410,000 tokens spent)',
        ready: false,
        verdict: null,
        not_ready_reasons: ['no trusted strict VERIFIED-CLEAN verdict', '2 open harmful finding(s)'],
      },
    ],
  },
];

export const insights = (withUsd = true): LoopInsights => ({
  caught: [
    { finding: 'Org key readable by members', ticket_id: 'tk_child2', run_id: 'run_a1', harm: 'data-exposed', class: 'access-recheck', file: 'src/routes/keys.py', line: 88, fixed_in_sha: 'abc1234def' },
    { finding: 'Retry loop double-charges', ticket_id: 'tk_child1', run_id: 'run_a2', harm: 'money-spent', class: 'idempotency', file: 'src/billing.py', line: 12, fixed_in_sha: null },
    { finding: 'Naming nit', ticket_id: 'tk_child1', run_id: 'run_a3', harm: 'other', class: 'style', file: null, line: null, fixed_in_sha: null },
  ],
  caught_total: 3,
  findings_raised: 6,
  findings_dismissed: 1,
  budget_recommendation: null,
  period_tokens: 1_200_000,
  ...(withUsd ? { period_cost_usd: 4.18 } : {}),
  cost_per_accepted_change: [
    { period: '2026-09', changes: 4, tokens: 900_000, ...(withUsd ? { cost_usd: 1.4 } : {}) },
    { period: '2026-10', changes: 11, tokens: 250_000, ...(withUsd ? { cost_usd: 0.38 } : {}) },
  ],
  scoreboard: scoreboard(withUsd),
  learning: [
    {
      class: 'access-recheck',
      title: 'Access rechecked after a slow step',
      joined_at: '2026-10-14T00:00:00Z',
      series: [
        { week: '2026-09-28', count: 2 },
        { week: '2026-10-05', count: 4 },
        { week: '2026-10-12', count: 1 },
        { week: '2026-10-19', count: 0 },
        { week: '2026-10-26', count: 0 },
      ],
    },
    {
      class: 'existence-oracles',
      title: 'Same 404 for every miss',
      joined_at: '2026-10-14T00:00:00Z',
      series: [
        { week: '2026-09-28', count: 1 },
        { week: '2026-10-05', count: 2 },
        { week: '2026-10-12', count: 0 },
        { week: '2026-10-19', count: 0 },
        { week: '2026-10-26', count: 0 },
      ],
    },
    {
      // Found in runs but never accepted onto the checklist: joined_at is null.
      class: 'idempotency',
      title: 'idempotency',
      joined_at: null,
      series: [
        { week: '2026-09-28', count: 0 },
        { week: '2026-10-05', count: 1 },
        { week: '2026-10-12', count: 2 },
        { week: '2026-10-19', count: 0 },
        { week: '2026-10-26', count: 1 },
      ],
    },
  ],
});

/** The Insights checklist: one suggestion, one rule working, one still slipping. */
export const insightsChecklist = (): ChecklistItem[] => [
  {
    id: 'lci_s1',
    project_id: 'proj_fixture01',
    slug: 'idempotency',
    title: 'Charge once, even on retry',
    check_text: 'Record usage once, after the provider call succeeds, so a retry never charges twice.',
    status: 'proposed',
    source: 'finding',
    source_finding_refs: [{ run_id: 'run_a2', title: 'Retry loop double-charges' }, { run_id: 'run_a3', title: 'Naming nit' }],
    times_found: 4,
    last_found_at: '2026-10-26T08:00:00Z',
    accepted_at: null,
    version: 1,
    effective_since: null,
    declined_at: null,
    created_at: '2026-10-26T08:00:00Z',
    updated_at: '2026-10-26T08:00:00Z',
  },
  {
    id: 'lci_a1',
    project_id: 'proj_fixture01',
    slug: 'existence-oracles',
    title: 'Same 404 for every miss',
    check_text: 'Every miss on one route returns the byte-identical 404 body.',
    status: 'active',
    source: 'finding',
    times_found: 3,
    last_found_at: '2026-10-10T08:00:00Z',
    accepted_at: '2026-10-14T00:00:00Z',
    version: 1,
    effective_since: '2026-10-14T00:00:00Z',
    declined_at: null,
    created_at: '2026-10-10T08:00:00Z',
    updated_at: '2026-10-14T00:00:00Z',
  },
  {
    id: 'lci_a2',
    project_id: 'proj_fixture01',
    slug: 'access-recheck',
    title: 'Recheck access after slow steps',
    check_text: 'After any step that waits on another service, check again that the caller can still access the record before changing it.',
    status: 'active',
    source: 'finding',
    times_found: 7,
    last_found_at: '2026-10-12T08:00:00Z',
    accepted_at: '2026-10-14T00:00:00Z',
    version: 2,
    effective_since: '2026-10-14T00:00:00Z',
    declined_at: null,
    created_at: '2026-10-01T08:00:00Z',
    updated_at: '2026-10-14T00:00:00Z',
  },
];

export const checklist = (): ChecklistItem[] => [
  {
    id: 'lci_1',
    project_id: 'proj_1',
    slug: 'access-rechecked-after-slow-steps',
    title: 'Access rechecked after slow steps',
    check_text: 'Re-run the write authorization after any await that can take seconds.',
    status: 'proposed',
    source: 'seed',
    times_found: 0,
    last_found_at: null,
    accepted_at: null,
    created_at: '2026-10-28T08:00:00Z',
    updated_at: '2026-10-28T08:00:00Z',
  },
  {
    id: 'lci_2',
    project_id: 'proj_1',
    slug: 'existence-oracles',
    title: 'Existence oracles',
    check_text: 'Every miss on one route returns the byte-identical 404 body.',
    status: 'active',
    source: 'finding',
    times_found: 3,
    last_found_at: '2026-10-20T08:00:00Z',
    accepted_at: '2026-10-14T00:00:00Z',
    created_at: '2026-10-10T08:00:00Z',
    updated_at: '2026-10-14T00:00:00Z',
  },
  {
    id: 'lci_3',
    project_id: 'proj_1',
    slug: 'usage-counted-on-every-path',
    title: 'Usage counted on every path',
    check_text: 'Record usage on every path that reached the provider.',
    status: 'retired',
    source: 'seed',
    times_found: 0,
    last_found_at: null,
    accepted_at: null,
    created_at: '2026-10-10T08:00:00Z',
    updated_at: '2026-10-15T00:00:00Z',
  },
];

export const story = (): Story => ({
  ticket_id: 'tk_child1',
  title: 'Record token usage per run',
  summary:
    'deepseek-v4 wrote it and codex-reviewer reviewed it. After 3 review rounds the reviewer found nothing on the commit in the pull request. One real problem was caught and fixed on the way. Total cost $0.66.',
  fold_summary: 'Then the reviewer found more problems, the agent fixed it, the reviewer found nothing new and the agent fixed it again.',
  merge_check: null,
  events: [
    { kind: 'brief', at: '2026-10-28T08:00:00Z', title: 'Record token usage per run', sentence: 'The Review Loop started on this ticket with a $1.10 budget.' },
    { kind: 'run', at: '2026-10-28T08:40:00Z', role: 'implementer', run_id: 'run_w1', tokens: 120_000, title: 'build', sentence: 'deepseek-v4 wrote the first version ($0.33).' },
    { kind: 'finding', at: '2026-10-28T09:05:00Z', run_id: 'run_r1', round: 1, harm: 'money-spent', class: 'idempotency', title: 'If the provider call times out, the retry records usage again, so the customer is charged twice.', file: 'src/billing.py', line: 12, finding_index: 2 },
    { kind: 'round', at: '2026-10-28T09:05:00Z', round: 1, title: 'NEEDS-FIXES', reviewer: 'codex-reviewer', sentence: 'codex-reviewer reviewed it and found one problem that would cost money.' },
    { kind: 'fix', at: '2026-10-28T09:31:00Z', run_id: 'run_r1', round: 1, harm: 'money-spent', class: 'idempotency', sha: 'abc1234def', title: 'Retry loop double-charges' },
    { kind: 'run', at: '2026-10-28T09:31:00Z', role: 'implementer', run_id: 'run_w2', tokens: 80_000, sentence: 'deepseek-v4 fixed it in commit abc1234.' },
    { kind: 'round', at: '2026-10-28T10:02:00Z', round: 2, title: 'NEEDS-FIXES', reviewer: 'codex-reviewer', sentence: 'codex-reviewer reviewed it and found nothing new.' },
    { kind: 'run', at: '2026-10-29T07:20:00Z', role: 'implementer', run_id: 'run_w3', tokens: 60_000, sentence: 'deepseek-v4 fixed it in commit 3f9a2c1.' },
    { kind: 'round', at: '2026-10-29T07:44:00Z', round: 3, title: 'VERIFIED-CLEAN', reviewer: 'codex-reviewer', sentence: 'codex-reviewer checked commit 3f9a2c1 and found nothing.' },
    { kind: 'verdict', at: '2026-10-29T07:44:00Z', reviewer: 'codex-reviewer', sha: '3f9a2c1d44aa', title: 'VERIFIED-CLEAN' },
  ],
  trail: [
    { kind: 'write', outcome: null, commit: 'e1d2c3b4a5', at: '2026-10-28T08:40:00Z', tokens: 120_000, cost_usd: '0.330000' },
    { kind: 'review', outcome: 'found_problems', commit: 'e1d2c3b4a5', at: '2026-10-28T09:05:00Z', tokens: 40_000, cost_usd: '0.080000' },
    { kind: 'fix', outcome: null, commit: 'abc1234def', at: '2026-10-28T09:31:00Z', tokens: 80_000, cost_usd: '0.120000' },
    { kind: 'review', outcome: 'nothing_new', commit: 'abc1234def', at: '2026-10-28T10:02:00Z', tokens: 30_000, cost_usd: '0.040000' },
    { kind: 'fix', outcome: null, commit: '3f9a2c1d44aa', at: '2026-10-29T07:20:00Z', tokens: 60_000, cost_usd: '0.060000' },
    { kind: 'review', outcome: 'found_nothing', commit: '3f9a2c1d44aa', at: '2026-10-29T07:44:00Z', tokens: 25_000, cost_usd: '0.030000' },
  ],
  trail_truncated: false,
  prs: [{ id: 'pr_1', provider: 'github', repo: 'acme/app', number: 14, title: 'Record usage', state: 'open', branch: 'feat/usage', head_sha: '3f9a2c1d44aa', merged_at: null, merge_commit_sha: null, external_url: 'https://github.com/acme/app/pull/14' }],
  releases: [{ version: 'v0.29.0', released_at: '2026-10-29T12:00:00Z' }],
  deployments: [{ environment: 'production', deployed_at: '2026-10-29T13:00:00Z', source: 'ci' }],
});

export const scoreboard = (withUsd = true): ScoreboardRow[] => [
  {
    implementer_model: 'deepseek-v4',
    reviewer_model: 'gpt-5.6',
    accepted_changes: 6,
    harmful_findings_per_accepted_change: 1.5,
    avg_rounds_to_clean: 2.5,
    cost_per_accepted_change: { tokens: 310_000, ...(withUsd ? { cost_usd: 0.41 } : {}) },
  },
  {
    implementer_model: 'claude-sonnet-5-5',
    reviewer_model: null,
    accepted_changes: 2,
    harmful_findings_per_accepted_change: 0,
    avg_rounds_to_clean: null,
    cost_per_accepted_change: { tokens: 520_000, ...(withUsd ? { cost_usd: 1.1 } : {}) },
  },
];

export const releaseList = (): ReleaseList => ({
  project_id: 'proj_1',
  releases: [
    { id: 'rel_2', project_id: 'proj_1', version: 'v0.29.0', tag_sha: 'abc', released_at: '2026-10-29T12:00:00Z', source: 'cli', created_at: '2026-10-29T12:00:00Z' },
    { id: 'rel_1', project_id: 'proj_1', version: 'v0.28.0', tag_sha: 'def', released_at: '2026-10-20T12:00:00Z', source: 'cli', created_at: '2026-10-20T12:00:00Z' },
  ],
});

export const shipReport = (withUsd = true): ShipReport => ({
  project_id: 'proj_1',
  version: 'v0.29.0',
  released_at: '2026-10-29T12:00:00Z',
  loops: 4,
  tickets: 9,
  review_rounds: 14,
  findings: 63,
  harmful: 19,
  harmful_by_harm: { 'data-exposed': 7, 'money-spent': 5, 'wrong-actor': 4, crash: 3 },
  all_fixed_before_merge: true,
  cost_per_accepted_change: { tokens: 310_000, ...(withUsd ? { cost_usd: 0.41 } : {}) },
  checklist_classes_learned: [
    { class: 'access-recheck', title: 'Access rechecked after a slow step', joined_at: '2026-10-14T00:00:00Z' },
    { class: 'existence-oracles', title: 'Existence oracles', joined_at: '2026-10-15T00:00:00Z' },
  ],
  gates: [
    { kind: 'tests', status: 'passed', url: null },
    { kind: 'lint', status: 'passed', url: null },
    { kind: 'security', status: 'failed', url: null },
    { kind: 'e2e', status: 'skipped', url: null },
  ],
  deployments: [{ environment: 'production', deployed_at: '2026-10-29T13:00:00Z', source: 'ci' }],
  prs: [
    { id: 'pr_1', provider: 'github', repo: 'acme/app', number: 12, title: 'Record usage', state: 'merged', external_url: 'https://github.com/acme/app/pull/12' },
    { id: 'pr_2', provider: 'github', repo: 'acme/app', number: 13, title: 'Bad link', state: 'merged', external_url: 'javascript:alert(1)' },
  ],
  markdown: '# Ship Report — v0.29.0\n\n- Loops: 4\n',
});

export const needsYou = (): NeedsYouResponse => ({
  items: [
    {
      kind: 'ready',
      project_id: 'proj_1',
      project_name: 'Acme Widgets',
      loop_id: 'tk_parent',
      ticket_id: 'tk_child1',
      ticket_title: 'Record token usage per run',
      checklist_item_id: null,
      title: 'Record token usage per run',
      reason: 'A trusted reviewer cleared commit 3f9a2c1',
      can_act: true,
    },
    {
      kind: 'needs_human',
      project_id: 'proj_1',
      project_name: 'Acme Widgets',
      loop_id: 'tk_parent',
      ticket_id: 'tk_child2',
      ticket_title: 'Expose spend endpoint',
      checklist_item_id: null,
      title: 'Expose spend endpoint',
      reason: 'Token budget hit (410,000 tokens spent)',
      can_act: false,
    },
    {
      kind: 'proposed_checklist',
      project_id: 'proj_2',
      project_name: 'Billing Service',
      loop_id: null,
      ticket_id: null,
      checklist_item_id: 'cl_1',
      title: 'Recheck access after any slow step',
      reason: 'Proposed by a reviewer in round 2',
      can_act: true,
    },
  ],
  counts: { ready: 1, needs_human: 1, proposed_checklist: 1, total: 3 },
});

export const shareLinks = (): ShareLink[] => [
  {
    id: 'lsl_1',
    kind: 'story',
    ticket_id: 'tk_child1',
    release_version: null,
    month: null,
    created_at: '2026-10-28T10:00:00Z',
    expires_at: '2036-11-27T10:00:00Z',
    revoked_at: null,
  },
  {
    id: 'lsl_2',
    kind: 'ship_report',
    ticket_id: null,
    release_version: 'v0.29.0',
    month: null,
    created_at: '2026-10-20T10:00:00Z',
    expires_at: '2026-10-27T10:00:00Z',
    revoked_at: null,
  },
];

/** The public story: the server leaves every dollar out. */
export const publicStory = (): Story => {
  const s = story();
  return {
    ...s,
    summary: 'deepseek-v4 wrote it and codex-reviewer reviewed it. After 3 review rounds the reviewer found nothing on the commit in the pull request. One real problem was caught and fixed on the way.',
    events: s.events.map((e) => ({
      ...e,
      ...(e.sentence ? { sentence: e.sentence.replace(' ($0.33)', '').replace('a $1.10 budget', 'a 400,000-token budget') } : {}),
    })),
    trail: s.trail!.map(({ cost_usd: _drop, ...rest }) => rest),
  };
};

/** The public ship report: no cost_usd, no identities. */
export const publicShipReport = (): ShipReport => shipReport(false);

/** My review runners: one on the fixture projects that checked in a minute ago. */
export const reviewRunners = (): ReviewRunner[] => [
  {
    id: 'rr_1',
    owner_user_id: 'user_fixture01',
    name: 'ola-macbook',
    kind: 'local',
    project_ids: ['proj_fixture01', 'proj_1'],
    status: 'active',
    last_seen_at: new Date(Date.now() - 60_000).toISOString(),
    created_at: '2026-11-20T10:00:00Z',
    retired_at: null,
  },
];

const minutesAgo = (m: number) => new Date(Date.now() - m * 60_000).toISOString();
type StepSpec = [TrailStep['kind'], TrailStep['outcome'], number];
const trailOf = (specs: StepSpec[], withUsd: boolean): TrailStep[] =>
  specs.map(([kind, outcome, ago], i) => ({
    kind,
    outcome,
    commit: kind === 'stopped' ? null : `3f9a2c1d44a${i}`,
    at: minutesAgo(ago),
    tokens: kind === 'stopped' ? null : 60_000 + i * 10_000,
    ...(withUsd && kind !== 'stopped' ? { cost_usd: (0.11 + i * 0.04).toFixed(6) } : {}),
  }));

/** The Work tab: out of budget, ready, two in progress, one stopped, one finished. */
export const workLoops = (withUsd = true): Loop[] => {
  const base = loops(withUsd)[0];
  const [ready, parked] = base.children;
  const usd = (n: number) => (withUsd ? { cost_usd: n } : {});
  const cap = (tokens: number, dollars: number) => ({ tokens, ...(withUsd ? { cost_usd: dollars } : {}) });
  const quiet = { ready: false, verdict: null, needs_human: null, budget_projection: null, trail_truncated: false };
  return [
    {
      ...base,
      children: [
        {
          ...parked,
          item_status: 'needs_human',
          ...usd(1.12),
          budget: cap(400_000, 1.1),
          trail: trailOf([['write', null, 200], ['review', 'found_problems', 160], ['fix', null, 120], ['review', 'found_problems', 40]], withUsd),
          trail_truncated: false,
          budget_projection: {
            last_round_tokens: 150_000,
            last_round_problems_fixed: 1,
            open_problems: 2,
            suggested_add_tokens: 300_000,
            ...(withUsd ? { last_round_cost_usd: 0.4, suggested_add_usd: 0.8 } : {}),
          },
        },
        {
          ...ready,
          item_status: 'done',
          round: 3,
          ...usd(0.66),
          pull_request: { provider: 'github', number: 14, url: 'https://github.com/acme/app/pull/14', state: 'open' },
          reviewer_persona: 'codex-reviewer',
          merge_check: { state: 'success' },
          trail: trailOf([['write', null, 400], ['review', 'found_problems', 350], ['fix', null, 300], ['review', 'nothing_new', 260], ['fix', null, 200], ['review', 'found_nothing', 120]], withUsd),
          trail_truncated: false,
          budget_projection: null,
        },
        {
          ...ready,
          ...quiet,
          ticket_id: 'tk_child3',
          title: 'Add rate limiting to the webhook endpoints',
          status: 'in_progress',
          item_status: 'active',
          round: 1,
          tokens: 190_000,
          ...usd(0.52),
          budget: cap(400_000, 1.1),
          trail: trailOf([['write', null, 90], ['review', 'found_problems', 60], ['fix', null, 30], ['working', null, 5]], withUsd).map((st) =>
            st.kind === 'working' ? { ...st, working_role: 'reviewer' } : st,
          ),
        },
        {
          ...ready,
          ...quiet,
          ticket_id: 'tk_child4',
          title: 'Mask emails in data exports',
          status: 'in_progress',
          item_status: 'active',
          round: 0,
          tokens: 40_000,
          ...usd(0.11),
          budget: cap(400_000, 1.1),
          trail: trailOf([['working', null, 3]], withUsd),
          no_progress: {
            tokens_since_change: 220_000,
            threshold_tokens: 200_000,
            writer: 'deepseek-v4',
            ...(withUsd ? { cost_usd_since_change: 0.41 } : {}),
          },
        },
        {
          ...ready,
          ...quiet,
          ticket_id: 'tk_child5',
          title: 'Rename the export flag',
          status: 'open',
          item_status: 'stopped',
          stopped_by_you: true,
          trail: trailOf([['write', null, 900], ['review', 'found_problems', 850], ['stopped', null, 800]], withUsd),
        },
        {
          ...ready,
          ...quiet,
          ticket_id: 'tk_child6',
          title: 'Fix the flaky retry test',
          status: 'done',
          item_status: 'done',
          round: 2,
          ...usd(0.31),
          trail: trailOf([['write', null, 3000], ['review', 'found_problems', 2900], ['fix', null, 2800], ['review', 'found_nothing', 2700]], withUsd),
        },
      ],
    },
  ];
};

/** Open findings on the out-of-budget child (GET …/review-state). */
export const parkedReviewState = () => ({
  ticket_id: 'tk_child2',
  review_state: {
    open_findings: [
      { severity: 'HIGH', text: '`src/routes/keys.py:88` any org member can read the org key (harm: data-exposed)', round: 2, harm: 'data-exposed' },
      { severity: 'HIGH', text: 'A retry can charge the customer twice src/billing.py:12 harm: money-spent', round: 2, harm: 'money-spent' },
    ],
    closed_findings: [],
    last_verdict: 'NEEDS-FIXES',
    rounds: [],
  },
});

/** The org's trusted list: codex-reviewer, org-wide. */
export const trustedReviewers = (): TrustedReviewer[] => [
  {
    id: 'tr_1',
    org_id: 'org_fixture01',
    project_id: null,
    user_id: null,
    service_key_id: 'sk_reviewer',
    reviewer_persona: 'codex-reviewer',
    is_active: true,
    created_by_user_id: 'user_fixture01',
    created_at: '2026-11-01T10:00:00Z',
    revoked_at: null,
  },
];
