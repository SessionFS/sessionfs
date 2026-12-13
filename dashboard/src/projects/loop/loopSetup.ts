import { useState } from 'react';
import type { ProjectContext } from '../../api/client';
import type { ReviewRunner, TrustedReviewer, TrustedReviewerName } from '../../api/reviewLoop';
import { useMyRunners, useTrustedReviewerNames, useTrustedReviewers } from '../../hooks/useLoopSetup';
import { timeAgo } from './format';

/**
 * The Review Loop setup signals: a connected repository and a trusted
 * reviewer are required; a review runner that has checked in is optional.
 * The runner (`sfs runner`) only writes draft reviews a person accepts; a
 * loop's trusted verdicts come from a registered trusted reviewer credential,
 * so a team whose reviewer agent runs under a trusted key never needs one.
 * Every step is read from the real API; a signal we can't read counts as not
 * done and says why in a plain sentence.
 */

export type SetupKey = 'repo' | 'reviewer' | 'runner';
export interface SetupStep {
  key: SetupKey;
  done: boolean;
  /** Shown in place of the action once done. */
  doneText?: string;
  /** Why we can't tell, when the signal is unavailable. */
  unknown?: string;
  /** Not needed to start a loop. */
  optional?: boolean;
}
export interface SetupState {
  loading: boolean;
  steps: SetupStep[];
  /** Every required step is done (optional steps don't count). */
  complete: boolean;
  /** Personas on the trusted list for this project (empty when unknown). */
  trustedPersonas: string[];
  /** False when the trusted list can't be read by this caller. */
  trustedKnown: boolean;
  /** A runner of mine that has checked in for this project. */
  runner: ReviewRunner | null;
}

const ONLINE_MS = 10 * 60_000;

function displayRepo(remote: string): string {
  return remote.replace(/^(https?:\/\/)?(www\.)?github\.com\//, '');
}

export function connectedRepo(project: ProjectContext): string | null {
  const repos = project.repos ?? [];
  const linked = repos.filter((r) => r.verified && r.verification_method === 'github_app');
  const pick = linked.find((r) => r.is_primary) ?? linked[0];
  return pick ? displayRepo(pick.git_remote_normalized) : null;
}

export function trustedPersonasFor(project: ProjectContext, rows: TrustedReviewer[]): string[] {
  const names = new Set<string>();
  for (const r of rows) {
    if (!r.is_active || r.revoked_at) continue;
    const here = r.project_id === project.id || (r.project_id === null && !!project.org_id && r.org_id === project.org_id);
    if (here) names.add(r.reviewer_persona);
  }
  return [...names].sort((a, b) => a.localeCompare(b));
}

export function checkedInRunner(projectId: string, runners: ReviewRunner[]): ReviewRunner | null {
  const mine = runners.filter((r) => r.status === 'active' && r.last_seen_at && r.project_ids.includes(projectId));
  mine.sort((a, b) => Date.parse(b.last_seen_at!) - Date.parse(a.last_seen_at!));
  return mine[0] ?? null;
}

function trustedText(names: string[]): string {
  if (names.length === 1) return `${names[0]} is trusted`;
  if (names.length === 2) return `${names[0]} and ${names[1]} are trusted`;
  return `${names[0]} and ${names.length - 1} more are trusted`;
}

function runnerText(r: ReviewRunner, now: number): string {
  const seen = Date.parse(r.last_seen_at ?? '');
  if (!Number.isNaN(seen) && now - seen <= ONLINE_MS) return `Runner on ${r.name} is online`;
  return `Runner on ${r.name} checked in ${timeAgo(r.last_seen_at, now)}`;
}

type Q<T> = { data?: T; error?: unknown; isLoading: boolean };

export interface TrustedView {
  /** The trusted personas, or null when they can't be read. */
  personas: string[] | null;
  /** Why they can't be read, in a plain sentence. */
  unknown?: string;
  loading: boolean;
}

/**
 * The project's trusted reviewers: from the names route every project member
 * can read; only if that fails, from the org route (owners and admins).
 */
export function resolveTrusted(project: ProjectContext, names: Q<TrustedReviewerName[]> | undefined, admin: Q<TrustedReviewer[]>): TrustedView {
  if (names?.data) return { personas: [...new Set(names.data.map((n) => n.persona))].sort((a, b) => a.localeCompare(b)), loading: false };
  if (names?.isLoading) return { personas: null, loading: true };
  if (!project.org_id) {
    return { personas: null, loading: false, unknown: "The trusted list can't be read from here for a personal project yet, so this step can't be checked." };
  }
  if (admin.error) {
    return { personas: null, loading: false, unknown: "Only an org owner or admin can see the trusted list, so this step can't be checked for you. Ask one of them." };
  }
  if (admin.data) return { personas: trustedPersonasFor(project, admin.data), loading: false };
  return { personas: null, loading: admin.isLoading };
}

/** Derive the setup steps (two required, one optional) from what the APIs returned. Pure. */
export function deriveSetup(args: {
  project: ProjectContext;
  /** GET /projects/{id}/trusted-reviewer-names; absent = only the admin route. */
  names?: Q<TrustedReviewerName[]>;
  trusted: Q<TrustedReviewer[]>;
  runners: { data?: { runners: ReviewRunner[] }; error?: unknown; isLoading: boolean };
  now?: number;
}): SetupState {
  const { project, trusted, runners, names } = args;
  const now = args.now ?? Date.now();
  const repo = connectedRepo(project);
  const repoStep: SetupStep = repo ? { key: 'repo', done: true, doneText: `${repo} connected` } : { key: 'repo', done: false };

  const view = resolveTrusted(project, names, trusted);
  const trustedPersonas = view.personas ?? [];
  const trustedKnown = view.personas !== null;
  const reviewerStep: SetupStep = trustedPersonas.length
    ? { key: 'reviewer', done: true, doneText: trustedText(trustedPersonas) }
    : { key: 'reviewer', done: false, ...(view.unknown ? { unknown: view.unknown } : {}) };

  let runner: ReviewRunner | null = null;
  let runnerStep: SetupStep;
  if (runners.error) {
    runnerStep = { key: 'runner', done: false, optional: true, unknown: "Your runners couldn't be checked just now." };
  } else {
    runner = runners.data ? checkedInRunner(project.id, runners.data.runners) : null;
    runnerStep = runner
      ? { key: 'runner', done: true, optional: true, doneText: runnerText(runner, now) }
      : { key: 'runner', done: false, optional: true };
  }

  const steps = [repoStep, reviewerStep, runnerStep];
  const loading = view.loading || runners.isLoading;
  const complete = steps.every((s) => s.optional || s.done);
  return { loading, steps, complete, trustedPersonas, trustedKnown, runner };
}

/** Reads the setup signals. `waiting` polls for a runner check-in. */
export function useLoopSetup(project: ProjectContext, waiting = false): SetupState {
  const names = useTrustedReviewerNames(project.id);
  // The admin route only as a fallback when the names route fails.
  const trusted = useTrustedReviewers(names.error ? project.org_id : null);
  const runners = useMyRunners(waiting ? 5_000 : false);
  return deriveSetup({ project, names, trusted, runners });
}

export function runnerCommand(projectId: string): string {
  return `sfs runner start --project ${projectId}`;
}

/** Keeps the first visit up once it has been shown, so finishing the last
 *  step reads "All set" with the start button rather than the page jumping. */
export function useStickyFirstVisit(show: boolean): boolean {
  const [stuck, setStuck] = useState(false);
  if (show && !stuck) setStuck(true);
  return show || stuck;
}
