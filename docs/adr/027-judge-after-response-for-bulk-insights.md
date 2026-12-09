# ADR-027: Run the bulk insight judges after the response

## Status

Accepted

## Context

EspoCRM creates an insight with `POST /v1/analyze-bulk` or
`POST /v1/summarize-bulk` (`Insight_creation_flowchart.csv`). Both endpoints
ran an LLM-as-judge call after the generation call and before the response.
The EspoCRM user waited for both calls.

EspoCRM no longer uses the judge output of these endpoints. It stored
`qualityScore` and `qualityText`, but no screen or rule reads them. The judge
scores still matter for the team, in Langfuse (see
[ADR-022](022-evaluation-port-for-live-judge-scores.md)).

Langfuse prd, 2026-11-02 to 2026-12-02, judge latency p50/p95:
`analyze:judge` 4.7 s / 8.9 s, `summarize_aggregate:judge` 1.6 s / 3.0 s.
That time was added to every insight request (#520).

## Decision

1. The judges of `AnalyzeService.analyze_bulk` (`single_pass`) and
   `SummarizeService.summarize_bulk` run after the response, in an
   `asyncio` task. The response no longer waits for them.
2. `qfa.services.background_judge.BackgroundJudgeRunner` owns these tasks.
   The composition root builds one and injects it into both services
   (composition only, [ADR-017](017-orchestrator-composition-only.md)). It is
   not a port, because it talks to no external system.
3. The task copies the request's ContextVars when it starts. The judge span
   therefore joins the request's Langfuse trace, its usage row keeps the
   request's `call_id`, and its scores go to that trace, as before.
4. The two responses lose `quality_score`, `faithfulness`, `coverage`,
   `clarity` and `quality_text`. For `single_pass`, `uncertainty_explanation`
   is `null`. The flowchart stops writing `qualityScore` and `qualityText`.
5. The background judge has no request deadline. Each attempt uses
   `LLM_TIMEOUT_SECONDS`, and the LLM client retries transient failures
   within `LLM_RETRY_BUDGET_MULTIPLIER` times that, as for every call. There
   is no second try after that budget and no concurrency limit: prd ran
   about 170 bulk judges in 30 days, so about one at a time.
6. A judge failure is logged as a warning with its error class and never
   changes the response. Before this decision, a malformed `summarize_bulk`
   judge reply failed the request with a 502.
7. On shutdown the lifespan waits up to 30 seconds for running judges, then
   cancels them. Scores of a cancelled or crashed judge are lost.

These sites keep their judge inside the request, because the response
needs its result: `/v1/assign-codes` (the score picks the code),
`/v1/detect-sensitive` (`confidence`), hierarchical `analyze-bulk`
(`confidence`), `/v1/summarize` and `/v1/summarize-community-meeting`.

## Alternatives considered

- **A faster judge model.** It lowers the wait but does not remove it. The
  model choice stays independent of this decision
  ([ADR-020](020-mistral-medium-as-judge-model.md)).
- **A durable queue (a Postgres table or a message queue and a worker).** No
  score is lost on a restart, but it adds a table, a worker and retries for a
  monitor-only score. Rejected for now.
- **FastAPI `BackgroundTasks` in the routes.** The services would return a
  judge coroutine, every route and return type would change, and the
  lifespan could not drain the tasks on shutdown. Rejected.
- **Keep the fields, always `null`.** Safer for old flowcharts, but it keeps
  dead fields in the contract. Rejected: the flowchart and the backend change
  in one PR, and the flowchart is imported first.

## Consequences

- An insight returns faster by the judge time of its endpoint.
- The judge scores appear in Langfuse a few seconds after the response.
  `eval/analyze_eval.py` waits for them on the request's trace instead of
  reading them from the response.
- A restart or crash during a judge call loses that request's scores.
- Import the new `Insight_creation_flowchart.csv` before the backend deploy.
  An old flowchart reads the removed fields as `null`.
- Scripts that call `analyze_bulk` in-process and exit at once can end
  before the judge runs, so their requests can have no judge scores.
