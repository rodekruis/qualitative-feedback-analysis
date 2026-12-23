# ADR-028: Code Kobo submissions and write the result back

## Status

Accepted

## Context

Teams collect feedback in KoboToolbox forms. A Kobo REST service can call
`POST /v1/assign-codes` with a custom wrapper, but two facts block real use:

- Kobo stops waiting after 30 seconds and retries a 502, 503 or 504 up to
  three times. A coding call can take up to 240 seconds, so a slow call
  times out, and the retry runs the LLM calls again.
- Kobo does not store the response anywhere that users read. The codes are
  lost.

Until now, QFA called no external system except the LLM provider and
Langfuse.

## Decision

1. A separate route, `POST /v1/kobo/assign-codes`, takes the Kobo wrapper
   `{"submission": %SUBMISSION%, ...}`. `/v1/assign-codes` does not change.
   Both routes translate the framework with one helper and call the same
   `CodingService.assign_codes`.
2. The route checks the request and returns `202` before any LLM call.
   `KoboCodingService` runs the coding and the write-back in a task on its
   own `BackgroundJudgeRunner` (the runner of
   [ADR-027](027-judge-after-response-for-bulk-insights.md)). The task copies
   the request's ContextVars, so usage rows keep the request's `call_id` and
   count as `assign_codes`.
3. At most `KOBO_MAX_CONCURRENT_JOBS` jobs (default 4) code at the same time
   in one process. The others wait in memory. If `KOBO_MAX_PENDING_JOBS`
   jobs (default 100) already run or wait, the route returns 503, and Kobo
   retries the call later.
4. `KoboPort` writes the result. Its adapter, `KoboClient`, sends
   `PATCH {server}/api/v2/assets/{asset_uid}/data/bulk/` for the submission
   `_id`. This is the only Kobo endpoint that edits submission data as JSON.
   An edit does not start the form's REST services again, so there is no
   loop.
5. Kobo sends the Kobo API token in the `X-Kobo-Token` header of each call.
   QFA does not store or log it. Teams use a dedicated Kobo user that has
   only `change_submissions` on the forms that use QFA.
6. QFA calls only the Kobo server in `KOBO_SERVER_URL` (default
   `https://kobo.ifrc.org`, the server of all current forms). The request
   cannot name a server, so a caller cannot make QFA send the token or a
   request to another host. `KoboClient` does not follow redirects.
7. A form can hold its framework as cascading select questions. If the
   wrapper has no `coding_levels`, QFA reads the form version of the
   submission (`GET /api/v2/assets/{uid}/versions/{__version__}/`) with the
   same token and builds the framework from the choice lists. The choice
   filters give the links between levels. QFA writes the choice name of
   each level back, and keeps the framework per form version in memory.
8. The record id is `meta/rootUuid`, because Kobo gives a submission a new
   `_uuid` on every edit, including our own write-back.
9. After the 202, errors cannot reach the caller. A coding error writes
   `QFA ERROR: coding failed (request id …)` to the explanation field. A
   failed write is retried once for a network error or a 5xx status, and
   is then only logged.

## Alternatives considered

- **A `kobo: true` flag on `/v1/assign-codes`.** One route then has two
  contracts (200 with codes, 202 without), which makes the OpenAPI
  documentation and the tests harder to read. Rejected.
- **A synchronous route.** Slow calls time out in Kobo and run twice.
  Rejected.
- **A durable queue and a worker.** No job is lost on a restart, but this
  adds infrastructure. Rejected for the first version.
- **Kobo tokens stored per tenant in QFA.** Safer than a token in the Kobo
  project, but it needs encrypted storage and an admin route. Rejected for
  the first version.
- **The framework only in the wrapper.** No call to Kobo, but the wrapper
  must be built again whenever the choices of the form change. Kept as an
  option, not as the only way.
- **A server URL in the request, with an address check.** Lets a form use
  any Kobo server, but QFA then calls a host that the caller chooses. The
  check must refuse private addresses, and it cannot stop DNS rebinding. All
  forms use one server, so this is rejected. If a second server comes, make
  `KOBO_SERVER_URL` a list.

## Consequences

- Kobo shows `202` in its REST service log. The codes appear in the form
  some seconds or minutes later.
- A restart or a crash loses the jobs that run or wait. The lifespan waits
  up to 30 seconds for running jobs, then cancels them.
- Anyone who can edit the Kobo project's REST services can read the Kobo
  token.
- A form on another Kobo server cannot use the route until QFA supports
  more than one server.
- `httpx` becomes a runtime dependency.
