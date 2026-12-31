# Settings reference

Every environment variable the app reads. Settings are loaded by `pydantic-settings` at startup; missing required variables cause the app to fail fast.

> **Tip:** rather than editing this table by hand, you can `uv run python -c "from qfa.settings import AppSettings; import json; print(AppSettings.model_json_schema())"` to dump the live schema.

## LLM (`LLM_*`)

| Variable | Required | Default | Notes |
|---|---|---|---|
| `LLM_MODEL` | no | `azure/gpt-6.1-sol` locally; deployed environments must set it via the `AZ_LLM_MODEL` GitHub environment variable (`var.llm_model`) — see [Changing the LLM model](release-flow.md#changing-the-llm-model-for-an-environment) | Routed by LiteLLM based on the prefix (`azure/…`, `azure_ai/…`, `openai/…`, …). Needs an entry in `src/qfa/resources/model_prices.yaml`, or its calls are recorded at zero cost. |
| `LLM_API_KEY` | **yes** | — | Provider API key. Stored as `SecretStr`. |
| `LLM_API_BASE` | only some providers | `""` | E.g. `https://<resource>.openai.azure.com/` for Azure OpenAI. |
| `LLM_API_VERSION` | no | picked from the `LLM_MODEL` prefix: `v1` for `azure/…`, `2024-05-01-preview` for `azure_ai/…`, none otherwise | Set only to override that choice. Deployed environments leave it unset ([ADR-026](../adr/026-azure-api-version-by-model-provider.md)). |
| `LLM_TIMEOUT_SECONDS` | no | `230.0` | Per-*attempt* LLM-call timeout. A single call retries transient failures (timeout, rate-limit) up to `3×` this budget; the shared `LLMCallExecutor` sizes the per-attempt timeout against the request deadline so the worst-case retry sequence still fits. |
| `LLM_MAX_TOTAL_TOKENS` | no | `250000` | Token budget guard. Estimated as `len(text) / LLM_CHARS_PER_TOKEN`. |
| `LLM_CHARS_PER_TOKEN` | no | `4` | Conversion ratio used by the token budget guard. |

## Judge LLM (`JUDGE_LLM_*`)

An optional *second* LLM connection used only for the LLM-as-judge quality
scores, so the model that produces an analysis or summary is not the one that
grades it. It applies to four call sites: the `analyze` judge, the judges in `summarize` and `summarize_aggregate`, and the
per-level judge inside `assign_codes`. The one-shot code *pick* stays on the
primary connection.

Because the `assign_codes` judge fires once per level per selected path,
enabling a judge model shifts a larger share of call volume — and cost — onto
the judge connection than the analyse and summarise sites alone would.

**Every variable below is optional, and an unset one inherits the matching
`LLM_*` value** — including `LLM_API_KEY`. That inheritance is the whole point
of the block: enabling a judge model needs **no new Key Vault secret** and no
credential provisioning, only non-secret variables.

`JUDGE_LLM_MODEL` is the switch. While it is unset (the default), no judge
client is built and judge calls run on the primary connection exactly as they
did before this block existed. Setting it alone is a complete, valid
configuration — the app will not fail to start for want of a matching key or
base URL.

| Variable | Required | Default | Notes |
|---|---|---|---|
| `JUDGE_LLM_MODEL` | no | unset locally; deployed environments set `azure_ai/mistral-medium-3-5` via Terraform (`var.judge_llm_model`) — see [ADR-020](../adr/020-mistral-medium-as-judge-model.md) | Enables the separate judge connection. Same LiteLLM prefix routing as `LLM_MODEL`. |
| `JUDGE_LLM_API_KEY` | no | inherits `LLM_API_KEY` | Only needed for a judge on a different Azure resource or provider. Stored as `SecretStr`. |
| `JUDGE_LLM_API_BASE` | no | inherits `LLM_API_BASE` | Needed when the judge sits on a different provider *route* — e.g. `azure_ai/…` uses `https://<resource>.services.ai.azure.com/models` while `azure/…` uses `https://<resource>.openai.azure.com/`. Non-secret. |
| `JUDGE_LLM_API_VERSION` | no | picked from the `JUDGE_LLM_MODEL` prefix, like `LLM_API_VERSION`; **not** inherited | Set only to override that choice. Not inherited because the right version depends on the judge's own provider ([ADR-026](../adr/026-azure-api-version-by-model-provider.md)). |

There are no judge-side equivalents of `LLM_TIMEOUT_SECONDS`,
`LLM_MAX_TOTAL_TOKENS` or `LLM_CHARS_PER_TOKEN`: both connections always share
the primary values, so the two clients cannot drift apart on timeout or token
accounting.

Minimum configuration — a judge on the same provider route as generation, one
variable:

```
JUDGE_LLM_MODEL=azure/<some-azure-openai-deployment>
```

A judge on the other provider route of the same Azure Foundry resource needs
two, both non-secret; the API key is still inherited:

```
JUDGE_LLM_MODEL=azure_ai/mistral-medium-3-5
JUDGE_LLM_API_BASE=https://<resource>.services.ai.azure.com/models
```

Cost and usage are recorded for judge calls exactly as for generation calls:
the judge client is wrapped in the same `TrackingLLMAdapter`, and each
`llm_calls` row carries the model that actually served the call, so a run with
two models in play remains attributable per model.

## Anonymisation (`ANONYMIZATION_*`)

Throughput tuning for the Presidio-based anonymisation adapter
(`qfa.adapters.presidio_anonymizer`). Neither knob changes which entities
get detected or how they are redacted — output is identical at every
setting.

| Variable | Required | Default | Notes |
|---|---|---|---|
| `ANONYMIZATION_MAX_WORKERS` | no | `4` | Threads used to parallelise entity detection across a batch. `1` restores fully serial detection — the kill switch if shared-engine concurrency ever misbehaves in production. |
| `ANONYMIZATION_BATCH_SIZE` | no | `64` | spaCy `nlp.pipe` batch size for the detection pass. |

## Orchestrator (`ORCHESTRATOR_*`)

Cross-cutting wiring shared by every use-case service. Endpoint-specific
tuning lives in its own settings group (see *Analyze* below).

| Variable | Required | Default | Notes |
|---|---|---|---|
| `ORCHESTRATOR_CHARS_PER_TOKEN` | no | `4` | Characters per token, for the token-budget estimate. |

## Analyze (`ANALYZE_*`)

Configuration of the coding-trend table in `POST /v1/analyze-bulk`.

| Variable | Required | Default | Notes |
|---|---|---|---|
| `ANALYZE_CODING_TREND_CODE_FIELDS` | no | `["coding_level_1", "coding_level_2", "coding_level_3"]` | JSON list. Metadata keys holding coding labels (comma-separated strings). |
| `ANALYZE_DEFAULT_CODING_TREND_PERIOD` | no | `week` | Server-side default granularity for the coding-trend table (`day` / `week` / `month`). Overridable per-request via the `period` body field. |

## Coding (`CODING_*`)

Configuration specific to `POST /v1/assign-codes`.

| Variable | Required | Default | Notes |
|---|---|---|---|
| `CODING_MAX_CONCURRENT_JUDGES` | no | `8` | Max per-level judge calls running concurrently within one request, across all selected paths. The fan-out is `len(selected) × hierarchy levels` and the pick response has no maximum length, so this bounds a wide pick and keeps it from bursting past the provider's rate limit. `1` = fully sequential judging. |

## Kobo (`KOBO_*`)

Configuration for `POST /v1/kobo/assign-codes` ([ADR-028](../adr/028-kobo-assign-codes-write-back.md)).

| Variable | Required | Default | Notes |
|---|---|---|---|
| `KOBO_SERVER_URL` | no | `https://kobo.ifrc.org` | The only Kobo server that QFA reads forms from, writes back to, and sends Kobo tokens to. Must be a bare `https` origin. |
| `KOBO_MAX_CONCURRENT_JOBS` | no | `4` | Kobo coding jobs that run at the same time in one process. A sync of many offline submissions arrives as a burst; the other jobs wait in memory, and a restart loses them. |
| `KOBO_MAX_PENDING_JOBS` | no | `100` | Kobo coding jobs that run or wait in one process. Above this number the endpoint returns 503 `kobo_queue_full`, and Kobo retries the call later. |

## Auth (`AUTH_*`)

| Variable | Required | Default | Notes |
|---|---|---|---|
| `AUTH_API_KEYS` | **yes** | — | JSON array of {py:class}`~qfa.domain.models.TenantApiKey` objects. See [API key management](auth-management.md) for the shape. |

## Database (`DB_*`)

Usage tracking is always on, so a database connection is mandatory: the app
fails to start unless either `DB_URL` or the host/user/name parts below are
provided (see {py:class}`~qfa.settings.DatabaseSettings`).

| Variable | Required | Default | Notes |
|---|---|---|---|
| `DB_URL` | only if host/user/name not split | `""` | Full asyncpg URL. Used when supplied; otherwise built from the next four. |
| `DB_HOST` | only if `DB_URL` not set | `""` | |
| `DB_PORT` | no | `5432` | |
| `DB_NAME` | only if `DB_URL` not set | `""` | |
| `DB_USER` | only if `DB_URL` not set | `""` | For `entra` mode, the managed-identity principal name. |
| `DB_PASSWORD` | only when `DB_AUTH_MODE=password` | — | Stored as `SecretStr`. |
| `DB_AUTH_MODE` | no | `password` | `password` or `entra`. |
| `DB_AAD_SCOPE` | no | `https://ossrdbms-aad.database.windows.net/.default` | AAD scope for the access token (Entra mode only). |

## Logging (`LOG_*`)

| Variable | Required | Default | Notes |
|---|---|---|---|
| `LOG_LOGLEVEL` | no | `DEBUG` | Level for the `qfa` package (string or numeric). |
| `LOG_LOGLEVEL_3RDPARTY` | no | `WARNING` | Level for third-party libraries. |
