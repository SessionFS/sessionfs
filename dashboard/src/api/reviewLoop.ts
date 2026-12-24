/**
 * Review Loop API: types and client functions in one module.
 *
 * Shapes follow the backend routes (routes/loops.py, review_loop.py,
 * loop_checklist.py, spend.py).
 *
 * Dollars are an admin-only field: `cost_usd` (and `budget.cost_usd`) is
 * ABSENT (not null, not zero) for everyone else, so the UI shows dollars only
 * when the key is present.
 */
import { ApiError, type TicketApproval } from './client';

export type RunRole =
  | 'implementer'
  | 'ui-implementer'
  | 'reviewer'
  | 'design-reviewer'
  | 'security-reviewer'
  | 'release';
export type Harm = 'data-exposed' | 'money-spent' | 'wrong-actor' | 'crash' | 'other' | 'none';

export interface SpendTotals {
  runs: number;
  input_tokens: number;
  output_tokens: number;
  cache_read_tokens: number;
  cache_write_tokens: number;
  cost_usd?: number;
  tokens_on_plans: number;
}
export type SpendGroupBy = 'persona' | 'model' | 'ticket' | 'role' | 'day';
export interface SpendGroup extends SpendTotals {
  key: string;
}
export interface ProjectSpend {
  totals: SpendTotals;
  groups: SpendGroup[];
}
export interface TicketSpend {
  project_id: string;
  ticket_id: string;
  totals: SpendTotals;
  per_persona: SpendGroup[];
  per_model: SpendGroup[];
  review_rounds: number;
}

export interface Readiness {
  ready: boolean;
  reasons: string[];
  verdict: {
    reviewer: string;
    reviewed_commit: string | null;
    at: string | null;
    /** "same_owner": another model run by the same owner reviewed it (absent on older servers). */
    independence?: 'independent' | 'same_owner';
  } | null;
  /** Approval policies that match this change (absent on older servers). */
  approvals?: TicketApproval[];
  /** Advisory notes, for example an advisory policy not yet approved. */
  warnings?: string[];
}

export interface LoopBudget {
  tokens?: number;
  cost_usd?: number;
  max_rounds?: number;
}

/* ── Trail: one ordered list of steps per loop child ── */

export type TrailKind = 'write' | 'review' | 'fix' | 'stopped' | 'working';
export type TrailOutcome = 'found_problems' | 'found_nothing' | 'nothing_new';
export interface TrailStep {
  kind: TrailKind;
  /** Review steps only; null for every other kind (and a review still under way). */
  outcome: TrailOutcome | null;
  /** The commit the step wrote or reviewed, when one was recorded. */
  commit: string | null;
  /** Null when the record has no time (a stop without one). */
  at: string | null;
  tokens: number | null;
  /** Dollar-visible callers only; absent (never zero) for everyone else. */
  cost_usd?: string;
  /** On a `working` step: who is running (absent on older servers). */
  working_role?: 'implementer' | 'reviewer' | string | null;
}

/** The "SessionFS review loop" check as last posted (absent on older servers). */
export interface MergeCheck {
  state: 'success' | 'failure' | 'pending' | 'action_required' | 'neutral' | string;
}
/** The pull request a loop child is bound to (absent on older servers). */
export interface LoopPullRequest {
  provider: 'github' | 'gitlab' | string;
  number: number | null;
  url: string | null;
  state: string | null;
}

/** What the last finished round cost and fixed (null until a fix was reviewed). */
export interface BudgetProjection {
  last_round_tokens: number;
  /** Dollar-visible callers only. */
  last_round_cost_usd?: number;
  last_round_problems_fixed: number;
  open_problems: number;
  /** Null when the last round fixed nothing (no rate to project from). */
  suggested_add_tokens: number | null;
  /** Dollar-visible callers only; null like the token suggestion. */
  suggested_add_usd?: number | null;
}

/** The child's review queue item state (`stopped` after a person stopped it). */
export type LoopItemStatus = 'pending' | 'active' | 'waiting' | 'needs_human' | 'failed' | 'done' | 'stopped' | string;

export interface LoopChild {
  ticket_id: string;
  title: string;
  status: string;
  /** Absent on older servers. */
  item_status?: LoopItemStatus | null;
  branch: string | null;
  head_sha: string | null;
  /** Review rounds so far. */
  round: number;
  harmful_open: number;
  /** OPEN findings per explicit harm bucket (never includes "none"). */
  findings_by_harm: Partial<Record<Harm, number>>;
  /** Harmful findings raised per round, oldest first, drives the round rings. */
  rounds: { round: number; harmful: number }[];
  tokens: number;
  cost_usd?: number;
  budget: LoopBudget;
  needs_human: string | null;
  ready: boolean;
  verdict: Readiness['verdict'];
  not_ready_reasons: string[];
  approvals?: TicketApproval[];
  warnings?: string[];
  /** Recorded steps, oldest first. Absent on servers that don't send it yet. */
  trail?: TrailStep[];
  /** True when older steps were left out of `trail`. */
  trail_truncated?: boolean;
  budget_projection?: BudgetProjection | null;
  /** The check as posted for the PR's commit; null when none was posted. */
  merge_check?: MergeCheck | null;
  pull_request?: LoopPullRequest | null;
  /** The loop's reviewer persona (a name, never an id). */
  reviewer_persona?: string | null;
  /** On a stopped child: whether the caller stopped it. */
  stopped_by_you?: boolean;
  /** The writer has spent a set share of its budget without a new commit
   *  (server work in progress; the Work tab card comes in a later phase). */
  no_progress?: NoProgress | null;
}

export interface NoProgress {
  tokens_since_change: number;
  threshold_tokens: number;
  /** The writer's name, or "The agent". */
  writer?: string;
  /** Dollar-visible callers only. */
  cost_usd_since_change?: number;
}

/** GET /projects/{id}/trusted-reviewer-names: readable by every project member. */
export interface TrustedReviewerName {
  persona: string;
  scope: 'project' | 'org' | string;
}

/** POST …/children/{ticket}/stop and /resume: the updated child plus a sentence. */
export type LoopChildChange = LoopChild & { message: string };
export interface Loop {
  id: string;
  title: string;
  /** Set for a loop started from a workflow template (the pinned version); absent or null otherwise. */
  workflow?: { template_id: string; lineage_id?: string | null; version?: number | null } | null;
  children: LoopChild[];
}

export interface CaughtFinding {
  finding: string;
  ticket_id: string;
  run_id: string;
  harm: Harm;
  class: string;
  file: string | null;
  line: number | null;
  fixed_in_sha: string | null;
}
export interface CostPoint {
  period: string;
  /** Changes finished in the period (absent on older servers). */
  changes?: number;
  tokens: number;
  cost_usd?: number;
}
export interface LearningClass {
  class: string;
  title: string;
  /** Null for a class that is not on the checklist (or never accepted). */
  joined_at: string | null;
  series: { week: string; count: number }[];
}
export interface ScoreboardRow {
  /** Null when no implementer run named a model. */
  implementer_model: string | null;
  reviewer_model: string | null;
  accepted_changes: number;
  harmful_findings_per_accepted_change: number;
  /** Null when no ticket of the pairing reached a clean verdict. */
  avg_rounds_to_clean: number | null;
  /** `cost_usd` is present for dollar-visible callers only. */
  cost_per_accepted_change: { tokens: number; cost_usd?: number };
}
export interface LoopInsights {
  caught: CaughtFinding[];
  /** Every harmful fixed finding in the window; `caught` is the latest 100. */
  caught_total?: number;
  cost_per_accepted_change: CostPoint[];
  learning: LearningClass[];
  /** Absent on older servers. */
  scoreboard?: ScoreboardRow[];
  /** Every finding reviewers raised in the window (dismissed ones included). */
  findings_raised?: number;
  /** Findings a person marked as not a real problem (never in `caught`). */
  findings_dismissed?: number;
  /** From the project's finished loops; null until there are 5. */
  budget_recommendation?: BudgetRecommendation | null;
  /** Loop writing + reviewing spend in the window. */
  period_tokens?: number;
  /** Dollar-visible callers only. */
  period_cost_usd?: number;
}

export interface BudgetRecommendation {
  finished_count: number;
  rounds_p25: number;
  rounds_p75: number;
  tokens_p50: number;
  tokens_p80: number;
  /** Dollar-visible callers only. */
  cost_usd_mean?: number;
  cost_usd_p80?: number;
}

export type StoryKind =
  | 'brief'
  | 'run'
  | 'round'
  | 'finding'
  | 'fix'
  | 'verdict'
  | 'merge'
  | 'pr'
  | 'release'
  | 'deploy';
export interface StoryEvent {
  kind: StoryKind;
  /** Null when the record has no timestamp. */
  at: string | null;
  title?: string;
  /** run / round / finding / fix / verdict */
  run_id?: string;
  role?: RunRole;
  round?: number | null;
  harm?: Harm | null;
  class?: string | null;
  file?: string | null;
  line?: number | null;
  sha?: string | null;
  reviewer?: string;
  url?: string | null;
  tokens?: number;
  cost_usd?: number;
  version?: string;
  environment?: string;
  /** The server's plain sentence for this event, shown verbatim. */
  sentence?: string;
  /** On a finding: a person marked it as not a real problem. */
  dismissed?: boolean;
  dismissed_at?: string | null;
  /** On a finding: its position in the run's findings (for dismissing it). */
  finding_index?: number;
  /** On a dismissed finding: the dismissal, so it can be undone. */
  dismissal_id?: string;
}
export interface StoryPr {
  id: string;
  provider: string;
  repo: string | null;
  number: number | null;
  title: string | null;
  state: string | null;
  branch: string | null;
  head_sha: string | null;
  merged_at: string | null;
  merge_commit_sha: string | null;
  external_url: string | null;
}
export interface StoryRelease {
  version: string;
  released_at: string | null;
}
export interface StoryDeployment {
  environment: string;
  deployed_at: string | null;
  source: string | null;
}
export interface Story {
  ticket_id: string;
  title: string;
  events: StoryEvent[];
  /** Shipped context; absent on older servers. */
  prs?: StoryPr[];
  releases?: StoryRelease[];
  deployments?: StoryDeployment[];
  /** One or two plain sentences about the whole change. */
  summary?: string;
  /** Same steps as the loop child's dot trail. */
  trail?: TrailStep[];
  trail_truncated?: boolean;
  /** Older review comments were left out of the story. */
  history_truncated?: boolean;
  /** The "SessionFS review loop" check, only when the server reports it. */
  merge_check?: MergeCheck | null;
  /** One sentence for the folded middle steps; null on short stories. */
  fold_summary?: string | null;
}

export interface ReleaseSummary {
  id: string;
  project_id: string;
  version: string;
  tag_sha: string | null;
  released_at: string | null;
  source: string | null;
  created_at: string | null;
}
export interface ReleaseList {
  project_id: string;
  releases: ReleaseSummary[];
}
export interface ShipGate {
  kind: string;
  status: string;
  url: string | null;
}
export interface ShipDeployment {
  environment: string;
  deployed_at: string | null;
  source: string | null;
}
export interface ShipPr {
  id: string;
  provider: string;
  repo: string | null;
  number: number | null;
  title: string | null;
  state: string | null;
  external_url: string | null;
}
export interface ShipClass {
  class: string;
  title: string;
  joined_at: string | null;
}
export interface ShipReport {
  project_id: string;
  /** The release version, or the YYYY-MM month. */
  version: string;
  released_at: string | null;
  loops: number;
  tickets: number;
  review_rounds: number;
  findings: number;
  harmful: number;
  harmful_by_harm: Partial<Record<Harm, number>>;
  all_fixed_before_merge: boolean;
  /** `cost_usd` is present for dollar-visible callers only. */
  cost_per_accepted_change: { tokens: number; cost_usd?: number };
  checklist_classes_learned: ShipClass[];
  gates: ShipGate[];
  deployments: ShipDeployment[];
  prs: ShipPr[];
  markdown: string;
}


/* ── Org-wide inbox and share links ── */

export type NeedsYouKind = 'ready' | 'needs_human' | 'no_progress' | 'proposed_checklist';
export interface NeedsYouItem {
  kind: NeedsYouKind;
  project_id: string;
  project_name: string;
  loop_id: string | null;
  ticket_id: string | null;
  ticket_title?: string | null;
  checklist_item_id: string | null;
  title: string;
  reason: string;
  can_act: boolean;
}
export interface NeedsYouResponse {
  items: NeedsYouItem[];
  counts: { ready: number; needs_human: number; no_progress?: number; proposed_checklist: number; total: number };
}

export interface ShareLink {
  id: string;
  kind: 'story' | 'ship_report';
  ticket_id: string | null;
  release_version: string | null;
  month: string | null;
  created_at: string | null;
  expires_at: string | null;
  revoked_at: string | null;
}
export interface CreatedShareLink {
  id: string;
  kind: 'story' | 'ship_report';
  ticket_id: string | null;
  release_version: string | null;
  month: string | null;
  token: string;
  url: string;
  expires_at: string | null;
}
export type ShareTarget =
  | { kind: 'story'; ticketId: string }
  | { kind: 'ship_report'; releaseVersion?: string; month?: string };

/** What the public endpoint serves: a story or a ship report (no dollars, no identities). */
export type PublicLoopShare = Story | ShipReport;
export function isPublicStory(d: PublicLoopShare): d is Story {
  return Array.isArray((d as Story).events);
}

/** Fetch a public loop share. No credentials are sent. Throws ApiError on a miss. */
export async function fetchPublicLoopShare(baseUrl: string, token: string): Promise<PublicLoopShare> {
  const resp = await fetch(`${baseUrl}/api/v1/share/loop/${encodeURIComponent(token)}`, {
    credentials: 'omit',
  });
  if (!resp.ok) throw new ApiError(resp.status, await resp.text());
  return (await resp.json()) as PublicLoopShare;
}

export type ChecklistStatus = 'proposed' | 'active' | 'retired';
export interface ChecklistItem {
  id: string;
  project_id: string;
  slug: string;
  title: string;
  check_text: string;
  status: ChecklistStatus;
  source: string;
  times_found: number;
  last_found_at: string | null;
  accepted_at: string | null;
  created_at: string | null;
  updated_at: string | null;
  /** Where reviewers caught it: `{run_id, title}` per finding. */
  source_finding_refs?: { run_id?: string; title?: string }[];
  /** Wording version; a reword makes a new one. */
  version?: number;
  /** When this wording started applying (activation or last reword). */
  effective_since?: string | null;
  /** Set when a person said "Not useful". */
  declined_at?: string | null;
}
/** PATCH …/loop-checklist/{id}: a status change, or a reword of an active rule. */
export interface ChecklistPatch {
  status?: ChecklistStatus;
  title?: string;
  check_text?: string;
}
export interface FindingDismissal {
  id: string;
  project_id: string;
  ticket_id: string;
  run_id: string;
  finding_index: number;
  finding_title: string | null;
  reason: string | null;
  dismissed_by_user_id: string | null;
  created_at: string | null;
}
export interface SeedResult {
  created: ChecklistItem[];
  skipped: string[];
}

/** Body of PATCH /loops/{id}: a field that is absent is untouched, null clears the cap. */
export interface LoopBudgetPatch {
  token_budget?: number | null;
  max_review_rounds?: number | null;
  cost_budget_usd?: number | null;
}

export interface CloseResult {
  ticket_id: string;
  loop_id: string;
  item_status: string;
}

export interface Range {
  from?: string;
  to?: string;
}

/* ── Starting a loop (POST /projects/{id}/loops, routes/loops.py LoopCreate) ── */

export type LoopTicketSpec =
  | { title: string; description?: string; acceptance_criteria?: string[] }
  /** Adopt an existing open task as the loop's change. */
  | { existing_ticket_id: string };
export interface LoopCreateBody {
  /** An issue to adopt as the loop parent. */
  from_ticket_id?: string;
  title?: string;
  description?: string;
  tickets: LoopTicketSpec[];
  reviewer_persona: string;
  /** The writer; an active agent other than the reviewer. */
  implementer_persona?: string;
  token_budget?: number;
  /** Org owners/admins (or the personal-project owner) only. */
  cost_budget_usd?: number;
  max_review_rounds?: number;
}
export interface LoopCreated {
  loop_id: string;
  tickets: { id: string; title: string; brief_markdown: string }[];
  queue_id: string;
  reviewer: { persona: string; trusted: boolean; setup_hint: string | null };
}

/* ── Setup signals for the first visit ── */

/** GET /api/v1/me/review-runners (routes/review_runners.py `_runner_dict`). */
export interface ReviewRunner {
  id: string;
  owner_user_id: string;
  name: string;
  kind: 'local' | 'ci' | string;
  project_ids: string[];
  status: 'active' | 'retired' | string;
  last_seen_at: string | null;
  created_at: string | null;
  retired_at: string | null;
}
/** GET /api/v1/orgs/{org}/trusted-reviewers (org owners/admins only). */
export interface TrustedReviewer {
  id: string;
  org_id: string | null;
  project_id: string | null;
  user_id: string | null;
  service_key_id: string | null;
  reviewer_persona: string;
  is_active: boolean;
  created_by_user_id: string | null;
  created_at: string;
  revoked_at: string | null;
}

const enc = encodeURIComponent;
function qs(params: Record<string, string | undefined>): string {
  const sp = new URLSearchParams();
  for (const [k, v] of Object.entries(params)) if (v) sp.set(k, v);
  const s = sp.toString();
  return s ? `?${s}` : '';
}

export function createReviewLoopApi(baseUrl: string, apiKey: string) {
  async function get<T>(path: string): Promise<T> {
    const resp = await fetch(`${baseUrl}${path}`, {
      headers: { Authorization: `Bearer ${apiKey}`, 'Content-Type': 'application/json' },
    });
    if (!resp.ok) throw new ApiError(resp.status, await resp.text());
    return (await resp.json()) as T;
  }
  async function send<T>(method: string, path: string, body?: unknown): Promise<T> {
    const resp = await fetch(`${baseUrl}${path}`, {
      method,
      headers: { Authorization: `Bearer ${apiKey}`, 'Content-Type': 'application/json' },
      body: body === undefined ? undefined : JSON.stringify(body),
    });
    if (!resp.ok) throw new ApiError(resp.status, await resp.text());
    return (await resp.json()) as T;
  }
  const base = (p: string) => `/api/v1/projects/${enc(p)}`;
  return {
    getNeedsYou: () => get<NeedsYouResponse>('/api/v1/me/loops/needs-you'),
    getNeedsYouCount: () => get<{ count: number }>('/api/v1/me/loops/needs-you/count'),
    listShareLinks: (projectId: string) => get<ShareLink[]>(`${base(projectId)}/loop-share-links`),
    createShareLink: (projectId: string, target: ShareTarget, expiresDays: number) =>
      send<CreatedShareLink>('POST', `${base(projectId)}/loop-share-links`, {
        kind: target.kind,
        expires_days: expiresDays,
        ...(target.kind === 'story'
          ? { ticket_id: target.ticketId }
          : { release_version: target.releaseVersion, month: target.month }),
      }),
    revokeShareLink: async (projectId: string, linkId: string) => {
      const resp = await fetch(`${baseUrl}${base(projectId)}/loop-share-links/${enc(linkId)}`, {
        method: 'DELETE',
        headers: { Authorization: `Bearer ${apiKey}` },
      });
      if (!resp.ok) throw new ApiError(resp.status, await resp.text());
    },
    updateLoop: (projectId: string, loopId: string, body: LoopBudgetPatch) =>
      send<Loop>('PATCH', `${base(projectId)}/loops/${enc(loopId)}`, body),
    closeLoopItem: (projectId: string, loopId: string, ticketId: string) =>
      send<CloseResult>('POST', `${base(projectId)}/loops/${enc(loopId)}/children/${enc(ticketId)}/close`),
    stopLoopItem: (projectId: string, loopId: string, ticketId: string) =>
      send<LoopChildChange>('POST', `${base(projectId)}/loops/${enc(loopId)}/children/${enc(ticketId)}/stop`),
    resumeLoopItem: (projectId: string, loopId: string, ticketId: string) =>
      send<LoopChildChange>('POST', `${base(projectId)}/loops/${enc(loopId)}/children/${enc(ticketId)}/resume`),
    keepGoing: (projectId: string, loopId: string, ticketId: string) =>
      send<{ ticket_id: string; loop_id: string }>('POST', `${base(projectId)}/loops/${enc(loopId)}/children/${enc(ticketId)}/keep-going`),
    undoKeepGoing: async (projectId: string, loopId: string, ticketId: string) => {
      const resp = await fetch(`${baseUrl}${base(projectId)}/loops/${enc(loopId)}/children/${enc(ticketId)}/keep-going`, {
        method: 'DELETE',
        headers: { Authorization: `Bearer ${apiKey}` },
      });
      if (!resp.ok) throw new ApiError(resp.status, await resp.text());
    },
    listChecklist: (projectId: string) => get<ChecklistItem[]>(`${base(projectId)}/loop-checklist`),
    seedChecklist: (projectId: string) => send<SeedResult>('POST', `${base(projectId)}/loop-checklist/seed`),
    patchChecklistItem: (projectId: string, itemId: string, body: ChecklistPatch) =>
      send<ChecklistItem>('PATCH', `${base(projectId)}/loop-checklist/${enc(itemId)}`, body),
    declineChecklistItem: (projectId: string, itemId: string) =>
      send<ChecklistItem>('POST', `${base(projectId)}/loop-checklist/${enc(itemId)}/decline`),
    restoreChecklistItem: (projectId: string, itemId: string) =>
      send<ChecklistItem>('POST', `${base(projectId)}/loop-checklist/${enc(itemId)}/restore`),
    dismissFinding: (projectId: string, ticketId: string, body: { run_id: string; finding_index: number; reason?: string }) =>
      send<FindingDismissal>('POST', `${base(projectId)}/tickets/${enc(ticketId)}/finding-dismissals`, body),
    undoFindingDismissal: async (projectId: string, ticketId: string, dismissalId: string) => {
      const resp = await fetch(`${baseUrl}${base(projectId)}/tickets/${enc(ticketId)}/finding-dismissals/${enc(dismissalId)}`, {
        method: 'DELETE',
        headers: { Authorization: `Bearer ${apiKey}` },
      });
      if (!resp.ok) throw new ApiError(resp.status, await resp.text());
    },
    listLoops: (projectId: string) => get<Loop[]>(`${base(projectId)}/loops`),
    getInsights: (projectId: string, r: Range = {}) =>
      get<LoopInsights>(`${base(projectId)}/loop-insights${qs({ from: r.from, to: r.to })}`),
    getSpend: (projectId: string, groupBy: SpendGroupBy, r: Range = {}) =>
      get<ProjectSpend>(`${base(projectId)}/spend${qs({ group_by: groupBy, from: r.from, to: r.to })}`),
    getTicketSpend: (projectId: string, ticketId: string) =>
      get<TicketSpend>(`${base(projectId)}/tickets/${enc(ticketId)}/spend`),
    getReadiness: (projectId: string, ticketId: string, sha: string) =>
      get<Readiness>(`${base(projectId)}/tickets/${enc(ticketId)}/readiness${qs({ sha })}`),
    listReleases: (projectId: string) => get<ReleaseList>(`${base(projectId)}/releases?limit=50`),
    getShipReport: (projectId: string, version: string) =>
      get<ShipReport>(`${base(projectId)}/releases/${enc(version)}/ship-report`),
    getMonthlyShipReport: (projectId: string, month: string) =>
      get<ShipReport>(`${base(projectId)}/ship-report${qs({ month })}`),
    startLoop: (projectId: string, body: LoopCreateBody) =>
      send<LoopCreated>('POST', `${base(projectId)}/loops`, body),
    listMyRunners: () => get<{ runners: ReviewRunner[] }>('/api/v1/me/review-runners'),
    listTrustedReviewerNames: (projectId: string) =>
      get<TrustedReviewerName[]>(`${base(projectId)}/trusted-reviewer-names`),
    listTrustedReviewers: (orgId: string) =>
      get<TrustedReviewer[]>(`/api/v1/orgs/${enc(orgId)}/trusted-reviewers`),
    getStory: (projectId: string, ticketId: string) =>
      get<Story>(`${base(projectId)}/tickets/${enc(ticketId)}/story`),
  };
}
export type ReviewLoopApi = ReturnType<typeof createReviewLoopApi>;
