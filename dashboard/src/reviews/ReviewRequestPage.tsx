import { useEffect, useMemo, useState } from 'react';
import { Link, useParams } from 'react-router-dom';
import { FileSearch } from 'lucide-react';
import { ApiError, type ReviewRequestDetail } from '../api/client';
import CopyButton from '../components/CopyButton';
import RelativeDate from '../components/RelativeDate';
import { Alert, Badge, Card, Icon, PageContainer, PageHeader } from '../components/ui';
import { useTicketPreview } from '../hooks/useTickets';
import { ticketHref } from '../projects/loop/format';
import { errorMessage } from '../utils/errorMessage';
import {
  coverageReasonText,
  RUNNER_HINT_AFTER_MS,
  formatTokens,
  groupFindings,
  severityCounts,
  severityLabel,
  severityVariant,
  shortSha,
  statusText,
  statusVariant,
  targetLabel,
  verdictText,
  verdictVariant,
} from './reviewModel';
import { isActiveReviewStatus, useReviewRequest } from './useReviews';

export const RUNNER_START_COMMAND = 'sfs runner start';

/** Now, ticking every few seconds while `active` (no impure reads in render). */
function useNow(active: boolean, everyMs = 5_000): number {
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    if (!active) return;
    const t = setInterval(() => setNow(Date.now()), everyMs);
    return () => clearInterval(t);
  }, [active, everyMs]);
  return now;
}

/** /review-requests/:id — one personal draft review (auto-reviewer P1). */
export default function ReviewRequestPage() {
  const { id } = useParams();
  const { data: r, isLoading, error } = useReviewRequest(id);

  if (isLoading) {
    return (
      <PageContainer>
        <p className="text-sm text-text-tertiary" role="status">
          Loading review…
        </p>
      </PageContainer>
    );
  }
  if (error || !r) {
    const missing = error instanceof ApiError && (error.status === 404 || error.status === 403);
    return (
      <PageContainer>
        <PageHeader title="Review" breadcrumb={<Link to="/settings/review-runners" className="hover:text-text-primary">Reviews</Link>} />
        <Alert variant={missing ? 'warning' : 'danger'}>
          {missing ? "This review doesn't exist, or it isn't yours." : errorMessage(error, "Couldn't load this review.")}
        </Alert>
      </PageContainer>
    );
  }
  return <ReviewRequestView r={r} />;
}

function ReviewRequestView({ r }: { r: ReviewRequestDetail }) {
  const active = isActiveReviewStatus(r.status);
  const now = useNow(r.status === 'queued');
  const createdMs = r.created_at ? new Date(r.created_at).getTime() : NaN;
  const waitingLong = r.status === 'queued' && Number.isFinite(createdMs) && now - createdMs > RUNNER_HINT_AFTER_MS;
  const ticket = useTicketPreview(r.ticket_id);
  const groups = useMemo(() => groupFindings(r.findings ?? []), [r.findings]);
  const counts = useMemo(() => severityCounts(r.findings ?? []), [r.findings]);
  const verdict = r.status === 'done' ? verdictText(r.verdict, r.findings_count ?? r.findings?.length) : null;

  return (
    <PageContainer>
      <PageHeader
        breadcrumb={<Link to="/settings/review-runners" className="hover:text-text-primary">Reviews</Link>}
        title={<span className="[overflow-wrap:anywhere]">{targetLabel(r)}</span>}
        description={
          <span className="flex flex-wrap items-center gap-x-2 gap-y-1">
            {r.head_sha && (
              <span>
                at <span className="font-mono text-text-secondary" title={r.head_sha}>{shortSha(r.head_sha)}</span>
              </span>
            )}
            {r.ticket_id && (
              <span className="min-w-0">
                for{' '}
                <Link
                  to={ticketHref(r.project_id, r.ticket_id)}
                  className="text-brand hover:underline [overflow-wrap:anywhere]"
                >
                  {ticket.data?.title ?? 'the ticket'}
                </Link>
              </span>
            )}
            <span>
              reviewer: <span className="text-text-secondary">{r.profile === 'default' ? 'standard' : r.profile}</span>
            </span>
          </span>
        }
      />

      <div className="space-y-5">
        <div className="flex flex-wrap items-center gap-2" aria-live="polite">
          <Badge variant={statusVariant(r.status)} label={statusText(r)} tint />
          {verdict && <Badge variant={verdictVariant(r.verdict)} label={verdict} tint />}
          {r.created_at && (
            <span className="text-xs text-text-tertiary">
              Asked <RelativeDate iso={r.created_at} />
            </span>
          )}
        </div>

        <p className="text-sm text-text-tertiary">Only you can see this review.</p>

        {waitingLong && (
          <Alert variant="info" title="Your runner hasn't picked this up yet">
            <p>Start your runner on the machine that has this repository checked out:</p>
            <div className="mt-2 flex flex-wrap items-center gap-2">
              <code className="rounded bg-bg-tertiary px-2 py-1 font-mono text-xs text-text-primary">
                {RUNNER_START_COMMAND}
              </code>
              <CopyButton text={RUNNER_START_COMMAND} />
            </div>
            <p className="mt-2">
              No runner set up yet? <Link to="/settings/review-runners" className="text-brand hover:underline">See the setup steps</Link>.
            </p>
          </Alert>
        )}

        {r.status === 'superseded' && (
          <Alert variant="info">
            A newer commit was pushed, so this review was replaced.
            {r.superseded_by_id && (
              <>
                {' '}
                <Link to={`/review-requests/${encodeURIComponent(r.superseded_by_id)}`} className="text-brand hover:underline">
                  Open the newer review
                </Link>
                .
              </>
            )}
          </Alert>
        )}

        {(r.status === 'failed' || r.status === 'expired') && (
          <Alert variant="danger">{statusText(r)}</Alert>
        )}

        {r.status === 'done' && <Findings groups={groups} counts={counts} verdict={r.verdict} />}

        {r.coverage && <Coverage coverage={r.coverage} />}

        {!active && <Usage r={r} />}
      </div>
    </PageContainer>
  );
}

function Findings({
  groups,
  counts,
  verdict,
}: {
  groups: ReturnType<typeof groupFindings>;
  counts: ReturnType<typeof severityCounts>;
  verdict: string | null;
}) {
  return (
    <section aria-labelledby="review-findings">
      <h2 id="review-findings" className="mb-2 text-base font-semibold text-text-primary">
        Findings
      </h2>
      {groups.length === 0 ? (
        <Card className="p-4">
          <div className="flex items-center gap-3 text-sm text-text-secondary">
            <span className="inline-flex h-10 w-10 shrink-0 items-center justify-center rounded-full bg-surface-active">
              <Icon icon={FileSearch} size={20} />
            </span>
            {verdict === 'incomplete'
              ? 'The reviewer reported no findings, but it did not finish the whole change.'
              : 'The reviewer found nothing to raise.'}
          </div>
        </Card>
      ) : (
        <div className="space-y-3">
          <p className="flex flex-wrap gap-1.5 text-xs text-text-tertiary">
            {counts.map((c) => (
              <Badge key={c.severity} variant={severityVariant(c.severity)} label={`${c.count} ${c.severity}`} tint />
            ))}
          </p>
          {groups.map((g) => (
            <Card key={g.path} className="p-4">
              <h3 className="mb-2 font-mono text-xs text-text-primary [overflow-wrap:anywhere]">{g.path}</h3>
              <ul className="divide-y divide-border">
                {g.findings.map((f, i) => (
                  <li key={`${f.line}-${i}`} className="flex flex-col gap-1 py-2 sm:flex-row sm:items-start sm:gap-3">
                    <div className="flex shrink-0 items-center gap-2 sm:w-36">
                      <span className="font-mono text-xs tabular-nums text-text-tertiary">Line {f.line}</span>
                      <Badge variant={severityVariant(f.severity)} label={severityLabel(f.severity)} tint />
                    </div>
                    <div className="min-w-0 flex-1 text-sm">
                      {f.class && <div className="font-mono text-2xs text-text-tertiary">{f.class}</div>}
                      {/* Plain text on purpose: findings come from a model and are never rendered as HTML or links. */}
                      <p className="whitespace-pre-wrap text-text-primary [overflow-wrap:anywhere]">{f.message}</p>
                    </div>
                  </li>
                ))}
              </ul>
            </Card>
          ))}
        </div>
      )}
    </section>
  );
}

function Coverage({ coverage }: { coverage: NonNullable<ReviewRequestDetail['coverage']> }) {
  const reviewed = coverage.reviewed_files?.length ?? 0;
  const skipped = coverage.skipped_files ?? [];
  return (
    <section aria-labelledby="review-coverage" className="space-y-2">
      <h2 id="review-coverage" className="text-base font-semibold text-text-primary">
        Coverage
      </h2>
      {coverage.incomplete && (
        <Alert variant="warning" title="Incomplete">
          {coverageReasonText(coverage.reason) ?? 'The reviewer did not get through the whole change.'}
        </Alert>
      )}
      <p className="text-sm text-text-secondary">
        {reviewed === 1 ? '1 file reviewed' : `${reviewed} files reviewed`}
        {skipped.length > 0 && `, ${skipped.length === 1 ? '1 file skipped' : `${skipped.length} files skipped`}`}.
      </p>
      {skipped.length > 0 && (
        <Card className="p-4">
          <h3 className="mb-2 text-sm font-medium text-text-primary">Skipped files</h3>
          <ul className="space-y-1.5 text-sm">
            {skipped.map((s) => (
              <li key={s.path} className="flex flex-col sm:flex-row sm:gap-3">
                <span className="font-mono text-xs text-text-primary [overflow-wrap:anywhere] sm:w-1/2">{s.path}</span>
                <span className="text-text-secondary [overflow-wrap:anywhere]">{s.reason}</span>
              </li>
            ))}
          </ul>
        </Card>
      )}
    </section>
  );
}

function Usage({ r }: { r: ReviewRequestDetail }) {
  const input = r.input_tokens ?? 0;
  const output = r.output_tokens ?? 0;
  const total = input + output + (r.cache_read_tokens ?? 0) + (r.cache_write_tokens ?? 0);
  const cost = r.cost_usd != null ? Number(r.cost_usd) : null;
  if (!total && cost == null) return null;
  return (
    <section aria-labelledby="review-usage" className="space-y-1">
      <h2 id="review-usage" className="text-base font-semibold text-text-primary">
        Usage
      </h2>
      <p className="text-sm text-text-secondary">
        <span className="font-mono tabular-nums">{formatTokens(total)}</span> tokens
        {total > 0 && (
          <span className="text-text-tertiary">
            {' '}
            ({formatTokens(input)} in, {formatTokens(output)} out
            {r.cache_read_tokens ? `, ${formatTokens(r.cache_read_tokens)} cache read` : ''})
          </span>
        )}
        {cost != null && Number.isFinite(cost) && (
          <>
            {' · '}
            <span className="font-mono tabular-nums">${cost.toFixed(cost < 1 ? 4 : 2)}</span>
            {r.cost_basis === 'estimated' && <span className="text-text-tertiary"> estimated</span>}
          </>
        )}
      </p>
    </section>
  );
}
