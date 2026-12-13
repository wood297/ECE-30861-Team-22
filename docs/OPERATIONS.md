# Operations: deploying, monitoring and maintaining the service

**Describes:** `main` as deployed at the end of the project (Phase 6). **Last checked:** 2026-12-13.

This is the runbook for the deployed system at `https://team22.13-58-35-224.sslip.io` (the system at `/system`, the tester at `/tester`). It says how a change reaches production, how to tell whether the service is healthy, what to do when it isn't, the routine maintenance, and the technical debt a future maintainer inherits. Step-by-step commands that already exist elsewhere are linked rather than repeated.

| Need | Where |
|---|---|
| What's on AWS and on the server | [GETTING_STARTED.md §7](../GETTING_STARTED.md#7-our-live-deployment) |
| Deploy, roll back, SSH, server commands | [GETTING_STARTED.md §8](../GETTING_STARTED.md#8-deploying-and-running-the-server) |
| How a request is processed, connectors, tokens, failure behavior | [PHASE5_SYSTEM_GUIDE.md](PHASE5_SYSTEM_GUIDE.md) |
| Why things are built the way they are | [DECISIONS.md](DECISIONS.md) |
| What limits apply to memory, storage, time, CPU, concurrency and quotas | §7 below |

---

## 1. How a change reaches production

1. **Merge to `main`.** CI (`.github/workflows/ci.yml`) runs ruff, mypy, bandit, pip-audit, the OpenAPI validator and pytest.
2. **If CI passes, the `deploy` job runs** with a scoped IAM key held in the `production` GitHub environment, which only `main` can use. It uploads the commit to S3 and runs `deploy/remote_deploy.sh` on the server through SSM (no SSH).
3. **On the server**, the release is installed beside the live one, `deploy/server_setup.sh` refreshes the systemd unit, rsyslog rule and CloudWatch agent, then `current` is switched and the service restarted. If the new version doesn't answer, it switches back by itself.
4. **Smoke test from GitHub** (`deploy/smoke_test.py`): the right `branch@commit` at `/system/version`, a `prd-88 v1.2` bundle reaches COMPLETED, and the zip downloads. On failure the job rolls back.

**Pause:** commit an empty `deploy/PAUSED` to stop automatic deploys (for example during another team's test window); delete it to resume. **Manual rollback:** `deploy/github_deploy.sh rollback` after `aws login`. **Settings** that aren't secret are in `deploy/cra.env`, which ships and rolls back with each release. **Secrets** are SSM SecureStrings under `/team22-cra/`, never in git.

**What a deploy costs users:** the restart clears every in-memory bundle, tester session and rate-limit counter (§6, item 1).

---

## 2. Monitoring health

### 2.1 Customer-facing signals

These are what a caller (another team's tester, a grader, a company user) experiences. Each can be observed from outside or derived from the access log.

| Signal | How to read it | Healthy |
|---|---|---|
| **Availability** | `GET /system/health` returns `{"status": "ok"}`; `GET /system/` lists the endpoints | 200 |
| **Version** | `GET /system/version` returns `branch@commit` | The commit you expect on `main` |
| **Bundle outcome** | `GET /system/bundles/{id}`: `status` is COMPLETED, PARTIAL_SUCCESS or FAILED | Shared releases match `test_runner/oracle.json` |
| **Per-category result, with reason** | Each manifest entry has `status`, `external_source`, `classified_by`, and for INVALID or INACCESSIBLE a `source_failure_detail` in plain words ("Jenkins is unavailable or rate limited (503)") | No INACCESSIBLE on the shared releases |
| **Latency** | The access log's last field (`…ms`) for each request | `POST /bundles` answers 202 at once; bundles reading Jenkins finish in 1–2 s, at most about 20 s |
| **Refused requests** | 429 with the rate limit (120 bundle requests a minute per IP without a login, 30 per organization); 413 above 1 MiB | Rare; a full tester run uses about 30 |
| **Conformance** | `python -m test_runner.spec_check --url https://team22.13-58-35-224.sslip.io/system` checks every operation against `spec.yaml` and every shared release's statuses and bytes | Exit 0 (50/50 on 2026-11-22) |
| **Acceptance** | Our tester against our system: `POST /tester/test/setup` then `/test/run` | 15/15, `coverage.model` 8/8 (2026-12-11) |

### 2.2 Internal metrics and logs

These explain *why* a customer-facing signal changed.

**Where logs go.** gunicorn writes the app's lines (`time level logger: message`, UTC) and one access line per request (`client "METHOD /path" status bytes ms`, no query string, no Referer, because `/auth/callback?code=…` carries a sign-in code) to journald. rsyslog copies them to `/var/log/cra/cra.log`, and the CloudWatch agent sends that file to the log group **`team22-cra`** (one stream per instance, 30-day retention; a traceback is one event).

```bash
aws logs tail team22-cra --follow --region us-east-2              # live
aws logs tail team22-cra --since 1h --filter-pattern ERROR --region us-east-2
```

**Metrics** (namespace `Team22CRA`, from metric filters on the log group, created by `deploy/aws_logging_setup.sh`):

| Metric | Counts | Alarm (5-minute window, emails SNS topic `team22-cra-alerts`) |
|---|---|---|
| `Errors` | Any line at ERROR: an unhandled request exception and its traceback, a bundle whose processing raised, a connector that crashed instead of returning an outcome, or company accounts switched off at start-up (`accounts are off: …`) | `team22-cra-Errors`, ≥ 1 |
| `RateLimited` | Access lines with status 429 | `team22-cra-RateLimited`, ≥ 20 |
| `ServerErrors` | Access lines with status 5xx | none (graph only) |

Plus the EC2 alarm `team22-cra-auto-recover`, which moves the instance to new hardware if AWS's host fails.

**Verified in production 2026-12-13:** the stream `i-09eef96d3f2df685a` has received events continuously since the 2026-12-10 deploy; bundle requests show their per-category `artifact_pipeline` lines; all three alarms are OK and the SNS email subscription is confirmed. `Errors` and `ServerErrors` each counted one event on 2026-12-10 and one on 2026-12-11, both the same defect (a JSON body that isn't an object, §6 item 14), and the Errors alarm fired and cleared each time.

**What the log lines tell you** (logger name first, so they can be filtered or raised to DEBUG one at a time):

| Logger | Line | Use |
|---|---|---|
| `artifact_pipeline` | `prd-88 v1.5-jenkins Test Logs: RETRIEVED from Jenkins pod/cra-test-logs#2` (INFO, one per category per bundle) | Which source answered, with which outcome (RETRIEVED, NOT_FOUND, AUTH_FAILED, UNAVAILABLE, SOURCE_ERROR) |
| `artifact_pipeline` | `Ignoring <file>: …` (WARNING) | Why a file didn't count: unsupported format, failed validation, classifier off, ambiguous |
| `bedrock_adapter` | `Bedrock request failed: …` / `returned status …` (WARNING) | The classifier is failing; affected files stay out of the bundle, never falsely PRESENT |
| `bundle_service` | `Processing failed for bundle …` (ERROR, with traceback) | A bug; triggers the Errors alarm |
| `connectors.*` | Source requests (DEBUG) | Detail for one source when needed (below); tokens are masked |
| `auth` | `accounts are off: …` (ERROR, at start-up), `sign-in failed: …` (WARNING), `refused a bearer token` (INFO) | Company login problems; the pod API is unaffected |
| `log_levels` | `Log levels now …` / `back to normal` (WARNING) | Audit of every runtime level change |

**More detail without a deploy.** `python -m log_levels set connectors.jenkins=DEBUG --minutes 30` (any logger, `root` for all, at most 24 hours), then `show` or `clear`. The value is stored in SSM at `/team22-cra/app/log-level`; the server checks it every minute, logs each change, and returns to normal at the end time even if the parameter is later broken or unreadable. SSM's parameter history is the audit trail. The normal level is `CRA_LOG_LEVEL` in `deploy/cra.env` (default INFO).

**Source health.** `CRA_SECRET_PREFIX=/team22-cra python -m connectors.account_live_check` (on the server, or a laptop with `CRA_LOCAL_SECRETS`) prints one line per pinned file and exits 0 only if every pin still returns its committed bytes.

**Server resources.** `free -m` on the server (909 MiB total; the app peaks near 100 MB and the CloudWatch agent uses 30–60 MB).

### 2.3 Routine checks

| When | Check |
|---|---|
| After every deploy | The workflow's smoke test (automatic); `aws logs tail team22-cra --since 10m` shows the restart and no ERROR |
| Before a cross-team test window | [PHASE5_SYSTEM_GUIDE.md §9.3](PHASE5_SYSTEM_GUIDE.md#93-checklist-before-a-test-window): `account_live_check`, `spec_check`, own-team tester run; commit `deploy/PAUSED` |
| Weekly while the service is in use | Alarms in OK; `ServerErrors` at 0; AWS Billing for the remaining credits |

---

## 3. When something goes wrong

| Symptom | First look | Likely cause and fix |
|---|---|---|
| `/system/health` doesn't answer | `aws logs tail team22-cra --since 30m`; EC2 console: instance running, Elastic IP attached | Service crashed or a bad deploy: `deploy/github_deploy.sh rollback`. Caddy or certificate: `journalctl -u caddy` on the server ([GETTING_STARTED.md §8.2](../GETTING_STARTED.md#82-logs-and-service-commands)) |
| Deploy job failed | GitHub Actions log | CI failure: nothing was deployed. Smoke test failure: already rolled back; reproduce with `deploy/smoke_test.py` |
| `Errors` alarm email | `aws logs tail team22-cra --since 1h --filter-pattern ERROR` | A traceback names the code path; fix, merge, and the deploy ships it |
| `RateLimited` alarm email | Access lines with ` 429 ` and their client addresses | A tester in a loop, or abuse. Limits are in `rate_limits.py` |
| Shared Jenkins release turns INACCESSIBLE | The manifest's `source_failure_detail`; raise `connectors.jenkins` to DEBUG | 401: token revoked, store a new one ([PHASE5_SYSTEM_GUIDE.md §6.6](PHASE5_SYSTEM_GUIDE.md#66-rotating-or-revoking)). 403 from Cloudflare: Team 24's allowlist ([TEAM24_CLOUDFLARE_ALLOWLIST.md](TEAM24_CLOUDFLARE_ALLOWLIST.md)). 404: a pinned build was deleted |
| Files that need the classifier stay out of bundles | `bedrock_adapter` warnings | Bedrock quota or outage; nothing becomes falsely PRESENT. To switch it off, `CRA_BEDROCK_ENABLED=0` in `deploy/cra.env` (needs a deploy) |
| Company users can't sign in | ERROR at start-up about accounts; Cognito console | The four `CRA_COGNITO_*`/`CRA_TENANT_TABLE` settings in `deploy/cra.env`, or the app secrets under `/team22-cra/app/` |
| Bundles or sessions vanished | `journalctl -u cra` for a restart; `/var/log/apt/history.log` | A deploy, or an automatic Ubuntu update restarting the service (§6, item 1). Request the bundle again |

---

## 4. Maintenance

| Task | How | How often |
|---|---|---|
| Dependency vulnerabilities | `pip-audit` runs in CI on every push; update `requirements.txt` and merge | When CI flags one |
| Operating-system updates | Ubuntu unattended upgrades apply security updates and may restart the service | Automatic |
| Connection tokens (Jenkins; GitHub and Confluence if added) | `deploy/put_connection_token.sh <type>` overwrites; then revoke the old token at the source | Before each token expires, or at once if leaked |
| Deploy key (`team22-cra-deploy`) | [GETTING_STARTED.md §8.1](../GETTING_STARTED.md#81-deploy-a-new-version): create a second key, update the `production` environment, `github_deploy.sh check`, delete the old one | No schedule yet (§6, item 3) |
| TLS certificate | Caddy renews it automatically | Automatic |
| Logs | 30 days in CloudWatch; on the server rotated daily, 7 kept | Automatic |
| AWS spend | Budget `team22-cra-monthly` ($15/month, emails at 80%); Free plan credits until 2027-04-06 | Monthly |

---

## 5. Rolling back the monitoring itself

The journal on the server stays the source of truth, so removing any monitoring piece loses nothing that isn't also there.

- Stop sending logs: `sudo systemctl disable --now amazon-cloudwatch-agent`, or delete the `logs` inline policy from the instance role.
- Stop runtime level changes: `python -m log_levels clear`; without the parameter the server keeps its normal levels.

---

## 6. Technical debt

Known, accepted shortcuts and what each one means for whoever maintains the system next.

| # | Debt | Consequence for maintenance |
|---|---|---|
| 1 | **Bundles, tester sessions and rate-limit counters are in memory**, so the service runs one gunicorn worker | Every deploy, reboot or automatic update restart loses them (Ubuntu's needrestart did this on 2026-12-03, 12-04 and 12-09). The service can't scale out or run a second instance until they move to a shared store |
| 2 | **One EC2 instance, built by shell scripts** (`aws_setup.sh`, `server_setup.sh`), no staging environment | No failover beyond AWS auto-recovery. Rebuilding or changing the infrastructure is manual and only testable in production; infrastructure as code would fix both |
| 3 | **Long-lived IAM deploy key**, because the AWS organization's policy blocks GitHub OIDC | The key must be rotated by hand, and no schedule is written down. A leaked key can deploy to production until revoked |
| 4 | **GitHub and Confluence have no tokens in production**; the Confluence connection still has a placeholder email in `test_account.json` | `v1.6-all-sources` is PARTIAL_SUCCESS. Both connectors pass their offline contract tests but haven't been proven live from EC2 |
| 5 | **The shared Jenkins releases depend on Team 24's server** and its Cloudflare rule for our Elastic IP | If either changes, three shared releases turn INACCESSIBLE with no change on our side; a new IP needs a new allowlist entry |
| 6 | **Bedrock uses `openai.gpt-oss-20b`** because the Free plan has no Claude quota; 2 of 96 evaluation answers were malformed, and the evaluation set is 32 team-written documents | Classification quality is unproven on real-world documents. Malformed answers fail safe (the file stays out), but recall suffers |
| 7 | **CycloneDX files are checked for structure, not against the full schema** | A structurally valid but non-conforming SBOM can be PRESENT |
| 8 | **Connector fetches run one after another** within a bundle | A bundle takes as long as all its source calls added together, up to the 20 s budget |
| 9 | **Monitoring gaps:** no outside uptime check (the smoke test only runs at deploy time), no metric for latency or for bundle outcomes (COMPLETED / PARTIAL_SUCCESS / FAILED, INACCESSIBLE per source), no dashboard | An outage between deploys is noticed only by users. Latency and source failures are in the logs but have to be searched for, not graphed or alarmed on |
| 10 | **Settings other than log levels still need a deploy** (`deploy/cra.env`), which restarts the service | Switching Bedrock off or changing a limit clears in-memory bundles (item 1). The SSM mechanism in `log_levels.py` could carry these later |
| 11 | **One instance role can read every organization's secrets**; separation between organizations is enforced by the app, not by IAM | A bug in the app's organization checks could expose another company's tokens. Per-organization IAM session tags would make AWS enforce it |
| 12 | **Companies have no API keys or machine access**, only browser login through Cognito | A company's CI can't request bundles on its own; adding it means a new credential type to issue, store and revoke |
| 13 | **The `/test/*` endpoints have no access control**: anyone can point our tester at any public URL or start a self-test on the system | The tester can be used to send requests to other sites in our name, and self-tests use server time. Before wider exposure, require a token or switch off `/test/selftest` ([TESTING.md](../TESTING.md#limitations-of-the-runner)) |
| 14 | **Open defect: `POST /bundles` with a JSON body that isn't an object** (for example `[]`) returns 500 instead of 400. `app.py` `start_bundle` calls `data.get(...)` without checking the body is a dict. Seen in production on 2026-12-10 and 2026-12-11 (CloudWatch `Errors`) | Any caller can trigger a 500, a traceback and an `Errors` alarm email, so alarms are noisier and a real fault is harder to spot. The fix is one `isinstance(data, dict)` check and a test |
| 15 | **No lockfile, and some dependencies have no version bounds**: `requirements.txt` leaves Flask, pytest and gunicorn unbounded, and PyYAML (used by `test_runner/spec_check.py`) arrives only as a dependency of another package. Each deploy installs the newest allowed versions | CI can pass on one set of versions while a later deploy installs another. On 2026-12-13 production ran gunicorn 27.0.1 while a development environment from the same file had 26.2.0. A major upgrade can reach production untested; a lockfile or exact pins (for example `pip-compile`) would fix it |

---

## 7. Resource limits

Every limit that applies to the deployment, its value, what enforces it, and when it resets. **Hard** means a request or process is stopped or refused at the limit; **cost** means usage continues and is billed to the AWS credits; **alert** means someone is told and nothing is stopped. A limit we haven't measured or can't read is marked **unknown**, never unlimited. Values checked 2026-12-13 unless dated otherwise.

### 7.1 Memory

| ID | Limit and component | Value | Set in / source | Enforcement and reset |
|---|---|---|---|---|
| L1 | RAM, the EC2 instance (everything) | t3.micro, 1 GiB (909 MiB visible). On 2026-12-10: 481 MiB available, app peak about 94 MB, CloudWatch agent 30–60 MB | `deploy/aws_setup.sh`; AWS EC2 instance types | Hard. No swap: the OOM killer stops the process and systemd restarts it, losing in-memory state |
| L2 | In-app stores (system, tester) | Bundles and archives: 500 each and 64 MiB each, 1 h. Pinned-source cache: 256 entries, 32 MiB, 10 min. Test sessions: 1,000 (system), 200 (tester), 1 h. Rate-limit callers: 10,000 | `bundle_service.py`, `artifact_pipeline.py`, `selftest.py`, `test_runner/service.py`, `rate_limits.py`; `expiring_store.py` | Hard (our code). Entries expire at their age limit; past a cap the oldest go first. All cleared by a restart |
| L3 | Request and data sizes (system, tester, connectors) | Request body 1 MiB. Each source response 1 MiB by default; 8 MiB of source data per bundle. Bedrock sees files up to 1 MiB, at most 10 per release. Secrets 4,096 bytes | `app.py` `MAX_REQUEST_BYTES`; `test_runner/service.py`; `safe_http.py`; `artifact_pipeline.py`; `secret_store.py` | Hard (our code): 413 for a request; INACCESSIBLE for an oversized source; an oversized file isn't classified |

### 7.2 Storage

| ID | Limit and component | Value | Set in / source | Enforcement and reset |
|---|---|---|---|---|
| L4 | Root volume (server) | 8 GiB EBS gp3 (3,000 IOPS, 125 MiB/s). At most 3 releases kept; app log rotated daily, 7 kept, 50 MB each; bundles never written to disk. **Current usage: unknown** | `deploy/aws_setup.sh`; `deploy/remote_deploy.sh` `KEEP_RELEASES`; logrotate rule in `deploy/server_setup.sh` | Hard (volume size). No disk alarm |
| L5 | Logs and account data (AWS) | CloudWatch `team22-cra`: 30-day retention, 5 GB a month ingestion free (whole journal ~83 MB in 45 days). DynamoDB `team22-cra-tenants`: on-demand, 400 KB per item. SSM standard parameters: 4 KB per value, 10,000 per account and region | `deploy/aws_logging_setup.sh`; `deploy/aws_tenant_setup.sh`; AWS quotas for CloudWatch Logs, DynamoDB, SSM | Retention: hard deletion after 30 days. Item and value sizes: hard (AWS). Ingestion past 5 GB: cost |

### 7.3 Time

| ID | Limit and component | Value | Set in / source | Enforcement and reset |
|---|---|---|---|---|
| L6 | One request (system, tester) | 180 s (gunicorn `--timeout`). Caddy: no timeout set; **its default is unknown** | `deploy/server_setup.sh` (systemd `ExecStart`) | Hard: gunicorn replaces a worker silent for 180 s |
| L7 | One bundle's processing (system) | Sources share 20 s per bundle; each outbound request 3 s by default; GitHub catalog 3 s; Bedrock 5 s connect, 30 s read. `POST /bundles` returns 202 at once | `artifact_pipeline.py` `CONNECTOR_SECONDS`, `GITHUB_TIMEOUT`; `safe_http.py`; `bedrock_adapter.py` | Hard (our code): a source out of time is INACCESSIBLE; a Bedrock timeout never gives PRESENT. Fresh budget per bundle |
| L8 | One test run (tester) | Setup 60 s; suite 120 s; each call to the target 10 s, no retries. Registered with the pod: setup 70 s, run 150 s | `test_runner/session.py`, `suite.py`, `client.py`; [phase-5-cross-team-testing.md §2](phase-5-cross-team-testing.md#2-our-services-registry-fields) | Hard (our code): over time is an error, not a pass. Fresh per session |
| L9 | Total runtime (account) | No EC2 runtime-hours quota; billed per second, always on (about $11 a month). The AWS Free plan ends 2027-04-06 or when credits run out ($122.21 left on 2026-12-10) | AWS Billing console; AWS Free plan terms | Hard at plan end: the account closes unless upgraded, and the service stops. No reset |

### 7.4 CPU, concurrency and request rates

| ID | Limit and component | Value | Set in / source | Enforcement and reset |
|---|---|---|---|---|
| L10 | CPU (instance) | 2 vCPU burstable, 10% baseline each; earns 12 credits an hour, banks at most 288; standard credit mode | `deploy/aws_setup.sh` `CpuCredits=standard`; AWS burstable instances | Hard: throttled to baseline when credits run out, no extra charge. Credits refill at 12 an hour. Not monitored |
| L11 | Concurrency (system, tester) | 1 gunicorn worker × 8 threads = 8 requests at once; 4 bundles processed at once, the rest queued; gunicorn backlog 2,048 (default) | `deploy/server_setup.sh`; `app.py` `ThreadPoolExecutor(max_workers=4)` | Hard (configuration): excess waits. One worker by design ([DECISIONS.md](DECISIONS.md) D17–D18) |
| L12 | Bundle request rate (system) | 120 a minute per IP without a login (a tester run uses ~30); 30 a minute per organization | `rate_limits.py` | Hard (our code), sliding 60 s window: 429 with `Retry-After`. Cleared by restart. Alert: `team22-cra-RateLimited` at ≥ 20 refusals in 5 min |

### 7.5 External quotas

| ID | Limit and component | Value | Set in / source | Enforcement and reset |
|---|---|---|---|---|
| L13 | Bedrock (classifier) | Ours: 200 calls per organization per UTC day; cached answers don't count. AWS's quotas for `openai.gpt-oss-20b`: **unknown** (most models are 0 on this account, see D5) | `rate_limits.py` `BEDROCK_CALLS_PER_DAY`; AWS Service Quotas | Ours: hard, resets 00:00 UTC; over the cap, files stay unclassified. AWS: hard, value unknown; throttling shows as `bedrock_adapter` warnings |
| L14 | Source APIs (connectors) | GitHub: 60 an hour per IP without a token (the catalog lookup), 5,000 with one (none stored). Confluence, Jenkins and Cloudflare: **unknown**. Pinned results cached 10 min | GitHub REST API rate limits; `artifact_pipeline.py` `PINNED_CACHE_SECONDS` | Hard (provider). GitHub resets hourly. A 429 or refusal makes the category INACCESSIBLE |
| L15 | Cognito (accounts) | Default email: 50 messages a day. Session: 8 h | Cognito quotas (no SES set in `deploy/aws_tenant_setup.sh`); `auth.py` `SESSION_HOURS` | Email: hard (AWS), resets daily. Session: hard (our code) |
| L16 | Account sizes (accounts) | Per organization: 25 members incl. invites, 10 connections, 50 products, 200 releases per product. 3 organizations created per person. Invites last 7 days | `accounts.py`; `org_sources.py` | Hard (our code): refused with a message |
| L17 | Bandwidth (instance) | Network up to 5 Gbps (burst); 100 GB a month out to the internet free, then billed per GB | AWS EC2 instance types; AWS data transfer pricing | Rate: hard. Past 100 GB: cost; resets monthly |
| L18 | Spend (account) | $15 a month, email at 80% of actual spend (`team22-cra-monthly`) | `deploy/aws_setup.sh` `BUDGET_USD` | Alert only, never stops anything; resets monthly |

### 7.6 Not applicable

- **Database connections:** DynamoDB and SSM are stateless HTTPS APIs, so there is no connection pool. Their throughput limits (DynamoDB on-demand; SSM standard GetParameter, 40 a second by default) are far above our use and not monitored.
- **Per-function runtime limits** (such as Lambda's 15 minutes): no serverless functions are used. The per-request limit is L6.
- **Runtime-hours quota:** EC2 has none; the Free plan's end date and credits (L9) are the effective limit.
