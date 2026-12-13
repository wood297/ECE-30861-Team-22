# Engineering decisions

**Describes:** the system as delivered at the end of the project (Phase 6). **Compiled:** 2026-12-13.

One record per decision that shapes the final system: what was decided, the alternatives, why, and what it costs. Decisions were made in the phase reports and the team's planning notes; this file collects them in the repository so a maintainer doesn't need either. Where a decision left debt behind, the last column points to [OPERATIONS.md §6](OPERATIONS.md#6-technical-debt).

Status is **Active** unless marked otherwise.

## Scope and behavior

| # | Decision | Alternatives considered | Why | Consequence / debt |
|---|---|---|---|---|
| D1 | **A failed source gives PARTIAL_SUCCESS, not an aborted bundle.** The other categories are still collected and the manifest names the failure (Phase 2, §9.2) | Abort the whole request on any source error | One third-party outage shouldn't block the rest of the evidence | A user might ignore a flagged category; the manifest's `source_failure_detail` makes it explicit |
| D2 | **INACCESSIBLE when a promised file can't be supplied; MISSING when no source is configured** (agreed with Team 24, Phase 4) | One status for both | A compliance officer needs to know whether to fix the source or produce the document | Shared with Team 24's system and both testers |
| D3 | **Every source reference is pinned**: a Jenkins build number, a GitHub commit SHA, a Confluence attachment version. `lastSuccessfulBuild`, branches and "latest" are refused (Phase 5) | Follow the latest build or branch | The same request must give the same bytes (AC-07), and pinned answers can be cached | Each new release needs its pins written down |
| D4 | **Bedrock only proposes a category; code decides every status.** It is asked only about supported-format files with a non-standard name or heading. With it off or failing, nothing becomes PRESENT through it (Phase 4) | Let the model set statuses; classify every file | A model must not be able to declare missing evidence present | Debt 6 |
| D5 | **`openai.gpt-oss-20b` on the Bedrock mantle endpoint**, schema in the prompt (Phase 4) | Claude Haiku on Bedrock; OpenAI's API | The AWS Free plan has no Claude quota; mantle needs only the instance role, no API key. `response_format` gave malformed JSON | Debt 6 |
| D6 | **Byte-for-byte preservation**: the zip holds the original bytes of each PRESENT file plus `manifest.json`; name clashes go into a category folder (Phase 3–5) | Convert to one format (PDF, JSON) | Evidence must be unaltered; testers check sha256 | Supported formats are limited to Markdown, HTML and CycloneDX JSON/XML |

## Sources and secrets

| # | Decision | Alternatives considered | Why | Consequence / debt |
|---|---|---|---|---|
| D7 | **One connector contract** (`connectors/base.py`): a connector fetches one file and never raises; it returns RETRIEVED, NOT_FOUND, AUTH_FAILED, UNAVAILABLE or SOURCE_ERROR, which the pipeline maps to statuses (Phase 5) | Each source with its own error handling | Teammates wrote the GitHub, Confluence and Jenkins connectors in parallel against one shared test suite (`tests/connector_contract.py`) | Debt 8 (fetches are sequential) |
| D8 | **All outbound requests go through `safe_http`**: HTTPS only, the connection's own host, no redirects, size and time limits (Phase 5) | Plain `requests` calls | Companies supply connection addresses, so the server must not be steerable to internal addresses (SSRF) | — |
| D9 | **Tokens are SSM SecureStrings** under `/team22-cra/orgs/<org>/conn/<id>`, write-only through our pages; never in git, DynamoDB, manifests or logs (Phase 5) | Store in DynamoDB; environment variables; AWS Secrets Manager | Encrypted at rest with the default key, no extra cost, per-parameter history, readable by the instance role without stored keys | Debt 11 (one role reads every organization's secrets) |
| D10 | **GitHub uses a fine-grained, read-only token per connection, not a GitHub App** (2026-11-17) | GitHub App with installations | Same model as Jenkins and Confluence; an App needs a public callback and ownership checks | Fine-grained tokens expire and must be renewed |
| D11 | **Test Logs come from Team 24's Jenkins** (`pod/cra-test-logs`, builds kept forever), as Markdown (2026-11-19) | Our own Jenkins on a second instance (~$15–20/month); GitHub Actions as the CI source | No room for Jenkins on our 1 GiB server; a shared server lets both teams test identical cases | Debt 5 |
| D12 | **`test_account.json` is the built-in `pod-test` organization**, a file in git with the same shape as DynamoDB records; requests without our login use it, read-only (Phase 5) | Seed DynamoDB; give testers logins | The pod API has no logins, and the class suite must reach the live connectors. A typo stops start-up instead of breaking a bundle | — |

## Accounts

| # | Decision | Alternatives considered | Why | Consequence / debt |
|---|---|---|---|---|
| D13 | **Amazon Cognito for login; companies self-register** and invite members; roles admin and member, plus the read-only `tester` identity for requests without a login (Phase 5) | API keys; our own password store | No passwords in our code; verified email for invites | Debt 12 (no machine access for companies' CI) |
| D14 | **DynamoDB (`team22-cra-tenants`) for organizations, members, connections and products** (Phase 5) | RDS | About $12+/month less and no database server to maintain, for data that fits key-value | — |
| D15 | **Server-rendered Flask templates** for the account pages | A separate front-end app | No build step or second deployment | — |
| D16 | **Rate limits and a daily Bedrock cap in memory**: 120 bundle requests a minute per IP without login, 30 per organization, 200 Bedrock calls a day per organization (Phase 5) | Flask-Limiter; a shared store | Limits depend on who the caller is, known only after login checks; one worker | Debt 1 |

## Deployment and operations

| # | Decision | Alternatives considered | Why | Consequence / debt |
|---|---|---|---|---|
| D17 | **One EC2 `t3.micro`, gunicorn (1 worker, 8 threads) behind Caddy** (Phase 3) | Lightsail, Elastic Beanstalk, ECS, Lambda, Render, Cloud Run ([GETTING_STARTED.md §7.4](../GETTING_STARTED.md#74-why-ec2)) | Needs one always-on process (in-memory sessions), long requests and a stable HTTPS URL, within Free plan credits | Debt 1, 2 |
| D18 | **Bundles and sessions stay in memory**, one hour (Phase 3; persistence deferred in Phase 5) | DynamoDB records and zips in S3 | Simplest thing that meets the acceptance criteria | Debt 1 |
| D19 | **Merges to `main` deploy automatically** through GitHub Actions with a scoped IAM user's key in a `production` environment limited to `main`; smoke test and automatic rollback; `deploy/PAUSED` switch (Phase 4) | GitHub OIDC (blocked by the AWS organization's policy); designs relying on a public repo (rejected: must work for a private repo); manual `deploy.sh` | Each merged change is built, tested and released (Phase 2, §6.3) | Debt 3 |
| D20 | **The server is configured on every deploy** (`server_setup.sh` from `remote_deploy.sh`), so server changes ship and roll back through CI (Phase 4, relied on in Phase 6) | One-time manual setup | No drift between the repository and the server | Debt 2 |
| D21 | **Logs to CloudWatch through the CloudWatch agent** reading an rsyslog copy of the journal; metric filters and SNS alarms (Phase 6) | Read the journal over SSM (before); ship from the app | No app changes; the journal stays the source of truth; about $0 within the free ingestion | Debt 9 |
| D22 | **Access log without query strings or Referer** (Phase 6) | gunicorn's default format | `/auth/callback?code=…` carries the Cognito sign-in code | Client IPs are personal data, kept 30 days |
| D23 | **Log levels change at runtime from one SSM parameter**, with a required end time (≤ 24 h) and automatic revert (Phase 6, at the course staff's suggestion) | AWS AppConfig; a deploy per change | One parameter on one instance needs no new service; SSM history is the audit trail | Debt 10 (other settings still need a deploy) |

## Testing

The tester's own design decisions (fixed oracle, sha256 content checks, one host for both roles, self-test in a subprocess, marked known gaps) are recorded in [TESTING.md, "Design decisions"](../TESTING.md#design-decisions).

## Superseded

| Decision | Replaced by |
|---|---|
| Phase 3: one controlled source, `fixtures/` | D7, D11, D12 (live sources in Phases 4–5) |
| Phase 4 plan: a `source` field on `POST /bundles` naming a repository (never merged; Phase 4 used `source_catalog.json`) | D12 and organization products: the request carries only `product_id` and `release_version` |
| Phase 3–4: manual deploy with `deploy/deploy.sh` over SSH | D19 (kept only as a fallback) |
| Phase 5 plan: a GitHub App | D10 |
