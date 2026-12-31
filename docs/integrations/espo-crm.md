# EspoCRM integration

EspoCRM is the primary upstream feeding feedback records into the service. The integration is one-way: EspoCRM calls the qfa backend's HTTP endpoints; the backend does not call EspoCRM.

## What the flows do

The flows are built as EspoCRM flowcharts in the EspoCRM UI. Their steps are written in EspoCRM Formula Script, a specialized language similar to PHP, embedded directly in the flowchart's exported CSV — there is no separate `.php` copy to keep in sync (see [Flowcharts](#flowcharts) below).

The flowcharts compose request bodies based on three distinct workflows.

### Single-feedback record flow

`Feedback_saving_flowchart.csv` triggers on a feedback record **save**.

![Espo flowchart for saving a single feedback item](../assets/espo_feedback_save_flow.png)

The flow calls `summarize`, `detect-sensitive` and `assign-codes` independently for requested operations. Its parallel gateway does not guarantee simultaneous HTTP calls. The summary gateway accepts `requested`, not `queued`.

Only the coding branch builds and sends the coding framework (`codingLevel1/2/3`) to `assign-codes`. Summary and sensitivity detection do not use `$$rootCodes`: they work without coding entities or fields when coding is not requested. Missing coding labels are sent as nullable metadata. Empty coding fields on a record do not prevent coding against a configured framework.

Non-coding installations must not request coding; an explicit coding request still requires its framework and output fields. Each enabled endpoint needs its own status, output and error fields (listed below), feedback text, `QFA_API_BASE_URL`, `QFA_API_KEY` and a working BPM runner. These remain configuration requirements, not optional coding dependencies.

> **Note:** The entire coding framework (all codingLevel1, codingLevel2, codingLevel3 items) is sent to the `assign-codes` endpoint. Names and any descriptions sent with them reach the model unchanged. Do not put personal data in these fields.

At all three levels, non-empty `description` fields are appended after the name and optional English name. Empty descriptions leave labels unchanged. Keep descriptions short: parent text repeats across candidate paths, increasing prompt size, and is included in returned code names.

### Insight saving flow

`Insight_creation_flowchart.csv` triggers when an insight record is **created**. It selects the related feedback and community meeting records chosen in `dataSourceType`, tags each with `record_type`, and calls `analyze-bulk` or `summarize-bulk`. An empty source selection uses all linked records. `numberOfFeedbackRecordsUsed` and `numberOfMeetingRecordsUsed` count records with non-empty text prepared for the request, even if the request fails.

Before importing, add `dataSourceType` to `CInsight` as a multi-enum stored as an array, with options `feedback` and `community_meeting`, and add both count fields as read-only integers. If an export shows a masked HTTP Authorization header, restore the environment's secret reference before committing or activating it, e.g. `Authorization: Bearer {#secrets.QFA_API_KEY}`.

![Espo flowchart for creating an insight entity](../assets/espo_insight_creation_flow.png)

### Community meeting flow

`Community_meeting_summary_flowchart.csv` triggers on a `CCommunityMeetingData` record **save** while `autoSummaryStatus` is `requested`, and calls `summarize-community-meeting`. An exclusive gateway re-checks the status (`requested` or `queued`) and routes straight to the end event otherwise, so a save that touches any other field costs nothing.

The record's nine metadata fields are sent as `metadata`. `dateOfMeeting` and `groupSize` are coerced with `string\concatenate($x, '')` because the API types every metadata value as a string while Espo stores them as a date and an enum. `url_id` is set to Espo's internal record `id`, since that is the path segment of the detail view the hyperlink has to join onto.

> **Meeting notes are rich text.** `meetingNotes` is a WYSIWYG field, so notes pasted from Word arrive as tens of thousands of characters of inline CSS wrapping a few kilobytes of prose — enough to exceed the endpoint's 100 000-character limit and 422 the record. The backend reduces the markup to plain text *before* checking that limit, so the flowchart sends the field untouched. Stripping it in Formula Script is not a workable alternative: `string\replace()` matches literal substrings only, Espo has no regex-replace, and rewriting field values in a flowchart is forbidden by `tests/scripts/test_espo_flowcharts.py` for the reasons in [Building a request body](#building-a-request-body).

Each flow builds its own `motherPayload` — a JSON object containing all key-value pairs needed by the endpoints. This holds information about the selected record(s) and their attributes. The attributes are saved as metadata in this flow.

### Building a request body

**Build the payload with `object\create()` / `list()` and serialise it with a single `json\encode()`. Never assemble it with `string\concatenate()`, and never rewrite field values with `string\replace()`.**

- Concatenating raw field values produces invalid JSON the moment feedback text contains a line break, tab, `"` or `\`. The request then dies in the JSON parser with a 422 `json_invalid` *before* any route handler runs, so no server-side sanitiser can rescue it (issue #245). `json\encode()` escapes all of these correctly and the feedback text survives intact — see [Request body encoding](../rest-api/index.md#request-body-encoding).
- Fields the API declares non-nullable — `id`, `content`, `url_id` and `metadata.created` — must be coerced with `ifThen($x == null, $x = '')` before serialising. `json\encode()` emits `null` where concatenation emitted `""`, and `null` is a 422.

`tests/scripts/test_espo_flowcharts.py` enforces both rules against the exported CSVs.

### Background processing and instance setup

These settings are per EspoCRM instance; importing a flowchart does not set them.
For record-triggered flows, use flowchart exports with a 0-minute **Run in
background** timer after the start event. The save returns before QFA finishes,
so a running Espo daemon or cron is required to continue the flow. Until the
worker picks it up, the status stays `requested` (Insight: `queued`).
Verify the timer is present after import; older exports may not contain it.

#### Configure settings with the script

Run [`configure-qfa.sh`](https://github.com/rodekruis/qualitative-feedback-analysis/blob/main/scripts/espo_crm/configure-qfa.sh)
on the EspoCRM VM, or paste it into Azure **Run command → RunShellScript**. It
sets these instance-wide EspoCRM values:

| Setting | Value | Notes |
|---|---:|---|
| `jobRunInParallel` | `true` | Requires a supported Unix-like environment and PHP's `pcntl` and `posix` extensions. |
| `bpmnRunInParallel` | `true` | Requires parallel jobs and Advanced Pack 3.10 or later. |
| `jobPeriodForReadyNotStarted` | `600` seconds | Starting point tested on dev2, not a capacity limit. Longer values delay detection of jobs that never start. |
| `workflowSendRequestTimeout` | `250` seconds | Gives EspoCRM time to receive a response or timeout from QFA, whose request budget is 240 seconds. It does not extend [Azure App Service's HTTP limit](https://learn.microsoft.com/en-us/troubleshoot/azure/app-service/web-request-times-out-app-service). |

It also enables [Administration → App Log](https://docs.espocrm.com/administration/log/#admin-ui)
by default for troubleshooting. Set `ENABLE_APP_LOG=0` to leave logging
unchanged. App Log requires EspoCRM 8.3 or later; the script does not change log
levels or enable trace or SQL logging.

Parallel processing affects all background jobs and can increase instance load.
Test with representative work and monitor resources before enabling it in
production.

The script checks that the selected Docker daemon container is running and
shares the Espo data directory. It reports PHP's CLI `memory_limit`; the target
is `512M`, but the script does not change it, and CLI configuration may differ
from web PHP/FPM. Verify the web and daemon PHP limits separately. Also check
that Advanced Pack is version 3.10 or later in **Administration → Extensions**
before applying. The script prints a reminder but does not check the version.

The script starts with these two lines. For the
[standard installer](https://github.com/rodekruis/EspoCRM-knowledge-base/wiki/Installation#installation-from-script)
they are the only ones you edit. Remove **everything** after the `=`, including
`${` and `}`, and type the value:

| Line in the script | Dry run | Apply |
|---|---|---|
| `EXPECTED_SITE=${EXPECTED_SITE:-}` | `EXPECTED_SITE='https://crm.example.org'` | same as dry run |
| `APPLY=${APPLY:-0}` | leave as is | `APPLY=1` |

Do not put the URL inside `${...}`: the script then stops with `Bad substitution`.

1. Paste the script into Azure, set `EXPECTED_SITE` to your URL and run it.
   Over SSH, run it with `sudo`. Review the site, target values, worker status,
   PHP CLI memory limits and the Advanced Pack reminder. The dry run makes no
   configuration changes.
2. Confirm Advanced Pack is at least 3.10, then set `APPLY=1` and run the
   script again. It worked if the requested values are verified in both
   `espocrm` and `espocrm-daemon`. Azure's "Enable succeeded" also appears when
   the script fails. Keep the printed backup path private: the backup contains
   instance configuration.
3. Check App Log and run a QFA workflow with synthetic data. The script does
   not test a live HTTP request or confirm the web PHP/FPM memory limit.

For custom Docker installs, set `ESPO_CONTAINER` and, when applicable,
`ESPO_WORKER`; set `ESPO_ROOT` or `ESPO_USER` if they differ from
`/var/www/html` and `www-data`. For native installs, set `ESPO_ROOT` and,
if needed, `ESPO_USER`. If there is no daemon container, confirm the daemon or
cron is running separately.

In the dev2 test, **Jobs Max Portion** was 15, **Jobs Pool Concurrency Number**
was 8, and the daemon used a 10-second interval and a maximum of 5 processes.
These are test settings, not recommended limits for every instance: max portion
is a per-run job limit, and pool concurrency is per pool, not a global QFA
request limit. Check QFA capacity, database resources and model provider request
and token limits before raising concurrency.

With EspoCRM 10.0.11 and Advanced Pack 3.13.6, a synthetic mixed burst of 120
feedback records and 60 small insights reached final states in about 15 minutes:
113 feedback records completed, 7 required human review, and all insights
completed. This is not a production capacity guarantee. Test the new instance
with representative record sizes, concurrent traffic and failure scenarios.

Other per-instance requirements:

| Setting | Where | Value | Why |
|---|---|---|---|
| PHP `memory_limit` | web *and* daemon containers | `512M` | The Insight flow builds the whole payload in memory. |

Known Insight limits for `mode=single_pass` (measured on dev2, depend on text length):

- above roughly 3,000–5,000 records, the request exceeds `LLM_MAX_TOTAL_TOKENS` and fails with 413. This is an estimate: the measured range was 1,200–2,000 records at the earlier limit of 100,000 tokens;
- at roughly 4,000 records (3,300 passed, 4,259 failed), collecting records runs out of memory at 512M. The worker crashes past the error boundary, so the Insight stays `queued` with no error.

### Overdue work and recovery

- Monitor requested or processing feedback operations and queued or processing
  insights, failed jobs, and scheduler health. Human review is a separate
  outcome and needs follow-up. Alerting for overdue work is tracked in
  [#485](https://github.com/rodekruis/qualitative-feedback-analysis/issues/485).
- Error boundaries on HTTP tasks cannot catch a background job that fails before
  the task starts. In the tested Advanced Pack version, stale BPM locks default
  to a three-hour unlock period; pending work may then be scheduled again if
  the scheduler is healthy. Two failed dev2 jobs recovered after roughly three
  hours, consistent with this mechanism, but the trigger was not confirmed.
  Recovery is not guaranteed and may take longer.
- Check the process, job, record statuses and logs before recovery. Confirm no
  worker or QFA request is still active; avoid direct database unlocks and
  blind retries, which can duplicate work. Use Espo's
  [process controls](https://docs.espocrm.com/administration/bpm/#manipulating)
  after assessing side effects.
- If Espo reports that a process for a flowchart is already running, check for
  an active process on that record first. A repeat save while its earlier run
  is still in progress can produce this message; it does not by itself mean a
  duplicate flowchart is enabled.
- A boundary timer or gateway inside the same locked root process also depends
  on the BPM scheduler, so it is not a reliable substitute for independent
  monitoring. Do not shorten the stale-lock period without testing long-running
  requests and duplicate protection.

## Error handling

Each outbound call has an EspoCRM error boundary. It saves the error code and
user guidance, not the raw exception. Analysis failures set `failed`, except
Feedback HTTP 502, which requires manual review. A 502 alone does not identify
the cause. Successful analysis clears that operation's old errors. Rating
failures only update rating error fields. Check Espo's BPM and application logs
for diagnostics, including failures before the request or in the scheduler.

### Single-feedback record flow

Each call tracks its own status, moving through `requested` → `processing` → `completed`, `human_review_required`, or `failed`. The trigger fires only while at least one status is `requested`:

| Endpoint | Status field | Error fields |
|---|---|---|
| `summarize` | `autoSummaryStatus` | `autoSummaryErrorCode`, `autoSummaryErrorMessage` |
| `assign-codes` | `autoCodingStatus` | `autoCodingErrorCode`, `autoCodingErrorMessage` |
| `detect-sensitive` | `autoSensitiveStatus` | `autoSensitiveErrorCode`, `autoSensitiveErrorMessage` |

The `assign-codes` step copies the first assigned path and explanation to the record. It computes a weighted confidence using level 1 / 2 / 3 weights of 0.20 / 0.30 / 0.50; missing scores are excluded and the remaining weights are normalized. Both the weighted score and the deepest available level's score must meet their App Secret thresholds. Otherwise, or when no confidence is available, the record requires human review. Before this, the API drops any candidate path with a level below the request's `confidence_threshold` (`QFA_CODING_MINIMUM_THRESHOLD`, default 0.1). If every candidate is dropped, no code is assigned, the explanation starts with `NO CODING APPLIED.`, and the record requires human review.

Only `assign-codes` receives `confidence_threshold`; sensitivity confidence is checked separately in EspoCRM.

The `detect-sensitive` step copies `is_sensitive`, `explanation` and `confidence` into `autoSensitive`, `autoSensitiveExplanation` and `autoSensitiveConfidence`. A null confidence or a score below the sensitivity threshold requires human review, regardless of whether the result is sensitive. The score covers both the flag and types. Empty feedback also produces a null confidence and requires review.

`autoSensitiveConfidence` is an entity field, not part of the flowchart export: add it (type Float, on Feedback Data) by hand on each EspoCRM instance before importing the flowchart.

### Insight saving flow

The insight call tracks a single status field, `autoInsightStatus`, moving through `queued` → `processing` → `completed` (or `failed`), alongside `autoInsightErrorCode` and `autoInsightErrorMessage` on failure. The flow sets `queued` on save, before the background timer.

`queued` is an option of the `autoInsightStatus` entity field, not part of the flowchart export: add it by hand on each EspoCRM instance before importing the flowchart.

### Community meeting flow

Tracks `autoSummaryStatus` on the meeting record through the same states, with `autoSummaryErrorCode` and `autoSummaryErrorMessage` on failure. On success it writes the response `summary` and `title` to `generatedSummary` and `generatedTitle`.

### Tracing a failed request back to EspoCRM

Each QFA call in the three flowcharts sends the
[EspoCRM trace headers](../rest-api/index.md#espocrm-trace-headers): the
instance, the ID of the current `BpmnProcess` run, and the ID of the feedback,
insight or meeting record. QFA adds them to the metadata of the Langfuse trace.
The insight flow does not send the IDs of the feedback and meeting records in
the insight. Open the insight to find them.

To find the failed step of a request:

1. In Langfuse, open the trace and read `espo_instance` and `espo_process_id` in its metadata.
2. Open `https://<espo_instance>/#BpmnProcess/view/<espo_process_id>`.
3. Look at the failed step of the process in EspoCRM.

The IDs are references, not anonymous data: a person with access to EspoCRM can
open the record. The record contents stay in EspoCRM behind its access controls.
If a flowchart fails before it calls QFA, there is no QFA trace.

## Flowcharts

The three workflows above are implemented as EspoCRM flowcharts, built and maintained inside the EspoCRM UI. Exports of these flowcharts are stored in `scripts/espo_crm/flowcharts/` as CSV files:

- `Feedback_saving_flowchart.csv` — feedback record save trigger
- `Insight_creation_flowchart.csv` — insight creation trigger
- `Community_meeting_summary_flowchart.csv` — community meeting record save trigger
- `user-feedback-to-Langfuse.csv` — sends a user's insight rating to Langfuse as `user_quality_score`, with `metadata.endpoint` set from the insight's `method` (`analyze`, otherwise `summarize_aggregate`, the same choice as the insight flow). Ratings sent before this flowchart was imported have no endpoint.

These CSV files serve as the versioning mechanism: whenever a flowchart is updated in the EspoCRM UI, export a fresh copy and commit it. Promoting a flowchart to staging or production is then a matter of importing the CSV through the EspoCRM UI. The CSV is the only maintained copy of a flow's formula script — do not add a separate `.php` mirror, since the flowchart's `data` column already embeds the same script and a second copy would drift out of sync.

> **Backend/flowchart deploy independence:** The request `metadata` object accepts a fixed set of keys (`created`, `coding_level_1`, `coding_level_2`, `coding_level_3`) and rejects unknown ones. It also still tolerates a deprecated `feedback_record_id` key that older flowcharts wrote into metadata (it is ignored — the record-level `id` is the identifier the backend uses). Because of this, a new backend can be deployed without importing updated flowcharts first, and vice versa. New flowcharts should not send `feedback_record_id`.

> **Version requirement:** Dynamic API URL selection requires EspoCRM **9.2.3 or higher**. On older versions `QFA_API_BASE_URL` cannot be read from App Secrets at runtime and the URL must be hard-coded in the flowchart. Always upgrade to the latest supported version.

The repository CSVs have fixed, instance-independent IDs. Use them for unadapted installs. For instance-specific copies and their suffixed IDs, see [Using QFA flowcharts on other EspoCRM instances](espo-crm-other-instances.md).

Keep [App Secrets](#authentication) in EspoCRM. Only use `customPrefixDisabled`
temporarily when a setup step explicitly calls for it.

### Exporting a flowchart

1. In EspoCRM, go to **Flowcharts**.
2. Open the folder containing the flowchart you want to export.
3. Select the flowchart and choose **Actions → Export**.
4. Select **CSV format** and check **Export all fields**.
5. For a repository update, keep the canonical `id` already in the source CSV. Do not commit an instance-specific export.

### Importing a flowchart

1. In EspoCRM, go to **Import** and select **Flowcharts**.
2. Upload the [combined delivery CSV](espo-crm-other-instances.md#delivery-format) for the instance. The source files in `scripts/espo_crm/flowcharts/` stay separate.
3. Use **Create & Update** only if the CSV `id` matches the intended record; map `id` to ID and match by it, not by name. If the ID has changed, follow the cutover below. For a first install, use **Create Only**.
4. Run the import and confirm the result: an update should not create a flowchart.

<img src="../assets/import_flowchart.png" alt="Import of Flowchart in EspoCRM" width="800"/>

### Changing a flowchart ID

The first import with a new ID (including the move from old generated IDs to canonical repository IDs) creates a separate flowchart. Use this one-time cutover rather than trying to overwrite the old record:

1. Export the old flowchart and record whether it was active. Import a copy of the new CSV with `isActive` set to `0`, using **Create Only**.
2. Deactivate the old flowchart and wait for its running processes to finish. Pause incoming work or track records saved during the cutover.
3. Test the new flowchart on synthetic records before enabling it for normal use. Restore the intended active state and check any links or automation references to the old ID.
4. Keep the old copy inactive until the new one is accepted. For rollback, deactivate the new copy, let its processes finish, and restore the old active state. Never run both copies at once.

## Display output

Both bulk endpoints return the same two fields for EspoCRM to write to separate entity fields:

| API field | EspoCRM field | Notes |
|---|---|---|
| `pretty_output` | `modelResponse` | Output text verbatim — no quality header, title, or separator. |
| `title` | `title` | `"Analysis"` for `analyze-bulk`; LLM-generated title for `summarize-bulk`. |

The bulk endpoints return no judge score (#520). Their judge runs after
the response, so EspoCRM does not wait for it, and its scores go to Langfuse
only. Import the updated `Insight_creation_flowchart.csv`, which no longer
writes `qualityText` or `qualityScore`, before you deploy a backend that
includes #520.

### Hyperlinking records in insight text

The `motherPayload` sends `espo_feedback_base_url` and `espo_meeting_base_url` to both bulk endpoints; each record also needs its `url_id`. Matching full record IDs in the generated text are rewritten as markdown hyperlinks — see [REST API § Hyperlinking records](../rest-api/index.md#hyperlinking-records). This flows through `pretty_output` automatically, so a markdown-aware EspoCRM field renders it as a clickable link. Bare numbers are not linked. Older flowcharts that omit these fields leave the output as plain text.

### Long record lists in analyses

`modelResponse` is a Text field. EspoCRM shows it as Markdown and escapes raw HTML, so a `<details>` fold shows as literal text (checked on dev). For a point with more than 5 records, `analyze-bulk` therefore leaves a pointer line in the point and lists the records under `### Records per point` at the end. See [REST API § Record lists in analyses](../rest-api/index.md#record-lists-in-analyses). The pointer cannot be a link: EspoCRM headings have no anchors. A collapsible list needs a separate EspoCRM field.

## Authentication

EspoCRM stores the bearer token as a server-side secret. Provisioning and rotation use the standard flow in [API key management](../operations/auth-management.md).

Within your EspoCRM instance, set the following values under _Administration_ → _App Secrets_:

The feedback flow also requires these per-instance thresholds, expressed as decimals from 0 to 1:

| Secret | Purpose |
|---|---|
| `QFA_CODING_WEIGHTED_THRESHOLD` | Minimum weighted coding confidence. |
| `QFA_CODING_DEEPEST_THRESHOLD` | Minimum confidence of the deepest available coding level. |
| `QFA_SENSITIVE_CONFIDENCE_THRESHOLD` | Minimum sensitivity confidence. |
| `QFA_CODING_MINIMUM_THRESHOLD` | Optional. Minimum score at every level for a code path to be kept. Defaults to 0.1 when unset. |

Set the required thresholds before activating the flow. Choose values based on human-reviewed examples.

| Secret | Value |
|---|---|
| `QFA_API_BASE_URL` | Base URL of the QFA backend for that environment, e.g. `https://qfa-dev-backend.azurewebsites.net` |
| `QFA_API_KEY` | Bearer token for the QFA instance |
| `QFA_ESPO_FEEDBACK_BASE_URL` | Feedback detail view, e.g. `https://cea.feedbackmanagement.dev2.510.global/#CFeedbackData/view`. The insight flow sends it as `espo_feedback_base_url` so analyses link to the feedback records they cite. |
| `QFA_ESPO_MEETING_BASE_URL` | Meeting detail view ending in `/#CCommunityMeetingData/view`. Both Insight and Community Meeting read this secret directly. Provision it even when testing feedback-only insights. |
| `QFA_ESPO_INSTANCE` | Optional. Hostname or URL of this EspoCRM instance, e.g. `https://cea.feedbackmanagement.dev2.510.global/`. QFA keeps only the hostname. The flowcharts send it as `X-Espo-Instance`, so a Langfuse trace shows which instance to open. If it is not set, traces do not show the instance. |
| `LANGFUSE_HOST` | For ratings only: the Langfuse base URL, without `/api/public/scores`. |
| `LANGFUSE_BASIC_AUTH` | For ratings only: the Basic authorization value for the intended Langfuse project. Keep the `Authorization: Basic {#secrets.LANGFUSE_BASIC_AUTH}` reference in the CSV. |
