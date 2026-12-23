/**
 * Resolve the SessionFS API base URL for the current environment.
 *
 * Shared by the login page and the SSO callback so both target the same API
 * host (the dashboard is served from app.<domain>, the API from api.<domain>).
 */
/** The hosted dashboard's own origin and the only API it may call. */
export const HOSTED_DASHBOARD_HOST = 'app.sessionfs.dev';
export const HOSTED_API_URL = 'https://api.sessionfs.dev';

/**
 * True on the hosted dashboard (app.sessionfs.dev). Its Content Security
 * Policy only allows requests to the hosted API, so the dashboard never
 * offers a server URL choice there.
 */
export function isHostedDashboard(): boolean {
  return window.location.hostname === HOSTED_DASHBOARD_HOST;
}

export function resolveApiBaseUrl(): string {
  // 0. The hosted dashboard only ever talks to the hosted API.
  if (isHostedDashboard()) return HOSTED_API_URL;
  // 1. Build-time env var wins.
  if (import.meta.env.VITE_API_URL) return import.meta.env.VITE_API_URL as string;
  // 2. Local dev.
  if (window.location.hostname === 'localhost') return 'http://localhost:8000';
  // 3. Production: app.<domain> → api.<domain>.
  const host = window.location.hostname;
  if (host.startsWith('app.')) {
    return `${window.location.protocol}//api.${host.slice(4)}`;
  }
  // 4. Last resort — same origin (self-hosted single-host deploys).
  return window.location.origin;
}
