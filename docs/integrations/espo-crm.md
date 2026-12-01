# EspoCRM integration

EspoCRM is the primary upstream feeding feedback records into the service. The integration is one-way: EspoCRM calls the qfa backend's HTTP endpoints; the backend does not call EspoCRM.

## What the flows do

The flows are built as EspoCRM flowcharts in the EspoCRM UI. Their steps are written in EspoCRM Formula Script, a specialized language similar to PHP, embedded directly in the flowchart's exported CSV — there is no separate `.php` copy to keep in sync (see [Flowcharts](#flowcharts) below).

The flowcharts compose request bodies based on three distinct workflows.

### Single-feedback record flow

`Feedback_saving_flowchart.csv` triggers on a feedback record **save**.

![Espo flowchart for saving a single feedback item](../assets/espo_feedback_save_flow.png)

The flow calls `summarize`, `detect-sensitive` and `assign-codes` independently when their status is `requested` (also `queued` for summarization).

Only the coding branch builds and sends the coding framework (`codingLevel1/2/3`) to `assign-codes`. Summary and sensitivity detection do not use `$$rootCodes`: they work without coding entities or fields when coding is not requested. Missing coding labels are sent as nullable metadata. Empty coding fields on a record do not prevent coding against a configured framework.

Non-coding installations must not request coding; an explicit coding request still requires its framework and output fields. Each enabled endpoint needs its own status, output and error fields (listed below), feedback text, `QFA_API_BASE_URL`, `QFA_API_KEY` and a working BPM runner. These remain configuration requirements, not optional coding dependencies.

### Insight saving flow

`Insight_creation_flowchart.csv` triggers when an insight record is **created**. This flow selects the endpoint that coincides with the user request, and calls one of the bulk endpoints: `analyze-bulk` or `summarize-bulk`. Both receive the insight's related feedback and community meeting records, each tagged with `record_type`.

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

## Error handling

Every flow wraps each outbound call in an EspoCRM error-boundary event. On success, the relevant status field is set to `completed`; on failure, the boundary runs an "error notification" step instead, which sets the status field to `failed` and stores the underlying error via `bpm\caughtErrorCode()` / `bpm\caughtErrorMessage()`. All of these are plain fields on the triggering feedback record or insight, so the outcome and any error detail are visible directly on that record in the EspoCRM UI — there is no separate error log to check.

### Single-feedback record flow

Each of the three calls tracks its own status field on the feedback record, moving through `requested` → `processing` → `completed` (or `failed`). The trigger itself only fires while at least one of these fields is `requested`:

| Endpoint | Status field | Error fields |
|---|---|---|
| `summarize` | `autoSummaryStatus` | `autoSummaryErrorCode`, `autoSummaryErrorMessage` |
| `assign-codes` | `autoCodingStatus` | `autoCodingErrorCode`, `autoCodingErrorMessage` |
| `detect-sensitive` | `autoSensitiveStatus` | `autoSensitiveErrorCode`, `autoSensitiveErrorMessage` |

The `assign-codes` step copies `assigned_codes.0.explanation` into `autoCodingExplanation`. A record can legitimately come back with no code applied while `autoCodingStatus` is still `completed` — that is a successful call, not an error, so it sets none of the error fields. The API guarantees that `assigned_codes` is never empty, so in that case `autoCodingExplanation` holds a message beginning with `NO CODING APPLIED.` explaining why. See the [REST API reference](../rest-api/index.md) for the exact wording.

The `detect-sensitive` step copies `is_sensitive`, `explanation` and the judge's `confidence` into `autoSensitive`, `autoSensitiveExplanation` and `autoSensitiveConfidence`. When `confidence` is null (the judge call failed) or below 0.80, it sets `autoSensitiveStatus` to `human_review_required` instead of `completed`. The score covers the whole classification, flag and types together, so a correct flag with poorly chosen types also scores low. The 0.80 threshold mirrors `assign-codes` and has not been calibrated for sensitivity yet.

`autoSensitiveConfidence` is an entity field, not part of the flowchart export: add it (type Float, on Feedback Data) by hand on each EspoCRM instance before importing the flowchart.

### Insight saving flow

The insight call tracks a single status field, `autoInsightStatus`, moving through the same `processing` → `completed` (or `failed`) states, alongside `autoInsightErrorCode` and `autoInsightErrorMessage` on failure.

### Community meeting flow

Tracks `autoSummaryStatus` on the meeting record through the same states, with `autoSummaryErrorCode` and `autoSummaryErrorMessage` on failure. On success it writes the response `summary` and `title` to `generatedSummary` and `generatedTitle`.

## Flowcharts

The three workflows above are implemented as EspoCRM flowcharts, built and maintained inside the EspoCRM UI. Exports of these flowcharts are stored in `scripts/espo_crm/flowcharts/` as CSV files:

- `Feedback_saving_flowchart.csv` — feedback record save trigger
- `Insight_creation_flowchart.csv` — insight creation trigger
- `Community_meeting_summary_flowchart.csv` — community meeting record save trigger
- `user-feedback-to-Langfuse.csv` — sends a user's insight rating to Langfuse as `user_quality_score`, with `metadata.endpoint` set from the insight's `method` (`analyze`, otherwise `summarize_aggregate`, the same choice as the insight flow). Ratings sent before this flowchart was imported have no endpoint.

These CSV files serve as the versioning mechanism: whenever a flowchart is updated in the EspoCRM UI, export a fresh copy and commit it. Promoting a flowchart to staging or production is then a matter of importing the CSV through the EspoCRM UI. The CSV is the only maintained copy of a flow's formula script — do not add a separate `.php` mirror, since the flowchart's `data` column already embeds the same script and a second copy would drift out of sync.

> **Backend/flowchart deploy independence:** The request `metadata` object accepts a fixed set of keys (`created`, `coding_level_1`, `coding_level_2`, `coding_level_3`) and rejects unknown ones. It also still tolerates a deprecated `feedback_record_id` key that older flowcharts wrote into metadata (it is ignored — the record-level `id` is the identifier the backend uses). Because of this, a new backend can be deployed without importing updated flowcharts first, and vice versa. New flowcharts should not send `feedback_record_id`.

> **Version requirement:** Dynamic API URL selection requires EspoCRM **9.2.3 or higher**. On older versions `QFA_API_BASE_URL` cannot be read from App Secrets at runtime and the URL must be hard-coded in the flowchart. Always upgrade to the latest supported version.

### Exporting a flowchart

1. In EspoCRM, go to **Flowcharts**.
2. Open the folder containing the flowchart you want to export.
3. Select the flowchart and choose **Actions → Export**.
4. Select **CSV format** and check **Export all fields**.
5. Commit the downloaded file to `scripts/espo_crm/flowcharts/`.

### Importing a flowchart

1. In EspoCRM, go to **Import** and select **Flowcharts**.
2. Upload the CSV file from `scripts/espo_crm/flowcharts/`.
3. Under **What to do?**, select **Create & Update** if the flowchart already exists, or **Create Only** for a fresh environment.
4. Click **Next**, then **Run Import**.

<img src="../assets/import_flowchart.png" alt="Import of Flowchart in EspoCRM" width="800"/>

## Display output

Both bulk endpoints return the same four fields for EspoCRM to write to separate entity fields:

| API field | EspoCRM field | Notes |
|---|---|---|
| `pretty_output` | `modelResponse` | Output text verbatim — no quality header, title, or separator. |
| `quality_text` | `qualityText` | Dots and percentage, e.g. `"●●●●● 100%"`. `null` only for `analyze-bulk` when the judge call failed. |
| `quality_score` | `qualityScore` | Float in [0, 1]. `null` only for `analyze-bulk` when the judge call failed. |
| `title` | `title` | `"Analysis"` for `analyze-bulk`; LLM-generated title for `summarize-bulk`. |

### Hyperlinking records in insight text

The `motherPayload` sends `espo_feedback_base_url` and `espo_meeting_base_url` to both bulk endpoints; each record also needs its `url_id`. Matching full record IDs in the generated text are rewritten as markdown hyperlinks — see [REST API § Hyperlinking records](../rest-api/index.md#hyperlinking-records). This flows through `pretty_output` automatically, so a markdown-aware EspoCRM field renders it as a clickable link. Bare numbers are not linked. Older flowcharts that omit these fields leave the output as plain text.

### Long record lists in analyses

`modelResponse` is a Text field. EspoCRM shows it as Markdown and escapes raw HTML, so a `<details>` fold shows as literal text (checked on dev). For a point with more than 5 records, `analyze-bulk` therefore leaves a pointer line in the point and lists the records under `### Records per point` at the end. See [REST API § Record lists in analyses](../rest-api/index.md#record-lists-in-analyses). The pointer cannot be a link: EspoCRM headings have no anchors. A collapsible list needs a separate EspoCRM field.

## Authentication

EspoCRM stores the bearer token as a server-side secret. Provisioning and rotation use the standard flow in [API key management](../operations/auth-management.md).

Within your EspoCRM instance, set the following values under _Administration_ → _App Secrets_:

| Secret | Value |
|---|---|
| `QFA_API_BASE_URL` | Base URL of the QFA backend for that environment, e.g. `https://qfa-dev-backend.azurewebsites.net` |
| `QFA_API_KEY` | Bearer token for the QFA instance |
| `QFA_ESPO_MEETING_BASE_URL` | Optional. Community meeting detail view, e.g. `https://cea.feedbackmanagement.dev2.510.global/#CCommunityMeetingData/view`. Unset disables hyperlinking in meeting summaries; the flow omits the key rather than sending an empty one. |
