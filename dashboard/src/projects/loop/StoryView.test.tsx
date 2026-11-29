import { render, screen, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter } from 'react-router-dom';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { StoryPage, StoryView } from './StoryView';
import { foldEntries, storyEntries, storyStatus, stripSteps } from './storyModel';
import { loops, publicStory, story, workLoops } from './fixtures';
import type { Loop, Story } from '../../api/reviewLoop';
import { axe } from '../../test/axe';

const { hooks, dismissal } = vi.hoisted(() => {
  const dismissal = {
    dismiss: { mutateAsync: vi.fn(), isPending: false },
    undo: { mutateAsync: vi.fn(), isPending: false },
  };
  return { dismissal, hooks: { useStory: vi.fn(), useDismissFinding: vi.fn(() => dismissal) } };
});
vi.mock('../../hooks/useReviewLoop', () => hooks);

const ok = (data: unknown) => ({ data, isLoading: false, error: null });

function renderView(opts: { loops?: Loop[]; story?: Story; canEdit?: boolean } = {}) {
  hooks.useStory.mockReturnValue(ok(opts.story ?? story()));
  const onBack = vi.fn();
  const utils = render(
    <MemoryRouter>
      <main>
        <StoryView projectId="proj_1" ticketId="tk_child1" loops={opts.loops ?? workLoops()} onBack={onBack} canEdit={opts.canEdit} />
      </main>
    </MemoryRouter>,
  );
  return { ...utils, onBack };
}

beforeEach(() => {
  vi.clearAllMocks();
  dismissal.dismiss.mutateAsync.mockResolvedValue({ id: 'fd_1' });
  dismissal.undo.mutateAsync.mockResolvedValue(undefined);
});

describe('Story page header', () => {
  it('goes back, says where the change stands, and opens the pull request', async () => {
    const { onBack } = renderView();
    expect(screen.getByText('Ready to merge')).toBeInTheDocument();
    expect(screen.getByRole('heading', { name: 'Record token usage per run' })).toBeInTheDocument();
    expect(screen.getByText(story().summary!)).toBeInTheDocument();
    expect(screen.getByRole('link', { name: /Open pull request #14 on GitHub/ })).toHaveAttribute('href', 'https://github.com/acme/app/pull/14');
    await userEvent.click(screen.getByRole('button', { name: 'Review Loop' }));
    expect(onBack).toHaveBeenCalled();
  });

  it('offers Share to editors only', () => {
    const { unmount } = renderView({ canEdit: true });
    expect(screen.getByRole('button', { name: 'Share' })).toBeInTheDocument();
    unmount();
    renderView();
    expect(screen.queryByRole('button', { name: 'Share' })).not.toBeInTheDocument();
  });

  it('shows no merge button unless the change is ready', () => {
    const l = workLoops();
    l[0].children[1] = { ...l[0].children[1], ready: false };
    renderView({ loops: l });
    expect(screen.getByText('In progress')).toBeInTheDocument();
    expect(screen.queryByRole('link', { name: /Open pull request/ })).not.toBeInTheDocument();
    expect(screen.queryByTestId('story-decide')).not.toBeInTheDocument();
  });
});

describe('step strip', () => {
  it('draws the trail with labels, outcomes and times', () => {
    renderView();
    const strip = screen.getByRole('list', { name: 'How this change went' });
    const items = within(strip).getAllByRole('listitem');
    expect(items.map((li) => li.getAttribute('data-tone'))).toEqual(['ring', 'problems', 'ring', 'nothing-new', 'ring', 'clean']);
    expect(items[0]).toHaveTextContent('Wrote it');
    expect(items[0]).toHaveTextContent('$0.33');
    expect(items[1]).toHaveTextContent('Review 1Found problems');
    expect(items[2]).toHaveTextContent('Commit abc1234');
    expect(items[5]).toHaveTextContent('Review 3Found nothing');
  });

  it('labels a working step by role when the server says', () => {
    const steps = stripSteps([{ kind: 'working', outcome: null, commit: null, at: null, tokens: null, working_role: 'reviewer' }]);
    expect(steps[0]).toMatchObject({ label: 'Working now', sub: 'Reviewing', tone: 'working' });
  });
});

describe('timeline', () => {
  it('uses the server sentences verbatim and folds the middle', async () => {
    renderView();
    const list = screen.getByRole('list', { name: 'What happened' });
    expect(within(list).getByText('deepseek-v4 wrote the first version ($0.33).')).toBeInTheDocument();
    expect(within(list).getByText('codex-reviewer checked commit 3f9a2c1 and found nothing.')).toBeInTheDocument();
    expect(within(list).queryByText('deepseek-v4 fixed it in commit abc1234.')).not.toBeInTheDocument();
    expect(within(list).getByText('The Review Loop started on this ticket with a $1.10 budget.')).toBeInTheDocument();
    expect(within(list).getByText(story().fold_summary!)).toBeInTheDocument();
    const fold = screen.getByRole('button', { name: 'Show these 3 steps' });
    expect(fold).toHaveAttribute('aria-expanded', 'false');
    await userEvent.click(fold);
    expect(screen.getByRole('button', { name: 'Hide these 3 steps' })).toHaveAttribute('aria-expanded', 'true');
    expect(within(list).queryByText(story().fold_summary!)).not.toBeInTheDocument();
    expect(within(list).getByText('deepseek-v4 fixed it in commit abc1234.')).toBeInTheDocument();
    expect(within(list).getByText('codex-reviewer reviewed it and found one problem that would cost money.')).toBeInTheDocument();
    expect(within(list).getByText('codex-reviewer reviewed it and found nothing new.')).toBeInTheDocument();
  });

  it('shows the merge sentence when the change was merged', () => {
    const s = story();
    s.events = [...s.events, { kind: 'merge', at: '2026-10-29T11:00:00Z', title: 'Merged', sentence: 'The change was merged.' }];
    renderView({ story: s });
    expect(screen.getByText('The change was merged.')).toBeInTheDocument();
  });

  it('shows the problem a review found in a red box with harm label and file:line', async () => {
    renderView();
    await userEvent.click(screen.getByRole('button', { name: /Show these/ }));
    const box = screen.getByText(/the customer is charged twice/).closest('div')!;
    expect(box).toHaveTextContent('Money spent');
    expect(box).toHaveTextContent('src/billing.py:12');
    expect(box.className).toContain('bg-danger/10');
  });

  it('ends with You decide when ready, and links each agent run', () => {
    renderView();
    expect(screen.getByTestId('story-decide')).toHaveTextContent('You decide. Open the pull request on GitHub to merge it.');
    expect(screen.getAllByRole('link', { name: 'See the agent run' })[0]).toHaveAttribute('href', '/projects/proj_1?tab=work&sub=agent-runs&run=run_w1');
  });

  it('says the GitHub check turned green only when the story says so', () => {
    const { unmount } = renderView();
    expect(screen.queryByText(/check on GitHub turned green/)).not.toBeInTheDocument();
    unmount();
    renderView({ story: { ...story(), merge_check: { state: 'success' } } });
    expect(screen.getByText('The “SessionFS review loop” check on GitHub turned green.')).toBeInTheDocument();
  });

  it('drops the alarm on a finding a person dismissed', async () => {
    const s = story();
    s.events = s.events.map((e) => (e.kind === 'finding' ? { ...e, dismissed: true } : e));
    renderView({ story: s });
    await userEvent.click(screen.getByRole('button', { name: /Show these/ }));
    const box = screen.getByText(/the customer is charged twice/).closest('div')!;
    expect(box).toHaveAttribute('data-dismissed', 'true');
    expect(box.className).not.toContain('bg-danger');
    expect(box).toHaveTextContent('A person marked this as not a real problem.');
  });

  it('says so when nothing has been recorded', () => {
    const l = workLoops();
    l[0].children[1] = { ...l[0].children[1], ready: false };
    renderView({ loops: l, story: { ...story(), events: [], trail: [] } });
    expect(screen.getByText('Nothing recorded for this change yet.')).toBeInTheDocument();
  });

  it('has no axe violations, folded and open', async () => {
    const { container } = renderView();
    expect(await axe(container)).toHaveNoViolations();
    await userEvent.click(screen.getByRole('button', { name: /Show these/ }));
    expect(await axe(container)).toHaveNoViolations();
  });
});

describe('marking a finding as not a real problem', () => {
  it('undoes an earlier dismissal by its id', async () => {
    const s = story();
    s.events = s.events.map((e) => (e.kind === 'finding' ? { ...e, dismissed: true, dismissal_id: 'fd_old' } : e));
    renderView({ canEdit: true, story: s });
    await userEvent.click(screen.getByRole('button', { name: /Show these/ }));
    const box = screen.getByText(/the customer is charged twice/).closest('div')!;
    await userEvent.click(within(box).getByRole('button', { name: 'Undo' }));
    expect(dismissal.undo.mutateAsync).toHaveBeenCalledWith('fd_old');
    expect(box).not.toHaveAttribute('data-dismissed');
    expect(box.className).toContain('bg-danger/10');
    expect(within(box).getByRole('button', { name: 'Not a real problem' })).toBeInTheDocument();
  });

  it('lets an editor mark it with an optional reason, then undo', async () => {
    renderView({ canEdit: true });
    await userEvent.click(screen.getByRole('button', { name: /Show these/ }));
    await userEvent.click(screen.getByRole('button', { name: 'Not a real problem' }));
    await userEvent.type(screen.getByRole('textbox', { name: /Why it isn't a real problem/ }), 'Covered by the gateway');
    await userEvent.click(screen.getByRole('button', { name: 'Mark as not a real problem' }));
    // The server's own index for the finding.
    expect(dismissal.dismiss.mutateAsync).toHaveBeenCalledWith({ run_id: 'run_r1', finding_index: 2, reason: 'Covered by the gateway' });
    const box = screen.getByText(/the customer is charged twice/).closest('div')!;
    expect(box).toHaveAttribute('data-dismissed', 'true');
    expect(box.className).not.toContain('bg-danger');
    expect(within(box).getByRole('status')).toHaveTextContent('Marked as not a real problem.');
    await userEvent.click(within(box).getByRole('button', { name: 'Undo' }));
    expect(dismissal.undo.mutateAsync).toHaveBeenCalledWith('fd_1');
    expect(screen.getByRole('button', { name: 'Not a real problem' })).toBeInTheDocument();
  });

  it('sends no reason when none is given, and is not offered to readers or on the public page', async () => {
    const { unmount } = renderView({ canEdit: true });
    await userEvent.click(screen.getByRole('button', { name: /Show these/ }));
    await userEvent.click(screen.getByRole('button', { name: 'Not a real problem' }));
    await userEvent.click(screen.getByRole('button', { name: 'Mark as not a real problem' }));
    expect(dismissal.dismiss.mutateAsync).toHaveBeenCalledWith({ run_id: 'run_r1', finding_index: 2 });
    unmount();
    renderView();
    expect(screen.queryByRole('button', { name: 'Not a real problem' })).not.toBeInTheDocument();
  });

  it('shows a refusal and keeps the finding as it was', async () => {
    dismissal.dismiss.mutateAsync.mockRejectedValue(new Error('Only editors can do this'));
    renderView({ canEdit: true });
    await userEvent.click(screen.getByRole('button', { name: /Show these/ }));
    await userEvent.click(screen.getByRole('button', { name: 'Not a real problem' }));
    await userEvent.click(screen.getByRole('button', { name: 'Mark as not a real problem' }));
    expect(await screen.findByText(/That didn't go through/)).toBeInTheDocument();
    expect(screen.getByText(/the customer is charged twice/).closest('div')!.className).toContain('bg-danger/10');
  });
});

describe('story model', () => {
  it('attaches each finding to the review that raised it', () => {
    const entries = storyEntries(story());
    const review1 = entries.find((e) => e.kind === 'round' && e.round === 1)!;
    expect(review1.problems).toHaveLength(1);
    expect(review1.tone).toBe('problems');
    expect(entries.every((e) => e.sentence)).toBe(true);
  });

  it('folds only when there are at least two middle steps', () => {
    const entries = storyEntries(story());
    expect(foldEntries(entries.slice(0, 4)).middle).toHaveLength(0);
    const f = foldEntries(entries);
    expect([f.head.length, f.middle.length, f.tail.length]).toEqual([3, 3, 1]);
  });

  it('knows the status from the child, else only from what the story proves', () => {
    expect(storyStatus(story(), workLoops()[0].children[1])).toBe('ready');
    expect(storyStatus(story(), loops()[0].children[1])).toBe('out-of-budget');
    expect(storyStatus(story())).toBeNull();
    const stopped = { ...story(), trail: [...story().trail!, { kind: 'stopped' as const, outcome: null, commit: null, at: null, tokens: null }] };
    expect(storyStatus(stopped)).toBe('stopped');
  });
});

describe('public share', () => {
  it('renders the same page without app links, buttons or dollars', async () => {
    const { container } = render(
      <MemoryRouter>
        <main>
          <StoryPage story={publicStory()} projectId="" publicView titleLevel="h1" />
        </main>
      </MemoryRouter>,
    );
    expect(screen.getByRole('heading', { level: 1, name: 'Record token usage per run' })).toBeInTheDocument();
    expect(screen.queryByRole('link', { name: 'See the agent run' })).not.toBeInTheDocument();
    expect(container.textContent).not.toMatch(/\$\d/);
    expect(await axe(container)).toHaveNoViolations();
  });
});
