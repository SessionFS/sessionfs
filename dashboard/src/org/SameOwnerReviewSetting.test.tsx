import { screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import SameOwnerReviewSetting from './SameOwnerReviewSetting';
import { ORG, authState, makeClient, renderWith, stubFetch, toast } from './groups/groupTestHarness';

vi.mock('../auth/AuthContext', async () => (await import('./groups/groupTestHarness')).authModule);
vi.mock('../hooks/useToast', async () => (await import('./groups/groupTestHarness')).toastModule);

const SETTINGS = `/api/v1/orgs/${ORG}/settings`;

let puts: unknown[];
beforeEach(() => {
  authState.client = makeClient();
  toast.addToast.mockReset();
  puts = [];
  stubFetch({
    [SETTINGS]: (init?: RequestInit) => {
      const body = init?.body ? JSON.parse(String(init.body)) : {};
      if (init?.method === 'PUT') puts.push(body);
      return { ...body };
    },
  });
});
afterEach(() => vi.unstubAllGlobals());

describe('SameOwnerReviewSetting', () => {
  it('explains both states and what never counts', () => {
    renderWith(<SameOwnerReviewSetting orgId={ORG} enabled={false} canEdit />);
    expect(screen.getByRole('switch', { name: 'Allow same-owner review' })).toHaveAttribute('aria-checked', 'false');
    expect(screen.getByText(/someone other than the person whose agent did the work/)).toBeInTheDocument();
    expect(screen.getByText(/on a different model family/)).toBeInTheDocument();
    expect(screen.getByText(/never independent/)).toBeInTheDocument();
  });

  it('saves only that field', async () => {
    const user = userEvent.setup();
    renderWith(<SameOwnerReviewSetting orgId={ORG} enabled={false} canEdit />);
    await user.click(screen.getByRole('switch', { name: 'Allow same-owner review' }));
    await waitFor(() => expect(puts).toEqual([{ same_owner_review: true }]));
    await waitFor(() => expect(toast.addToast).toHaveBeenCalledWith('success', 'Same-owner review is on.'));
  });

  it('members can see it but not change it', () => {
    renderWith(<SameOwnerReviewSetting orgId={ORG} enabled canEdit={false} />);
    expect(screen.getByRole('switch', { name: 'Allow same-owner review' })).toBeDisabled();
    expect(screen.getByText(/Only org owners and admins can change this/)).toBeInTheDocument();
  });
});
