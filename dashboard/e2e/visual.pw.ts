import { expect, test, type Page } from '@playwright/test';
import { appendFileSync } from 'node:fs';
import { createRequire } from 'node:module';
import { join } from 'node:path';
import { mockApi } from './fixtures/mock-api';
import { fyCaughtUpFeed, fyLongFeed, fyLoops, FY_PROJECT } from '../src/foryou/fixtures';
import {
  agentRuns,
  GROUP_ID,
  CHAT_ID,
  GROUP_MEETING_ID,
  MEETING_ID,
  LINKED_TICKET_ID,
  linkedTicket,
  linkedTicketJiraLink,
  ORG_ID,
  PROJECT_ID,
  REMINDER_ID,
  APPROVAL_ID,
  reminderDone,
  confluenceDriftError,
  CONTACT_ID,
  EMPTY_SESSION_ID,
  SESSION_ID,
  contactRef,
  meetingDetail,
  confluenceLink,
  confluencePreview,
  jiraConnection,
  jiraHealth,
  jiraProjectPage,
  me,
  orgHelperSettingsMember,
  orgInfo,
  effectiveAssignments,
  projectGroupDetail,
  projects,
  skillRegistries,
  tickets,
  ticketsRich,
} from './fixtures/data';
import * as loop from '../src/projects/loop/fixtures';
import { workflowLoop } from '../src/projects/workflows/fixtures';

const overdueTickets = tickets.filter(
  (t) => t.due_date && t.due_date < '2026-10-20' && !['done', 'closed', 'cancelled'].includes(t.status),
);

const require = createRequire(import.meta.url);
const AXE_PATH = require.resolve('axe-core/axe.min.js');

const OUT = process.env.SFS_VISUAL_OUT!;
const PORT = process.env.SFS_VISUAL_PORT!;
const BASE_URL = `http://127.0.0.1:${PORT}`;

// Obviously fake: the API is fully intercepted, nothing here is a credential.
const FAKE_KEY = 'sk_sfs_FAKE_VISUAL_TEST_KEY_0000000000';

// Project pages are routed by id (a legacy remote URL redirects to it).
const PROJECT = PROJECT_ID;

interface Scenario {
  name: string;
  path: string;
  /** Interaction to run after load and before the screenshot (e.g. open a menu). */
  prepare?: (page: Page) => Promise<void>;
  /** Extra API overrides, registered after the shared mocks so they win. */
  mock?: (page: Page) => Promise<void>;
  /** Load state to wait for before capture (a loading state can't wait for network idle). */
  waitUntil?: 'load' | 'networkidle';
}

const fulfillJson = (status: number, body: unknown) => ({
  status,
  contentType: 'application/json',
  body: JSON.stringify(body),
});

const PAGES: Scenario[] = [
  { name: 'sessions', path: '/sessions' },
  { name: 'projects', path: '/projects' },
  { name: 'project-overview', path: `/projects/${PROJECT}` },
  { name: 'project-knowledge', path: `/projects/${PROJECT}?tab=knowledge` },
  { name: 'project-work', path: `/projects/${PROJECT}?tab=work` },
  { name: 'project-rules-skills', path: `/projects/${PROJECT}?tab=config` },
  { name: 'project-settings', path: `/projects/${PROJECT}?tab=settings` },
  { name: 'handoffs', path: '/handoffs' },
  { name: 'ticket-inbox', path: '/inbox' },
  { name: 'reminders', path: '/reminders' },
  {
    name: 'reminders-done-tab',
    path: '/reminders',
    mock: async (page) => {
      await page.route(
        (u) => u.pathname === '/api/v1/me/reminders' && u.searchParams.get('status') === 'done',
        (route) => route.fulfill(fulfillJson(200, { items: [reminderDone], next_cursor: null })),
      );
    },
    prepare: async (page) => {
      await page.getByRole('tab', { name: 'Done' }).click();
      await page.getByText('Send the signed order form').waitFor();
    },
  },
  { name: 'approvals-queue', path: '/approvals' },
  { name: 'approval-request-drawer', path: `/approvals?request=${APPROVAL_ID}` },
  { name: 'approval-policies', path: '/settings/organization?tab=governance' },
  {
    name: 'approval-log',
    path: '/settings/organization?tab=governance',
    prepare: async (page) => {
      await page.getByRole('tab', { name: 'Approval log' }).click();
      await page.getByText('Checked the token handling').waitFor();
    },
  },
  {
    name: 'org-workflow-templates',
    path: '/settings/organization?tab=governance',
    prepare: async (page) => {
      await page.getByRole('tab', { name: 'Workflow templates' }).click();
      await page.getByRole('button', { name: 'New template' }).waitFor();
    },
  },
  { name: 'reminder-drawer', path: `/reminders?reminder=${REMINDER_ID}` },
  {
    name: 'reminder-snooze-menu',
    path: `/reminders?reminder=${REMINDER_ID}`,
    prepare: async (page) => {
      await page.getByRole('dialog').getByRole('button', { name: 'Snooze' }).click();
      await page.getByRole('menu', { name: 'Snooze options' }).waitFor();
    },
  },
  {
    name: 'reminder-add-dialog',
    path: '/reminders',
    prepare: async (page) => {
      await page.getByRole('button', { name: 'Add reminder' }).click();
      await page.getByRole('dialog', { name: 'Add reminder' }).waitFor();
    },
  },
  { name: 'invites', path: '/invites' },
  { name: 'transfers', path: '/transfers' },
  { name: 'marketplace', path: '/marketplace' },
  { name: 'org-members', path: '/settings/organization?tab=members' },
  { name: 'org-security', path: '/settings/organization?tab=security' },
  { name: 'org-groups', path: '/settings/organization?tab=groups' },
  { name: 'org-policies', path: '/settings/organization?tab=policies' },
  { name: 'group-detail', path: `/settings/organization/groups/${GROUP_ID}?org=${ORG_ID}` },
  { name: 'settings-account', path: '/settings/account' },
  { name: 'settings-preferences', path: '/settings/preferences' },
  { name: 'settings-integrations', path: '/settings/integrations' },
  { name: 'settings-data-protection', path: '/settings/data-protection' },
  { name: 'settings-sync', path: '/settings/sync' },
  { name: 'settings-review-runners', path: '/settings/review-runners' },
  { name: 'review-request', path: '/review-requests/rr_fixture01' },
  { name: 'review-request-queued', path: '/review-requests/rr_fixture02' },
  { name: 'review-request-incomplete', path: '/review-requests/rr_fixture03' },
  { name: 'help', path: '/help' },
  { name: 'billing', path: '/settings/billing' },
];

const THEMES = ['dark', 'light'] as const;
const WIDTHS = [375, 768, 1280];

// The shared top bar at every width the sidebar changes it, expanded and
// collapsed. The centred tagline must never run into the actions.
const assertTaglineClear = async (page: Page) => {
  const header = page.locator('header').first();
  const tagline = header.getByText('Memory Layer For AI Agents');
  const inbox = header.getByRole('button', { name: /^Inbox/ });
  const actions = await inbox.locator('xpath=..').boundingBox();
  if (!actions) throw new Error('top bar actions not rendered');
  if (!(await tagline.isVisible())) return;
  const t = await tagline.boundingBox();
  if (t && t.x + t.width > actions.x - 8) {
    throw new Error(`tagline (right=${Math.round(t.x + t.width)}) overlaps the actions (left=${Math.round(actions.x)})`);
  }
};
const SHELL_SCENARIOS: Scenario[] = [
  { name: 'shell-topbar', path: '/', prepare: assertTaglineClear },
  {
    name: 'shell-topbar-collapsed',
    path: '/',
    mock: async (page) => {
      await page.addInitScript(() => {
        try {
          localStorage.setItem('sfs-sidebar-collapsed', 'true');
        } catch {
          /* storage unavailable */
        }
      });
    },
    prepare: assertTaglineClear,
  },
];
const SHELL_WIDTHS = [375, 768, 900, 1024, 1280];

// Open-overlay scenarios, captured at a phone and a wide desktop width.
const OVERLAY_SCENARIOS: Scenario[] = [
  {
    name: 'sessions-model-filter',
    path: '/sessions?model=gpt-5&model=retired-model-x',
    prepare: async (page) => {
      await page.getByRole('button', { name: 'Filter by model' }).click();
      await page.getByRole('dialog', { name: 'Filter by model' }).waitFor();
    },
  },
  {
    name: 'help-tools-expanded',
    path: '/help',
    prepare: async (page) => {
      await page.getByRole('button', { name: 'Expand all' }).click();
      await page.getByRole('button', { name: 'Collapse all' }).waitFor();
    },
  },
];
const OVERLAY_WIDTHS = [390, 1440];

// Glossary terms and icon-button tooltips, open. The bubble is fixed to the
// viewport, so these also prove it stays inside the screen on a phone.
const TOOLTIP_SCENARIOS: Scenario[] = [
  {
    name: 'tooltip-term-knowledge',
    path: `/projects/${PROJECT}?tab=knowledge`,
    prepare: async (page) => {
      await page.locator('[data-term="kb-claim"] > button').first().click();
      await page.getByRole('link', { name: /Learn more about Claim/ }).waitFor();
    },
  },
  {
    name: 'tooltip-term-review-loops',
    path: '/review-loops',
    prepare: async (page) => {
      await page.locator('[data-term="needs-human"] > button').first().click();
      await page.getByRole('link', { name: /Learn more about Needs a person/ }).waitFor();
    },
  },
  {
    name: 'tooltip-icon-button',
    path: '/sessions',
    prepare: async (page) => {
      await page.keyboard.press('Tab');
      await page.getByRole('button', { name: 'Grid view' }).focus();
      await page.getByRole('tooltip').waitFor();
    },
  },
];

// "Test connection" on the personal judge key form: a success and an error.
const judgeTestScenario = (name: string, result: Record<string, unknown>, waitFor: string): Scenario => ({
  name,
  path: '/settings/data-protection',
  mock: async (page) => {
    await page.route(
      (u) => u.pathname === '/api/v1/settings/judge',
      (route) =>
        route.fulfill(
          fulfillJson(200, { provider: 'deepseek', model: 'deepseek-v4-pro', key_set: true, base_url: null }),
        ),
    );
    await page.route(
      (u) => u.pathname === '/api/v1/settings/judge/test',
      (route) => route.fulfill(fulfillJson(200, result)),
    );
  },
  prepare: async (page) => {
    await page.getByRole('button', { name: 'Test connection' }).click();
    await page.getByText(waitFor).waitFor();
  },
});

const JUDGE_TEST_SCENARIOS: Scenario[] = [
  judgeTestScenario(
    'judge-test-success',
    {
      ok: true,
      code: 'ok',
      message: 'Connected to api.deepseek.com · deepseek-v4-pro',
      provider: 'deepseek',
      model: 'deepseek-v4-pro',
      endpoint_host: 'api.deepseek.com',
      latency_ms: 420,
    },
    'Connection works',
  ),
  judgeTestScenario(
    'judge-test-error',
    {
      ok: false,
      code: 'endpoint_not_api',
      message:
        "This address doesn't accept chat requests. platform.deepseek.com is DeepSeek's web console, not its API. Use https://api.deepseek.com, or leave Base URL empty to use DeepSeek's API.",
      provider: 'deepseek',
      model: 'deepseek-v4-pro',
      endpoint_host: 'platform.deepseek.com',
      latency_ms: 310,
    },
    "This address isn't a chat API",
  ),
];

// Assistant (session helper) settings: org admin + member, personal, gated.
const ASSISTANT_SCENARIOS: Scenario[] = [
  { name: 'assistant-org-admin', path: '/settings/organization?tab=policies' },
  {
    name: 'assistant-org-admin-errors',
    path: '/settings/organization?tab=policies',
    mock: async (page) => {
      await page.route(
        (u) => u.pathname.endsWith('/helper-settings'),
        (route) =>
          route.request().method() === 'PUT'
            ? route.fulfill(
                fulfillJson(422, {
                  error: {
                    code: '422',
                    message: 'Validation error',
                    details: {
                      errors: [
                        {
                          loc: ['body', 'settings', 'max_output_tokens'],
                          msg: 'Input should be less than or equal to 32000',
                          type: 'less_than_equal',
                        },
                      ],
                    },
                  },
                }),
              )
            : route.fallback(),
      );
    },
    prepare: async (page) => {
      const field = page.getByRole('textbox', { name: 'Max output tokens', exact: true });
      await field.fill('32000');
      await page.getByLabel('Instructions for the assistant').fill('x'.repeat(4012));
      await page.getByRole('button', { name: 'Save changes' }).click();
      await page.getByText('Use at most 4,000 characters.').waitFor();
      await page.getByLabel('Instructions for the assistant').fill('Cite the newest session first.');
      await page.getByRole('button', { name: 'Save changes' }).click();
      await page.getByText('Must be less than or equal to 32000.').waitFor();
    },
  },
  {
    name: 'assistant-org-member',
    path: '/settings/organization?tab=policies',
    mock: async (page) => {
      await page.route(
        (u) =>
          u.pathname === '/api/v1/org' || u.pathname === '/api/v1/auth/me' || u.pathname.endsWith('/helper-settings'),
        (route) => {
          const p = new URL(route.request().url()).pathname;
          if (p === '/api/v1/org') return route.fulfill(fulfillJson(200, { ...orgInfo, current_user_role: 'member' }));
          if (p === '/api/v1/auth/me') return route.fulfill(fulfillJson(200, { ...me, org_role: 'member' }));
          return route.fulfill(fulfillJson(200, orgHelperSettingsMember));
        },
      );
    },
  },
  {
    name: 'assistant-org-member-budget',
    path: '/settings/organization?tab=policies',
    mock: async (page) => {
      await page.route(
        (u) =>
          u.pathname === '/api/v1/org' || u.pathname === '/api/v1/auth/me' || u.pathname.endsWith('/helper-settings'),
        (route) => {
          const p = new URL(route.request().url()).pathname;
          if (p === '/api/v1/org') return route.fulfill(fulfillJson(200, { ...orgInfo, current_user_role: 'member' }));
          if (p === '/api/v1/auth/me') return route.fulfill(fulfillJson(200, { ...me, org_role: 'member' }));
          return route.fulfill(fulfillJson(200, { ...orgHelperSettingsMember, budget_reached: true, budget_used_pct: 100 }));
        },
      );
    },
  },
  { name: 'assistant-settings', path: '/settings/assistant' },
  {
    name: 'assistant-settings-gated',
    path: '/settings/assistant',
    mock: async (page) => {
      await page.route(
        (u) => u.pathname === '/api/v1/settings/helper',
        (route) =>
          route.fulfill(
            fulfillJson(403, {
              error: {
                code: 'upgrade_required',
                message: "This feature requires the user's plan to be enterprise or above.",
                details: { feature: 'session_helper', required_tier: 'enterprise' },
              },
            }),
          ),
      );
    },
  },
];

// Org settings → Integrations → Jira → Add mapping (GitHub #103): both
// pickers open inside the dialog, with a large Jira site and many projects.
const manyOrgProjects = Array.from({ length: 24 }, (_, i) => ({
  ...projects[0],
  id: `proj_fixture_${String(i).padStart(2, '0')}`,
  name: `${['Billing', 'Checkout', 'Identity', 'Mobile', 'Payments', 'Search'][i % 6]} service ${i + 1}`,
  repos: [],
}));
const jiraMappingMocks = async (page: Page, orgProjects: unknown[] = manyOrgProjects) => {
  await page.route(
    (u) => u.pathname === '/api/v1/projects/' || u.pathname === '/api/v1/projects',
    (route) => route.fulfill(fulfillJson(200, orgProjects)),
  );
  await page.route(
    (u) => /\/integrations\/jira\/projects$/.test(u.pathname),
    (route) => {
      const url = new URL(route.request().url());
      const limit = Number(url.searchParams.get('limit') || 50);
      return route.fulfill(fulfillJson(200, jiraProjectPage(url.searchParams.get('q') || '', limit)));
    },
  );
};
const JIRA_MAPPINGS_PATH = '/settings/organization?tab=integrations&integration=jira&section=mappings';
const openAddMapping = async (page: Page) => {
  // The Confluence card has its own "Add mapping" button on the same tab.
  await page.getByRole('region', { name: 'Jira project mappings' }).getByRole('button', { name: 'Add mapping' }).click();
  await page.getByRole('dialog', { name: 'Add mapping' }).waitFor();
};

const JIRA_MAPPING_SCENARIOS: Scenario[] = [
  {
    name: 'jira-mapping-sessionfs-picker',
    path: JIRA_MAPPINGS_PATH,
    mock: (page) => jiraMappingMocks(page),
    prepare: async (page) => {
      await openAddMapping(page);
      await page.getByRole('button', { name: 'SessionFS project' }).click();
      await page.getByRole('listbox', { name: 'SessionFS project' }).waitFor();
    },
  },
  {
    name: 'jira-mapping-jira-picker',
    path: JIRA_MAPPINGS_PATH,
    mock: (page) => jiraMappingMocks(page),
    prepare: async (page) => {
      await openAddMapping(page);
      await page.getByRole('button', { name: 'Jira project' }).click();
      await page.getByText('Showing the first 50 projects — type to search').waitFor();
    },
  },
  {
    name: 'jira-mapping-jira-search',
    path: JIRA_MAPPINGS_PATH,
    mock: (page) => jiraMappingMocks(page),
    prepare: async (page) => {
      await openAddMapping(page);
      await page.getByRole('button', { name: 'Jira project' }).click();
      await page.getByRole('combobox', { name: 'Search jira project' }).fill('ai');
      // Wait for the server page to replace the unfiltered one.
      await page.getByRole('option', { name: 'AACD · Team AACD' }).waitFor({ state: 'detached' });
      await page.keyboard.press('ArrowDown');
    },
  },
  {
    name: 'jira-mapping-no-projects',
    path: JIRA_MAPPINGS_PATH,
    mock: (page) => jiraMappingMocks(page, []),
    prepare: async (page) => {
      await openAddMapping(page);
      await page.getByRole('button', { name: 'SessionFS project' }).click();
      await page.getByText('No projects in this organization yet — create one first').waitFor();
    },
  },
];

// Organization → Integrations: the overview rows, then each section of the
// Jira and Confluence detail views. Captured at phone, tablet and desktop.
const INTEGRATIONS = '/settings/organization?tab=integrations';
const JIRA_DETAIL = `${INTEGRATIONS}&integration=jira`;
const CONFLUENCE_DETAIL = `${INTEGRATIONS}&integration=confluence`;
const INTEGRATION_SCENARIOS: Scenario[] = [
  { name: 'org-integrations', path: INTEGRATIONS },
  {
    name: 'org-integrations-not-connected',
    path: INTEGRATIONS,
    mock: async (page) => {
      await page.route(
        (u) => /\/integrations\/(jira|confluence)$/.test(u.pathname),
        (route) => route.fulfill(fulfillJson(200, { connected: false, has_token: false })),
      );
    },
  },
  { name: 'org-jira-overview', path: JIRA_DETAIL },
  { name: 'org-jira-connection', path: `${JIRA_DETAIL}&section=connection` },
  {
    name: 'org-jira-connection-edit',
    path: `${JIRA_DETAIL}&section=connection`,
    prepare: async (page) => {
      await page.getByRole('button', { name: 'Edit connection' }).click();
      await page.getByLabel('API token').waitFor();
    },
  },
  {
    // "Detect fields": the agile-field inputs filled with what the site has, for review.
    name: 'org-jira-connection-detect',
    path: `${JIRA_DETAIL}&section=connection`,
    prepare: async (page) => {
      await page.getByRole('button', { name: 'Detect fields' }).click();
      await page.getByText(/Found sprint field customfield_10020/).waitFor();
    },
  },
  {
    // A hand-typed field id that fails the customfield_<n> check.
    name: 'org-jira-connection-field-error',
    path: `${JIRA_DETAIL}&section=connection`,
    prepare: async (page) => {
      const field = page.getByLabel('Sprint field ID');
      await field.fill('sprint');
      await field.blur();
      await page.getByText(/Use a Jira custom field id/).waitFor();
    },
  },
  {
    name: 'org-jira-not-connected',
    path: JIRA_DETAIL,
    mock: async (page) => {
      await page.route(
        (u) => /\/integrations\/jira$/.test(u.pathname),
        (route) => route.fulfill(fulfillJson(200, { connected: false, has_token: false })),
      );
    },
  },
  { name: 'org-jira-mappings', path: `${JIRA_DETAIL}&section=mappings` },
  { name: 'org-jira-templates', path: `${JIRA_DETAIL}&section=templates` },
  {
    name: 'org-jira-templates-builtins',
    path: `${JIRA_DETAIL}&section=templates`,
    prepare: async (page) => {
      await page.getByRole('button', { name: /built-in templates/ }).click();
      await page.getByText('Agile Standard').waitFor();
    },
  },
  { name: 'org-jira-sync', path: `${JIRA_DETAIL}&section=sync` },
  {
    name: 'org-jira-sync-off',
    path: `${JIRA_DETAIL}&section=sync`,
    mock: async (page) => {
      await page.route(
        (u) => /\/integrations\/jira$/.test(u.pathname),
        (route) => route.fulfill(fulfillJson(200, { ...jiraConnection, sync_status: false, sync_comments: 'off' })),
      );
    },
  },
  {
    name: 'org-jira-webhook-secret',
    path: `${JIRA_DETAIL}&section=sync`,
    mock: async (page) => {
      await page.route(
        (u) => /\/integrations\/jira\/webhook-secret$/.test(u.pathname),
        (route) =>
          route.fulfill(fulfillJson(200, { webhook_secret: 'whsec_FAKE_fixture_9f3a2c7d41e04b8b', webhook_secret_last4: '4b8b' })),
      );
    },
    prepare: async (page) => {
      await page.getByRole('button', { name: 'Rotate secret' }).click();
      await page.getByText(/It will not be shown again/).waitFor();
    },
  },
  { name: 'org-jira-activity', path: `${JIRA_DETAIL}&section=activity` },
  {
    name: 'org-jira-healthy',
    path: JIRA_DETAIL,
    mock: async (page) => {
      await page.route(
        (u) => /\/integrations\/jira\/health$/.test(u.pathname),
        (route) =>
          route.fulfill(
            fulfillJson(200, { ...jiraHealth, unmapped_project_count: 0, failed_sync_events_24h: 0 }),
          ),
      );
    },
  },
  { name: 'org-confluence-overview', path: CONFLUENCE_DETAIL },
  { name: 'org-confluence-connection', path: `${CONFLUENCE_DETAIL}&section=connection` },
  { name: 'org-confluence-mappings', path: `${CONFLUENCE_DETAIL}&section=mappings` },
];
const INTEGRATION_WIDTHS = [390, 768, 1440];

// Project groups (GitHub #101): dialogs, pickers, read-only and gated states.
const GROUP_PATH = `/settings/organization/groups/${GROUP_ID}?org=${ORG_ID}`;
const groupOrgProjects = async (page: Page) => {
  await page.route(
    (u) => u.pathname === '/api/v1/projects/' || u.pathname === '/api/v1/projects',
    (route) => route.fulfill(fulfillJson(200, [projects[0], ...manyOrgProjects.map((p) => ({ ...p, org_id: ORG_ID, can_edit: true }))])),
  );
};
const GROUP_SCENARIOS: Scenario[] = [
  {
    name: 'group-create-dialog',
    path: '/settings/organization?tab=groups',
    prepare: async (page) => {
      await page.getByRole('button', { name: 'New group' }).click();
      await page.getByRole('dialog', { name: 'New project group' }).waitFor();
      await page.getByRole('textbox', { name: 'Name' }).fill('Checkout & Payments — EU');
    },
  },
  {
    name: 'group-create-conflict',
    path: '/settings/organization?tab=groups',
    mock: async (page) => {
      await page.route(
        (u) => u.pathname === `/api/v1/orgs/${ORG_ID}/groups`,
        (route) =>
          route.request().method() === 'POST'
            ? route.fulfill(
                fulfillJson(409, {
                  error: { code: '409', message: "A project group with slug 'payments-platform' already exists in this org" },
                }),
              )
            : route.fallback(),
      );
    },
    prepare: async (page) => {
      await page.getByRole('button', { name: 'New group' }).click();
      await page.getByRole('textbox', { name: 'Name' }).fill('Payments platform');
      await page.getByRole('button', { name: 'Create group' }).click();
      await page.getByText('A group with that slug already exists').waitFor();
    },
  },
  {
    name: 'org-groups-upgrade',
    path: '/settings/organization?tab=groups',
    mock: async (page) => {
      await page.route(
        (u) => u.pathname === '/api/v1/org',
        (route) => route.fulfill(fulfillJson(200, { ...orgInfo, org: { ...orgInfo.org, tier: 'pro' } })),
      );
      await page.route(
        (u) => u.pathname === `/api/v1/orgs/${ORG_ID}/groups`,
        (route) => route.fulfill(fulfillJson(200, [])),
      );
    },
  },
  {
    name: 'org-groups-member-empty',
    path: '/settings/organization?tab=groups',
    mock: async (page) => {
      await page.route(
        (u) => u.pathname === '/api/v1/org' || u.pathname === `/api/v1/orgs/${ORG_ID}/groups`,
        (route) => {
          const p = new URL(route.request().url()).pathname;
          if (p === '/api/v1/org') return route.fulfill(fulfillJson(200, { ...orgInfo, current_user_role: 'member' }));
          return route.fulfill(fulfillJson(200, []));
        },
      );
    },
  },
  {
    name: 'group-add-project-picker',
    path: GROUP_PATH,
    mock: groupOrgProjects,
    prepare: async (page) => {
      await page.getByRole('button', { name: 'Add a project' }).click();
      await page.getByRole('listbox', { name: 'Add a project' }).waitFor();
    },
  },
  {
    name: 'group-grant-member-picker',
    path: GROUP_PATH,
    prepare: async (page) => {
      await page.getByRole('button', { name: 'Member', exact: true }).click();
      await page.getByRole('listbox', { name: 'Member' }).waitFor();
    },
  },
  {
    name: 'group-revoke-confirm',
    path: GROUP_PATH,
    prepare: async (page) => {
      await page.getByRole('button', { name: 'Revoke access for peer@example.test' }).click();
      await page.getByRole('dialog', { name: 'Revoke access' }).waitFor();
    },
  },
  {
    name: 'group-add-project-forbidden',
    path: GROUP_PATH,
    mock: async (page) => {
      await groupOrgProjects(page);
      await page.route(
        (u) => /\/groups\/[^/]+\/projects\/[^/]+$/.test(u.pathname),
        (route) =>
          route.fulfill(
            fulfillJson(403, { error: { code: 'project_edit_forbidden', message: 'You can read this project but not change it.' } }),
          ),
      );
    },
    prepare: async (page) => {
      await page.getByRole('button', { name: 'Add a project' }).click();
      await page.getByRole('option').first().click();
      await page.getByRole('button', { name: 'Add project' }).click();
      await page.getByText('You can only add projects you can edit').waitFor();
    },
  },
  {
    name: 'group-detail-reader',
    path: GROUP_PATH,
    mock: async (page) => {
      await page.route(
        (u) => u.pathname === '/api/v1/org' || u.pathname === `/api/v1/orgs/${ORG_ID}/groups/${GROUP_ID}`,
        (route) => {
          const p = new URL(route.request().url()).pathname;
          if (p === '/api/v1/org') return route.fulfill(fulfillJson(200, { ...orgInfo, current_user_role: 'member' }));
          return route.fulfill(fulfillJson(200, { ...projectGroupDetail, my_role: 'reader' }));
        },
      );
      await page.route(
        (u) => u.pathname === `/api/v1/orgs/${ORG_ID}/members`,
        (route) =>
          route.fulfill(
            fulfillJson(200, { org_id: ORG_ID, members: orgInfo.members, seats_used: 3, seats_limit: 50, current_user_role: 'member' }),
          ),
      );
    },
  },
  {
    name: 'group-detail-missing',
    path: `/settings/organization/groups/pg_gone?org=${ORG_ID}`,
    mock: async (page) => {
      await page.route(
        (u) => u.pathname === `/api/v1/orgs/${ORG_ID}/groups/pg_gone`,
        (route) => route.fulfill(fulfillJson(404, { error: { code: '404', message: 'Project group not found' } })),
      );
    },
  },
  {
    name: 'group-self-downgrade',
    path: GROUP_PATH,
    mock: async (page) => {
      await page.route(
        (u) => u.pathname === '/api/v1/org' || u.pathname === `/api/v1/orgs/${ORG_ID}/members`,
        (route) => {
          const p = new URL(route.request().url()).pathname;
          if (p === '/api/v1/org') return route.fulfill(fulfillJson(200, { ...orgInfo, current_user_role: 'member' }));
          return route.fulfill(
            fulfillJson(200, { org_id: ORG_ID, members: orgInfo.members, seats_used: 3, seats_limit: 50, current_user_role: 'member' }),
          );
        },
      );
    },
    prepare: async (page) => {
      await page.getByRole('button', { name: `Role for ${me.email}` }).click();
      await page.getByRole('option', { name: 'Reader' }).click();
      await page.getByRole('dialog', { name: 'Lower your own role?' }).waitFor();
    },
  },
  {
    name: 'group-org-admin-grant',
    path: GROUP_PATH,
    mock: async (page) => {
      await page.route(
        (u) => u.pathname === `/api/v1/orgs/${ORG_ID}/groups/${GROUP_ID}`,
        (route) =>
          route.fulfill(
            fulfillJson(200, {
              ...projectGroupDetail,
              members: projectGroupDetail.members.map((m) => (m.user_id === me.user_id ? { ...m, role: 'reader' } : m)),
            }),
          ),
      );
    },
  },
  {
    name: 'org-secondary-groups',
    path: '/settings/organization?org=org_fixture_other&tab=groups',
    mock: async (page) => {
      await page.route(
        (u) => u.pathname.startsWith('/api/v1/orgs/org_fixture_other/') || u.pathname === '/api/v1/orgs',
        (route) => {
          const p = new URL(route.request().url()).pathname;
          if (p === '/api/v1/orgs')
            return route.fulfill(fulfillJson(200, { orgs: [{ org_id: 'org_fixture_other', name: 'Globex Partners', role: 'admin' }] }));
          if (p.endsWith('/members'))
            return route.fulfill(
              fulfillJson(200, { org_id: 'org_fixture_other', members: orgInfo.members, seats_used: 3, seats_limit: 10, current_user_role: 'admin' }),
            );
          if (p.endsWith('/groups'))
            return route.fulfill(fulfillJson(200, [{ id: 'pg_other', org_id: 'org_fixture_other', slug: 'partners', name: 'Partner integrations', description: null, member_count: 2, project_count: 1, my_role: 'admin' }]));
          return route.fulfill(fulfillJson(200, []));
        },
      );
    },
  },
  {
    name: 'project-settings-editor',
    path: `/projects/${PROJECT_ID}?tab=settings`,
    mock: async (page) => {
      await page.route(
        (u) => u.pathname === `/api/v1/projects/${PROJECT_ID}`,
        (route) => route.fulfill(fulfillJson(200, { ...projects[0], can_edit: true, can_admin: false, groups: [] })),
      );
    },
  },
  {
    name: 'org-restrict-confirm',
    path: '/settings/organization?tab=policies',
    prepare: async (page) => {
      await page.getByRole('switch', { name: 'Restrict project visibility' }).click();
      await page.getByRole('dialog', { name: 'Restrict project visibility?' }).waitFor();
    },
  },
  {
    name: 'org-restrict-upgrade',
    path: '/settings/organization?tab=policies',
    mock: async (page) => {
      await page.route(
        (u) => u.pathname === '/api/v1/org',
        (route) => route.fulfill(fulfillJson(200, { ...orgInfo, org: { ...orgInfo.org, tier: 'pro' } })),
      );
    },
  },
];

// Confluence (Enterprise): the org card and the project publish dialog.
const confluenceProject = async (page: Page) => {
  await page.route(
    (u) => u.pathname === `/api/v1/projects/${PROJECT_ID}`,
    (route) =>
      route.fulfill(fulfillJson(200, { ...projects[0], effective_tier: 'enterprise', can_edit: true, can_admin: true, groups: [] })),
  );
  // useMyOrgs reads `{orgs: [...]}`; membership in the project's org gates
  // the Confluence surface.
  await page.route(
    (u) => u.pathname === '/api/v1/orgs',
    (route) => route.fulfill(fulfillJson(200, { orgs: [{ org_id: ORG_ID, name: 'Acme Fixtures', role: 'admin' }] })),
  );
};
const confluencePreviewRoute = async (page: Page, body: unknown) => {
  await page.route(
    (u) => u.pathname === `/api/v1/projects/${PROJECT_ID}/confluence/preview`,
    (route) => route.fulfill(fulfillJson(200, body)),
  );
};
const CONFLUENCE_PAGE_PATH = `/projects/${PROJECT_ID}?tab=knowledge&sub=pages&page=architecture`;
const openConfluenceDialog = async (page: Page) => {
  await page.getByRole('button', { name: 'Publish to Confluence' }).click();
  await page.getByRole('dialog', { name: /Confluence/ }).getByLabel('Title').waitFor();
};
const CONFLUENCE_SCENARIOS: Scenario[] = [
  { name: 'org-confluence-card', path: '/settings/organization?tab=integrations' },
  {
    name: 'confluence-publish-dialog',
    path: CONFLUENCE_PAGE_PATH,
    mock: async (page) => {
      await confluenceProject(page);
      await confluencePreviewRoute(page, confluencePreview);
    },
    prepare: openConfluenceDialog,
  },
  {
    name: 'confluence-publish-drifted',
    path: CONFLUENCE_PAGE_PATH,
    mock: async (page) => {
      await confluenceProject(page);
      await confluencePreviewRoute(page, { ...confluencePreview, dropped: [], notes: [] });
      await page.route(
        (u) => u.pathname === `/api/v1/projects/${PROJECT_ID}/confluence/publish`,
        (route) => route.fulfill(fulfillJson(409, confluenceDriftError)),
      );
    },
    prepare: async (page) => {
      await openConfluenceDialog(page);
      await page.getByRole('button', { name: 'Publish update' }).click();
      await page.getByLabel('Changes made in Confluence').waitFor();
    },
  },
  {
    name: 'confluence-publish-stale',
    path: CONFLUENCE_PAGE_PATH,
    mock: async (page) => {
      await confluenceProject(page);
      const { existing: _existing, ...rest } = confluencePreview;
      void _existing;
      await confluencePreviewRoute(page, {
        ...rest,
        dropped: [],
        notes: [],
        // Real server shape: 200 with the link flagged stale, no page URL,
        // no `existing`.
        link: { ...confluenceLink, stale: true, page_url: null },
      });
    },
    prepare: openConfluenceDialog,
  },
];

// Ticket detail: an open ticket, and a Jira-linked one with review rounds,
// Jira activity and a mixed comment thread (list view and board drawer).
const TICKET_PATH = (id: string) => `/projects/${PROJECT_ID}?tab=work&sub=tickets&ticket=${id}`;
// The Jira controls live on the ticket pane's Jira tab.
const TICKET_JIRA_PATH = (id: string) => `${TICKET_PATH(id)}&ticket_tab=jira`;
const enterpriseProject = confluenceProject;
const attachedLink = async (page: Page) => {
  await enterpriseProject(page);
  await page.route(
    (u) => u.pathname === `/api/v1/projects/${PROJECT_ID}/tickets/${LINKED_TICKET_ID}/jira`,
    (route) => route.fulfill(fulfillJson(200, { ...linkedTicketJiraLink, attached_not_published: true })),
  );
};
const openPromoteDialog = async (page: Page) => {
  await page.getByRole('button', { name: 'Promote to Jira' }).click();
  await page.getByRole('dialog', { name: 'Promote to Jira' }).getByRole('textbox', { name: 'Summary', exact: true }).waitFor();
};
const TICKET_SCENARIOS: Scenario[] = [
  { name: 'ticket-open', path: TICKET_PATH('tk_fixture2') },
  // Project → Settings grouped into sections, at the same three widths.
  { name: 'project-settings-sections', path: `/projects/${PROJECT_ID}?tab=settings` },
  { name: 'ticket-jira-linked', path: TICKET_JIRA_PATH(LINKED_TICKET_ID), mock: enterpriseProject },
  // Linked from Jira and never published: the "Sync with Jira…" choice, and
  // the confirm for taking the Jira text into the ticket.
  {
    name: 'ticket-jira-attached-sync-menu',
    path: TICKET_JIRA_PATH(LINKED_TICKET_ID),
    mock: attachedLink,
    prepare: async (page) => {
      await page.getByRole('button', { name: 'Sync with Jira…' }).click();
      await page.getByRole('menu', { name: 'Sync with Jira' }).waitFor();
    },
  },
  {
    name: 'ticket-jira-attached-pull-confirm',
    path: TICKET_JIRA_PATH(LINKED_TICKET_ID),
    mock: attachedLink,
    prepare: async (page) => {
      await page.getByRole('button', { name: 'Sync with Jira…' }).click();
      await page.getByRole('menuitem', { name: 'Overwrite this ticket from WID-43…' }).click();
      await page.getByRole('dialog', { name: /Overwrite this ticket from WID-43/ }).waitFor();
    },
  },
  // Publishing an unlinked ticket: the sprint picker open, the explanation
  // when the site has no Jira Software, a publish Jira accepted with
  // warnings, and the 422 for a connection without a sprint field.
  {
    name: 'ticket-jira-publish-sprint-picker',
    path: TICKET_JIRA_PATH('tk_fixture2'),
    mock: enterpriseProject,
    prepare: async (page) => {
      await openPromoteDialog(page);
      await page.getByRole('button', { name: 'Sprint' }).click();
      await page.getByRole('listbox', { name: 'Sprint' }).waitFor();
    },
  },
  {
    name: 'ticket-jira-publish-sprints-unavailable',
    path: TICKET_JIRA_PATH('tk_fixture2'),
    mock: async (page) => {
      await enterpriseProject(page);
      await page.route(
        (u) => u.pathname === `/api/v1/projects/${PROJECT_ID}/jira/sprints`,
        (route) => route.fulfill(fulfillJson(200, { sprints: [], unavailable: 'jira_software_not_available' })),
      );
    },
    prepare: async (page) => {
      await openPromoteDialog(page);
      await page.getByText(/Sprints aren’t available/).waitFor();
    },
  },
  {
    // The connection has no sprint field: members get the explanation, no picker.
    name: 'ticket-jira-publish-sprint-field-missing',
    path: TICKET_JIRA_PATH('tk_fixture2'),
    mock: async (page) => {
      await enterpriseProject(page);
      await page.route(
        (u) => u.pathname === `/api/v1/projects/${PROJECT_ID}/jira/sprints`,
        (route) => route.fulfill(fulfillJson(200, { sprints: [], unavailable: 'jira_sprint_field_unknown' })),
      );
    },
    prepare: async (page) => {
      await openPromoteDialog(page);
      await page.getByText(/doesn’t know the site’s sprint field/).waitFor();
    },
  },
  {
    name: 'ticket-jira-publish-warnings',
    path: TICKET_JIRA_PATH('tk_fixture2'),
    mock: enterpriseProject,
    prepare: async (page) => {
      await openPromoteDialog(page);
      await page.getByRole('button', { name: 'Sprint' }).click();
      await page.getByRole('option', { name: /WID Sprint 15/ }).click();
      await page.getByRole('dialog').getByRole('button', { name: 'Publish', exact: true }).click();
      await page.getByRole('dialog', { name: 'Published WID-57, with notes' }).waitFor();
    },
  },
  {
    name: 'ticket-jira-publish-sprint-field-unknown',
    path: TICKET_JIRA_PATH('tk_fixture2'),
    mock: async (page) => {
      await enterpriseProject(page);
      await page.route(
        (u) => u.pathname === `/api/v1/projects/${PROJECT_ID}/tickets/tk_fixture2/jira/publish`,
        (route) =>
          route.fulfill(
            // The server's re-enveloped HTTPException shape.
            fulfillJson(422, {
              error: {
                code: '422',
                message: 'This Jira connection has no sprint field discovered.',
                details: { error: 'jira_sprint_field_unknown' },
              },
            }),
          ),
      );
    },
    prepare: async (page) => {
      await openPromoteDialog(page);
      await page.getByRole('button', { name: 'Sprint' }).click();
      await page.getByRole('option', { name: /WID Sprint 14/ }).click();
      await page.getByRole('dialog').getByRole('button', { name: 'Publish', exact: true }).click();
      await page.getByText('Jira sprint field unknown').waitFor();
    },
  },
  // "Link existing issue" open on an unlinked ticket, showing the key check.
  {
    name: 'ticket-jira-link-form',
    path: TICKET_JIRA_PATH('tk_fixture2'),
    mock: enterpriseProject,
    prepare: async (page) => {
      await page.getByRole('button', { name: 'Link existing issue' }).click();
      const field = page.getByRole('textbox', { name: 'Jira issue key' });
      await field.fill('not-a-key');
      await field.press('Enter');
      await page.getByText(/like PROJ-123/).waitFor();
    },
  },
  {
    // New ticket: a persona that represents no one is picked, then the
    // assignee picker is reopened over the warning.
    name: 'ticket-assignee-picker-warning',
    path: `/projects/${PROJECT_ID}?tab=work&sub=tickets`,
    prepare: async (page) => {
      await page.getByRole('button', { name: 'New ticket' }).click();
      const dialog = page.getByRole('dialog', { name: 'New ticket' });
      await dialog.getByRole('button', { name: 'Assignee' }).click();
      await dialog.getByRole('option', { name: /atlas/ }).click();
      await dialog.getByText(/No one is notified/).waitFor();
      await dialog.getByRole('button', { name: 'Assignee' }).click();
      await dialog.getByRole('listbox', { name: 'Assignee' }).waitFor();
    },
  },
  {
    // Reassigning from the detail header: the inline editor with the
    // "notifies" note for a person.
    name: 'ticket-reassign',
    path: TICKET_PATH('tk_fixture2'),
    prepare: async (page) => {
      await page.getByRole('button', { name: /^Reassign,/ }).click();
      const editor = page.getByRole('group', { name: 'Reassign ticket' });
      await editor.getByRole('button', { name: 'Assignee' }).click();
      await editor.getByRole('option', { name: /Peer Fixture/ }).click();
      await editor.getByText('Notifies Peer Fixture').waitFor();
    },
  },
  {
    name: 'ticket-jira-linked-drawer',
    path: TICKET_PATH(LINKED_TICKET_ID),
    mock: async (page) => {
      await enterpriseProject(page);
      await page.addInitScript(() => {
        try {
          localStorage.setItem('sfs-tickets-view', 'board');
        } catch {
          /* storage unavailable */
        }
      });
    },
    prepare: async (page) => {
      await page.getByRole('dialog', { name: /Split ProjectDetail/ }).waitFor();
    },
  },
];

// Ticket history (GitHub #113): provenance, due date + estimate, the event
// log merged into the activity timeline, the estimate editor refusing a bad
// value, and the Overdue list filter.
const TIMELINE_SCENARIOS: Scenario[] = [
  { name: 'ticket-history', path: `${TICKET_PATH(LINKED_TICKET_ID)}&ticket_tab=activity`, mock: enterpriseProject },
  {
    name: 'ticket-history-estimate-edit',
    path: TICKET_PATH(LINKED_TICKET_ID),
    mock: enterpriseProject,
    prepare: async (page) => {
      await page.getByRole('button', { name: 'Edit estimate' }).click();
      const field = page.getByRole('textbox', { name: 'Estimate' });
      await field.fill('two days');
      await field.press('Enter');
      await page.getByText(/Use Jira durations/).waitFor();
    },
  },
  {
    name: 'tickets-overdue',
    path: `/projects/${PROJECT_ID}?tab=work&sub=tickets&due=overdue`,
    mock: async (page) => {
      await page.route(
        (u) => u.pathname === `/api/v1/projects/${PROJECT_ID}/tickets` && u.searchParams.get('overdue') === 'true',
        (route) => route.fulfill(fulfillJson(200, overdueTickets)),
      );
    },
  },
];

// Tickets list (redesign phase 1): saved views, grouping, row signals and the
// row menus, over a richer ticket set.
const TICKETS_LIST = (query = '') => `/projects/${PROJECT_ID}?tab=work&sub=tickets${query}`;
const richList = (body: unknown, status = 200) => async (page: Page) => {
  await page.route(
    (u) => u.pathname === `/api/v1/projects/${PROJECT_ID}/tickets`,
    (route) => route.fulfill(fulfillJson(status, body)),
  );
};
const TICKETS_LIST_WIDTHS = [390, 768, 1024, 1440];
const TICKETS_LIST_SCENARIOS: Scenario[] = [
  { name: 'tickets-list-all', path: TICKETS_LIST(), mock: richList(ticketsRich) },
  { name: 'tickets-list-mine', path: TICKETS_LIST('&view=mine'), mock: richList(ticketsRich) },
  { name: 'tickets-list-triage', path: TICKETS_LIST('&view=triage'), mock: richList(ticketsRich) },
  { name: 'tickets-list-review', path: TICKETS_LIST('&view=review'), mock: richList(ticketsRich) },
  { name: 'tickets-list-blocked', path: TICKETS_LIST('&view=blocked'), mock: richList(ticketsRich) },
  { name: 'tickets-list-overdue', path: TICKETS_LIST('&view=overdue'), mock: richList(ticketsRich) },
  { name: 'tickets-list-group-issue', path: TICKETS_LIST('&group=issue'), mock: richList(ticketsRich) },
  { name: 'tickets-list-group-assignee', path: TICKETS_LIST('&group=assignee&sort=due'), mock: richList(ticketsRich) },
  { name: 'tickets-list-show-finished', path: TICKETS_LIST('&group=none&sort=updated&finished=1'), mock: richList(ticketsRich) },
  {
    name: 'tickets-list-status-menu',
    path: TICKETS_LIST('&view=triage'),
    mock: richList(ticketsRich),
    prepare: async (page) => {
      await page.getByRole('button', { name: /^Status: Suggested/ }).first().click();
      await page.getByRole('menu').waitFor();
    },
  },
  {
    name: 'tickets-list-dismiss-confirm',
    path: TICKETS_LIST('&view=triage'),
    mock: richList(ticketsRich),
    prepare: async (page) => {
      await page.getByRole('button', { name: /^Status: Suggested/ }).first().click();
      await page.getByRole('menuitem', { name: /Dismiss/ }).click();
      await page.getByRole('dialog', { name: 'Dismiss this ticket?' }).waitFor();
    },
  },
  {
    name: 'tickets-list-assign-menu',
    path: TICKETS_LIST('&view=review'),
    mock: richList(ticketsRich),
    prepare: async (page) => {
      // The assignee column is hidden on phones; the detail reassigns there.
      const btn = page.getByRole('button', { name: /^Assignee: atlas/ }).first();
      if (await btn.isVisible()) {
        await btn.click();
        await page.getByRole('dialog', { name: /^Reassign/ }).waitFor();
      }
    },
  },
  {
    name: 'tickets-list-search-empty',
    path: TICKETS_LIST('&q=nothing-matches-this'),
    mock: richList(ticketsRich),
  },
  { name: 'tickets-list-empty-project', path: TICKETS_LIST(), mock: richList([]) },
  {
    name: 'tickets-list-error',
    path: TICKETS_LIST(),
    mock: richList({ error: { code: '500', message: 'Internal server error' } }, 500),
  },
];

// Ticket pane (Tickets redesign phase 2): the split pane beside the list at
// 1440, the slide-over at 1024 and full screen on a phone, plus the Review
// and Child tasks tabs and a ticket waiting on dependencies.
const ISSUE_ID = tickets[3].id;
const routeTicket = async (page: Page, id: string, patch: Record<string, unknown>, inList = false) => {
  const base = tickets.find((t) => t.id === id)!;
  await page.route(
    (u) => u.pathname === `/api/v1/projects/${PROJECT_ID}/tickets/${id}`,
    (route) => route.fulfill(fulfillJson(200, { ...base, ...patch })),
  );
  if (inList) {
    await page.route(
      (u) => u.pathname === `/api/v1/projects/${PROJECT_ID}/tickets`,
      (route) =>
        route.fulfill(
          fulfillJson(
            200,
            tickets.map((t) => (t.id === id ? { ...t, ...patch } : t.id === LINKED_TICKET_ID ? linkedTicket : t)),
          ),
        ),
    );
  }
};
const issueWithChildren = async (page: Page) => {
  await enterpriseProject(page);
  await routeTicket(page, ISSUE_ID, {
    status: 'in_progress',
    child_ticket_ids: [LINKED_TICKET_ID, tickets[4].id, tickets[5].id],
  }, true);
};
const PANE_WIDE_SCENARIOS: Scenario[] = [
  {
    name: 'tickets-pane-split',
    path: TICKET_PATH(LINKED_TICKET_ID),
    mock: enterpriseProject,
    prepare: async (page) => {
      await page.getByRole('region', { name: /Split ProjectDetail/ }).waitFor();
    },
  },
  {
    name: 'tickets-pane-review-tab',
    path: `${TICKET_PATH(LINKED_TICKET_ID)}&ticket_tab=review`,
    mock: enterpriseProject,
    prepare: async (page) => {
      await page.getByText('Merge readiness').waitFor();
    },
  },
  {
    name: 'tickets-pane-children-tab',
    path: `${TICKET_PATH(ISSUE_ID)}&ticket_tab=children`,
    mock: issueWithChildren,
    prepare: async (page) => {
      await page.getByRole('img', { name: /finished/ }).waitFor();
    },
  },
  {
    name: 'tickets-pane-blocked',
    path: TICKET_PATH(ISSUE_ID),
    mock: async (page) => {
      await enterpriseProject(page);
      await routeTicket(page, ISSUE_ID, { kind: 'task', depends_on: [tickets[1].id, LINKED_TICKET_ID] }, true);
    },
    prepare: async (page) => {
      await page.getByRole('region', { name: 'Next step' }).getByText(/Waiting on 2 tickets/).waitFor();
    },
  },
];
const PANE_SLIDEOVER_SCENARIOS: Scenario[] = [
  {
    name: 'tickets-pane-slideover',
    path: TICKET_PATH(tickets[4].id),
    prepare: async (page) => {
      await page.getByRole('dialog', { name: /Review marketplace publish copy/ }).waitFor();
    },
  },
];
// Tickets redesign phase 3: the bulk bar (and its Assign… panel), the
// keyboard shortcuts dialog, the board and the new-ticket dialog.
const asBoard = async (page: Page) => {
  await richList(ticketsRich)(page);
  await page.addInitScript(() => {
    try {
      localStorage.setItem('sfs-tickets-view', 'board');
    } catch {
      /* storage unavailable */
    }
  });
};
const selectTwo = async (page: Page) => {
  await page.getByRole('button', { name: /^Status: Suggested/ }).first().waitFor();
  await page.evaluate(() => (document.activeElement as HTMLElement | null)?.blur());
  // Keyboard selection works at every width (the checkboxes hide on phones).
  await page.keyboard.press('j');
  await page.keyboard.press('x');
  await page.keyboard.press('j');
  await page.keyboard.press('x');
  await page.getByRole('group', { name: 'Bulk actions' }).getByText('2 selected').waitFor();
};
const TICKETS_PHASE3_WIDTHS = [390, 1440];
const TICKETS_PHASE3_SCENARIOS: Scenario[] = [
  { name: 'tickets-bulk-bar', path: TICKETS_LIST('&view=triage'), mock: richList(ticketsRich), prepare: selectTwo },
  {
    name: 'tickets-bulk-assign',
    path: TICKETS_LIST('&view=triage'),
    mock: richList(ticketsRich),
    prepare: async (page) => {
      await selectTwo(page);
      await page.getByRole('group', { name: 'Bulk actions' }).getByRole('button', { name: 'Assign…' }).click();
      await page.getByRole('dialog', { name: 'Assign 2 tickets' }).waitFor();
    },
  },
  {
    name: 'tickets-shortcuts-dialog',
    path: TICKETS_LIST(),
    mock: richList(ticketsRich),
    prepare: async (page) => {
      await page.getByRole('heading', { name: /^Tickets/ }).waitFor();
      await page.keyboard.press('?');
      await page.getByRole('dialog', { name: 'Keyboard shortcuts' }).waitFor();
    },
  },
  {
    name: 'tickets-board',
    path: TICKETS_LIST(),
    mock: asBoard,
    prepare: async (page) => {
      await page.getByRole('region', { name: /^Triage/ }).waitFor();
    },
  },
  {
    name: 'tickets-board-finished',
    path: TICKETS_LIST('&finished=1'),
    mock: asBoard,
    prepare: async (page) => {
      await page.getByRole('region', { name: /^Done/ }).waitFor();
    },
  },
  {
    name: 'tickets-new-dialog',
    path: TICKETS_LIST(),
    mock: richList(ticketsRich),
    prepare: async (page) => {
      await page.getByRole('button', { name: /^New ticket/ }).click();
      const dialog = page.getByRole('dialog', { name: 'New ticket' });
      await dialog.waitFor();
      await dialog.getByLabel('Title').fill('Cache the assignable-users list per project');
    },
  },
  {
    name: 'tickets-new-dialog-more',
    path: TICKETS_LIST(),
    mock: richList(ticketsRich),
    prepare: async (page) => {
      await page.getByRole('button', { name: /^New ticket/ }).click();
      const dialog = page.getByRole('dialog', { name: 'New ticket' });
      await dialog.getByRole('group', { name: 'Kind' }).getByRole('button', { name: 'Issue' }).click();
      await dialog.getByText(/^More details/).click();
      await dialog.getByLabel('Due date').waitFor();
    },
  },
];
const PANE_PHONE_SCENARIOS: Scenario[] = [
  {
    name: 'tickets-pane-phone',
    path: TICKET_PATH(LINKED_TICKET_ID),
    mock: enterpriseProject,
    prepare: async (page) => {
      await page.getByRole('button', { name: 'Back to tickets' }).waitFor();
    },
  },
];

// Marketplace (calmer browse page): filters, install dialog, package detail,
// managed library with content, publish dialog, publishers and moderation.
const adminOfFixtureOrg = async (page: Page) => {
  await page.route(
    (u) => u.pathname === '/api/v1/orgs',
    (route) => route.fulfill(fulfillJson(200, { orgs: [{ org_id: ORG_ID, name: 'Acme Fixtures', role: 'admin' }] })),
  );
};
const openPackage = async (page: Page) => {
  await page.getByRole('button', { name: 'Database Migration Reviewer For Large Monorepos' }).click();
  await page.getByRole('dialog', { name: 'Database Migration Reviewer For Large Monorepos' }).waitFor();
};
const MARKETPLACE_SCENARIOS: Scenario[] = [
  {
    name: 'marketplace-filters',
    path: '/marketplace',
    prepare: async (page) => {
      await page.getByRole('button', { name: 'Filters' }).click();
      const panel = page.getByRole('dialog', { name: 'Filters' });
      await panel.waitFor();
      await panel.getByLabel('Verified publishers only').check();
      await panel.getByLabel('Hide deprecated packages').check();
    },
  },
  {
    name: 'marketplace-filter-chips',
    path: '/marketplace',
    prepare: async (page) => {
      await page.getByRole('button', { name: 'Filters' }).click();
      const panel = page.getByRole('dialog', { name: 'Filters' });
      await panel.getByLabel('Verified publishers only').check();
      await panel.getByLabel('Published from CI only').check();
      await panel.getByRole('button', { name: 'Done' }).click();
      await page.getByRole('button', { name: 'Testing' }).click();
      await page.getByRole('group', { name: 'Active filters' }).waitFor();
    },
  },
  {
    name: 'marketplace-install-dialog',
    path: '/marketplace',
    prepare: async (page) => {
      await page.getByRole('button', { name: 'Install in your tool' }).click();
      await page.getByRole('dialog', { name: 'Install in your tool' }).waitFor();
    },
  },
  { name: 'marketplace-package-detail', path: '/marketplace', prepare: openPackage },
  {
    name: 'marketplace-package-install-details',
    path: '/marketplace',
    prepare: async (page) => {
      await openPackage(page);
      await page.getByRole('tab', { name: 'Install details' }).click();
      await page.getByTestId('disclosure-card').waitFor();
    },
  },
  {
    name: 'marketplace-package-compatibility',
    path: '/marketplace',
    prepare: async (page) => {
      await openPackage(page);
      await page.getByRole('tab', { name: 'Compatibility' }).click();
      await page.getByRole('heading', { name: 'Works in' }).waitFor();
    },
  },
  {
    name: 'marketplace-managed-library',
    path: '/marketplace',
    mock: async (page) => {
      await adminOfFixtureOrg(page);
      await page.route(
        (u) => u.pathname === `/api/v1/orgs/${ORG_ID}/skills/registries` || u.pathname === '/api/v1/users/me/skills/assignments',
        (route) => {
          const p = new URL(route.request().url()).pathname;
          return route.fulfill(fulfillJson(200, p.endsWith('/registries') ? skillRegistries : effectiveAssignments));
        },
      );
    },
    prepare: async (page) => {
      await page.getByRole('heading', { name: 'From your organization' }).scrollIntoViewIfNeeded();
    },
  },
  {
    name: 'marketplace-publish-dialog',
    path: '/marketplace',
    mock: adminOfFixtureOrg,
    prepare: async (page) => {
      await page.getByRole('button', { name: 'Publish package' }).click();
      await page.getByRole('dialog', { name: 'Publish a package' }).waitFor();
    },
  },
  { name: 'marketplace-publishers', path: '/marketplace/publishers', mock: adminOfFixtureOrg },
  { name: 'marketplace-moderation', path: '/marketplace/moderation', mock: adminOfFixtureOrg },
  { name: 'marketplace-usage', path: '/marketplace/usage', mock: adminOfFixtureOrg },
  {
    name: 'marketplace-analytics',
    path: '/marketplace/publishers/pub_fixture01/analytics',
    mock: async (page) => {
      await adminOfFixtureOrg(page);
      await page.route(
        (u) => u.pathname === '/api/v1/publishers/pub_fixture01/analytics',
        (route) =>
          route.fulfill(
            fulfillJson(403, { error: { code: 'upgrade_required', message: 'Publisher analytics need the Team plan.', details: { feature: 'publisher_analytics' } } }),
          ),
      );
    },
  },
  {
    name: 'marketplace-report-detail',
    path: '/marketplace/moderation',
    mock: adminOfFixtureOrg,
    prepare: async (page) => {
      await page.getByRole('button', { name: 'Review report spr_fixture1' }).click();
      await page.getByRole('dialog', { name: /Malicious/ }).waitFor();
    },
  },
];

// Org → Policies → AI key for the session helper: "Fetch models" (GitHub #114).
const orgKeyModelsMock = async (page: Page) => {
  await page.route(
    (u) => /\/orgs\/[^/]+\/llm-settings$/.test(u.pathname),
    (route) =>
      route.request().method() === 'GET'
        ? route.fulfill(
            fulfillJson(200, {
              provider: 'deepseek',
              model: 'deepseek-v4-pro',
              has_api_key: true,
              key_hint: '7f3a',
              base_url: null,
              enabled: true,
              plan_includes_helper: true,
            }),
          )
        : route.fallback(),
  );
  await page.route(
    (u) => /\/orgs\/[^/]+\/llm-settings\/models$/.test(u.pathname),
    (route) =>
      route.fulfill(
        fulfillJson(200, {
          provider: 'deepseek',
          base_url: 'https://api.deepseek.com/models',
          models: [
            { id: 'deepseek-v4-pro', owned_by: 'deepseek' },
            { id: 'deepseek-flash', owned_by: 'deepseek' },
            { id: 'deepseek-v4-reasoner', owned_by: 'deepseek' },
          ],
        }),
      ),
  );
};
const ORG_KEY_SCENARIOS: Scenario[] = [
  {
    name: 'org-helper-key-models',
    path: '/settings/organization?tab=policies',
    mock: orgKeyModelsMock,
    prepare: async (page) => {
      const card = page.getByRole('region', { name: 'AI key for the session helper' });
      await card.getByRole('button', { name: 'Fetch models' }).click();
      await card.getByRole('button', { name: /Model id not in list/ }).waitFor();
      await card.getByRole('button', { name: 'Model', exact: true }).click();
      await card.getByRole('listbox').waitFor();
    },
  },
  {
    name: 'org-helper-key-manual-model',
    path: '/settings/organization?tab=policies',
    mock: orgKeyModelsMock,
    prepare: async (page) => {
      const card = page.getByRole('region', { name: 'AI key for the session helper' });
      await card.getByRole('button', { name: 'Fetch models' }).click();
      await card.getByRole('button', { name: /Model id not in list/ }).click();
      await card.getByRole('textbox', { name: 'Model', exact: true }).fill('deepseek-v4-pro-0925');
    },
  },
];

// Org → Integrations → Jira → Templates → New template (GitHub #113 D9).
const templateEditorMocks = async (page: Page) => {
  await jiraMappingMocks(page);
  await page.route(
    (u) => u.pathname.endsWith('/integrations/jira/mappings'),
    (route) =>
      route.fulfill(
        fulfillJson(
          200,
          manyOrgProjects.slice(0, 12).map((p, i) => ({
            project_id: p.id,
            jira_project_key: `K${String(i).padStart(2, '0')}`,
            issue_type: 'Story',
            template: null,
            done_status_name: null,
          })),
        ),
      ),
  );
};
const openNewTemplate = async (page: Page) => {
  await page.getByRole('region', { name: 'Jira story templates' }).getByRole('button', { name: 'New template' }).click();
  await page.getByRole('dialog', { name: 'New template' }).waitFor();
};
const TEMPLATE_EDITOR_SCENARIOS: Scenario[] = [
  {
    name: 'jira-template-editor',
    path: `${JIRA_DETAIL}&section=templates`,
    mock: templateEditorMocks,
    prepare: async (page) => {
      await openNewTemplate(page);
      const dlg = page.getByRole('dialog', { name: 'New template' });
      await dlg.getByRole('button', { name: 'Copy sections from a template' }).click();
      await dlg.getByRole('option', { name: /Agile Standard/ }).click();
      await dlg.getByRole('status').waitFor();
    },
  },
  {
    name: 'jira-template-editor-mode-help',
    path: `${JIRA_DETAIL}&section=templates`,
    mock: templateEditorMocks,
    prepare: async (page) => {
      await openNewTemplate(page);
      const dlg = page.getByRole('dialog', { name: 'New template' });
      await dlg.getByRole('button', { name: 'About Mode' }).first().click();
      await page.getByRole('tooltip').waitFor();
    },
  },
  {
    name: 'jira-template-editor-field-help',
    path: `${JIRA_DETAIL}&section=templates`,
    mock: templateEditorMocks,
    prepare: async (page) => {
      await openNewTemplate(page);
      const dlg = page.getByRole('dialog', { name: 'New template' });
      await dlg.getByRole('button', { name: 'About Linked sessions' }).first().click();
      await page.getByRole('tooltip').waitFor();
    },
  },
  {
    name: 'jira-template-editor-project-picker',
    path: `${JIRA_DETAIL}&section=templates`,
    mock: templateEditorMocks,
    prepare: async (page) => {
      await openNewTemplate(page);
      const dlg = page.getByRole('dialog', { name: 'New template' });
      await dlg.getByRole('button', { name: 'Mapped project' }).click();
      await dlg.getByRole('listbox', { name: 'Mapped project' }).waitFor();
    },
  },
];

// Meetings (GitHub #116): the project list, its empty state, a meeting
// with highlighted lines, the upload and promote dialogs, a DLP refusal, the
// group section and a deleted meeting.
const MEETINGS = `/projects/${PROJECT}?tab=work&sub=meetings`;
const MEETING_SCENARIOS: Scenario[] = [
  { name: 'meetings-list', path: MEETINGS },
  {
    name: 'meetings-empty',
    path: MEETINGS,
    mock: async (page) => {
      await page.route(
        (u) => u.pathname === `/api/v1/projects/${PROJECT}/meetings`,
        (route) => route.fulfill(fulfillJson(200, { meetings: [], next_cursor: null })),
      );
    },
  },
  { name: 'meeting-detail', path: `${MEETINGS}&meeting=${MEETING_ID}&lines=7-9` },
  {
    name: 'meeting-participant-match',
    path: `${MEETINGS}&meeting=${MEETING_ID}`,
    prepare: async (page) => {
      await page.getByRole('button', { name: 'Match Jordan (contractor)' }).click();
      await page.getByRole('button', { name: /Match “Jordan \(contractor\)” to/ }).click();
      await page.getByRole('listbox').waitFor();
    },
  },
  {
    name: 'meeting-promote-dialog',
    path: `${MEETINGS}&meeting=${MEETING_ID}`,
    prepare: async (page) => {
      await page.getByRole('button', { name: /^Create ticket: Draft the rollout plan/ }).click();
      const dlg = page.getByRole('dialog', { name: 'Create ticket' });
      await dlg.getByRole('textbox', { name: 'Title' }).waitFor();
    },
  },
  {
    // 0.29.11: "Looks like tk_… · title · status" with Link / Not this one /
    // Create new, and an item already linked to a ticket (Unlink).
    name: 'meeting-item-suggested-and-linked',
    path: `${MEETINGS}&meeting=${MEETING_ID}`,
    prepare: async (page) => {
      const row = page.getByText('Looks like').first();
      await row.waitFor();
      await page.getByRole('button', { name: /^Unlink: Review status page wording/ }).waitFor();
      await row.scrollIntoViewIfNeeded();
    },
  },
  {
    name: 'meeting-link-ticket-picker',
    path: `${MEETINGS}&meeting=${MEETING_ID}`,
    prepare: async (page) => {
      await page.getByRole('button', { name: /^Link to ticket: Draft the rollout plan/ }).click();
      const dlg = page.getByRole('dialog', { name: 'Link to a ticket' });
      await dlg.getByRole('button', { name: 'Ticket' }).click();
      await dlg.getByRole('option', { name: /Add retry budget/ }).waitFor();
    },
  },
  {
    name: 'meeting-link-ticket-preview',
    path: `${MEETINGS}&meeting=${MEETING_ID}`,
    prepare: async (page) => {
      await page.getByRole('button', { name: /^Link to ticket: Draft the rollout plan/ }).click();
      const dlg = page.getByRole('dialog', { name: 'Link to a ticket' });
      await dlg.getByRole('button', { name: 'Ticket' }).click();
      await dlg.getByRole('option', { name: /Add retry budget/ }).click();
      await dlg.getByText(/Raised again in meeting/).waitFor();
    },
  },
  {
    name: 'meeting-item-reminder-dialog',
    path: `${MEETINGS}&meeting=${MEETING_ID}`,
    prepare: async (page) => {
      await page.getByRole('button', { name: /^Add reminder: Draft the rollout plan/ }).click();
      const dlg = page.getByRole('dialog', { name: 'Add reminder' });
      await dlg.getByRole('textbox', { name: 'Title' }).waitFor();
    },
  },
  {
    name: 'meeting-upload-dialog',
    path: MEETINGS,
    prepare: async (page) => {
      await page.getByRole('button', { name: 'Add meeting' }).click();
      const dlg = page.getByRole('dialog', { name: 'Add a meeting' });
      await dlg.getByRole('textbox', { name: 'Title' }).fill('Launch readiness — weekly sync');
      await dlg.getByRole('textbox', { name: 'Transcript' }).fill(
        'Dev Fixture: Three things today.\nPeer Fixture: I can draft the rollout plan by Friday.\nLead: I will send the support briefing on Monday.',
      );
    },
  },
  {
    name: 'meeting-upload-dlp-blocked',
    path: MEETINGS,
    mock: async (page) => {
      await page.route(
        (u) => u.pathname === `/api/v1/projects/${PROJECT}/meetings`,
        (route) =>
          route.request().method() === 'POST'
            ? route.fulfill(
                fulfillJson(422, {
                  error: {
                    code: '422',
                    message: 'DLP policy blocked upload: 3 finding(s)',
                    details: { error: 'dlp_blocked', findings: { aws_access_key: 2, email_address: 1 } },
                  },
                }),
              )
            : route.fallback(),
      );
    },
    prepare: async (page) => {
      await page.getByRole('button', { name: 'Add meeting' }).click();
      const dlg = page.getByRole('dialog', { name: 'Add a meeting' });
      await dlg.getByRole('textbox', { name: 'Title' }).fill('Infra handover');
      await dlg.getByRole('textbox', { name: 'Transcript' }).fill('Lead: the key is AKIA…');
      await dlg.getByRole('button', { name: 'Add meeting' }).click();
      await dlg.getByText(/data protection policy blocked/).waitFor();
    },
  },
  { name: 'chat-detail', path: `${MEETINGS}&meeting=${CHAT_ID}&lines=2-3` },
  {
    name: 'chat-upload-dialog',
    path: MEETINGS,
    prepare: async (page) => {
      await page.getByRole('button', { name: 'Add chat thread' }).click();
      const dlg = page.getByRole('dialog', { name: 'Add a chat thread' });
      await dlg.getByRole('textbox', { name: 'Channel name' }).fill('#infra');
      await dlg.getByRole('textbox', { name: 'Export' }).fill('[{"user":"U1","text":"We are going with managed certs.","ts":"1761746520.0"}]');
    },
  },
  {
    name: 'chat-upload-paste-attest',
    path: MEETINGS,
    prepare: async (page) => {
      await page.getByRole('button', { name: 'Add chat thread' }).click();
      const dlg = page.getByRole('dialog', { name: 'Add a chat thread' });
      await dlg.getByRole('button', { name: /Source/ }).click();
      await dlg.getByRole('option', { name: 'Pasted from Teams' }).click();
      await dlg.getByRole('textbox', { name: 'Channel name' }).fill('#platform');
      await dlg.getByRole('textbox', { name: 'Thread' }).fill('Tolu: We are going with managed certs.');
    },
  },
  { name: 'group-meetings', path: `/settings/organization/groups/${GROUP_ID}?org=${ORG_ID}` },
  {
    name: 'group-meeting-detail',
    path: `/settings/organization/groups/${GROUP_ID}?org=${ORG_ID}&meeting=${GROUP_MEETING_ID}&lines=10-11`,
  },
  { name: 'meeting-not-found', path: '/meetings/meet_00000000000000ff' },
];

// Review Loop: Mission Control with data, empty, and one ticket's Story.
const LOOP_PATH = `/projects/${PROJECT_ID}?tab=work&sub=loop`;
// First visit: no loops yet, nobody trusted, no runner checked in.
async function mockFirstVisit(page: Page) {
  await page.route(
    (u) => u.pathname === `/api/v1/projects/${PROJECT_ID}/loops`,
    (route) => route.fulfill(fulfillJson(200, [])),
  );
  await page.route(
    (u) => u.pathname === `/api/v1/projects/${PROJECT_ID}/loop-insights`,
    (route) => route.fulfill(fulfillJson(200, { caught: [], cost_per_accepted_change: [], learning: [] })),
  );
  await page.route(
    (u) => u.pathname === `/api/v1/projects/${PROJECT_ID}/trusted-reviewer-names`,
    (route) => route.fulfill(fulfillJson(200, [])),
  );
  await page.route(
    (u) => u.pathname === '/api/v1/me/review-runners',
    (route) => route.fulfill(fulfillJson(200, { runners: [] })),
  );
}
const LOOP_SCENARIOS: Scenario[] = [
  { name: 'loop-mission-control', path: LOOP_PATH },
  { name: 'loop-board', path: `${LOOP_PATH}&view=board` },
  { name: 'loop-ship-report', path: `${LOOP_PATH}&view=ship` },
  {
    name: 'loop-empty',
    path: LOOP_PATH,
    mock: async (page) => {
      await page.route(
        (u) => u.pathname === `/api/v1/projects/${PROJECT_ID}/loops`,
        (route) => route.fulfill(fulfillJson(200, [])),
      );
      await page.route(
        (u) => u.pathname === `/api/v1/projects/${PROJECT_ID}/loop-insights`,
        (route) => route.fulfill(fulfillJson(200, { caught: [], cost_per_accepted_change: [], learning: [] })),
      );
    },
  },
  { name: 'loop-insights', path: `${LOOP_PATH}&view=insights` },
  {
    name: 'loop-insights-added',
    path: `${LOOP_PATH}&view=insights`,
    prepare: async (page) => {
      await page.getByRole('button', { name: 'Add to checklist' }).click();
      await page.getByText(/It applies from the next run/).waitFor();
    },
  },
  {
    name: 'loop-insights-reword',
    path: `${LOOP_PATH}&view=insights`,
    prepare: async (page) => {
      await page.getByRole('button', { name: /^Reword/ }).click();
      await page.getByRole('button', { name: 'Save' }).waitFor();
    },
  },
  {
    name: 'loop-insights-no-dollars',
    path: `${LOOP_PATH}&view=insights`,
    mock: async (page) => {
      await page.route(
        (u) => u.pathname === `/api/v1/projects/${PROJECT_ID}/loop-insights`,
        (route) => route.fulfill(fulfillJson(200, loop.insights(false))),
      );
      await page.route(
        (u) => u.pathname === `/api/v1/projects/${PROJECT_ID}/spend`,
        (route) => route.fulfill(fulfillJson(200, { totals: { runs: 0, input_tokens: 0, output_tokens: 0, cache_read_tokens: 0, cache_write_tokens: 0, tokens_on_plans: 0 }, groups: [] })),
      );
    },
  },
  {
    name: 'loop-start-dialog-recommended',
    path: LOOP_PATH,
    mock: async (page) => {
      await page.route(
        (u) => u.pathname === `/api/v1/projects/${PROJECT_ID}/loop-insights`,
        (route) => route.fulfill(fulfillJson(200, { ...loop.insights(), budget_recommendation: { finished_count: 11, rounds_p25: 2, rounds_p75: 3, tokens_p50: 300000, tokens_p80: 380000, cost_usd_mean: 0.38, cost_usd_p80: 0.6 } })),
      );
    },
    prepare: async (page) => {
      await page.getByRole('button', { name: 'Start a loop on a ticket' }).click();
      await page.getByText('Recommended: enough for 3 rounds').waitFor();
    },
  },
  {
    name: 'loop-first-visit',
    path: LOOP_PATH,
    mock: mockFirstVisit,
  },
  {
    name: 'loop-first-visit-waiting',
    path: LOOP_PATH,
    mock: mockFirstVisit,
    prepare: async (page) => {
      await page.getByRole('button', { name: 'Show me the command' }).click();
      await page.getByText('Waiting for your runner to check in…').waitFor();
    },
  },
  {
    name: 'loop-how-it-works',
    path: LOOP_PATH,
    prepare: async (page) => {
      await page.getByRole('button', { name: 'How it works' }).click();
      await page.getByRole('dialog', { name: 'How it works' }).waitFor();
    },
  },
  {
    name: 'loop-start-dialog',
    path: LOOP_PATH,
    prepare: async (page) => {
      await page.getByRole('button', { name: 'Start a loop on a ticket' }).click();
      const dlg = page.getByRole('dialog', { name: 'Start a Review Loop' });
      await dlg.waitFor();
      await dlg.getByRole('button', { name: /Ticket/ }).click();
      await page.getByRole('option', { name: /Rotate the staging signing key/ }).click();
    },
  },
  {
    name: 'loop-start-dialog-tokens',
    path: LOOP_PATH,
    mock: async (page) => {
      await page.route(
        (u) => u.pathname === `/api/v1/projects/${PROJECT_ID}/spend`,
        (route) => route.fulfill(fulfillJson(200, { totals: { runs: 0, input_tokens: 0, output_tokens: 0, cache_read_tokens: 0, cache_write_tokens: 0, tokens_on_plans: 0 }, groups: [] })),
      );
    },
    prepare: async (page) => {
      await page.getByRole('button', { name: 'Start a loop on a ticket' }).click();
      await page.getByRole('dialog', { name: 'Start a Review Loop' }).waitFor();
      await page.getByRole('button', { name: 'Start the loop' }).click();
      await page.getByText('Choose a ticket.').waitFor();
    },
  },
  { name: 'loop-story', path: `${LOOP_PATH}&story=tk_child1` },
  {
    name: 'loop-story-dismiss',
    path: `${LOOP_PATH}&story=tk_child1`,
    prepare: async (page) => {
      await page.getByRole('button', { name: /Show these/ }).click();
      await page.getByRole('button', { name: 'Not a real problem' }).click();
      await page.getByRole('button', { name: 'Mark as not a real problem' }).waitFor();
    },
  },
  {
    name: 'loop-story-open',
    path: `${LOOP_PATH}&story=tk_child1`,
    prepare: async (page) => {
      await page.getByRole('button', { name: /Show these/ }).click();
      await page.getByRole('button', { name: /Hide these/ }).waitFor();
    },
  },
  { name: 'loop-share-dialog', path: `${LOOP_PATH}&story=tk_child1`, prepare: async (page) => {
      await page.getByRole('button', { name: 'Share', exact: true }).click();
      await page.getByRole('dialog', { name: 'Share' }).waitFor();
    },
  },
  { name: 'review-loops-inbox', path: '/review-loops' },
  {
    name: 'review-loops-inbox-empty',
    path: '/review-loops',
    mock: async (page) => {
      await page.route(
        (u) => u.pathname === '/api/v1/me/loops/needs-you',
        (route) => route.fulfill(fulfillJson(200, { items: [], counts: { ready: 0, needs_human: 0, proposed_checklist: 0, total: 0 } })),
      );
    },
  },
  { name: 'loop-share-public-story', path: '/share/loop/story-token' },
  { name: 'loop-share-public-report', path: '/share/loop/ship-token' },
  { name: 'loop-share-public-unavailable', path: '/share/loop/gone-token' },
  {
    name: 'loop-raise-result',
    path: LOOP_PATH,
    prepare: async (page) => {
      await page.getByRole('button', { name: /Add \$0\.80 and continue/ }).click();
      await page.getByText('Added $0.80. The agent picks it up on its next run.').waitFor();
    },
  },
  {
    name: 'loop-stop-result',
    path: LOOP_PATH,
    prepare: async (page) => {
      await page.getByTestId('card-out-of-budget').getByRole('button', { name: /Stop the loop/ }).click();
      await page.getByText(/Loop stopped. The ticket and the branch are kept/).waitFor();
    },
  },
  {
    name: 'loop-keep-going-result',
    path: LOOP_PATH,
    prepare: async (page) => {
      await page.getByRole('button', { name: /Keep going/ }).click();
      await page.getByText(/It keeps going/).waitFor();
    },
  },
  {
    name: 'loop-insights-more',
    path: `${LOOP_PATH}&view=insights`,
    prepare: async (page) => {
      await page.getByRole('button', { name: 'More detail' }).click();
      await page.getByRole('button', { name: 'Less detail' }).waitFor();
    },
  },
  {
    name: 'loop-work-finished',
    path: LOOP_PATH,
    prepare: async (page) => {
      await page.getByRole('button', { name: /finished this week/ }).click();
    },
  },
  {
    name: 'loop-work-no-dollars',
    path: LOOP_PATH,
    mock: async (page) => {
      await page.route(
        (u) => u.pathname === `/api/v1/projects/${PROJECT_ID}/loops`,
        (route) => route.fulfill(fulfillJson(200, loop.workLoops(false))),
      );
    },
  },
  {
    name: 'loop-raise-limit',
    path: LOOP_PATH,
    mock: async (page) => {
      const l = loop.workLoops();
      l[0].children[0] = { ...l[0].children[0], budget_projection: null };
      await page.route(
        (u) => u.pathname === `/api/v1/projects/${PROJECT_ID}/loops`,
        (route) => route.fulfill(fulfillJson(200, l)),
      );
    },
    prepare: async (page) => {
      await page.getByRole('button', { name: /Add budget and continue/ }).click();
      await page.getByRole('dialog', { name: 'Raise limit' }).waitFor();
    },
  },
  {
    name: 'loop-checklist-empty',
    path: LOOP_PATH,
    mock: async (page) => {
      await page.route(
        (u) => u.pathname === `/api/v1/projects/${PROJECT_ID}/loop-checklist`,
        (route) => route.fulfill(fulfillJson(200, [])),
      );
    },
  },
  { name: 'agent-run-linked', path: `/projects/${PROJECT_ID}?tab=work&sub=agent-runs&run=run_2` },
  {
    name: 'agent-run-linked-old',
    path: `/projects/${PROJECT_ID}?tab=work&sub=agent-runs&run=run_old`,
    mock: async (page) => {
      await page.route(
        (u) => u.pathname === `/api/v1/projects/${PROJECT_ID}/agent-runs/run_old`,
        (route) => route.fulfill(fulfillJson(200, { ...agentRuns[1], id: 'run_old' })),
      );
    },
  },
  {
    name: 'agent-run-linked-missing',
    path: `/projects/${PROJECT_ID}?tab=work&sub=agent-runs&run=run_gone`,
    mock: async (page) => {
      await page.route(
        (u) => u.pathname === `/api/v1/projects/${PROJECT_ID}/agent-runs/run_gone`,
        (route) => route.fulfill(fulfillJson(404, { detail: 'Run not found' })),
      );
    },
  },
];

// Workflow templates: the project Workflows sub-tab, its dialogs, and a
// workflow loop's step lanes on the Loop Board.
const WORKFLOW_PATH = `/projects/${PROJECT_ID}?tab=config&sub=workflows`;
const WORKFLOW_SCENARIOS: Scenario[] = [
  { name: 'workflow-templates', path: WORKFLOW_PATH },
  {
    name: 'workflow-template-graph',
    path: WORKFLOW_PATH,
    prepare: async (page) => {
      await page.getByRole('button', { name: /Show graph for Ship a change/ }).click();
      await page.getByRole('region', { name: 'Ship a change graph' }).waitFor();
    },
  },
  {
    name: 'workflow-template-editor',
    path: WORKFLOW_PATH,
    prepare: async (page) => {
      await page.getByRole('button', { name: 'New template' }).click();
      await page.getByRole('dialog', { name: 'New workflow template' }).waitFor();
    },
  },
  {
    name: 'workflow-start-dialog',
    path: WORKFLOW_PATH,
    prepare: async (page) => {
      await page.getByRole('button', { name: 'Start workflow' }).first().click();
      await page.getByRole('dialog', { name: 'Start workflow' }).waitFor();
    },
  },
  {
    name: 'workflow-templates-empty',
    path: WORKFLOW_PATH,
    mock: async (page) => {
      await page.route(
        (u) => u.pathname === `/api/v1/projects/${PROJECT_ID}/workflow-templates`,
        (route) => route.fulfill(fulfillJson(200, [])),
      );
    },
  },
  {
    name: 'workflow-loop-board',
    path: `${LOOP_PATH}&view=insights`,
    mock: async (page) => {
      await page.route(
        (u) => u.pathname === `/api/v1/projects/${PROJECT_ID}/loops`,
        (route) => route.fulfill(fulfillJson(200, [...loop.loops(), workflowLoop()])),
      );
    },
    prepare: async (page) => {
      await page.getByTestId('workflow-lanes').waitFor();
    },
  },
];
// Evaluations + lineage: Work → Evals and Work → Artifacts.
const EVALS_PATH = `/projects/${PROJECT_ID}?tab=work&sub=evals`;
const ARTIFACTS_PATH = `/projects/${PROJECT_ID}?tab=work&sub=artifacts`;
const EVAL_SCENARIOS: Scenario[] = [
  { name: 'evals-runs', path: EVALS_PATH },
  { name: 'evals-run-detail', path: `${EVALS_PATH}&ev=runs&evrun=evr_failed002` },
  {
    name: 'evals-run-void',
    path: `${EVALS_PATH}&ev=runs&evrun=evr_failed002`,
    mock: async (page) => {
      await page.route(
        (u) => u.pathname === `/api/v1/projects/${PROJECT_ID}`,
        (route) => route.fulfill(fulfillJson(200, { ...projects[0], can_admin: true, can_edit: true })),
      );
    },
    prepare: async (page) => {
      await page.getByRole('button', { name: 'Void run' }).click();
      await page.getByRole('dialog', { name: 'Void this run?' }).waitFor();
    },
  },
  { name: 'evals-suites', path: `${EVALS_PATH}&ev=suites` },
  { name: 'evals-suite-detail', path: `${EVALS_PATH}&ev=suites&suite=evs_clinical0002` },
  { name: 'evals-suite-reference', path: `${EVALS_PATH}&ev=suites&suite=evs_phi00000001` },
  { name: 'evals-compare', path: `${EVALS_PATH}&ev=compare&a=evr_trusted01&b=evr_failed002` },
  {
    name: 'evals-empty',
    path: EVALS_PATH,
    mock: async (page) => {
      await page.route(
        (u) => u.pathname === `/api/v1/projects/${PROJECT_ID}/eval-runs`,
        (route) => route.fulfill(fulfillJson(200, { runs: [], next_cursor: null })),
      );
    },
  },
  {
    name: 'evals-gated',
    path: EVALS_PATH,
    mock: async (page) => {
      await page.route(
        (u) => u.pathname === `/api/v1/projects/${PROJECT_ID}`,
        (route) => route.fulfill(fulfillJson(200, { ...projects[0], effective_tier: 'free' })),
      );
    },
  },
  { name: 'artifacts', path: ARTIFACTS_PATH },
  { name: 'artifact-detail', path: `${ARTIFACTS_PATH}&art=art_model_v25` },
  {
    name: 'artifact-family',
    path: `${ARTIFACTS_PATH}&family=model:note-summarizer`,
    mock: async (page) => {
      await page.route(
        (u) => u.pathname === `/api/v1/projects/${PROJECT_ID}`,
        (route) => route.fulfill(fulfillJson(200, { ...projects[0], can_admin: true, can_edit: true })),
      );
    },
  },
];

// For You, the dashboard home (tk_dc118ffd6e804a9a): full, caught up,
// loading, error, reduced motion, and its open disclosures and panels.
const FY_FEED = (u: URL) => u.pathname === '/api/v1/me/for-you';
const FOR_YOU_SCENARIOS: Scenario[] = [
  { name: 'for-you', path: '/' },
  {
    name: 'for-you-caught-up',
    path: '/',
    mock: async (page) => {
      await page.route(FY_FEED, (route) => route.fulfill(fulfillJson(200, fyCaughtUpFeed())));
    },
    prepare: async (page) => {
      await page.getByRole('heading', { name: /all caught up/ }).waitFor();
      await page.waitForTimeout(1800);
    },
  },
  {
    name: 'for-you-loading',
    path: '/',
    waitUntil: 'load',
    mock: async (page) => {
      // Never answered: the page stays on its loading skeleton.
      await page.route(FY_FEED, () => undefined);
    },
    prepare: async (page) => {
      await page.getByRole('status').filter({ hasText: 'Loading what needs you' }).waitFor();
    },
  },
  {
    name: 'for-you-error',
    path: '/',
    mock: async (page) => {
      await page.route(FY_FEED, (route) =>
        route.fulfill(fulfillJson(503, { error: { code: 'unavailable', message: 'The feed is temporarily unavailable.' } })),
      );
    },
    prepare: async (page) => {
      await page.getByRole('button', { name: 'Try again' }).waitFor();
    },
  },
  {
    name: 'for-you-reduced-motion',
    path: '/',
    mock: async (page) => {
      await page.emulateMedia({ reducedMotion: 'reduce' });
    },
    prepare: async (page) => {
      await page.getByRole('button', { name: 'Next item' }).waitFor();
    },
  },
  {
    name: 'for-you-more-context',
    path: '/',
    prepare: async (page) => {
      await page.getByRole('button', { name: /More context/ }).first().click();
      await page.getByText("Why you're seeing it").first().waitFor();
      await page.waitForTimeout(400);
    },
  },
  {
    name: 'for-you-more-context-details',
    path: '/',
    prepare: async (page) => {
      await page.getByRole('button', { name: /More context/ }).first().click();
      await page.getByText("Why you're seeing it").first().waitFor();
      await page.locator('details.techbox > summary').first().click();
      await page.getByText('Why it ranks here').first().waitFor();
      await page.waitForTimeout(400);
    },
  },
  {
    name: 'for-you-acknowledge',
    path: '/',
    prepare: async (page) => {
      await page.getByRole('button', { name: /Acknowledge/ }).first().click();
      await page.getByRole('button', { name: 'Create ticket' }).waitFor();
    },
  },
  {
    name: 'for-you-snooze-menu',
    path: '/',
    prepare: async (page) => {
      // Phones keep Snooze behind "More actions".
      const more = page.getByRole('button', { name: 'More actions' }).first();
      if (await more.isVisible()) await more.click();
      await page.getByRole('button', { name: /^Snooze/ }).filter({ visible: true }).first().click();
      await page.getByRole('menu', { name: 'Snooze until' }).waitFor();
    },
  },
  {
    name: 'for-you-remind-composer',
    path: '/',
    prepare: async (page) => {
      await page.getByRole('button', { name: 'Send a reminder to Kemi' }).click();
      await page.getByRole('textbox', { name: 'Message' }).waitFor();
    },
  },
  {
    name: 'for-you-before-you-start',
    path: '/',
    prepare: async (page) => {
      await page.getByRole('button', { name: /Before you start/ }).first().click();
      await page.getByText(/A service key is its minter/).waitFor();
    },
  },
  {
    name: 'for-you-shortcuts',
    path: '/',
    prepare: async (page) => {
      await page.getByRole('heading', { name: 'On your radar' }).waitFor();
      await page.keyboard.press('?');
      await page.getByRole('dialog', { name: 'Keyboard shortcuts' }).waitFor();
    },
  },
];
// Approval cards: the inline Approve / Reject panels and the stamp.
const FY_APPROVAL = (page: import('@playwright/test').Page) => page.locator('[data-key="fy_appr1"]');
FOR_YOU_SCENARIOS.push(
  {
    name: 'for-you-approval-card',
    path: '/',
    prepare: async (page) => {
      await FY_APPROVAL(page).waitFor();
      await FY_APPROVAL(page).scrollIntoViewIfNeeded();
    },
  },
  {
    name: 'for-you-approve-panel',
    path: '/',
    prepare: async (page) => {
      await FY_APPROVAL(page).getByRole('button', { name: /^Approve/ }).click();
      await page.getByRole('textbox', { name: 'Reason' }).waitFor();
      await page.getByRole('textbox', { name: 'Reason' }).fill('Secret read path reviewed; the value is never logged.');
    },
  },
  {
    name: 'for-you-reject-error',
    path: '/',
    prepare: async (page) => {
      const more = FY_APPROVAL(page).getByRole('button', { name: 'More actions' });
      if (await more.isVisible()) await more.click();
      await FY_APPROVAL(page).getByRole('button', { name: /^Reject$/ }).click();
      await page.getByRole('button', { name: 'Reject with this reason' }).click();
      await page.getByRole('alert').filter({ hasText: 'Add a reason' }).waitFor();
    },
  },
  {
    name: 'for-you-approved-stamp',
    path: '/',
    mock: async (page) => {
      await page.route(
        (u) => u.pathname === '/api/v1/approval-requests/apr_19f2c4/decide',
        (route) => route.fulfill(fulfillJson(200, {
          id: 'apr_19f2c4', state: 'approved', approved_count: 2, required_count: 2, decisions: [],
        })),
      );
    },
    prepare: async (page) => {
      await FY_APPROVAL(page).getByRole('button', { name: /^Approve/ }).click();
      await page.getByRole('textbox', { name: 'Reason' }).fill('Reviewed.');
      await FY_APPROVAL(page).locator('.panel').getByRole('button', { name: 'Approve', exact: true }).click();
      await page.getByText('Approved · 2 of 2').first().waitFor();
    },
  },
  {
    name: 'for-you-raise-limit',
    path: '/',
    mock: async (page) => {
      await page.route(
        (u) => u.pathname === `/api/v1/projects/${FY_PROJECT}/loops`,
        (route) => route.fulfill(fulfillJson(200, fyLoops)),
      );
    },
    prepare: async (page) => {
      await page.locator('[data-key="fy_loop1"]').getByRole('button', { name: /^Raise limit/ }).click();
      await page.getByRole('radiogroup', { name: 'New limit' }).waitFor();
    },
  },
);
FOR_YOU_SCENARIOS.push({
  name: 'for-you-more-actions',
  path: '/',
  prepare: async (page) => {
    const more = page.getByRole('button', { name: 'More actions' }).first();
    if (await more.isVisible()) await more.click();
  },
});
// A 79-item "Worth a second look": the first 10 with Show 69 more, then
// expanded; and a section the feed returned only part of (30 of 312).
const FY_LONG = (feed: ReturnType<typeof fyLongFeed>) => async (page: Page) => {
  await page.route(FY_FEED, (route) => route.fulfill(fulfillJson(200, feed)));
};
FOR_YOU_SCENARIOS.push(
  {
    name: 'for-you-long-collapsed',
    path: '/',
    mock: FY_LONG(fyLongFeed()),
    prepare: async (page) => {
      const btn = page.getByRole('button', { name: 'Show 69 more' });
      await btn.waitFor();
      await page.waitForTimeout(1800);
      await btn.scrollIntoViewIfNeeded();
    },
  },
  {
    name: 'for-you-long-expanded',
    path: '/',
    mock: FY_LONG(fyLongFeed(30, 312)),
    prepare: async (page) => {
      await page.getByRole('button', { name: 'Show 20 more' }).click();
      await page.getByText('Showing 30 of 312. More appear as you clear these.').waitFor();
      await page.waitForTimeout(1800);
    },
  },
);
const FOR_YOU_WIDTHS = [400, 768, 1280];


// External contacts (GitHub #125): Organization -> Contacts, the "To confirm"
// queue, a contact's page with its dialogs, and contacts on meetings and tickets.
const CONTACTS = '/settings/organization?tab=contacts';
const CONTACT_SCENARIOS: Scenario[] = [
  { name: 'org-contacts', path: CONTACTS },
  { name: 'org-contacts-to-confirm', path: `${CONTACTS}&view=confirm` },
  {
    name: 'org-contacts-to-confirm-existing',
    path: `${CONTACTS}&view=confirm`,
    prepare: async (page) => {
      await page.getByRole('button', { name: 'Existing contact…' }).first().click();
      await page.getByRole('button', { name: /Who is “Priya”/ }).click();
      await page.getByRole('listbox').waitFor();
    },
  },
  { name: 'org-contact-detail', path: `${CONTACTS}&contact=${CONTACT_ID}` },
  {
    name: 'org-contact-create-duplicate',
    path: CONTACTS,
    prepare: async (page) => {
      await page.getByRole('button', { name: 'New contact' }).click();
      const dlg = page.getByRole('dialog', { name: 'New contact' });
      await dlg.getByRole('textbox', { name: 'Name', exact: true }).fill('priya raman');
      await dlg.getByText('Possible duplicate').waitFor();
    },
  },
  {
    name: 'org-contact-merge-preview',
    path: `${CONTACTS}&contact=${CONTACT_ID}`,
    prepare: async (page) => {
      await page.getByRole('button', { name: 'Merge…' }).click();
      const dlg = page.getByRole('dialog', { name: /Merge into/ });
      await dlg.getByRole('button', { name: 'Duplicate contact' }).click();
      await page.getByRole('option', { name: /Marta/ }).click();
      await dlg.getByTestId('merge-preview').waitFor();
    },
  },
  {
    name: 'org-contact-delete-confirm',
    path: `${CONTACTS}&contact=${CONTACT_ID}`,
    prepare: async (page) => {
      await page.getByRole('link', { name: /Collect on-call sign-off/ }).waitFor();
      await page.getByRole('button', { name: 'Delete' }).click();
      await page.getByRole('dialog', { name: /Delete Jordan Okafor/ }).waitFor();
    },
  },
  {
    // A participant and an action-item owner matched to a contact.
    name: 'meeting-contact-owner',
    path: `/projects/${PROJECT}?tab=work&sub=meetings&meeting=${MEETING_ID}`,
    mock: async (page) => {
      const withContact = {
        ...meetingDetail,
        participants: meetingDetail.participants.map((p) =>
          p.id === 'mp_f5' ? { ...p, resolution_method: 'manual', contact_id: CONTACT_ID, contact: contactRef } : p,
        ),
      };
      await page.route(
        (u) => u.pathname === `/api/v1/meetings/${MEETING_ID}`,
        (route) => route.fulfill(fulfillJson(200, withContact)),
      );
    },
    prepare: async (page) => {
      await page.getByTestId('external-badge').first().waitFor();
    },
  },
  {
    name: 'ticket-contact-assignee',
    path: `/projects/${PROJECT}?tab=work&sub=tickets&ticket=tk_fixture2`,
    mock: async (page) => {
      const base = tickets.find((t) => t.id === 'tk_fixture2')!;
      await page.route(
        (u) => u.pathname === `/api/v1/projects/${PROJECT}/tickets/tk_fixture2`,
        (route) =>
          route.fulfill(
            fulfillJson(200, { ...base, assigned_to: null, assigned_user_id: null, assigned_user: null, assigned_contact_id: CONTACT_ID, assigned_contact: contactRef }),
          ),
      );
    },
    prepare: async (page) => {
      await page.getByTestId('external-badge').first().waitFor();
    },
  },
  {
    name: 'ticket-reassign-contacts',
    path: `/projects/${PROJECT}?tab=work&sub=tickets&ticket=tk_fixture2`,
    prepare: async (page) => {
      await page.getByRole('button', { name: /^Reassign,/ }).click();
      const editor = page.getByRole('group', { name: 'Reassign ticket' });
      await editor.getByRole('button', { name: 'Assignee' }).click();
      await editor.getByRole('option', { name: /Jordan Okafor/ }).click();
      await editor.getByText(/no one is notified/).waitFor();
    },
  },
];

// Session detail: a captured session's conversation (user, assistant, tool
// calls and tool results), its Changes, Summary and Audit tabs, and the same
// tabs empty for a session with nothing recorded.
const sessionTab = (tab: string, ready: string) => async (page: Page) => {
  await page.getByRole('tab', { name: tab }).click();
  await page.getByText(ready).first().waitFor();
};
const SESSION_DETAIL_SCENARIOS: Scenario[] = [
  {
    name: 'session-detail-conversation',
    path: `/sessions/${SESSION_ID}`,
    prepare: async (page) => {
      await page.getByText('All 24 billing tests pass.').first().waitFor();
    },
  },
  { name: 'session-detail-changes', path: `/sessions/${SESSION_ID}`, prepare: sessionTab('Changes', 'tests/billing/test_webhooks.py') },
  { name: 'session-detail-summary', path: `/sessions/${SESSION_ID}`, prepare: sessionTab('Summary', 'Files modified') },
  {
    // A report with one finding opened, so its evidence and actions show.
    name: 'session-detail-audit',
    path: `/sessions/${SESSION_ID}`,
    prepare: async (page) => {
      await sessionTab('Audit', 'Trust Score')(page);
      await page.getByRole('button', { name: /hallucination 92%/ }).click();
      await page.getByText('1 failed, 23 passed in 2.41s').first().waitFor();
    },
  },
  {
    name: 'session-detail-conversation-empty',
    path: `/sessions/${EMPTY_SESSION_ID}`,
    prepare: async (page) => {
      await page.getByText('No messages yet').waitFor();
    },
  },
  { name: 'session-detail-changes-empty', path: `/sessions/${EMPTY_SESSION_ID}`, prepare: sessionTab('Changes', 'No file changes recorded') },
  { name: 'session-detail-summary-empty', path: `/sessions/${EMPTY_SESSION_ID}`, prepare: sessionTab('Summary', 'No summary yet') },
  { name: 'session-detail-audit-empty', path: `/sessions/${EMPTY_SESSION_ID}`, prepare: sessionTab('Audit', 'Run Audit') },
];

// Empty states drawn as a 20 px icon in a 40 px circle (design phase 1c
// follow-up), and the public share page's error.
const emptyList = (pathname: string, body: unknown) => async (page: Page) => {
  await page.route(
    (u) => u.pathname === pathname,
    (route) => route.fulfill(fulfillJson(200, body)),
  );
};
const EMPTY_STATE_SCENARIOS: Scenario[] = [
  {
    name: 'handoffs-inbox-empty',
    path: '/handoffs',
    mock: emptyList('/api/v1/handoffs/inbox', { handoffs: [], total: 0 }),
    prepare: async (page) => {
      await page.getByText('No handoffs received yet').waitFor();
    },
  },
  {
    name: 'handoffs-sent-empty',
    path: '/handoffs',
    mock: emptyList('/api/v1/handoffs/sent', { handoffs: [], total: 0 }),
    prepare: async (page) => {
      await page.getByRole('tab', { name: 'Sent' }).click();
      await page.getByText('No handoffs sent yet').waitFor();
    },
  },
  {
    name: 'agent-runs-empty',
    path: `/projects/${PROJECT_ID}?tab=work&sub=agent-runs`,
    mock: emptyList(`/api/v1/projects/${PROJECT_ID}/agent-runs`, []),
    prepare: async (page) => {
      await page.getByText('No runs yet').waitFor();
    },
  },
  {
    name: 'share-not-found',
    path: '/s/revoked-token',
    prepare: async (page) => {
      await page.getByRole('heading', { name: 'Link Not Found' }).waitFor();
    },
  },
];

const RUNS: Array<{ width: number; scenarios: Scenario[] }> = [
  ...WIDTHS.map((width) => ({ width, scenarios: PAGES })),
  ...SHELL_WIDTHS.map((width) => ({ width, scenarios: SHELL_SCENARIOS })),
  ...OVERLAY_WIDTHS.map((width) => ({ width, scenarios: OVERLAY_SCENARIOS })),
  ...OVERLAY_WIDTHS.map((width) => ({ width, scenarios: TOOLTIP_SCENARIOS })),
  ...OVERLAY_WIDTHS.map((width) => ({ width, scenarios: ASSISTANT_SCENARIOS })),
  ...OVERLAY_WIDTHS.map((width) => ({ width, scenarios: JUDGE_TEST_SCENARIOS })),
  ...OVERLAY_WIDTHS.map((width) => ({ width, scenarios: JIRA_MAPPING_SCENARIOS })),
  ...OVERLAY_WIDTHS.map((width) => ({ width, scenarios: GROUP_SCENARIOS })),
  ...OVERLAY_WIDTHS.map((width) => ({ width, scenarios: CONFLUENCE_SCENARIOS })),
  ...OVERLAY_WIDTHS.map((width) => ({ width, scenarios: MARKETPLACE_SCENARIOS })),
  ...INTEGRATION_WIDTHS.map((width) => ({ width, scenarios: INTEGRATION_SCENARIOS })),
  ...INTEGRATION_WIDTHS.map((width) => ({ width, scenarios: TICKET_SCENARIOS })),
  ...TICKETS_LIST_WIDTHS.map((width) => ({ width, scenarios: TICKETS_LIST_SCENARIOS })),
  ...OVERLAY_WIDTHS.map((width) => ({ width, scenarios: TIMELINE_SCENARIOS })),
  { width: 1440, scenarios: PANE_WIDE_SCENARIOS },
  { width: 1024, scenarios: PANE_SLIDEOVER_SCENARIOS },
  { width: 390, scenarios: PANE_PHONE_SCENARIOS },
  ...TICKETS_PHASE3_WIDTHS.map((width) => ({ width, scenarios: TICKETS_PHASE3_SCENARIOS })),
  ...OVERLAY_WIDTHS.map((width) => ({ width, scenarios: ORG_KEY_SCENARIOS })),
  ...INTEGRATION_WIDTHS.map((width) => ({ width, scenarios: TEMPLATE_EDITOR_SCENARIOS })),
  ...INTEGRATION_WIDTHS.map((width) => ({ width, scenarios: MEETING_SCENARIOS })),
  ...INTEGRATION_WIDTHS.map((width) => ({ width, scenarios: LOOP_SCENARIOS })),
  ...INTEGRATION_WIDTHS.map((width) => ({ width, scenarios: WORKFLOW_SCENARIOS })),
  ...INTEGRATION_WIDTHS.map((width) => ({ width, scenarios: EVAL_SCENARIOS })),
  ...FOR_YOU_WIDTHS.map((width) => ({ width, scenarios: FOR_YOU_SCENARIOS })),
  ...INTEGRATION_WIDTHS.map((width) => ({ width, scenarios: CONTACT_SCENARIOS })),
  ...WIDTHS.map((width) => ({ width, scenarios: SESSION_DETAIL_SCENARIOS })),
  ...WIDTHS.map((width) => ({ width, scenarios: EMPTY_STATE_SCENARIOS })),
];

for (const theme of THEMES) {
  for (const { width, scenarios } of RUNS) {
    test.describe(`${theme} ${width}`, () => {
      test.use({ viewport: { width, height: 900 }, colorScheme: theme });

      for (const pg of scenarios) {
        test(pg.name, async ({ page }) => {
          const misses = await mockApi(page);
          if (pg.mock) await pg.mock(page);
          const errors: string[] = [];
          page.on('pageerror', (e) => errors.push(`pageerror: ${e.message}`));
          page.on('console', (m) => {
            if (m.type() === 'error') errors.push(`console: ${m.text()}`);
          });

          await page.addInitScript(
            ({ key, base, theme }) => {
              try {
                sessionStorage.setItem('sessionfs_auth', JSON.stringify({ apiKey: key, baseUrl: base }));
                localStorage.setItem('sfs-theme', theme);
              } catch {
                /* storage unavailable */
              }
            },
            { key: FAKE_KEY, base: BASE_URL, theme },
          );

          await page.goto(pg.path, { waitUntil: pg.waitUntil ?? 'networkidle' });
          // Lazy chunks and react-query settle after the network goes quiet.
          await page.waitForTimeout(400);
          if (pg.prepare) {
            await pg.prepare(page);
            await page.waitForTimeout(150);
          }

          const file = `${pg.name}__${theme}__${width}.png`;
          await page.screenshot({ path: join(OUT, file), fullPage: true });
          // Requests the page made up to the capture (plus a short settle for
          // ones already in flight) are deterministic: an unmocked one fails
          // the scenario. Anything later (a poll timer, a refetch racing the
          // axe run) is only reported, so timing can't make a scenario flaky.
          await page.waitForTimeout(250);
          const capturedMisses = [...new Set(misses)];

          const metrics = await page.evaluate(() => {
            const el = document.scrollingElement!;
            const text = document.body.innerText.trim();
            return {
              scrollWidth: el.scrollWidth,
              innerWidth: window.innerWidth,
              textLength: text.length,
              hasBoundary: /something went wrong|unexpected error|failed to load/i.test(text),
              loginShown: location.pathname === '/login',
              sample: text.slice(0, 80).replace(/\s+/g, ' '),
            };
          });

          // document scrollWidth misses content clipped by an overflow-hidden ancestor, so
          // also look for visible elements whose right edge is past the viewport.
          const clipped = await page.evaluate(() => {
            const vw = window.innerWidth;
            const out: string[] = [];
            const describe = (el: Element) =>
              `${el.tagName.toLowerCase()}${el.id ? '#' + el.id : ''}${
                typeof el.className === 'string' && el.className
                  ? '.' + el.className.trim().split(/\s+/).slice(0, 3).join('.')
                  : ''
              }`;
            const inScroller = (el: Element) => {
              for (let p = el.parentElement; p && p !== document.body; p = p.parentElement) {
                const o = getComputedStyle(p).overflowX;
                if ((o === 'auto' || o === 'scroll') && p.scrollWidth > p.clientWidth) return true;
              }
              return false;
            };
            for (const el of Array.from(document.body.querySelectorAll('*'))) {
              const r = el.getBoundingClientRect();
              if (r.width === 0 || r.height === 0 || r.right <= vw + 1) continue;
              const cs = getComputedStyle(el);
              if (cs.visibility === 'hidden' || cs.display === 'none' || Number(cs.opacity) === 0) continue;
              if (r.left >= vw || el.closest('[aria-hidden="true"], .sr-only')) continue;
              if (inScroller(el) || cs.pointerEvents === 'none') continue;
              out.push(`${describe(el)} right=${Math.round(r.right)}`);
            }
            return out.slice(0, 8);
          });

          let broken: string | null = null;
          if (metrics.loginShown) broken = 'redirected to /login (auth seed not honoured)';
          else if (metrics.textLength < 40) broken = `near-blank page (${metrics.textLength} chars)`;
          else if (metrics.hasBoundary) broken = `error text on page: "${metrics.sample}"`;

          await page.addScriptTag({ path: AXE_PATH });
          const axe = await page.evaluate(async () => {
            // eslint-disable-next-line @typescript-eslint/no-explicit-any
            const res = await (window as any).axe.run(document, { resultTypes: ['violations'] });
            // eslint-disable-next-line @typescript-eslint/no-explicit-any
            return res.violations.map((v: any) => ({
              id: v.id,
              impact: v.impact,
              nodes: v.nodes.length,
              targets: v.nodes
                .slice(0, 3)
                .map((n: any) => String(n.target.join(' ')).slice(0, 120)),
              detail: v.nodes
                .slice(0, 12)
                .map((n: any) => `${String(n.target.join(' ')).slice(0, 70)} :: ${(n.any[0]?.message || n.failureSummary || '').slice(0, 150)}`),
            }));
          });

          const row = {
            page: pg.name,
            theme,
            width,
            file,
            overflowPx: Math.max(0, metrics.scrollWidth - metrics.innerWidth),
            broken,
            clipped,
            errors: [...new Set(errors)].slice(0, 5),
            unmocked: capturedMisses,
            lateUnmocked: [...new Set(misses)].filter((m) => !capturedMisses.includes(m)),
            axe,
          };
          appendFileSync(join(OUT, 'report.jsonl'), JSON.stringify(row) + '\n');
          // Layout and a11y findings are collected into the report. An
          // unmocked API call fails the scenario: the page rendered against a
          // 501 rather than fixture data, so the screenshot can't be trusted
          // and the fixtures have drifted from the client.
          expect(row.unmocked, 'API requests with no fixture in e2e/fixtures/mock-api.ts').toEqual([]);
        });
      }
    });
  }
}
