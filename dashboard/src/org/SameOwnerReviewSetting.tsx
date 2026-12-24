import { Alert, Switch } from '../components/ui';
import { useToast } from '../hooks/useToast';
import { errorMessage } from '../utils/errorMessage';
import { useUpdateOrgSettings } from './useOrgSettings';

interface SameOwnerReviewSettingProps {
  orgId: string;
  /** Current value from GET /orgs/{org}/settings. */
  enabled: boolean;
  /** Org owner/admin. */
  canEdit: boolean;
}

/**
 * Org settings → "Same-owner review". When on, a person can build with one
 * model and have a trusted reviewer key on a different model family pass the
 * review, instead of needing a second person's key. Such reviews are always
 * labelled "same owner", never independent. Off by default for organizations.
 */
export default function SameOwnerReviewSetting({ orgId, enabled, canEdit }: SameOwnerReviewSettingProps) {
  const update = useUpdateOrgSettings(orgId);
  const { addToast } = useToast();

  return (
    <section aria-labelledby="org-same-owner-heading" className="mt-8">
      <h3 id="org-same-owner-heading">Same-owner review</h3>
      <div className="mt-2 flex flex-col gap-3 rounded-lg border border-border bg-bg-primary p-4">
        <Switch
          checked={enabled}
          onChange={(next) => {
            update.mutate(
              { same_owner_review: next },
              {
                onSuccess: () =>
                  addToast(
                    'success',
                    next ? 'Same-owner review is on.' : 'Reviews must come from someone else again.',
                  ),
              },
            );
          }}
          disabled={!canEdit || update.isPending}
          label="Allow same-owner review"
          aria-describedby="org-same-owner-help"
        />
        <div id="org-same-owner-help" className="space-y-1.5 text-sm text-text-secondary">
          <p>
            <strong className="font-medium text-text-primary">Off:</strong> a review only counts when the reviewer is
            someone other than the person whose agent did the work.
          </p>
          <p>
            <strong className="font-medium text-text-primary">On:</strong> a member can build with one model and have a
            trusted reviewer key of theirs, on a different model family, pass the review. For example, work done with
            Claude can be reviewed by GPT or Gemini. The same key, the same model family, an unrecorded model or a
            person reviewing their own work never counts. These reviews are marked “same owner”, never independent.
          </p>
        </div>
        <p className="text-xs text-text-tertiary">
          Currently <strong className="font-medium text-text-secondary">{enabled ? 'on' : 'off'}</strong>.
          {!canEdit && ' Only org owners and admins can change this.'}
        </p>
        {update.isError && (
          <Alert variant="danger">Couldn’t change same-owner review: {errorMessage(update.error)}</Alert>
        )}
      </div>
    </section>
  );
}
