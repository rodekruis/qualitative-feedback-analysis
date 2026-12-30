# KoboToolbox coding

`POST /v1/kobo/assign-codes` codes each new Kobo submission and writes the
codes back into the submission. A Kobo REST service calls it once for each
new submission. The design is in
[ADR-028](../adr/028-kobo-assign-codes-write-back.md).

```{mermaid}
sequenceDiagram
    participant K as Kobo
    participant Q as QFA
    K->>Q: POST /v1/kobo/assign-codes (submission)
    Q-->>K: 202 accepted
    Q->>K: GET the form version (only if the wrapper has no framework)
    Q->>Q: assign codes (as /v1/assign-codes)
    Q->>K: PATCH /api/v2/assets/{uid}/data/bulk/ (codes)
```

## Before you start

You need:

- A QFA API key for your organisation. The QFA team gives it to you.
- The form on `https://kobo.ifrc.org`. QFA works only with this server.
- Permission to edit the form and its REST services.

## Step 1: Prepare the form

A form gets its codes in one of two ways. Use option A, unless the form
does not list the coding framework.

| | Option A (recommended): select questions | Option B: text questions |
|---|---|---|
| The coding framework is in | The form, as select questions | The REST service wrapper |
| QFA writes | The chosen choice in each select question | The code names and explanations as text |
| Use it when | The form already lists the framework | The framework is not in the form |

### Option A (recommended): select questions

The form holds the framework as up to three linked select questions. An
example is Feedback Type, Feedback Category and Feedback Code.

1. Make sure that the form has a text question for the feedback message.
2. Make sure that each select question after the first has a choice filter
   on the level above. For example, the category choices have a `level1`
   column, and the filter is `level1=${Feedback_Type}`.
3. Write a hint on the select questions that QFA fills them in. QFA
   replaces any answer that a person gives.
4. Optional: add a text question named `qfa_explanation` to see why QFA
   chose a code.
5. Deploy the form.

QFA reads the choice lists from the deployed form. If you change the
choices, deploy the form again. You do not need to change the REST service.

### Option B: text questions

1. Add a text question for the feedback message.
2. Add two text or hidden questions named `qfa_codes` and `qfa_explanation`.
3. Deploy the form.

If the form does not have these two questions, Kobo still stores the
values. But the data table and the exports do not show them.

## Step 2: Create a Kobo user for QFA

QFA writes to the submissions with the API token of a Kobo user.

1. Create a Kobo user on `https://kobo.ifrc.org` only for QFA.
2. Share the form with this user. Give only the permission to edit
   submissions.
3. Log in as this user and open Account Settings > Security.
4. Click Display next to API Key, and copy the token.

You can also open `https://kobo.ifrc.org/token/?format=json` while you are
logged in. Kobo then shows the token as JSON.

Anyone who can edit the REST services of the form can read this token. Do
not use the token of a personal account with more permissions.

This is the ideal situation, any token that has the rights to edit feedback forms will work.

## Step 3: Find the question names

QFA uses the question names, not the labels.

1. Open the form in the form builder.
2. Open the settings of each question, and copy its Data Column Name.
3. If the question is in a group, copy the Data Column Name of the group
   too.

A question in a group has the path `group name/question name`. For
example, `Feedback_Type` in the group `coding` has the path
`coding/Feedback_Type`. Each form has its own group names. If you do not
give a group a name, the form builder gives it a random name, such as
`group_ny34j28`. If you rename a group, deploy the form and update the
paths in the wrapper.

The column headers of Data > Table also show the paths. The XML file of
the form (Form > Download > XML) shows them too.

## Step 4: Add the REST service

In the form, open Settings > REST Services, and click Register a new
service. Fill in:

| Setting | Value |
|---|---|
| Name | Any name, for example `QFA coding` |
| Endpoint URL | `https://<qfa-host>/v1/kobo/assign-codes` |
| Enabled | On |
| Receive emails notifications | On. Kobo sends you an email when a call fails. |
| Type | JSON |
| Security | No Authorization |
| Select fields subset | Leave empty |
| Header `Authorization` | `Bearer <QFA API key>` |
| Header `X-Kobo-Token` | The token from step 2, without `Token` in front |
| Custom wrapper | One of the wrappers below |

Leave Select fields subset empty. A subset removes `_id` and
`__version__` from the submission, and QFA needs them.

Wrapper for option A. Replace `<group>` and the question names with the paths from step 3:

```text
{
  "submission": %SUBMISSION%,
  "content_field": "Feedback_Message",
  "target_fields": {
    "codes": null,
    "coding_level_1": "<group>/Feedback_Type",
    "coding_level_2": "<group>/Feedback_Category",
    "coding_level_3": "<group>/Feedback_Code"
  },
  "max_codes": 1
}
```

If the questions are not in a group, leave out `<group>/`. For a form with two
levels, leave out `coding_level_3`. Keep `max_codes` at
`1`, because a select question holds one answer.

Wrapper for option B. Put your coding framework in `coding_levels`:

```text
{
  "submission": %SUBMISSION%,
  "content_field": "content",
  "coding_levels": {"root_codes": [
    {"id": "1", "name": "Water", "children": [
      {"id": "1.1", "name": "Distribution", "children": [
        {"id": "1.1.1", "name": "Waiting times"}
      ]}
    ]}
  ]},
  "max_codes": 3
}
```

Kobo replaces `%SUBMISSION%` with the submission. Do not put quotes around
it.

## Step 5: Test

1. Open the form and send a submission with a clear feedback message.
2. Open Settings > REST Services, and open the service. The log must show
   status `202` for the submission.
3. Wait one or two minutes, and open Data > Table.
4. Make sure that the select questions (option A) or `qfa_codes` (option B)
   have a value.

If the feedback message is empty, QFA does not code it. The select
questions then stay empty.

## Troubleshooting

| What you see | Cause and fix |
|---|---|
| REST service log: `401` | The QFA API key is wrong. Check the `Authorization` header. It must start with `Bearer `. |
| REST service log: `404` `Not Found` | The Endpoint URL is wrong. It must end with `/v1/kobo/assign-codes`. |
| REST service log: `422` | The wrapper or a header is wrong. The response names the field, for example `body.submission` (wrapper key) or `header.x-kobo-token` (missing header). |
| Log shows `202`, but the form does not change | QFA did not read the form or did not write to it. Give the QFA team the `request_id` from the log. |
| The select questions are empty for clear feedback | A question path in `target_fields` is wrong, or the token cannot view the form. |

The QFA team can find the reason in the QFA logs with the `request_id`:

- `Kobo form unreadable`: QFA did not read the framework. The log gives
  the reason, for example a wrong path or a missing choice filter.
- `Kobo coding failed`: the coding failed.
- `Kobo write-back failed`: Kobo refused the write. `HTTP 401` or `HTTP 403`
  means a wrong token or a missing permission. `HTTP 404` means that the
  form is not on `https://kobo.ifrc.org`.

## Request fields

| Field | Default | Notes |
|---|---|---|
| `submission` | required | Kobo puts the submission here. QFA reads `_id`, `_xform_id_string`, `__version__`, `meta/rootUuid` (else `_uuid`) and the answer under `content_field`. |
| `content_field` | `content` | The answer that holds the feedback text. A missing or empty answer is not sent to the model. A non-text answer gives 422. |
| `coding_levels` | read from the form | The coding framework, as in `/v1/assign-codes`. If it is missing, `target_fields.coding_level_1` is required, and the level fields must not skip a level. |
| `max_codes`, `confidence_threshold` | as `/v1/assign-codes` | The coding options. |
| `target_fields.codes` | `qfa_codes` | Receives the code names. `null` skips it. |
| `target_fields.explanation` | `qfa_explanation` | Receives the explanations. `null` skips it. |
| `target_fields.coding_level_1` to `_3` | none | Receive the code `id` of each level of the best code. |

The `X-Kobo-Token` header is required (422 without it). QFA calls only the
Kobo server in `KOBO_SERVER_URL`, by default `https://kobo.ifrc.org`.

When `coding_levels` is missing, QFA reads the form version of the
submission (`__version__`). It uses the Kobo API with the same token. The
permission to edit submissions includes the permission to view the form.
QFA builds the framework from the choice lists: choice names become code
ids, and labels become code names. QFA keeps the framework per form version
in memory. If a submission has no version, QFA reads the deployed form.

## What the form receives

The response is `202` with `{"status": "accepted", "submission_id": 42, "request_id": "..."}`.
The fields change some seconds or minutes later:

| Result | `coding_level_1` to `_3` | `codes` | `explanation` |
|---|---|---|---|
| Codes applied | Choice names of the best code | `Water > Distribution > Waiting times; Health` | `1. <why code 1>` and `2. <why code 2>` on separate lines |
| No code, or empty text | empty | empty | The `NO CODING APPLIED.` text with the reason |
| Coding failed | empty | empty | `QFA ERROR: coding failed (request id <id>). Contact the QFA team.` |
| Framework not readable | empty | empty | `QFA ERROR: could not read the coding framework of the form (request id <id>). Contact the QFA team.` |

A level that the best code does not reach gets an empty value. If the
write to Kobo fails, QFA tries once more for a network error or a 5xx
status.

## Limits and good-to-know details

### Setting up the form

- **Use simple parent links in choice filters.** When QFA reads the coding
  framework from the form, use `level1=${Feedback_Type}` or combine links to
  earlier coding levels with `and`, for example
  `level1=${Feedback_Type} and level2=${Feedback_Category}`. QFA does not
  evaluate the full Kobo filter. Extra conditions, such as `or name='other'`,
  `and active='yes'`, or `and country=${Country}`, can be silently ignored.
  For a shared Other option, add a separate choice row under each parent,
  or provide `coding_levels` explicitly with the intended hierarchy and valid
  Kobo choice IDs. See [issue #587](https://github.com/rodekruis/qualitative-feedback-analysis/issues/587)
  for the follow-up to reject unsupported filters.
- **Give each output its own question.** Use distinct paths for every
  non-null entry in `target_fields`. If two outputs use the same path,
  one value can overwrite the other. Set unused text outputs to `null`.
- **Test after redeploying changed choices.** If a submission includes a
  form version that QFA cannot read because it is malformed or not found,
  QFA falls back to the deployed form. If the same unresolved version is
  sent again after a redeploy, QFA can reuse the previously cached choices
  until that cache entry is evicted or QFA restarts.

### Offline uploads and write-back

- **Plan for bursts after offline collection.** Kobo sends a separate call
  for each new submission. Calls from all forms reaching the same QFA
  process share its limits. By default, each process can code 4 jobs at
  once (`KOBO_MAX_CONCURRENT_JOBS`) and hold 100 unfinished jobs total
  (`KOBO_MAX_PENDING_JOBS`), including the ones already running. A burst
  of 100 fills an empty process; if jobs are already pending, fewer slots
  are available. See the [settings reference](../operations/settings-reference.md).
- **Check overflow separately from accepted jobs.** When the process is full,
  QFA returns `503 kobo_queue_full` and does not accept the job. Kobo retries
  these calls according to its server settings. If retries are exhausted,
  check the failed calls in the REST service log before resending them.
  Test a realistic offline sync on dev before relying on the integration for
  large batches.
- **`202` means accepted, not coded.** Confirm the expected fields in
  Data > Table after the batch has had time to finish. The queue is in
  memory: a restart can lose accepted jobs that have not finished, and Kobo
  does not automatically resend them because the REST service call already
  succeeded. For an expected result that is missing after `202`, give the
  QFA team the `request_id`. The original feedback remains in Kobo.
- **Edits do not trigger another coding run.** QFA codes new submissions
  only. Kobo gives the submission a new `_uuid` after write-back; QFA uses
  `meta/rootUuid` when present because it stays the same.
