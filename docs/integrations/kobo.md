# KoboToolbox coding

`POST /v1/kobo/assign-codes` codes each new Kobo submission and writes the
codes back into the submission. A Kobo REST service calls it once for each
new submission. The design is in
[ADR-028](../adr/028-kobo-assign-codes-write-back.md).

```{mermaid}
sequenceDiagram
    participant K as Kobo
    participant Q as QFA
    K->>Q: POST /v1/kobo/assign-codes (submission + framework)
    Q-->>K: 202 accepted
    Q->>Q: assign codes (as /v1/assign-codes)
    Q->>K: PATCH /api/v2/assets/{uid}/data/bulk/ (codes, explanation)
```

## Set up the form

1. Add a text question for the feedback. Its question name is the
   `content_field` of the wrapper, by default `content`.
2. Add two hidden questions named `qfa_codes` and `qfa_explanation`. Kobo
   stores the values without them, but it does not show the values in the
   data table or in exports.
3. Deploy the form again.

You can use other names or questions in a group, for example
`grp/feedback`. Set them in `content_field` and `target_fields`.

## Create a Kobo user for QFA

1. Create a Kobo user only for QFA.
2. Share each form with this user with the permission to edit submissions
   (`change_submissions`), and nothing more.
3. Copy the API token of this user from its account settings.

Anyone who can edit the REST services of the project can read this token.
The limited permission limits what someone can do with it.

## Add the REST service

In the form, open Settings > REST Services and add a service:

| Setting | Value |
|---|---|
| Endpoint URL | `https://<qfa-host>/v1/kobo/assign-codes` |
| Type | JSON |
| Security | No Authorization |
| Header `Authorization` | `Bearer <QFA API key>` |
| Header `X-Kobo-Token` | `<API token of the QFA Kobo user>` |
| Custom wrapper | See below |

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
  "max_codes": 3,
  "confidence_threshold": 0.5
}
```

## Request fields

| Field | Default | Notes |
|---|---|---|
| `submission` | required | Kobo puts the submission here. QFA reads `_id`, `_xform_id_string`, `meta/rootUuid` (else `_uuid`) and the answer under `content_field`. |
| `content_field` | `content` | The answer that holds the feedback text. A missing or empty answer is not sent to the model. A non-text answer gives 422. |
| `coding_levels`, `max_codes`, `confidence_threshold` | as `/v1/assign-codes` | The coding framework and options. |
| `target_fields.codes` | `qfa_codes` | Receives the code names. |
| `target_fields.explanation` | `qfa_explanation` | Receives the explanations. |

The `X-Kobo-Token` header is required (422 without it). QFA writes to the
Kobo server in `KOBO_SERVER_URL`, by default `https://kobo.ifrc.org`. The
form must be on that server.

## What the form receives

The response is `202` with `{"status": "accepted", "submission_id": 42, "request_id": "..."}`.
Kobo shows it in the REST service log. The fields change some seconds or
minutes later:

| Result | `qfa_codes` | `qfa_explanation` |
|---|---|---|
| Codes applied | `Water > Distribution > Waiting times; Health` | `1. <why code 1>` and `2. <why code 2>` on separate lines |
| No code, or empty text | empty | The `NO CODING APPLIED.` text with the reason |
| Coding failed | empty | `QFA ERROR: coding failed (request id <id>). Contact the QFA team.` |

If the write to Kobo fails, QFA tries once more for a network error or a
5xx status. After that, only the QFA logs show the error. Look for
`Kobo write-back failed` with the submission id.

## Limits

- QFA codes at most `KOBO_MAX_CONCURRENT_JOBS` submissions at the same time
  ([settings](../operations/settings-reference.md)). The others wait.
- If `KOBO_MAX_PENDING_JOBS` jobs already run or wait, QFA returns 503
  `kobo_queue_full`. Kobo retries the call up to three times. After that,
  the submission stays without codes.
- A restart of QFA loses the jobs that run or wait. Kobo does not send them
  again, because the REST service log shows them as successful.
- Kobo gives the submission a new `_uuid` after the write-back. QFA uses
  `meta/rootUuid` as the record id, which stays the same.
