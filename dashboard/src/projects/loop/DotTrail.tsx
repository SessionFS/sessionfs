import { Fragment } from 'react';
import { Tooltip } from '../../components/ui';
import type { TrailStep } from '../../api/reviewLoop';
import { formatTokens, shortSha, timeAgo } from './format';
import { capitalize, stepLabel, stepTone, trailLabel, type Tone } from './trail';

/**
 * The dot trail: one dot per recorded step of a change, oldest first.
 * Written and fixed are grey rings, a review that found problems is red, one
 * that found nothing is green, a review with nothing new is a grey dot, a
 * stop is amber and the step under way is a blue ring that pulses gently
 * (and holds still when the system asks for reduced motion). Built only from the server's trail, never
 * invented. Shared by cards, rows and the Story strip.
 */

const DOT: Record<Tone, string> = {
  ring: 'border-2 border-text-tertiary bg-surface',
  working: 'border-2 border-brand bg-surface motion-safe:animate-pulse',
  problems: 'bg-danger',
  clean: 'bg-success',
  'nothing-new': 'bg-text-tertiary',
  stopped: 'bg-warning',
};

function money(raw: string | undefined): string | null {
  if (raw === undefined || raw === null) return null;
  const n = Number(raw);
  if (!Number.isFinite(n)) return null;
  return `$${n.toFixed(2)}`;
}

function StepTip({ step, now }: { step: TrailStep; now?: number }) {
  const when = timeAgo(step.at, now);
  const sha = shortSha(step.commit);
  const where = [sha ? `On ${sha}` : null, when || null].filter(Boolean).join(', ');
  const usd = money(step.cost_usd);
  const spend = [usd, step.tokens != null ? `${formatTokens(step.tokens)} tokens` : null].filter(Boolean).join(' · ');
  return (
    <span className="flex flex-col gap-0.5 text-left">
      <span className="font-semibold">{capitalize(stepLabel(step))}</span>
      {where && <span>{where}</span>}
      {spend && <span>{spend}</span>}
    </span>
  );
}

export interface DotTrailProps {
  steps: TrailStep[] | null | undefined;
  /** Older steps were left out. */
  truncated?: boolean;
  className?: string;
  /** For tests: the clock the tooltips read. */
  now?: number;
}

export function DotTrail({ steps, truncated = false, className = '', now }: DotTrailProps) {
  if (!steps || steps.length === 0) return null;
  const label = trailLabel(steps, truncated);
  return (
    <span role="img" aria-label={label} data-testid="dot-trail" className={`inline-flex items-center ${className}`}>
      {truncated && (
        <span aria-hidden="true" className="mr-1 text-xs leading-none text-text-tertiary">
          …
        </span>
      )}
      {steps.map((step, i) => {
        const tone = stepTone(step);
        return (
          <Fragment key={`${i}-${step.at}`}>
            {i > 0 && <span aria-hidden="true" className="h-0.5 w-2.5 flex-none bg-border-strong" />}
            <Tooltip content={<StepTip step={step} now={now} />} describe={false} toggleOnClick>
              <span
                data-tone={tone}
                data-kind={step.kind}
                className={`box-border block size-2.5 flex-none rounded-full ${DOT[tone]}`}
              />
            </Tooltip>
          </Fragment>
        );
      })}
    </span>
  );
}
