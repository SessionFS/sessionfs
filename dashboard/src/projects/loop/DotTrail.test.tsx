import { render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { describe, expect, it } from 'vitest';
import { DotTrail } from './DotTrail';
import { stepLabel, stepTone, trailLabel } from './trail';
import type { TrailStep } from '../../api/reviewLoop';
import { axe } from '../../test/axe';

const NOW = Date.parse('2026-11-29T12:00:00Z');
const step = (s: Partial<TrailStep>): TrailStep => ({
  kind: 'write',
  outcome: null,
  commit: null,
  at: '2026-11-29T11:00:00Z',
  tokens: null,
  ...s,
});

describe('dot trail mapping', () => {
  const cases: Array<[Partial<TrailStep>, string, string]> = [
    [{ kind: 'write' }, 'ring', 'written'],
    [{ kind: 'fix' }, 'ring', 'fixed'],
    [{ kind: 'review', outcome: 'found_problems' }, 'problems', 'review found problems'],
    [{ kind: 'review', outcome: 'found_nothing' }, 'clean', 'review found nothing'],
    [{ kind: 'review', outcome: 'nothing_new' }, 'nothing-new', 'review with nothing new'],
    [{ kind: 'review', outcome: null }, 'ring', 'reviewed'],
    [{ kind: 'stopped' }, 'stopped', 'stopped'],
    [{ kind: 'working' }, 'working', 'working now'],
  ];
  it.each(cases)('%o → %s / %s', (s, tone, label) => {
    expect(stepTone(step(s))).toBe(tone);
    expect(stepLabel(step(s))).toBe(label);
  });

  it('paints each tone from theme tokens', () => {
    const steps = cases.map(([s]) => step(s));
    const { container } = render(<DotTrail steps={steps} now={NOW} />);
    const dots = [...container.querySelectorAll<HTMLElement>('[data-tone]')];
    expect(dots).toHaveLength(8);
    const cls = (i: number) => dots[i].className;
    expect(cls(0)).toMatch(/border-2 border-text-tertiary bg-surface/); // written: grey ring
    expect(cls(1)).toMatch(/border-2 border-text-tertiary bg-surface/); // fixed: grey ring
    expect(cls(2)).toMatch(/\bbg-danger\b/); // found problems: red
    expect(cls(3)).toMatch(/\bbg-success\b/); // found nothing: green
    expect(cls(4)).toMatch(/\bbg-text-tertiary\b/); // nothing new: grey filled
    expect(cls(5)).toMatch(/border-text-tertiary/); // review without an outcome: grey ring
    expect(cls(6)).toMatch(/\bbg-warning\b/); // stopped: amber
    expect(cls(7)).toMatch(/border-2 border-brand/); // working: blue ring
    // One connector between each pair of dots.
    expect(container.querySelectorAll('span[aria-hidden="true"].h-0\\.5')).toHaveLength(7);
  });
});

describe('DotTrail', () => {
  const story: TrailStep[] = [
    step({ kind: 'write', commit: '3f9a2c1d44aa', tokens: 120_000, cost_usd: '0.33' }),
    step({ kind: 'review', outcome: 'found_problems' }),
    step({ kind: 'fix' }),
    step({ kind: 'review', outcome: 'found_nothing' }),
  ];

  it('summarises the steps in plain words', () => {
    render(<DotTrail steps={story} now={NOW} />);
    expect(screen.getByRole('img', { name: 'Written, review found problems, fixed, review found nothing' })).toBeInTheDocument();
    expect(trailLabel(story)).toBe('Written, review found problems, fixed, review found nothing');
  });

  it('says when older steps were left out', () => {
    render(<DotTrail steps={story.slice(2)} truncated now={NOW} />);
    expect(screen.getByRole('img', { name: 'Latest steps: fixed, review found nothing' })).toBeInTheDocument();
  });

  it('renders nothing without steps', () => {
    const { container } = render(<DotTrail steps={[]} />);
    expect(container).toBeEmptyDOMElement();
    const none = render(<DotTrail steps={undefined} />);
    expect(none.container).toBeEmptyDOMElement();
  });

  it('pulses the step under way only when motion is allowed', () => {
    const { container } = render(<DotTrail steps={[step({ kind: 'working' })]} />);
    const dot = container.querySelector<HTMLElement>('[data-tone="working"]')!;
    // motion-safe: applies only without prefers-reduced-motion: reduce.
    expect(dot.className).toContain('motion-safe:animate-pulse');
    expect(dot.className.split(/\s+/)).not.toContain('animate-pulse');
    const still = render(<DotTrail steps={[step({ kind: 'review', outcome: 'found_nothing' })]} />);
    expect(still.container.innerHTML).not.toContain('animate-pulse');
  });

  it('shows a tooltip per dot with commit, time and spend', async () => {
    const { container } = render(<DotTrail steps={story} now={NOW} />);
    const first = container.querySelector<HTMLElement>('[data-kind="write"]')!;
    await userEvent.click(first);
    const tip = await screen.findByRole('tooltip');
    expect(tip).toHaveTextContent('Written');
    expect(tip).toHaveTextContent('On 3f9a2c1, 1 hour ago');
    expect(tip).toHaveTextContent('$0.33 · 120k tokens');
  });

  it('leaves dollars out when the server sends none', async () => {
    const { container } = render(<DotTrail steps={[step({ tokens: 5000 })]} now={NOW} />);
    await userEvent.click(container.querySelector<HTMLElement>('[data-kind="write"]')!);
    const tip = await screen.findByRole('tooltip');
    expect(tip.textContent).not.toMatch(/\$/);
    expect(tip).toHaveTextContent('5.0k tokens');
  });

  it('has no axe violations', async () => {
    const { container } = render(<DotTrail steps={story} now={NOW} />);
    expect(await axe(container)).toHaveNoViolations();
  });
});
