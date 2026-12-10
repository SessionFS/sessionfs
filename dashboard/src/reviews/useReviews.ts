import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { useAuth } from '../auth/AuthContext';
import type {
  CreateReviewRequestBody,
  ReviewRequestDetail,
  ReviewRequestPage,
  ReviewRunner,
} from '../api/client';

/**
 * Auto-reviewer P1 (tk_732a749b92d94ff4): personal review requests and the
 * runners that serve them. User keys only on the server.
 *
 *   POST /api/v1/projects/{id}/review-requests
 *   GET  /api/v1/me/review-requests
 *   GET  /api/v1/review-requests/{id}
 *   GET  /api/v1/me/review-runners
 *   POST /api/v1/me/review-runners/{id}/retire
 */

/** Statuses that will still change on their own. */
export const ACTIVE_REVIEW_STATUSES = new Set(['queued', 'claimed', 'running']);

export const REVIEW_POLL_MS = 5_000;

export function isActiveReviewStatus(status: string | undefined | null): boolean {
  return !!status && ACTIVE_REVIEW_STATUSES.has(status);
}

export function useReviewRequest(id: string | undefined) {
  const { auth } = useAuth();
  return useQuery<ReviewRequestDetail>({
    queryKey: ['review-request', id],
    queryFn: () => auth!.client.getReviewRequest(id!),
    enabled: !!auth && !!id,
    // Poll while a runner may still pick it up or finish it; stop once the
    // request reaches a terminal state.
    refetchInterval: (query) =>
      isActiveReviewStatus(query.state.data?.status) ? REVIEW_POLL_MS : false,
    retry: (count, err) => {
      const status = (err as { status?: number })?.status;
      if (status === 404 || status === 403) return false;
      return count < 2;
    },
  });
}

export function useMyReviewRequests(limit = 20) {
  const { auth } = useAuth();
  return useQuery<ReviewRequestPage>({
    queryKey: ['review-requests', 'mine', limit],
    queryFn: () => auth!.client.listMyReviewRequests({ limit }),
    enabled: !!auth,
    staleTime: 15_000,
  });
}

export function useCreateReviewRequest(projectId: string) {
  const { auth } = useAuth();
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (body: CreateReviewRequestBody) =>
      auth!.client.createReviewRequest(projectId, body),
    onSuccess: (data) => {
      qc.setQueryData(['review-request', data.id], data);
      void qc.invalidateQueries({ queryKey: ['review-requests'] });
    },
  });
}

export function useMyReviewRunners() {
  const { auth } = useAuth();
  return useQuery<ReviewRunner[]>({
    queryKey: ['review-runners'],
    queryFn: async () => (await auth!.client.listMyReviewRunners()).runners,
    enabled: !!auth,
    staleTime: 15_000,
  });
}

export function useRetireReviewRunner() {
  const { auth } = useAuth();
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (id: string) => auth!.client.retireReviewRunner(id),
    onSuccess: () => {
      void qc.invalidateQueries({ queryKey: ['review-runners'] });
    },
  });
}
