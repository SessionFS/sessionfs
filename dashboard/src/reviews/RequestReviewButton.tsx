import { useId, useMemo, useState, type FormEvent } from 'react';
import { useNavigate } from 'react-router-dom';
import type { Ticket } from '../api/client';
import { Alert, Button, Dialog, DialogFooter, DialogHeader, Select } from '../components/ui';
import { usePersonas } from '../hooks/usePersonas';
import { createErrorText } from './reviewModel';
import { useCreateReviewRequest } from './useReviews';

/** Statuses a review makes no sense for. */
const CLOSED_STATUSES = new Set(['cancelled', 'dismissed']);

export const DEFAULT_PROFILE = 'default';

/**
 * "Review" on the ticket detail: asks the viewer's own runner to review the
 * ticket's linked pull request. The ticket response doesn't say whether a PR
 * is linked, so the server decides and the dialog explains its answer.
 */
export function RequestReviewButton({ projectId, ticket }: { projectId: string; ticket: Pick<Ticket, 'id' | 'status'> }) {
  const [open, setOpen] = useState(false);
  const closed = CLOSED_STATUSES.has(ticket.status);
  return (
    <>
      <Button
        size="sm"
        variant="secondary"
        disabled={closed}
        disabledReason={closed ? "This ticket is closed, so there's nothing to review." : undefined}
        onClick={() => setOpen(true)}
      >
        Review
      </Button>
      {open && <RequestReviewDialog projectId={projectId} ticketId={ticket.id} onClose={() => setOpen(false)} />}
    </>
  );
}

export function RequestReviewDialog({
  projectId,
  ticketId,
  onClose,
}: {
  projectId: string;
  ticketId: string;
  onClose: () => void;
}) {
  const titleId = useId();
  const navigate = useNavigate();
  const personas = usePersonas(projectId);
  const create = useCreateReviewRequest(projectId);
  const [profile, setProfile] = useState(DEFAULT_PROFILE);

  const options = useMemo(() => {
    const active = (personas.data ?? []).filter((p) => p.is_active);
    return [
      { value: DEFAULT_PROFILE, label: 'Standard reviewer' },
      ...active.map((p) => ({ value: p.name, label: p.role ? `${p.name} (${p.role})` : p.name })),
    ];
  }, [personas.data]);

  async function submit(e: FormEvent) {
    e.preventDefault();
    if (create.isPending || !profile) return;
    try {
      const r = await create.mutateAsync({ profile, ticket_id: ticketId });
      onClose();
      navigate(`/review-requests/${encodeURIComponent(r.id)}`);
    } catch {
      // Shown below from create.error.
    }
  }

  return (
    <Dialog open onClose={() => !create.isPending && onClose()} titleId={titleId} className="max-w-md">
      <DialogHeader titleId={titleId}>Ask for a review</DialogHeader>
      <form onSubmit={(e) => void submit(e)} className="space-y-4 text-sm">
        <p className="text-text-secondary">
          Your own runner reviews this ticket's pull request at its latest commit. The code stays on your machine;
          only the findings come back here.
        </p>
        <Select
          id={`${titleId}-reviewer`}
          title="Reviewer"
          value={profile}
          onValueChange={setProfile}
          options={options}
          disabled={create.isPending}
          hint={
            personas.isLoading
              ? 'Loading this project’s agents…'
              : 'The standard reviewer uses built-in instructions. An agent uses the instructions written for it.'
          }
        />
        {create.isError && (
          <Alert variant="danger">{createErrorText(create.error)}</Alert>
        )}
        <DialogFooter>
          <Button type="button" variant="ghost" onClick={onClose} disabled={create.isPending}>
            Cancel
          </Button>
          <Button
            type="submit"
            loading={create.isPending}
            disabled={!profile}
            disabledReason={!profile ? 'Pick a reviewer first.' : undefined}
          >
            Start review
          </Button>
        </DialogFooter>
      </form>
    </Dialog>
  );
}
