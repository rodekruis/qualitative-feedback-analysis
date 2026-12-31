# Observability

Logging, request tracing, and usage reporting.

## Where logs go

The app writes structured logs to stdout/stderr. On Azure App Service these are picked up by the App Service log stream and any attached log sink. Locally, they show up in your terminal.

Capture depends on **Application Logging (Filesystem)** being on for the App Service — this is the `application_logs { file_system_level = "Information" }` block on `azurerm_linux_web_app.backend.logs` in `infra/app_service.tf`. This is a separate setting from `http_logs` (raw per-request access log) and from the diagnostic setting in `infra/observability.tf` (which ships both into Log Analytics) — without it, the container's stdout/stderr is never captured at all, so there's nothing in the Log stream and nothing for the diagnostic setting to route, regardless of what the app logs or how the diagnostic setting is configured.

The log level is controlled by `LOG_LOGLEVEL` for application packages (default `DEBUG`) and `LOG_LOGLEVEL_3RDPARTY` for third-party libraries (default `WARNING`). Both accept either a numeric level or a string (`"debug"`, `"info"`, `"warning"`, `"error"`, `"critical"`). `file_system_level` above is a second, independent filter on the App Service side — raising it (e.g. to `Warning`) will silently drop lines even if `LOG_LOGLEVEL` would have let them through.

## Hard prohibitions

Some things must **never** appear in logs at any level:

- Feedback record `text` / `content`
- User-supplied `prompt`
- The assembled system or user message sent to the LLM
- LLM response text
- API key values (protected by `SecretStr`)

The constants and helpers in `qfa.utils` make this easy to honour. When in doubt, log the character count or a hash, not the value.

Two more rules, added with [ADR-018](../adr/018-no-third-party-text-in-error-envelope.md):

- **Tracebacks are in scope for data classification.** Adapter code translates third-party exceptions (litellm, pydantic, SQLAlchemy) into domain errors with `raise ... from exc`, kept for debuggability. A log line emitted with `exc_info=True` or `logger.exception` therefore still carries the original provider-controlled text through `__cause__`, even though the log message itself does not. This is a deliberate trade-off, not an oversight — log output must not be exported to third-party log analytics without review.
- **`str(exc)` may be logged or echoed in a response only when the message was authored in this repo.** A log line or exception handler may interpolate `str(exc)` only for domain errors whose messages are literal constants raised from `qfa.services` (e.g. `AnalysisError`). Provider-derived errors (`LLMError` and subclasses, `UsageRepositoryUnavailableError`) are logged as content-free scalars instead — `type=%s status=%s`, never the exception text.
- **Dependency spans carry parameterised SQL and endpoint URLs only.** `AppDependencies` records `db.statement` in its placeholder form (`... VALUES (:tenant_id)`) plus the outbound host — never bound parameter values, feedback text, prompts, or model output. Guarded by `test_sqlalchemy_spans_do_not_record_bound_parameters` in `tests/test_telemetry.py`.

## Safe to log

Everything that's not in the prohibition list above is fine, especially:

- `request_id` (every response carries `X-Request-ID`)
- `tenant_id` from the authenticated key
- `operation` (`analyze`, `summarize`, …)
- Record count, estimated tokens
- Attempt numbers and retry reasons
- Model name, latency, `prompt_tokens`, `completion_tokens`, `cost`
- HTTP status codes
- Azure content-filter `category`/`severity` on `LLMContentPolicyViolationError` (a closed annotation, e.g. `violence`/`high` — never the flagged text itself)
- The provider-rejection diagnostic's `model`, `response_format`, `schema_name`, `schema_keys` and `rejected_keyword` — the first four describe a schema this repo built, the last is drawn from a closed vocabulary of JSON-Schema token names (never the provider's message)
- Judge scores (`faithfulness`, `coverage`, `clarity`, `quality_score`,
  `confidence_level_*`, `sensitivity_confidence`) — never the `uncertainty_explanation`

## Diagnosing a provider 400

Every `BadRequestError` logs a second line at ERROR naming the schema we sent and
the token the provider objected to:

```
LLM provider rejected request: model=azure/gpt-5.4 response_format=json_schema schema_name=CodingResponse schema_keys=additionalProperties,properties,... rejected_keyword=minimum
```

1. Read `rejected_keyword`. A named keyword is the fix: add it to
   `_UNSUPPORTED_SCHEMA_KEYWORDS` in `qfa.adapters.llm_client` and to the wire-schema
   contract test in `tests/adapters/test_llm_client.py`.
2. `rejected_keyword=unknown` means the rejection did not use the "unsupported
   keyword" phrasing that names a schema element — a parameter-level or
   whole-schema refusal reads this way, so do not strip anything. Capture the raw
   response body: raise `LOG_LOGLEVEL_3RDPARTY` to `debug` (or call
   `litellm._turn_on_debug()`), reproduce once, then revert immediately.
3. **Step 2 is dev-test-only, with synthetic feedback only.** litellm's debug stream
   prints the assembled messages, so the Hard prohibitions above apply to it in full —
   never run it against real feedback or a production tenant.

This diagnostic only fires for a call site that requests structured output.
**No judge call site does.** All five judge calls (the `analyze` judge, the
hierarchical leaf judge, both `summarize`/`summarize_bulk` judges, and the
`assign_codes` per-level judge) parse a free-text reply instead of requesting a
`response_format` — confirmed that the judge deployment
(`azure_ai/mistral-medium-3-5`) rejects *any* `response_format`, structured or
not, regardless of what it names. A malformed judge reply surfaces as
`AnalysisError: LLM judge returned an unparsable response` (coding, analyze) or
`AnalysisError: LLM judge returned invalid quality score` (the two free-text
summarize sites), not this diagnostic. This diagnostic still applies to the
*generation* calls that remain structured on the primary connection
(`CodingResponse`, `SummaryResultModel`, `AggregateSummaryResultModel`) — the
example above is one of those, not a judge call.

## Pipeline timing

Hierarchical analysis (`mode=hierarchical`) logs where wall-clock time goes, so a
slow run can be diagnosed from logs alone — no profiler attach required.
`analyze_bulk` (`mode=single_pass`) and `summarize_bulk` log the same
`anonymisation: N record(s) in <seconds>s` line for their one
anonymise-before-LLM step, at INFO — both paths have only that one pre-LLM phase
to account for, so they don't need the per-phase breakdown below.

- **Per phase, at INFO** — `AnalyzeService.analyze_hierarchical` logs a `starting
  <phase>` line *before* each potentially slow step (embedding, clustering, map,
  reduce, then judge) and a `<phase> … in <seconds>s` line after it, plus a closing
  one-line breakdown: `analyze_hierarchical done in 87.7s (anonymise=… embed=…
  cluster=… map=… reduce=… judge=…)`. Reduce runs *before* the judges (the
  synthesis is the deliverable and gets slot priority; the judges only feed the
  confidence), so the two are timed separately. The map line reports the
  concurrency cap (`up to N concurrent LLM call(s)`). These lines carry only
  record/chunk counts and durations.
- **Per chunk and per LLM call, at DEBUG** — each map chunk logs a `starting map
  chunk i/N` line and a `done` line; each leaf judge logs a `starting`/`done` line
  with its score (or `excluded` when the chunk could not be judged). The reduce
  phase is a *recursive* tree-reduce rather than a flat fan-out; rather than log
  every call, it emits a single line each time it has to split (`N partial(s)
  exceed the token budget; tree-reducing in K group(s)`), so a multi-level
  synthesis is visible without one line per group. The per-chunk `done` lines
  split their duration into `queued=<s>` (time waiting for a
  concurrency slot) and `call=<s>` (the LLM round-trip after the slot was
  acquired), so a long chunk caused by queue backlog is distinguishable from a
  genuinely slow call. Each LLM round-trip also logs `model`, `latency`,
  `prompt_tokens`, `completion_tokens`, and `cost` from the `LiteLLMClient`
  adapter, and its per-attempt timeout plus the retry budget. DEBUG (not INFO)
  because hierarchical mode fans out one call per chunk plus judges and reduces —
  at INFO this would flood the log. Because map runs concurrently, these per-chunk
  lines interleave.

All of these are built from the safe-to-log list above; none interpolate
feedback text, prompts, or model output. The timing itself comes from
`qfa.utils.timed`, a context manager that measures a block and deliberately does
**not** log — the caller owns the message and keeps it content-free.

Raise the app log level to `INFO` (`LOG_LOGLEVEL=info`) to keep the phase
breakdown while dropping the per-call/per-chunk noise.

## Judge components (single_pass)

Each successful `analyze_bulk` judge emits one INFO line:

```
judge components: call_id=<uuid> faithfulness=0.900 coverage=0.800 clarity=0.400 quality_score=0.820
```

`call_id` is the same UUID as `X-Request-ID` and `llm_calls.call_id`, so the
line joins the cost rows for that request. Outside an HTTP request it is `-`.
Hierarchical keeps only its per-chunk DEBUG line until per-chunk aggregation
lands. The uncertainty explanation is LLM free text and is never logged.

### Judges after the response (bulk endpoints)

The `analyze_bulk` (`single_pass`) and `summarize_bulk` judges run after the
response is sent, in a background task (#520, ADR-027). Expect these effects:

- The log line and the Langfuse scores appear seconds after the request log
  line, not before it. They keep the request's `call_id`.
- A judge failure logs `Background judge failed: name=<site>:judge
  error_class=...` and never changes the response.
- On shutdown the app waits up to 30 seconds for running judges, then
  cancels them and logs `Cancelling N background judge task(s)`. A cancelled
  or crashed judge sends no scores. Its request has no scores in Langfuse.

## Live judge scores (Langfuse)

A judge call also sends its four scores to Langfuse. This sits next to the
log line above. Neither sink replaces the other.

`qfa.services.judge_scoring.record_judge_scores` sends `faithfulness`,
`coverage`, `clarity`, and `quality_score` as four named scores. It sends
them through the `EvaluationPort` each judged service holds. Every score
carries `call_id` as its key, so you can join it to that request's
`llm_calls` rows and to its Langfuse trace (see below). Every score also
carries `metadata.endpoint`, set to the operation (for example `summarize`).
Use it to filter scores by endpoint in a Langfuse dashboard. The
`user_quality_score` that EspoCRM sends also carries `metadata.endpoint`,
`analyze` or `summarize_aggregate` (see
[EspoCRM integration](../integrations/espo-crm.md#flowcharts)).

`single_pass` sends one set of four scores per request, from
`AnalyzeService.analyze_bulk`. Hierarchical sends one set per chunk, from
each leaf judge: a request-level average would hide which chunk the judge
scored. Both `summarize` and `summarize_bulk` send one set per request, the
same as `single_pass`.

`assign_codes` sends a different shape. Its judge reports one score per
hierarchy level, not the four-component set above.
`qfa.services.judge_scoring.record_coding_judge_score` sends one score per
judged level instead. Each score uses the name `confidence_level_1`,
`confidence_level_2`, or `confidence_level_3`. These names match the field
names on `AssignedCodeModel`.

`CodingService` stops judging a candidate path at the first level that
falls below `confidence_threshold`. A trace can therefore carry fewer
`confidence_level_*` scores than the path depth. When the request judges
several candidate paths, a trace can carry more than one set of these
scores.

`detect_sensitive_content` sends a single score named
`sensitivity_confidence`, via
`qfa.services.judge_scoring.record_sensitivity_judge_score`. The name
matches `SensitivityAnalysisResultModel.confidence`. One score per request:
the judge runs once per record whether or not the record was rated
sensitive, so a low-scoring not-sensitive trace is how a suspected false
negative surfaces. A failed or unparsable judge reply records nothing, so
a missing score and a low score mean different things.

`qfa.adapters.evaluation.LangfuseEvaluationAdapter` sends the scores through
the `langfuse` Python client. `NoOpEvaluationAdapter` discards them instead.
When `LANGFUSE_PUBLIC_KEY` or `LANGFUSE_SECRET_KEY` is unset, the
composition root (`qfa.api.composition.build_evaluator`) picks the no-op
adapter — the same condition that disables the call tracer below. A
Langfuse outage never affects an analysis: `Langfuse.create_score` queues
the score locally for later delivery and never raises an error, so this
adapter needs no timeout or retry logic of its own. The client gets its own
`TracerProvider`, passed explicitly. This is the same isolation the call
tracer below uses. Left unset, the `langfuse` client attaches to whatever
`TracerProvider` Application Insights already installed. Every App
Insights span then also exports to Langfuse.

These scores never reach the API response body. They stay a Langfuse-only
channel. The response fields `qfa.services.judge_scoring.parse_judge_components`
produces (`faithfulness`, `coverage`, `clarity`, `quality_score` on the
analyze/summarize responses) do not change.

## Request tracing

Every response includes an `X-Request-ID` header generated by the request-id middleware. The header value is a canonical UUID string and is also the value persisted in `llm_calls.call_id` for every LLM call the request makes — so the same ID appears in the response header, every log line for that request, the error envelope's `request_id` field, and the database. A caller reporting a 502 can hand you that one UUID and you can grep the logs end-to-end and `SELECT … FROM llm_calls WHERE call_id = '<uuid>'` to recover the cost/duration history for the request.

## Usage queries

Two endpoints expose aggregates over the `llm_calls` table:

- `GET /v1/usage` — stats scoped to the caller's tenant. Accepts `from` and `to` query parameters (ISO 8601, timezone-aware).
- `GET /v1/usage/all` — stats across all tenants. Requires `is_superuser=true`.

Returned shape: counts and token totals per operation, plus simple latency distribution stats. The endpoints are reporting-only — no mutation.

If the database is down, both endpoints return 503 with `code=usage_backend_unavailable` — a transient condition, so retry with backoff.

## Langfuse tracing

This is a fourth channel, next to Postgres usage and the two Azure signals below. Every LLM call also produces one span in a self-hosted [Langfuse](https://langfuse.com) instance, sent over OpenTelemetry (OTLP/HTTP). `qfa.api.composition.build_langfuse_tracer` builds the tracer that `LiteLLMClient.complete` wraps each call in.

This channel is for browsing individual calls, including the map, reduce, and judge calls of hierarchical analysis. Postgres (`GET /v1/usage`) remains the source of truth for total cost and token counts.

For a plain-English tour of what Langfuse shows, written for non-developers, see [QFA in Langfuse](langfuse-guide.html).

Every call made inside one request shares one trace id, taken from `call_id`. `qfa.services.call_context.call_scope` sets it. A request with both a generation call and a judge call therefore shows as one trace with two observations, not two separate traces. This is what lets a live judge score (see below) land next to the call it graded.

The tracer's span processor is attached only when `LANGFUSE_PUBLIC_KEY` and `LANGFUSE_SECRET_KEY` are set. It stays detached in local dev, the same pattern as `APPLICATIONINSIGHTS_CONNECTION_STRING` below. If you set the keys, you must also set `LANGFUSE_HOST`. This deployment always self-hosts Langfuse, so it has no cloud fallback. `LangfuseSettings` rejects a key that has no host.

The tracer's `TracerProvider` is independent from the process-global one that Application Insights installs when it is configured. This keeps Langfuse-shaped span attributes out of App Insights, and Azure spans out of Langfuse, regardless of which of the two is configured.

Each span carries these attributes:

- `langfuse.observation.model.name`
- `langfuse.user.id`, set to the tenant ID (matches the per-tenant grouping in `GET /v1/usage`)
- `langfuse.trace.tags`, set to the operation, inside an active request (unset for scripts and tests run outside one)
- `langfuse.trace.metadata`, set to the deployed `version` and `commit` (JSON), inside an active request. It also holds the EspoCRM references of the request, when EspoCRM sends them (see [EspoCRM trace headers](../rest-api/index.md#espocrm-trace-headers)).
- `langfuse.observation.usage_details` and `langfuse.observation.cost_details` (JSON, holding token counts and cost)
- `langfuse.observation.prompt.name` and `langfuse.observation.prompt.version`, set only when the call site named a prompt from `qfa.services.prompt_registry.SYSTEM_PROMPTS` and that name has a version in `GET /v1/health`'s `prompts` field (#398)

A judge call is marked apart from the generation call it grades. This covers the leaf judges of hierarchical analysis, and the per-record and per-level judges in `summarize` and `coding`. Its span name gets a `:judge` suffix, for example `summarize:judge`, and its tags gain a `"judge"` entry. `qfa.services.call_context.judge_call` sets this. Every current judge call site wraps itself in it. A generation call's name and tags stay exactly as they were before this marker existed.

A request over `LLM_MAX_TOTAL_TOKENS` fails with 413 before any LLM call, so it has no generation span. `LLMCallExecutor.check_token_limit` calls `LLMPort.record_token_limit_exceeded` before it raises, and `LiteLLMClient` emits one span for the rejection:

- name `<operation>:token_limit_exceeded`, in the trace of the request
- `langfuse.observation.type` `event` and `langfuse.observation.level` `ERROR`
- `langfuse.observation.metadata` with `estimated_tokens` and `limit` (JSON)
- the same tenant, tags and trace metadata as a generation span

This covers every service that uses the executor: analyze, summarize and assign-codes. The rejection makes no `llm_calls` row, because no provider call was made.

A 422 on one of the six LLM routes also gets one span, named `<operation>:validation_error`, with the same type, level, tenant and tags. The `call_scope_for` dependency catches the `RequestValidationError`, calls `RequestTracePort.record_rejected_request`, and raises the error again. Its metadata has `error_count` and at most 20 `errors`, each with only `field` (the `loc` path) and `type`. The span never carries `input`, `msg`, `ctx` or the request body, because these can contain feedback text.

These 422 responses get no span:

- invalid JSON, because FastAPI parses the body before authentication
- a request that also fails authentication, because the client gets 401 first
- a 422 on the admin and usage routes, which have no call scope

Both rejection spans come from `qfa.adapters.langfuse_events`.

The span's own start and end time carry the latency. Langfuse needs no separate attribute for it. No attribute ever carries the prompt or completion text. `langfuse.observation.input` and `langfuse.observation.output` are the only attributes that carry that text, and this integration never sets either one.

## Azure Monitor

App Service logs are shipped to an Azure Log Analytics workspace (`qfa-<env>-logs`) and surfaced in Application Insights (`qfa-<env>-appinsights`). Both are created by Terraform in `infra/observability.tf`. The App Service passes the App Insights connection string to the container as the `APPLICATIONINSIGHTS_CONNECTION_STRING` app setting (wired in `infra/app_service.tf`); when that setting is present, the app enables application telemetry at startup — see [Application Insights (application telemetry)](#application-insights-application-telemetry) below.

### Architecture at a glance

New to Azure? Start here. There are **two independent signal sources**, and they
answer different questions — confusing them is the single most common source of "the
deployment looks broken when it mostly isn't":

- **Application logs** — the log lines the app writes. Answers
  *"what did the app do / why did this request fail?"*
- **Platform metrics** — CPU / memory / disk / HTTP counters the Azure **host** emits
  automatically, with zero code. Answers *"is the box healthy / saturated?"*

Plus a third, app-specific channel that is neither of those: **cost/usage** tracked in
Postgres and exposed via `GET /v1/usage`.

The critical thing the diagram makes explicit is that **Log Analytics and Application
Insights are two separate sinks filled by two different pipes** — even though
workspace-based App Insights physically *stores* its data inside the same Log Analytics
workspace. The **diagnostic setting** pushes `AppService*` log tables into Log Analytics
with no app involvement; the **OpenTelemetry SDK inside the container** pushes the
`App*` telemetry tables (`AppRequests`, `AppDependencies`, `AppExceptions`, `AppTraces`)
into Application Insights over the connection string. They fail independently: logs can
arrive while App Insights stays empty, or vice-versa.

```mermaid
flowchart TB
    subgraph app["Your app (container)"]
        py["Application logs → stdout<br/>(request_id, tenant, cost, latency)"]
        otel["Application telemetry<br/>(enabled at startup)<br/>captures requests, outbound calls, exceptions"]
        db[("Postgres: llm_calls<br/>token/cost tracking")]
    end

    subgraph host["Azure App Service (host running your container)"]
        stdout_cap["stdout / stderr capture"]
        stream["Live Log stream<br/>(real-time tail, ephemeral)"]
        metrics["Platform metrics (emitted automatically)<br/>CPU% · Memory% · Disk · Http5xx · HealthCheckStatus"]
    end

    subgraph mon["Azure Monitor"]
        diag["Diagnostic setting<br/>routes console / HTTP / platform logs + AllMetrics"]
        law[("Log Analytics workspace<br/>qfa-env-logs · 30-day retention<br/>AppService* tables · query with KQL")]
        ai["Application Insights (workspace-based)<br/>qfa-env-appinsights<br/>App* tables: AppRequests / AppDependencies /<br/>AppExceptions / AppTraces"]
        alerts["4 metric alert rules<br/>5xx · health · CPU · memory"]
        ag["Action group → Teams webhook"]
    end

    subgraph see["Where YOU look (Azure Portal)"]
        portal_stream["App Service → Log stream<br/>(live tail)"]
        portal_logs["Log Analytics → Logs<br/>(KQL, historical)"]
        portal_metrics["App Service / Plan → Metrics<br/>(CPU / mem / disk / 5xx charts)"]
        portal_ai["App Insights → Live Metrics /<br/>Transaction search / Application Map"]
        portal_alerts["Azure Monitor → Alerts → Teams channel"]
        usage["App API: GET /v1/usage<br/>(cost / token reporting)"]
    end

    py --> stdout_cap
    stdout_cap --> stream
    stdout_cap --> diag
    stream --> portal_stream
    host -.emits.-> metrics
    metrics --> diag
    metrics --> alerts
    metrics --> portal_metrics
    diag --> law
    law --> portal_logs

    otel -->|"exports via connection string"| ai
    ai -.stored in.-> law
    ai --> portal_ai

    alerts --> ag --> portal_alerts
    db --> usage
```

The one-line mental model: **host signals** (stdout logs, CPU%, memory%) do *not* need
the OTel SDK and already have homes — Log stream / Log Analytics for logs, the Metrics
blade for CPU/memory. **Application telemetry** (per-request traces in the App Insights
`App*` tables) is what the OTel SDK lights up. Wiring OTel is required for App Insights;
it is *not* required for logs or host metrics.

### Running these queries in the portal

1. Azure Portal → search for **`qfa-<env>-logs`** (or **Resource group → `qfa-<env>-logs`**) and open the Log Analytics workspace.
2. In the workspace's left-hand menu, open **Logs**. Dismiss the sample-queries dialog if it appears — you want the empty editor.
3. Paste a query into the editor and set the time range with the picker above it. If the query already contains a `TimeGenerated` filter, the picker shows *Set in query* and defers to it — don't set both.
4. Click **Run** (or press Shift+Enter). Click any result row to expand its full set of columns.

Two gotchas: **Run** executes the *whole* editor unless you first select a single query, and a *"failed to resolve table"* error means nothing has been ingested into that table yet — it is not a syntax error. Ingestion also lags the live log stream by a few minutes (see below), so re-run after a short wait if a fresh event is missing.

The Application Insights `App*` tables (populated by the OpenTelemetry SDK — see [Application Insights (application telemetry)](#application-insights-application-telemetry) below):

```kql
// All requests in the last hour
AppRequests
| where TimeGenerated > ago(1h)
| project TimeGenerated, Name, ResultCode, DurationMs

// Exceptions
AppExceptions
| where TimeGenerated > ago(1h)
| project TimeGenerated, ProblemId, OuterMessage
```

### App Service log tables

The queries above target the Application Insights `App*` tables, which the app's
telemetry populates (see [Application Insights (application telemetry)](#application-insights-application-telemetry)
below). Independently of that, the App
Service **diagnostic setting** in `infra/observability.tf` ships three log
categories straight to the same workspace, so these tables are populated as soon
as the container runs — they are the authoritative log source today:

- `AppServiceConsoleLogs` — the container's stdout/stderr: the application's own
  log lines plus web-server output. The message text is in the
  **`ResultDescription`** column.
- `AppServicePlatformLogs` — App Service platform lifecycle events: container
  start/stop, warm-up probe results, and startup failures such as
  `ContainerTimeout`. The message text is in the **`Message`** column — a
  *different* column name from the console table, which is easy to trip over in a
  joint query.
- `AppServiceHTTPLogs` — one row per HTTP request (method, path, status,
  latency), written by the front end regardless of whether the app logs.

For "what API calls have been made and what did they return" specifically, skip
hand-writing KQL: `infra/observability.tf` provisions a saved query,
**`qfa-<env>-api-calls-overview`** (category `qfa-monitoring`), against
`AppServiceHTTPLogs`. Find it in the Log Analytics workspace under **Logs →
Queries → Saved Queries**, or run it directly:

```kql
AppServiceHTTPLogs
| project TimeGenerated, CsMethod, CsUriStem, ScStatus, TimeTaken
| order by TimeGenerated desc
```

**Container (console) logs** — the application's own output:

```kql
AppServiceConsoleLogs
| where TimeGenerated > ago(1h)
| project TimeGenerated, ResultDescription
| order by TimeGenerated desc
```

**Platform logs** — container lifecycle and startup failures (note `Message`, not
`ResultDescription`):

```kql
AppServicePlatformLogs
| where TimeGenerated > ago(1h)
| project TimeGenerated, Level, Message
| order by TimeGenerated desc
```

**Joint view** — console and platform logs merged into one time-ordered stream
(the Log Analytics equivalent of `az webapp log tail`). The two tables name their
message column differently, so `coalesce` picks whichever is populated per row,
and `Type` records which table each row came from:

```kql
union AppServiceConsoleLogs, AppServicePlatformLogs
| where TimeGenerated > ago(1h)
| extend Msg = coalesce(ResultDescription, Message)
| project TimeGenerated, Type, Msg
| order by TimeGenerated desc
```

Log Analytics ingestion lags the live **App Service → Log stream** (and
`az webapp log tail`) by roughly 2–5 minutes. Use the log stream for real-time
debugging and these queries for historical search, filtering, and alerting.

## Alerting

Four metric alert rules are provisioned in `infra/observability.tf`, all routed through the `qfa-<env>-alerts` action group, which POSTs to the Microsoft Teams incoming webhook configured via `var.teams_webhook_url` (see [Set up a new environment](setup-new-env.md)):

| Alert | Metric | Threshold | Severity |
|---|---|---|---|
| HTTP 5xx | `Http5xx` | >5 in 5 min | 2 |
| Health check | `HealthCheckStatus` | <1 (i.e. `/v1/health` failing) | 1 |
| High CPU | `CpuPercentage` | >85% for 5 min | 2 |
| High memory | `MemoryPercentage` | >85% for 5 min | 2 |

Thresholds are identical across environments, but the hardware under them is not: prd runs 1 vCPU (`P0v3`) against dev/staging's 2 (`B2`), so the startup CPU spike from loading the embedding model sits closer to the 85% line on prd. Sustained firing of `high_cpu` or `high_memory` on prd is the trigger to move prd to `P1v3` ([ADR-019](../adr/019-per-environment-app-service-plan-sizing.md)), not to raise the threshold further.

The health-check alert (severity 1) fires when the App Service platform's built-in health probe of `/v1/health` fails — this is the most direct signal that the container is down or crashed.

## Posting to teams channel.

If one of the alerts, as described above, is triggered, a webhook is triggered. This webhook is stored as a git secret with the variable name `TEAMS_ALERTS_WEBHOOK_URL`. For now we use the same channel for dev/stg/prd alerts, so this one variable is used for all of the environments.


The webhook is linked to a workflow. This workflow posts the alert as an adaptive card in the teams channel `QFA Monitor` (in `510 - Community Engagement & Accountability`). To see this workflow you need to press on the three dots on the `QFA Monitor` channel and then press `Workflows`. From there you will see the workflow.

The workflow does three things:m receive the alert, parse the json and post it as adaptive card in the teams channel.

## Application Insights (application telemetry)

Application Insights holds *application* telemetry — one record per request
(`AppRequests`), per outbound call (`AppDependencies`), per exception (`AppExceptions`),
plus the app's log lines (`AppTraces`). This is a separate signal from the `AppService*`
log tables above: those arrive via the diagnostic setting and do **not** depend on the
app, whereas the `App*` tables are emitted by the app itself.

Telemetry turns on automatically when the `APPLICATIONINSIGHTS_CONNECTION_STRING` app
setting is present — i.e. in deployed environments, where Terraform wires it. Local dev
leaves the setting unset and emits nothing, so an empty App Insights locally is expected.

### What populates each `App*` table

Each table has a *separate* cause, so they fail independently — one empty table is not
evidence about the others. All four are wired in `qfa.telemetry`.

| Table | Populated by | Breaks if |
|---|---|---|
| `AppRequests`, `AppExceptions` | FastAPI ASGI instrumentation, attached to the app **instance** by `instrument_app()` in `qfa.main` | the app is served from an instance that was never instrumented |
| `AppDependencies` (Postgres) | SQLAlchemy instrumentation, attached to the **engine** in the `qfa.api.app` lifespan | the engine is created without `instrument_db_engine()` |
| `AppDependencies` (LLM) | **aiohttp** instrumentation, process-global, from `configure_telemetry()` | litellm changes its default transport again (see below) |
| `AppTraces` | the SDK's own handler on the **root logger** | anything removes root handlers — `logging.basicConfig(force=True)` did exactly this |

Why the LLM row says aiohttp and not httpx: litellm calls the LLM through
`LiteLLMAiohttpTransport` by default, which drives aiohttp directly and never passes
through httpx's transport — so httpx instrumentation alone records **no** LLM
dependencies. httpx instrumentation is still needed for litellm's own housekeeping
requests (the model-price list), so both are installed.
`test_litellms_default_transport_is_not_traced_by_httpx_alone` fails if litellm ever
switches back, which is the signal to drop the extra dependency.

Two things about `AppRequests` that read as data loss but are not:

- It is **rate-limit sampled at 5 spans/sec** by default, so it is not a complete request
  log. `AppServiceHTTPLogs` remains the authoritative one-row-per-request table.
- The platform health probe hits `/v1/health` roughly every minute (`always_on` +
  `health_check_path`), so an *idle* environment still shows a non-zero request rate.
  That is the free continuous signal that telemetry is alive. Set
  `OTEL_PYTHON_FASTAPI_EXCLUDED_URLS=/v1/health` if the volume ever becomes a cost
  concern.

> **Look at the `qfa-<env>-appinsights` resource, not the App Service tab.** Open that
> Application Insights resource directly. Do **not** use `qfa-<env>-backend → Application
> Insights` — that App Service tab controls Azure's *codeless* auto-instrumentation, a
> different mechanism this app does not use, so it always shows "Enable Application
> Insights…" even though telemetry is already wired. **Don't click Enable there** — it
> would attach an injected agent on top of the app's own telemetry and duplicate every
> record.

> **Verification pending.** #223 fixed four defects, one per empty table: the app
> instance was never instrumented (`AppRequests`, `AppExceptions`), `setup_logging` tore
> the SDK's handler off the root logger (`AppTraces`), and neither SQLAlchemy nor the
> LLM's HTTP client was instrumented at all (`AppDependencies`). Each is covered by a
> unit test, but **end-to-end delivery to Azure is still unconfirmed** — that cannot be
> tested outside a deployed environment. After the next deploy, run the KQL in step 3
> below and check the Application Map renders; if both look right, replace this note with
> the date it was verified. Until then, treat the App Service log stream and the
> `AppService*` tables as the authoritative log source.

**Validating that App Insights receives telemetry** (fastest → slowest):

1. **Live Metrics** (`qfa-<env>-appinsights` → **Live Metrics**). Near-real-time (~1 s)
   and it *bypasses* the 2–5 min ingestion lag that affects the KQL tables. Open it, then
   send a handful of requests (`curl https://<app>/v1/health`). If the server shows as
   **connected** and the request rate ticks up, telemetry is flowing. If it stays "not
   connected", the app isn't emitting — check the connection string reached the container
   and that the app isn't crash-looping (telemetry is batched, so a container killed
   during a crash-loop can lose it before it is sent).
2. **Transaction search** — inspect a single request end-to-end (request + dependencies +
   exceptions), correlated by `OperationId`.
3. **Logs (KQL)**, after ingestion:
   `AppRequests | where TimeGenerated > ago(15m) | project TimeGenerated, Name, ResultCode, DurationMs`.
4. **Application Map** — appears once `AppDependencies` has rows; draws app → Postgres →
   OpenAI.

Once telemetry is confirmed, your application log lines appear in **both**
`AppServiceConsoleLogs` (via the diagnostic setting) and `AppTraces` (via App Insights) —
the same lines in two tables, reaching them by two independent paths.
