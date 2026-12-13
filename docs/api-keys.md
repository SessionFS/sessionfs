# API Keys

*v0.10.10+ — scoped service keys for cloud agents; v0.10.11+ — CLI surface.*

SessionFS supports two kinds of API keys:

| Kind | Created via | Scopes | Intended for |
|---|---|---|---|
| **Personal user key** | `sfs auth keys create` (or `POST /api/v1/auth/me/api-keys`) | Inherits the owning user's permissions (`scopes=["*"]`) | Interactive use, scripting, single-developer CI, anywhere a human's authority is the right ceiling. |
| **Scoped service key** | `sfs admin service-keys create` (or `POST /api/v1/orgs/{org_id}/service-keys`) | Enumerated capability scopes (e.g. `handoffs:write`, `tickets:read`) | Cloud agents (Bedrock, Vertex), CI runners (GitHub Actions, GitLab MR), Slack/PagerDuty bots — anywhere a non-human caller acts on behalf of an org. |

**Service keys are the recommended credential for any non-human caller**, even when a personal key would technically work. The scope vocabulary gives you a least-privilege envelope and audit trail that a wildcard-permissioned personal key cannot match.

---

## Service keys

### When to mint one

At v0.10.19 the live capabilities are **handoff lifecycle**, **CI agent runs**, **ticket triage**, **knowledge intake**, and **runtime persona load** (see [Scope vocabulary](#scope-vocabulary) for the current opt-in status):

- A cloud agent (Bedrock action group, Vertex function calling) that sends and claims handoffs on behalf of users — give it `handoffs:write`.
- A GitHub Actions or GitLab MR runner that reports build/review findings — give it `agent_runs:write`. The same key can also `POST /handoffs/{id}/comments` if you add `handoffs:write`.
- A triage or workflow bot that polls tickets, creates tickets, reads comments/review state, posts triage comments, and moves tickets through start/complete — give it `tickets:read` and `tickets:write`.
- An autonomous research agent that loads its runtime persona, searches project knowledge, adds findings, and opens follow-up tickets — give it `personas:read`, `knowledge:read`, `knowledge:write`, and `tickets:write`.

For workloads that depend on the remaining reserved scopes (rules updates, read-side handoffs/sessions/agent-runs), continue using personal user keys until their route opt-in lands. The bookkeeping is identical — `SESSIONFS_API_KEY` works for either kind — so the eventual migration is just one line per CI job (the mint command's `--scope` flags).

Service keys live on an organization, are minted by an org admin, and are enforced **deny-by-default**: a service key can only call routes that explicitly opted in via `require_scope(...)` and only when one of the route's required scopes is in the key's scope list. Every other route (read-side, dashboard, billing, ungated writes) rejects service keys with `service_key_not_allowed` (see [Errors](#errors) below).

### Scope vocabulary

The capability scopes defined for service keys (including `devices:report`). The `*` wildcard is **reserved for legacy personal user keys** and is rejected at create time for service keys.

**Route opt-in is incremental.** v0.10.10 shipped the auth machinery (`require_scope(...)` decorator + `AuthContext`) and converted a first wave of write routes. Later releases opted in ticket read/write, ticket create, the knowledge intake routes, and persona CRUD. Remaining read-side routes and higher-trust write surfaces stay on the legacy `get_current_user` dependency for now and reject service keys with `service_key_not_allowed`.

| Scope | Status today | Routes that accept it |
|---|---|---|
| `handoffs:write` | ✅ live | `POST /api/v1/handoffs`, `POST /api/v1/handoffs/{id}/claim`, `POST /api/v1/handoffs/{id}/revoke`, `POST /api/v1/handoffs/{id}/decline`, `POST /api/v1/handoffs/{id}/comments` |
| `agent_runs:write` | ✅ live | `POST /api/v1/projects/{project_id}/agent-runs`, `POST /api/v1/projects/{project_id}/agent-runs/{run_id}/complete` |
| `tickets:read` | ✅ live | `GET /api/v1/tickets/{ticket_id}`, `GET /api/v1/projects/{project_id}/tickets`, `GET /api/v1/projects/{project_id}/tickets/{ticket_id}`, `GET /api/v1/projects/{project_id}/tickets/{ticket_id}/comments`, `GET /api/v1/projects/{project_id}/tickets/{ticket_id}/review-state` |
| `tickets:write` | ✅ live | `POST /api/v1/projects/{project_id}/tickets`, `POST /api/v1/projects/{project_id}/tickets/{ticket_id}/comments`, `POST /api/v1/projects/{project_id}/tickets/{ticket_id}/start`, `POST /api/v1/projects/{project_id}/tickets/{ticket_id}/complete` |
| `knowledge:read` | ✅ live | `GET /api/v1/projects/{project_id}/entries`, `GET /api/v1/projects/{project_id}/entries/{entry_id}` |
| `knowledge:write` | ✅ live | `POST /api/v1/projects/{project_id}/entries/add`, `PUT /api/v1/projects/{project_id}/entries/{entry_id}`, `PUT /api/v1/projects/{project_id}/entries/{entry_id}/refresh`, `PUT /api/v1/projects/{project_id}/entries/{entry_id}/promote`, `PUT /api/v1/projects/{project_id}/entries/{entry_id}/supersede` |
| `personas:read` | ✅ live | `GET /api/v1/projects/{project_id}/personas`, `GET /api/v1/projects/{project_id}/personas/{name}`, `GET /api/v1/orgs/{org_id}/personas`, `GET /api/v1/orgs/{org_id}/personas/{name}` (key's own org only) |
| `personas:write` | ✅ live | `POST /api/v1/projects/{project_id}/personas`, `PUT /api/v1/projects/{project_id}/personas/{name}`, `DELETE /api/v1/projects/{project_id}/personas/{name}`, and the same three under `/api/v1/orgs/{org_id}/personas` (key's own org only; refused for keys limited to specific projects) |
| `sessions:read` | reserved | — |
| `handoffs:read` | reserved | — |
| `rules:read` | reserved | — |
| `rules:write` | reserved | — |
| `agent_runs:read` | ✅ live | `GET /api/v1/projects/{project_id}/agent-runs`, `GET /api/v1/projects/{project_id}/agent-runs/{run_id}` |
| `loops:read` | ✅ live | `GET /api/v1/projects/{project_id}/loops`, `GET /api/v1/projects/{project_id}/loops/{loop_id}`, `GET /api/v1/projects/{project_id}/loop-checklist`, `GET /api/v1/projects/{project_id}/loop-checklist.md`, `GET /api/v1/projects/{project_id}/tickets/{ticket_id}/loop-report`, `GET /api/v1/projects/{project_id}/loop-insights`, `GET /api/v1/projects/{project_id}/tickets/{ticket_id}/story` (read-only review-loop rollups) |
| `loops:write` | ✅ live | `POST /api/v1/projects/{project_id}/loops` (also requires editor standing for user keys; `cost_budget_usd` is org-admin only), `POST /api/v1/projects/{project_id}/loop-checklist`, `POST /api/v1/projects/{project_id}/loop-checklist/seed`, `PATCH /api/v1/projects/{project_id}/loop-checklist/{item_id}`, `POST /api/v1/projects/{project_id}/agent-runs/start-worker` (also needs `tickets:write` + `agent_runs:write`), `POST /api/v1/projects/{project_id}/agent-runs/{run_id}/finish` (also needs `agent_runs:write`), `POST /api/v1/projects/{project_id}/loops/{loop_id}/rounds` (also needs `tickets:write` + `agent_runs:write` + `work_queues:write`) |
| `work_queues:read` | ✅ live | `GET /api/v1/projects/{project_id}/work-queues`, `GET /api/v1/projects/{project_id}/work-queues/{queue_id}` |
| `work_queues:write` | ✅ live | `POST /api/v1/projects/{project_id}/work-queues`, `POST .../work-queues/{queue_id}/status`, `POST .../work-queues/{queue_id}/step`, `POST .../work-queues/{queue_id}/step/complete` (acting also requires the downstream `tickets:write` / `agent_runs:write`) |
| `reminders:read` | ✅ live | `GET /api/v1/me/reminders`, `GET /api/v1/me/reminders/{id}`, `GET /api/v1/me/reminders/{id}/notes`, `GET /api/v1/projects/{project_id}/meetings/{meeting_id}/reminders`, `GET /api/v1/projects/{project_id}/tickets/{ticket_id}/reminders` (only reminders whose source project is in the key's org and allowlist) |
| `reminders:write` | ✅ live | `POST /api/v1/me/reminders` (for the minter only, on a project source), `PATCH /api/v1/me/reminders/{id}`, `DELETE /api/v1/me/reminders/{id}`, `POST /api/v1/me/reminders/{id}/snooze`, `POST /api/v1/me/reminders/{id}/notes` |
| `contacts:read` | ✅ live | `GET /api/v1/orgs/{org_id}/contacts`, `GET /api/v1/orgs/{org_id}/contacts/{id}`, `GET /api/v1/orgs/{org_id}/contacts/{id}/references` (the key's own org only; emails are never returned to a service key; references are limited to the minter's readable sources inside the key's allowlist) |
| `contacts:write` | ✅ live | `POST /api/v1/orgs/{org_id}/contacts`, `PATCH /api/v1/orgs/{org_id}/contacts/{id}`, `POST`/`DELETE /api/v1/orgs/{org_id}/contacts/{id}/aliases`. Merge, delete, export and the suggestions queue are user-key only (`403 service_key_not_allowed`) |
| `approvals:read` | ✅ live | `GET /api/v1/orgs/{org_id}/approval-policies` (key's own org only; names and requirements), `GET /api/v1/approval-requests/{request_id}` (only requests on a project in the key's org and allowlist), `GET /api/v1/me/approvals` (requests the key's user could decide, limited to the key's org and allowlist). Read-only: deciding (`POST /api/v1/approval-requests/{request_id}/decide`) and policy writes are user-key only, so a service key gets `403 service_key_not_allowed` |
| `jira:read` | ✅ live | `POST /api/v1/orgs/{org_id}/integrations/jira/search` (the key's own org only, while its minter is an active member; results limited to Jira projects mapped to allowlisted projects the minter can read) |
| `attention:read` | ✅ live | `GET /api/v1/me/for-you`, `GET /api/v1/me/for-you/count`, `GET /api/v1/me/for-you/items/{item_key}/context` (the minter's For You feed, limited to the key's org and project allowlist; reminders follow the `reminders:read` source rule, group meetings appear only without an allowlist, dollars never; the context lists related knowledge only with `knowledge:read` and the minter's sessions only with `sessions:read`). `POST /api/v1/me/for-you/hide` takes a user key |
| `evals:read` | ✅ live | `GET /api/v1/projects/{project_id}/eval-suites`, `GET .../eval-suites/{suite}`, `GET .../eval-suites/{suite}/cases`, `GET .../eval-runs`, `GET .../eval-runs/compare`, `GET .../eval-runs/{run_id}`, `GET .../eval-runs/{run_id}/cases`, `GET .../eval-runs/{run_id}/results`, `GET .../artifact-families/{kind}/{name}/evals` (see [evals.md](evals.md); dollars never) |
| `evals:write` | ✅ live | `POST /api/v1/projects/{project_id}/eval-runs` (the key becomes the run's grader), `POST .../eval-runs/{run_id}/results`, `POST .../eval-runs/{run_id}/finish`. Suite and case writes, suite disable and run void need a user key (`403 service_key_not_allowed`) |
| `artifacts:read` | ✅ live | `GET /api/v1/projects/{project_id}/artifacts`, `GET .../artifacts/{id}`, `GET .../artifacts/{id}/lineage`, `GET .../artifacts/{id}/promotion-check`, `GET .../artifact-families`, `GET .../artifact-families/{kind}/{name}/requirements`, `GET .../artifact-families/{kind}/{name}/evals` |
| `artifacts:write` | ✅ live | `POST /api/v1/projects/{project_id}/artifacts`, `PUT .../artifacts/{id}/tags`, `POST .../artifacts/{id}/deprecate`, `POST .../artifact-edges`, `DELETE .../artifact-edges/{edge_id}`. Promote, family requirements and hard delete need a user key |
| `devices:report` | ✅ live | `POST /api/v1/devices/me/policy-report` (skills-policy compliance from `sfs skill pull` / the daemon, CI runners included); `GET /api/v1/devices/me/policy` also accepts `skills:read` |
| `retrieval_audit:read` | reserved | — |
| `skills_verify:run` | ✅ live (platform, tier-coupled) | `POST /api/v1/admin/skills/verify/jobs/claim`, `GET /api/v1/admin/skills/verify/jobs/{job_id}/projection`, `POST /api/v1/admin/skills/verify/jobs/{job_id}/result`. The works-in harness credential: only a platform admin may mint or rotate a key with it, a key minted by anyone else is refused, and the key stops working once the user it runs as or the admin who minted or last rotated it is no longer an active platform admin |
| `skills_registry:poll` | ✅ live (platform, tier-coupled) | `POST /api/v1/admin/skills/registries/poll`. The registry poller's scheduler credential (Cloud Scheduler, the Helm CronJob, `sfs admin registries poll` in cron): only a platform admin may mint or rotate a key with it, a key minted by anyone else is refused, and the key stops working once the user it runs as or the admin who minted or last rotated it is no longer an active platform admin |
| `platform_sweeps:run` | ✅ live (platform, tier-coupled) | `POST /api/v1/admin/skills/catalogs/regenerate`, `POST /api/v1/admin/skills/verify` (the sweep that queues verification jobs, not the harness protocol), `POST /api/v1/admin/marketplace/freshness/sweep`, `POST /api/v1/admin/skills/rescan`, `POST /api/v1/admin/marketplace/publishers/recheck`, `POST /api/v1/admin/github-webhook-deliveries/sweep` (and its `/purge` alias), `POST /api/v1/admin/sweeps/kb-compile`, `POST /api/v1/admin/sweeps/org-digest`, `POST /api/v1/admin/sweeps/helper-retention`, `POST /api/v1/admin/sweeps/ticket-notifications`, `POST /api/v1/admin/sweeps/jira-sync`, `POST /api/v1/admin/sweeps/confluence-publish`, `POST /api/v1/admin/sweeps/meeting-retention`, `POST /api/v1/admin/sweeps/reminders-due`, `POST /api/v1/admin/sweeps/attention-hides`, `POST /api/v1/admin/sweeps/eval-outputs`, `POST /api/v1/admin/sweeps/idempotency-keys`, `POST /api/v1/admin/sweeps/review-requests`. The scheduled jobs' credential, so they don't need a platform-admin user key: only a platform admin may mint or rotate a key with it, and the key works only while the user it runs as and the admin who minted or last rotated it are both still active platform admins (demote or deactivate either and the key stops). It cannot override the webhook-delivery retention windows (`retention_days`, `tombstone_retention_days`) or run a report-only or forced rescan (`report_only`, `force`): those return `403 sweep_override_not_allowed` and need an admin user key (explicit `false` is accepted). The sweeps' audit rows record `actor_type`, `service_key_id` and `service_key_name` |
| `admin_metrics:read` | ✅ live (platform, tier-coupled) | `GET /api/v1/admin/metrics` (Prometheus text exposition 0.0.4, GitHub #90). The operator-metrics scrape credential: only a platform admin may mint or rotate a key with it, and the key works only while the user it runs as and the admin who minted or last rotated it are both still active platform admins (demote or deactivate either and the key stops) |
| `admin:*` | reserved | — |

**Tier-coupled scopes.** The four `platform` scopes above are *tier-coupled*: they are mint/rotate-only by a platform admin **and** the key keeps working only while both the user it runs as and the admin who minted or last rotated it are still active platform admins. Demoting or deactivating either one stops the key with a `403` that gives a coarse reason (`minter_not_admin`, `owner_not_admin` or `minter_missing`) and the fix (restore the minter, or mint a new key as a user who stays a platform admin); it never names another user or their plan, since the key's holder may not be its minter. Minting and rotating a tier-coupled key returns a `warnings` array with a `minter_tier_coupling` entry so the operator knows before they build a job around it, and `service-keys list` exposes `coupling_ok` (`true`/`false`/`null`) plus `coupling_reason` so a silently-broken key is visible. Platform admins see which account lost standing (`minter no longer admin` / `owner no longer admin`); other org admins see `platform admin standing lapsed`. Elevating to admin, minting, then reverting the elevation yields a key that still won't work — the security rule is unchanged, it's just visible now.

Practically, this means today's service keys are useful for **handoff lifecycle automation** (Bedrock/Vertex bots sending and claiming handoffs, GitHub Actions / GitLab MR runners posting handoff comments), **CI agent runs** (test runners reporting findings), **ticket triage automation** (bots polling tickets, creating follow-ups, reading review state, posting comments, and moving assigned tickets through start/complete), **knowledge intake** (bots searching existing knowledge, adding new entries, and opening tickets for follow-up work), and **persona management** (bots loading runtime persona content and, when explicitly trusted, creating/updating/deactivating project personas). Reserved scopes are safe to include on a key — they just won't unlock any routes until their opt-in lands. The key reject-by-default posture means a leak today exposes only the live scope surface.

The following knowledge endpoints remain user-key only because they are higher-trust, heavier, or dashboard-oriented operations: `POST /api/v1/projects/{project_id}/compile`, `POST /api/v1/projects/{project_id}/rebuild`, `POST /api/v1/projects/{project_id}/entries/dismiss-stale`, `GET /api/v1/projects/{project_id}/health`, and `GET /api/v1/projects/{project_id}/compilations`.

The local session-state persona commands remain user-key only: `sfs persona assume`, `sfs persona forget`, and the MCP `assume_persona` / `forget_persona` tools mutate the caller's local provenance bundle rather than a project row. Use `GET /api/v1/projects/{project_id}/personas/{name}` with `personas:read` when an n8n or cloud agent only needs to load persona content at runtime.

List the live vocabulary from the CLI: `sfs admin service-keys scopes`.

### Mint a service key

Org admin role + Team-or-above tier required.

```bash
sfs admin service-keys create \
  --org org_9e39b81833e6fdd5 \
  --name "github-actions-review-bot" \
  --scope agent_runs:write \
  --scope handoffs:write \
  --expires-days 90
```

Output:

```
Service key created: id=a7e3dbe0-b3d2-4166-be57-1cc837a65205 name=github-actions-review-bot prefix=sk_sfs_584c9...

Raw key: sk_sfs_584c9d12e7f3a8b4c2... (full key)

Save this key now — it will not be shown again.
```

The raw key is returned **exactly once** — on `create` and on `rotate`. Every subsequent read response only exposes `key_prefix` (first 12 chars). For any non-human caller: capture the raw key into the CI secret store / vault on the same machine that minted it, then never echo it again.

For CI runners, use `--output-key` to emit only the raw key on stdout (no decorations, no warning):

```bash
KEY=$(sfs admin service-keys create \
  --org org_9e39b81833e6fdd5 \
  --name "bedrock-action-group" \
  --scope handoffs:write \
  --expires-days 365 \
  --output-key)

aws secretsmanager put-secret-value \
  --secret-id sessionfs/bedrock-key \
  --secret-string "$KEY"
```

### Optional: per-key project allowlist

By default, a service key can act on any project in its org. Restrict it further with `--project`:

```bash
sfs admin service-keys create \
  --org org_9e39b81833e6fdd5 \
  --name "frontend-team-ci" \
  --scope agent_runs:write --scope handoffs:write \
  --project proj_frontend_a \
  --project proj_frontend_b \
  --expires-days 365
```

The key will be rejected with `project_not_in_allowlist` if it tries to act on `proj_backend`. Useful for siloing CI jobs to a specific repo cluster within a multi-project org.

### Reminders

A service key acts as the user who minted it. With `reminders:write` it can
create reminders only for that user (asking for anyone else returns the same
`422 reminder_owner_not_eligible` as an ineligible teammate), and only on a
source whose project is inside the key's org and project allowlist; a
reminder without a source is refused (`422 reminder_source_required`) because
the key could never see it again. With `reminders:read` it sees only the
minter's reminders whose live source project passes the same org and
allowlist check; every other reminder, like any reminder id that doesn't
exist, is `404 Reminder not found`. Writes share the per-user limit of 60 a
minute with the minter's own keys.

### Ticket triage example

```bash
TRIAGE_KEY=$(sfs admin service-keys create \
  --org org_9e39b81833e6fdd5 \
  --name "n8n-triage-agent" \
  --scope tickets:read \
  --scope tickets:write \
  --project proj_c0242b0fccbd48b4 \
  --expires-days 90 \
  --output-key)

curl -sS \
  -H "Authorization: Bearer $TRIAGE_KEY" \
  "https://api.sessionfs.dev/api/v1/projects/proj_c0242b0fccbd48b4/tickets?status=open"

curl -sS -X POST \
  -H "Authorization: Bearer $TRIAGE_KEY" \
  -H "Content-Type: application/json" \
  -d '{"content":"Queued by n8n triage.","author_persona":"n8n-triage"}' \
  "https://api.sessionfs.dev/api/v1/projects/proj_c0242b0fccbd48b4/tickets/tk_123/comments"
```

### Knowledge intake example

`POST /api/v1/projects/{project_id}/entries/add` accepts the usual
knowledge fields plus optional `persona_name` and `author_class`.
`persona_name` is caller-supplied and is not auto-derived by the server;
after checking the v0.10.7 wiki provenance path, it follows the same
policy and must match a persona in the project. `author_class` is
`human` or `agent`; service keys are always forced to `agent` even if
the request body sends `"author_class": "human"`.

`GET /api/v1/projects/{project_id}/entries` can filter retrieval
with `persona_name=<exact>`, `author_class=human|agent`, and
`source_filter=<substring of source_context>`. These compose with the
existing `claim_class`, `freshness_class`, `dismissed`, `session_id`,
`search`, and pagination parameters.

The MCP `add_knowledge` tool exposes the same attribution surface:
`persona_name` and `author_class` are optional inputs that forward to
`POST /entries/add`. When `persona_name` is not explicitly supplied,
the handler auto-threads the active-ticket bundle's persona
(`~/.sessionfs/active_ticket.json`) when its `project_id` matches the
resolved project — this mirrors the v0.10.7 `update_wiki_page`
provenance pattern so an agent that has started a ticket gets free
attribution on every KB write inside that ticket's project. When
bundle auto-threading fires AND `author_class` was not explicitly
supplied, the handler defaults `author_class` to `"agent"` so the
write lands in the `GET /entries?persona_name=<name>&author_class=agent`
retrieval channel — without this, the server's `human` default would
silently exclude bundle-attributed writes from the agent-memory loop.
Explicit args always win: callers can pass `author_class: "human"`
to attribute a manual write on a persona's behalf while the bundle
is active. The server-side anti-spoof rule is authoritative: an MCP
caller authenticated as a service key cannot persist
`author_class: "human"` regardless of payload — the tool response
surfaces the attribution that actually landed so callers can verify.

```bash
AGENT_KEY=$(sfs admin service-keys create \
  --org org_9e39b81833e6fdd5 \
  --name "n8n-research-agent" \
  --scope personas:read \
  --scope knowledge:read \
  --scope knowledge:write \
  --scope tickets:write \
  --project proj_c0242b0fccbd48b4 \
  --expires-days 90 \
  --output-key)

curl -sS \
  -H "Authorization: Bearer $AGENT_KEY" \
  "https://api.sessionfs.dev/api/v1/projects/proj_c0242b0fccbd48b4/personas/atlas"

curl -sS \
  -H "Authorization: Bearer $AGENT_KEY" \
  "https://api.sessionfs.dev/api/v1/projects/proj_c0242b0fccbd48b4/entries?search=auth&limit=10"

curl -sS \
  -H "Authorization: Bearer $AGENT_KEY" \
  "https://api.sessionfs.dev/api/v1/projects/proj_c0242b0fccbd48b4/entries?persona_name=atlas&limit=30"

curl -sS -X POST \
  -H "Authorization: Bearer $AGENT_KEY" \
  -H "Content-Type: application/json" \
  -d '{
    "entry_type": "discovery",
    "content": "src/sessionfs/server/routes/knowledge.py supports service-key add-entry for agent research intake.",
    "confidence": 0.9,
    "session_id": "agent-auth-pass",
    "source_context": "research HN auth-route scan",
    "persona_name": "atlas",
    "author_class": "agent"
  }' \
  "https://api.sessionfs.dev/api/v1/projects/proj_c0242b0fccbd48b4/entries/add"

curl -sS -X POST \
  -H "Authorization: Bearer $AGENT_KEY" \
  -H "Content-Type: application/json" \
  -d '{
    "title": "Follow up on auth-route finding",
    "description": "The agent found an auth-route follow-up that needs backend review.",
    "priority": "medium",
    "source": "agent",
    "created_by_persona": "n8n-research",
    "acceptance_criteria": ["Backend owner triages the finding"]
  }' \
  "https://api.sessionfs.dev/api/v1/projects/proj_c0242b0fccbd48b4/tickets"
```

### List, rotate, revoke

```bash
# List all keys in the org (active + revoked)
sfs admin service-keys list --org org_9e39b81833e6fdd5

# Rotate — same scopes/expiry/allowlist, new raw secret
sfs admin service-keys rotate a7e3dbe0-b3d2-4166-be57-1cc837a65205 --org org_9e39b81833e6fdd5

# Revoke — required audit reason
sfs admin service-keys revoke a7e3dbe0-b3d2-4166-be57-1cc837a65205 \
  --org org_9e39b81833e6fdd5 \
  --reason "ci runner decommissioned, replaced by github-actions-review-bot"
```

`rotate` is atomic: the old key flips to `revoked` (with `revoke_reason="rotated by <user_email>"`) in the same transaction the new key is minted. There is no window where both are valid or both are invalid.

`revoke` is a soft delete — the row stays for the audit trail. Rotating a revoked key returns 409 (`cannot rotate revoked key`); create a fresh one instead.

### Rotation policy

The product surface does not enforce a rotation schedule. A reasonable starting point, informed by typical enterprise compliance windows:

- **Long-lived service keys** (Bedrock agents, integration partners): `--expires-days 365`, rotate at the 9-month mark.
- **CI runner keys** that bind to a specific job's lifecycle: `--expires-days 90`, rotate on job decommission.
- **Short-lived bot keys** that you can easily re-mint: `--expires-days 30`.
- **Test keys**: `--expires-days 1`.

A key that has crossed `expires_at` returns `api_key_expired` on every request — no grace period.

---

## Personal user keys

Personal keys are tied to a single user and inherit the wildcard scope (`["*"]`). They can call any route the owning user could call from a logged-in browser session. Use them for interactive scripting, single-developer dev work, and quick one-offs.

```bash
# List your own keys
sfs auth keys list

# Mint one
sfs auth keys create --name "macbook16-laptop" --expires-days 90

# Or for CI capture:
KEY=$(sfs auth keys create --name "personal-ci" --expires-days 30 --output-key)

# Revoke
sfs auth keys revoke c9276ef2-ac53-4f2a-b8d1-... --reason "rotated"
```

The same raw-key-once + `--output-key` semantics as service keys apply.

Why use a service key over a personal key for non-human callers? Three reasons:

1. **Scope reduction.** A service key with `tickets:read, handoffs:write` cannot escalate into your billing, your other orgs, or your KB writes. A personal user key carries the full ambient authority of the user it was minted by.
2. **Org-bound audit.** Live service-key writes today stamp `actor_type=service_key`, `service_key_id`, and `service_key_name` on `HandoffEvent`, `AgentRun`, `Ticket`, `TicketComment`, and `KnowledgeEntry` rows where those routes are opted in. `RetrievalAuditEvent` already carries the same provenance columns for its route opt-in. Personal keys show up as the user across all of these.
3. **Cross-org safety.** Service keys are pinned to an `org_id`. A leaked service key cannot accidentally write into the wrong org.

---

## Errors

Most service-key authorization failures return structured JSON bodies with a stable `error` code field. The CLI surfaces these verbatim (`<code>: <message>`) so you can grep on the code without parsing prose. A few legacy paths (e.g. plain `Invalid API key`) still use FastAPI's unstructured `detail` string — these are called out explicitly in the table below.

| HTTP | Code | When | Remediation |
|---|---|---|---|
| 401 | `api_key_revoked` | Key was explicitly revoked. | Mint a new key (`create`); update your client. |
| 401 | `api_key_expired` | Key's `expires_at` has passed. | Rotate the key (`rotate`); update your client. |
| 401 | (none — `"Invalid API key"`) | Key string doesn't match any row. | Re-paste the key — check for whitespace / truncation. |
| 403 | `service_key_not_allowed` | A service key called a route that doesn't opt in via `require_scope(...)`. | The route is user-only. Use a personal user key, or file a ticket asking for the route to opt in. |
| 403 | `insufficient_scope` | The route requires a scope your key doesn't have. Response includes `required` (array) and `current` (array). | Rotate the key with a wider scope list — service keys can't add scopes in-place. |
| 403 | `cross_org_denied` | Service key tried to access a project in a different org. Response includes `key_org_id`, `project_org_id`. | The key is org-bound. Mint a separate key in the other org if you need cross-org access. |
| 403 | `project_not_in_allowlist` | Service key has a `--project` allowlist and the requested project isn't in it. Response includes `allowed_project_ids`, `requested_project_id`. | Either rotate the key without the allowlist, or expand the allowlist. |
| 403 | `service_key_project_required` | Handoff route needs to anchor on a specific project but couldn't infer one from the request. | Provide an explicit `project_id` in the request, or use a personal key. |
| 403 | `service_key_project_not_registered` | Handoff session anchored on a project that isn't in the org. | The handoff source session belongs to another org — service key cannot bridge orgs. |
| 403 | `service_key_project_ambiguous` | Handoff session could resolve to more than one project via `git_remote_normalized`. | Pre-resolve the project on the caller side and pass `project_id` explicitly. |

The `insufficient_scope` error specifically includes `required` and `current` arrays so a CI runner can diff them and fail with an actionable log line:

```json
{
  "detail": {
    "error": "insufficient_scope",
    "required": ["agent_runs:write"],
    "current": ["tickets:read", "handoffs:read"],
    "message": "Scope required: one of ['agent_runs:write']. Key has: ['tickets:read', 'handoffs:read']."
  }
}
```

---

## Cloud-agent integration recipes

For the v0.10.11 doc cycle, the CLI flow is documented above. The full integration recipes for each platform live in:

- **AWS Bedrock action groups** — `docs/integrations/bedrock-action-group.yaml` (action-group schema) + `docs/integrations/bedrock_lambda.py` (dispatcher Lambda with `OPERATIONS` allowlist)
- **GCP Vertex AI function calling** — `docs/integrations/vertex_tools.py` (function-calling schema + dispatcher)
- **GitHub Actions** — `docs/integrations/github-actions-agent-run.yml` (`SESSIONFS_API_KEY` from secrets context, `--enforce` flag for fail-on-finding gating)
- **GitLab MR** — `docs/integrations/gitlab-agent-run.yml` (per-user webhook secret, comment dedup pattern)
- **Site narrative** — [sessionfs.dev/integrations/cloud-agents](https://sessionfs.dev/integrations/cloud-agents) walks through the dispatcher pattern end-to-end

The migration path: each of those examples currently uses a personal user key with `scopes=["*"]`. They'll be re-cut to use scoped service keys in a separate v0.10.11 ticket — the breaking change is one line (the `--scope` flags on the mint command) plus an env-var rename if you want to make it explicit (`SESSIONFS_API_KEY` works for either kind).

---

## Curl fallback

The CLI wraps these REST endpoints. When debugging or in environments without `sfs`:

```bash
# Mint a service key
curl -X POST "https://api.sessionfs.dev/api/v1/orgs/$ORG_ID/service-keys" \
  -H "Authorization: Bearer $ADMIN_KEY" \
  -H "Content-Type: application/json" \
  -d '{
    "name": "github-actions-review-bot",
    "scopes": ["agent_runs:write", "handoffs:write"],
    "expires_in_days": 90
  }'

# List keys
curl "https://api.sessionfs.dev/api/v1/orgs/$ORG_ID/service-keys" \
  -H "Authorization: Bearer $ADMIN_KEY"

# Rotate
curl -X POST "https://api.sessionfs.dev/api/v1/orgs/$ORG_ID/service-keys/$KEY_ID/rotate" \
  -H "Authorization: Bearer $ADMIN_KEY"

# Revoke (DELETE-with-body — note the -X DELETE + JSON payload)
curl -X DELETE "https://api.sessionfs.dev/api/v1/orgs/$ORG_ID/service-keys/$KEY_ID" \
  -H "Authorization: Bearer $ADMIN_KEY" \
  -H "Content-Type: application/json" \
  -d '{"reason": "rotated"}'
```

Personal key endpoints follow the same shapes under `/api/v1/auth/me/api-keys`. See [REST API](https://sessionfs.dev/api/) for the full route list.

---

## See also

- [Org Admin Guide](./org-admin.md) — who can mint service keys, how org admin role works
- [CLI Reference](./cli-reference.md) — `sfs admin service-keys` + `sfs auth keys` complete option tables
- [sessionfs.dev/api](https://sessionfs.dev/api) — full REST API reference including the underlying service-key endpoints
- [sessionfs.dev/integrations/cloud-agents](https://sessionfs.dev/integrations/cloud-agents) — Bedrock + Vertex dispatcher walkthrough
