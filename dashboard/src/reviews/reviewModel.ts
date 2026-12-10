import { ApiError, type ReviewFinding, type ReviewRequestSummary } from '../api/client';
import { errorMessage } from '../utils/errorMessage';

/** A queued request older than this shows how to start a runner. */
export const RUNNER_HINT_AFTER_MS = 60_000;

export const SEVERITY_ORDER = ['critical', 'high', 'medium', 'low', 'info'] as const;

export function severityRank(severity: string): number {
  const i = SEVERITY_ORDER.indexOf(severity as (typeof SEVERITY_ORDER)[number]);
  return i === -1 ? SEVERITY_ORDER.length : i;
}

export function severityVariant(severity: string): 'danger' | 'warning' | 'info' | 'default' {
  if (severity === 'critical' || severity === 'high') return 'danger';
  if (severity === 'medium') return 'warning';
  if (severity === 'low') return 'info';
  return 'default';
}

export function severityLabel(severity: string): string {
  return severity ? severity.charAt(0).toUpperCase() + severity.slice(1) : 'Note';
}

/** Plain sentences for the reason codes the runner and the server report. */
const REASON_TEXT: Record<string, string> = {
  incomplete: "the review didn't cover the whole change",
  expired: 'no runner finished it in time',
  repo_source_missing: 'your runner has no repository set up for this project',
  head_unavailable: "your runner couldn't fetch the pull request's latest commit",
  base_unavailable: "your runner couldn't fetch the base commit",
  base_unknown: "the pull request's base branch isn't known, so only the last commit was reviewed",
  merge_base_unknown: "the base branch's shared history couldn't be found, so the change was compared with the base directly",
  invalid_head_sha: "the pull request's latest commit couldn't be read",
  invalid_base_sha: "the base commit couldn't be read",
  invalid_base_ref: "the base branch name couldn't be used",
  invalid_source: "your runner's repository address isn't one it can use",
  git_failed: 'git failed on your runner',
  git_timeout: 'git took too long on your runner',
  git_unavailable: "git isn't installed on your runner",
  git_too_old: 'git on your runner is too old',
  prepare_timeout: 'fetching the commits took too long on your runner',
  cancelled: 'your runner lost its claim on the review',
  server_too_old: 'SessionFS needs to be updated (0.34.0 or newer) for the runner to review',
  dlp_blocked: 'your data protection policy blocked something in the change, so nothing was sent to the model',
  dlp_policy_incomplete: "your data protection policy couldn't be applied in full, so nothing was sent to the model",
  dlp_timeout: 'the data protection check took too long, so nothing more was sent to the model',
  model_error: 'the model call failed',
  malformed_output: "the model's answer wasn't a usable review",
  budget_tokens: 'the review reached its token budget',
  budget_seconds: 'the review reached its time budget',
  finish_rejected: 'SessionFS refused the findings',
  runner_error: 'your runner hit an unexpected error',
};

/** A plain sentence for a reason code; never the raw code. */
export function reasonText(code: string | null | undefined): string | null {
  if (!code) return null;
  const key = code.split(':', 1)[0].trim();
  return Object.hasOwn(REASON_TEXT, key) ? REASON_TEXT[key] : 'something went wrong on your runner';
}

function capitalize(text: string): string {
  return text.charAt(0).toUpperCase() + text.slice(1);
}

/** The runner's coverage note with any "code: detail" part turned into a
 * plain sentence (parts are joined with "; "). */
export function coverageReasonText(reason: string | null | undefined): string | null {
  if (!reason) return null;
  return reason
    .split('; ')
    .map((part) => {
      const m = /^([a-z][a-z_]*)(?::|$)/.exec(part.trim());
      if (m && Object.hasOwn(REASON_TEXT, m[1])) return capitalize(REASON_TEXT[m[1]]);
      return part;
    })
    .join('; ');
}

/** The status in plain words. */
export function statusText(r: Pick<ReviewRequestSummary, 'status' | 'error'>): string {
  switch (r.status) {
    case 'queued':
      return 'Waiting for your runner';
    case 'claimed':
    case 'running':
      return 'Reviewing…';
    case 'done':
      return 'Ready';
    case 'failed': {
      const why = reasonText(r.error);
      return why ? `Couldn't finish: ${why}` : "Couldn't finish";
    }
    case 'expired':
      return `Couldn't finish: ${reasonText(r.error) ?? REASON_TEXT.expired}`;
    case 'superseded':
      return 'Replaced by a newer commit';
    default:
      return capitalize(r.status);
  }
}

export function statusVariant(status: string): 'success' | 'warning' | 'danger' | 'info' | 'default' {
  switch (status) {
    case 'done':
      return 'success';
    case 'queued':
    case 'claimed':
    case 'running':
      return 'info';
    case 'failed':
    case 'expired':
      return 'danger';
    default:
      return 'default';
  }
}

export function verdictText(verdict: string | null | undefined, findingsCount?: number | null): string | null {
  switch (verdict) {
    case 'clean':
      return 'No problems found';
    case 'findings': {
      const n = findingsCount ?? 0;
      return n === 1 ? '1 finding' : `${n} findings`;
    }
    case 'incomplete':
      return 'Review incomplete';
    default:
      return null;
  }
}

export function verdictVariant(verdict: string | null | undefined): 'success' | 'warning' | 'danger' | 'default' {
  if (verdict === 'clean') return 'success';
  if (verdict === 'findings') return 'danger';
  if (verdict === 'incomplete') return 'warning';
  return 'default';
}

export function shortSha(sha: string | null | undefined): string {
  return sha ? sha.slice(0, 7) : '';
}

/** "owner/repo#12", or just the repo when there is no PR number. */
export function targetLabel(r: Pick<ReviewRequestSummary, 'repo' | 'pr_number' | 'provider'>): string {
  if (r.pr_number == null) return r.repo;
  return `${r.repo}${r.provider === 'gitlab' ? '!' : '#'}${r.pr_number}`;
}

export interface FileFindings {
  path: string;
  findings: ReviewFinding[];
}

/** Findings grouped by file (paths in order), each file's findings by line. */
export function groupFindings(findings: ReviewFinding[]): FileFindings[] {
  const byPath = new Map<string, ReviewFinding[]>();
  for (const f of findings) {
    const list = byPath.get(f.path);
    if (list) list.push(f);
    else byPath.set(f.path, [f]);
  }
  return [...byPath.entries()]
    .sort(([a], [b]) => (a < b ? -1 : a > b ? 1 : 0))
    .map(([path, list]) => ({
      path,
      findings: [...list].sort(
        (a, b) => a.line - b.line || severityRank(a.severity) - severityRank(b.severity),
      ),
    }));
}

export function severityCounts(findings: ReviewFinding[]): { severity: string; count: number }[] {
  const counts = new Map<string, number>();
  for (const f of findings) counts.set(f.severity, (counts.get(f.severity) ?? 0) + 1);
  return [...counts.entries()]
    .sort(([a], [b]) => severityRank(a) - severityRank(b))
    .map(([severity, count]) => ({ severity, count }));
}

/** Why creating a review failed, in a plain sentence. */
export function createErrorText(err: unknown): string {
  const code = err instanceof ApiError ? err.code : undefined;
  const status = err instanceof ApiError ? err.status : undefined;
  switch (code) {
    case 'no_linked_pr':
      return 'This ticket has no linked pull request yet. Link one, then ask for a review.';
    case 'persona_not_found':
      return 'That reviewer is no longer active in this project. Pick another one.';
    case 'invalid_head_sha':
      return "The linked pull request's latest commit couldn't be read. Push a commit or relink it, then try again.";
    case 'instructions_too_large':
      return "This reviewer's instructions are too long to send with a review. Shorten them and try again.";
    case 'upgrade_required':
      return "Reviews aren't included in this project's plan.";
    case 'dlp_blocked':
      return "This reviewer's instructions contain something your data protection policy blocks.";
    default:
      break;
  }
  if (status === 404) return "This ticket or project couldn't be found.";
  if (status === 403) return "You can't ask for reviews in this project.";
  return errorMessage(err, "Couldn't start the review.");
}

/** "12,345". */
export function formatTokens(n: number): string {
  return n.toLocaleString('en');
}
