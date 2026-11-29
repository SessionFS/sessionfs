import { useMemo } from 'react';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { useAuth } from '../auth/AuthContext';
import { createReviewLoopApi, type ChecklistPatch, type LoopBudgetPatch, type Range, type ShareTarget } from '../api/reviewLoop';

/**
 * Review Loop reads. Light polling only (no websockets): the board refreshes
 * every 30 s while open, the slower rollups every 2 min.
 */
function useApi() {
  const { auth } = useAuth();
  const api = useMemo(
    () => (auth ? createReviewLoopApi(auth.baseUrl, auth.apiKey) : null),
    [auth],
  );
  return { api, enabled: !!api };
}

export function useLoops(projectId: string | undefined) {
  const { api, enabled } = useApi();
  return useQuery({
    queryKey: ['loops', projectId],
    queryFn: () => api!.listLoops(projectId!),
    enabled: enabled && !!projectId,
    staleTime: 15_000,
    refetchInterval: 30_000,
  });
}

export function useLoopInsights(projectId: string | undefined, range: Range = {}) {
  const { api, enabled } = useApi();
  return useQuery({
    queryKey: ['loopInsights', projectId, range.from ?? null, range.to ?? null],
    queryFn: () => api!.getInsights(projectId!, range),
    enabled: enabled && !!projectId,
    staleTime: 60_000,
    refetchInterval: 120_000,
  });
}

/** Project spend for a period (dollars only for dollar-visible callers). */
export function useProjectSpend(projectId: string | undefined, range: Range = {}) {
  const { api, enabled } = useApi();
  return useQuery({
    queryKey: ['loopSpend', projectId, range.from ?? null, range.to ?? null],
    queryFn: () => api!.getSpend(projectId!, 'role', range),
    enabled: enabled && !!projectId,
    staleTime: 60_000,
  });
}

export function useStory(projectId: string | undefined, ticketId: string | null) {
  const { api, enabled } = useApi();
  return useQuery({
    queryKey: ['loopStory', projectId, ticketId],
    queryFn: () => api!.getStory(projectId!, ticketId!),
    enabled: enabled && !!projectId && !!ticketId,
    staleTime: 15_000,
    refetchInterval: 30_000,
  });
}

export function useReleases(projectId: string | undefined) {
  const { api, enabled } = useApi();
  return useQuery({
    queryKey: ['loopReleases', projectId],
    queryFn: () => api!.listReleases(projectId!),
    enabled: enabled && !!projectId,
    staleTime: 60_000,
  });
}

/** `selection` is a release version, or `month:YYYY-MM` for the monthly report. */
export function useShipReport(projectId: string | undefined, selection: string | null) {
  const { api, enabled } = useApi();
  return useQuery({
    queryKey: ['loopShipReport', projectId, selection],
    queryFn: () =>
      selection!.startsWith('month:')
        ? api!.getMonthlyShipReport(projectId!, selection!.slice(6))
        : api!.getShipReport(projectId!, selection!),
    enabled: enabled && !!projectId && !!selection,
    staleTime: 60_000,
  });
}

export function useTicketSpend(projectId: string | undefined, ticketId: string | null) {
  const { api, enabled } = useApi();
  return useQuery({
    queryKey: ['loopTicketSpend', projectId, ticketId],
    queryFn: () => api!.getTicketSpend(projectId!, ticketId!),
    enabled: enabled && !!projectId && !!ticketId,
    staleTime: 60_000,
  });
}

export function useChecklist(projectId: string | undefined) {
  const { api, enabled } = useApi();
  return useQuery({
    queryKey: ['loopChecklist', projectId],
    queryFn: () => api!.listChecklist(projectId!),
    enabled: enabled && !!projectId,
    staleTime: 30_000,
  });
}

/** Loop writes refresh the board; checklist writes refresh the list and the rollups. */
export function useUpdateLoop(projectId: string) {
  const { api } = useApi();
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (v: { loopId: string; body: LoopBudgetPatch }) => api!.updateLoop(projectId, v.loopId, v.body),
    onSuccess: () => void qc.invalidateQueries({ queryKey: ['loops', projectId] }),
  });
}

export function useCloseLoopItem(projectId: string) {
  const { api } = useApi();
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (v: { loopId: string; ticketId: string }) => api!.closeLoopItem(projectId, v.loopId, v.ticketId),
    onSuccess: () => void qc.invalidateQueries({ queryKey: ['loops', projectId] }),
  });
}

/** Stop a loop item (people only); the ticket and branch are kept. */
export function useStopLoopItem(projectId: string) {
  const { api } = useApi();
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (v: { loopId: string; ticketId: string }) => api!.stopLoopItem(projectId, v.loopId, v.ticketId),
    onSuccess: () => void qc.invalidateQueries({ queryKey: ['loops', projectId] }),
  });
}

/** Undo a stop: the item goes back to where it was. */
export function useResumeLoopItem(projectId: string) {
  const { api } = useApi();
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (v: { loopId: string; ticketId: string }) => api!.resumeLoopItem(projectId, v.loopId, v.ticketId),
    onSuccess: () => void qc.invalidateQueries({ queryKey: ['loops', projectId] }),
  });
}

/** "Keep going" on a no-progress warning, and its Undo. */
export function useKeepGoing(projectId: string) {
  const { api } = useApi();
  const qc = useQueryClient();
  return useMutation({
    mutationFn: async (v: { loopId: string; ticketId: string; undo?: boolean }): Promise<void> => {
      if (v.undo) await api!.undoKeepGoing(projectId, v.loopId, v.ticketId);
      else await api!.keepGoing(projectId, v.loopId, v.ticketId);
    },
    onSuccess: () => void qc.invalidateQueries({ queryKey: ['loops', projectId] }),
  });
}

function useChecklistInvalidate(projectId: string) {
  const qc = useQueryClient();
  return () => {
    void qc.invalidateQueries({ queryKey: ['loopChecklist', projectId] });
    void qc.invalidateQueries({ queryKey: ['loopInsights', projectId] });
  };
}

export function useSeedChecklist(projectId: string) {
  const { api } = useApi();
  const done = useChecklistInvalidate(projectId);
  return useMutation({ mutationFn: () => api!.seedChecklist(projectId), onSuccess: done });
}

export function usePatchChecklistItem(projectId: string) {
  const { api } = useApi();
  const done = useChecklistInvalidate(projectId);
  return useMutation({
    mutationFn: (v: { itemId: string } & ChecklistPatch) => {
      const { itemId, ...body } = v;
      return api!.patchChecklistItem(projectId, itemId, body);
    },
    onSuccess: done,
  });
}

/** "Not useful" on a suggestion, and its Undo. */
export function useDeclineChecklistItem(projectId: string) {
  const { api } = useApi();
  const done = useChecklistInvalidate(projectId);
  return useMutation({
    mutationFn: (v: { itemId: string; undo?: boolean }) =>
      v.undo ? api!.restoreChecklistItem(projectId, v.itemId) : api!.declineChecklistItem(projectId, v.itemId),
    onSuccess: done,
  });
}

/** Mark a review finding as not a real problem, and its Undo. */
export function useDismissFinding(projectId: string, ticketId: string) {
  const { api } = useApi();
  const qc = useQueryClient();
  const done = () => {
    void qc.invalidateQueries({ queryKey: ['loopStory', projectId, ticketId] });
    void qc.invalidateQueries({ queryKey: ['loopInsights', projectId] });
  };
  return {
    dismiss: useMutation({
      mutationFn: (v: { run_id: string; finding_index: number; reason?: string }) => api!.dismissFinding(projectId, ticketId, v),
      onSuccess: done,
    }),
    undo: useMutation({
      mutationFn: (dismissalId: string) => api!.undoFindingDismissal(projectId, ticketId, dismissalId),
      onSuccess: done,
    }),
  };
}

/** Sidebar badge: lightly polled, like the notification bell. */
export function useNeedsYouCount() {
  const { api, enabled } = useApi();
  return useQuery({
    queryKey: ['loopNeedsYouCount'],
    queryFn: () => api!.getNeedsYouCount(),
    enabled,
    staleTime: 30_000,
    refetchInterval: 60_000,
  });
}

export function useNeedsYouItems() {
  const { api, enabled } = useApi();
  return useQuery({
    queryKey: ['loopNeedsYou'],
    queryFn: () => api!.getNeedsYou(),
    enabled,
    staleTime: 15_000,
    refetchInterval: 60_000,
  });
}

export function useShareLinks(projectId: string | undefined, enabledFlag = true) {
  const { api, enabled } = useApi();
  return useQuery({
    queryKey: ['loopShareLinks', projectId],
    queryFn: () => api!.listShareLinks(projectId!),
    enabled: enabled && !!projectId && enabledFlag,
  });
}

export function useCreateShareLink(projectId: string) {
  const { api } = useApi();
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (v: { target: ShareTarget; expiresDays: number }) =>
      api!.createShareLink(projectId, v.target, v.expiresDays),
    onSuccess: () => void qc.invalidateQueries({ queryKey: ['loopShareLinks', projectId] }),
  });
}

export function useRevokeShareLink(projectId: string) {
  const { api } = useApi();
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (linkId: string) => api!.revokeShareLink(projectId, linkId),
    onSuccess: () => void qc.invalidateQueries({ queryKey: ['loopShareLinks', projectId] }),
  });
}
