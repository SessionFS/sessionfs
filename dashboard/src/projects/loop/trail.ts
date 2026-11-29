import type { TrailStep } from '../../api/reviewLoop';

/* How each recorded step reads on the dot trail. */

export type Tone = 'ring' | 'problems' | 'clean' | 'nothing-new' | 'stopped' | 'working';


export function stepTone(step: Pick<TrailStep, 'kind' | 'outcome'>): Tone {
  switch (step.kind) {
    case 'review':
      if (step.outcome === 'found_problems') return 'problems';
      if (step.outcome === 'found_nothing') return 'clean';
      if (step.outcome === 'nothing_new') return 'nothing-new';
      return 'ring';
    case 'stopped':
      return 'stopped';
    case 'working':
      return 'working';
    default:
      return 'ring';
  }
}

/** The step in plain words, lower case: "review found problems". */
export function stepLabel(step: Pick<TrailStep, 'kind' | 'outcome'>): string {
  switch (step.kind) {
    case 'write':
      return 'written';
    case 'fix':
      return 'fixed';
    case 'stopped':
      return 'stopped';
    case 'working':
      return 'working now';
    case 'review':
      if (step.outcome === 'found_problems') return 'review found problems';
      if (step.outcome === 'found_nothing') return 'review found nothing';
      if (step.outcome === 'nothing_new') return 'review with nothing new';
      return 'reviewed';
    default:
      return 'step';
  }
}

export const capitalize = (s: string) => (s ? s[0].toUpperCase() + s.slice(1) : s);

/** "Written, review found problems, fixed, review found nothing". */
export function trailLabel(steps: TrailStep[], truncated = false): string {
  const words = steps.map(stepLabel).join(', ');
  if (truncated) return `Latest steps: ${words}`;
  return capitalize(words);
}
