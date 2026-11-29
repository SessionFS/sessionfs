import { useMemo } from 'react';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { useAuth } from '../auth/AuthContext';
import { createReviewLoopApi, type LoopCreateBody } from '../api/reviewLoop';

/**
 * What the Review Loop first visit and the Start a loop dialog read: the
 * caller's review runners, the org's trusted reviewers, and whether this
 * caller sees dollars. HTTP polling only (no websockets).
 */
function useApi() {
  const { auth } = useAuth();
  const api = useMemo(
    () => (auth ? createReviewLoopApi(auth.baseUrl, auth.apiKey) : null),
    [auth],
  );
  return { api, enabled: !!api };
}

/** My review runners. `pollMs` polls while waiting for a check-in. */
export function useMyRunners(pollMs: number | false = false) {
  const { api, enabled } = useApi();
  return useQuery({
    queryKey: ['reviewRunners'],
    queryFn: () => api!.listMyRunners(),
    enabled,
    staleTime: 15_000,
    refetchInterval: pollMs,
    retry: false,
  });
}

/** The trusted list is readable by org owners/admins only, so a miss is
 *  "unavailable", not an error to show. */
export function useTrustedReviewers(orgId: string | null | undefined) {
  const { api, enabled } = useApi();
  return useQuery({
    queryKey: ['trustedReviewers', orgId],
    queryFn: () => api!.listTrustedReviewers(orgId!),
    enabled: enabled && !!orgId,
    staleTime: 60_000,
    retry: false,
  });
}

/** Trusted reviewer names for a project; every project member may read them. */
export function useTrustedReviewerNames(projectId: string | undefined) {
  const { api, enabled } = useApi();
  return useQuery({
    queryKey: ['trustedReviewerNames', projectId],
    queryFn: () => api!.listTrustedReviewerNames(projectId!),
    enabled: enabled && !!projectId,
    staleTime: 60_000,
    retry: false,
  });
}

/** Whether this caller sees dollars on this project. The spend rollup
 *  carries `cost_usd` only for dollar-visible callers (org owners/admins, the
 *  personal-project owner), even when nothing has been spent. */
export function useDollarsVisible(projectId: string | undefined) {
  const { api, enabled } = useApi();
  const q = useQuery({
    queryKey: ['loopSpendVisibility', projectId],
    queryFn: () => api!.getSpend(projectId!, 'role'),
    enabled: enabled && !!projectId,
    staleTime: 5 * 60_000,
    retry: false,
  });
  return { dollars: q.data ? q.data.totals.cost_usd !== undefined : false, isLoading: q.isLoading };
}

export function useStartLoop(projectId: string) {
  const { api } = useApi();
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (body: LoopCreateBody) => api!.startLoop(projectId, body),
    onSuccess: () => {
      void qc.invalidateQueries({ queryKey: ['loops', projectId] });
      void qc.invalidateQueries({ queryKey: ['tickets', projectId] });
    },
  });
}
