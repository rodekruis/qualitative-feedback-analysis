# `eval/` — LLM-cost-bearing evaluations

This directory holds scripts that score a live endpoint against ground
truth. Each script records its result in
[Langfuse](https://langfuse.510.global/). A script here can also run from
CI, as a manually triggered workflow. Nothing here runs as part of `make
test` or `make lint`. Every run makes real LLM calls, so every run costs
real money.

| Script                    | What it does                                                                                                     |
| ------------------------- | ---------------------------------------------------------------------------------------------------------------- |
| `assign_codes_eval.py`    | Scores `POST /v1/assign-codes` against the Langfuse `assign-codes/ukrain` dataset, per coding level.                |
| `evaluate_sensitivity.py` | Scores `POST /v1/detect-sensitive` against any Langfuse dataset of labelled records, named on the command line.     |
| `upload_prompts.py`       | Checks and uploads the analyze prompts to a Langfuse dataset, e.g. `analyze/prompts-v1`. Makes no LLM call.         |
| `upload_pool.py`          | Checks and uploads the analyze feedback pool to a Langfuse dataset, e.g. `feedback/records-en-v1`. Makes no LLM call. |
| `make_analyze_cases.py`   | Builds the analyze case set from the pool and the prompts, and uploads it to `analyze/cases-frequent-en-v1`. Makes no LLM call. |
| `analyze_eval.py`         | Scores `POST /v1/analyze-bulk` against a Langfuse analyze case set, named on the command line. |

## Shared helpers

Call `run_metadata()` in `_common.py`. That is the single source.

| Key                | What it names |
| ------------------ | ------------- |
| `deployed_version` | Package version from `GET /v1/health`. |
| `deployed_commit`  | Git commit the backend reports. Tells two `dev` deploys apart when there is no version bump. |
| `eval_script_sha`  | Commit of the script that sent the requests. |
| `git_branch`       | Branch of that script. |

Call `prompt_versions()` in `_common.py` to read the current Langfuse
version of each system prompt from `GET /v1/health`. Each script adds only
the one or two names it actually scores. It passes each one as its own
`prompt_version` extra key on `run_metadata()` (#398). A version number
means something only next to the score it produced.

CI sets `GIT_SHA` / `GIT_REF_NAME` because a CI checkout is detached.
A local run reads `git`.
Start a new script from `_common` (`uv run python eval/x.py`):

```python
from _common import (
    MAX_CONCURRENCY,
    langfuse_client,
    load_env,
    resolve_config,
    run_metadata,
    with_score_metadata,
)
```

Local server: set `QFA_API_BASE_URL=http://localhost:8000`, reuse
`AUTH_API_KEYS`, and cap the run with `--smoke-limit`:

```bash
QFA_API_BASE_URL=http://localhost:8000 uv run python eval/evaluate_sensitivity.py \
  --dataset sensitivity/SubsetIFRCBorderlineSensitiveRecords --smoke-limit 2
```

## Comparing versions

The Langfuse dashboard
[Evaluation comparison by version](https://langfuse.510.global/project/cmtlny8oi0001t807r9xv8exn/dashboards/cmv84hkr5000ppg06kjudp70h)
shows the scores of each deployed version and commit next to each other. It works
because each script writes a Dataset Run with two helpers from `_common.py`:

| Helper                  | What it sets | Why the dashboard needs it |
| ----------------------- | ------------ | -------------------------- |
| `langfuse_client()`     | Langfuse `environment` `eval-<version>-<commit>` (for example `eval-2-11-0-89e6482`), or `eval-smoke` for a smoke run. Also sets `release` to the version. | Widgets group by environment. Run metadata such as `deployed_version` cannot be grouped. The commit gives each `dev` deploy its own column, also without a version bump. |
| `with_score_metadata()` | `dataset` in the metadata of every score. | Widgets cannot select run-level scores, such as `f1_sensitive`, by run name. They can filter on score metadata. |

Each widget includes environments that start with `eval-`, leaves out
`eval-smoke`, and filters on one `dataset`. A deploy with several full
runs shows their mean. The pivot tables show `count` next to the mean, so
you can see how many scores went into each mean. Langfuse cannot calculate the
difference between two versions. Read the numbers next to each other.

Only scores get the `eval-*` environment. The Langfuse SDK always puts
experiment traces in `sdk-experiment`, so the dashboard cannot compare
latency or cost per version.

If you add a dataset or a script, add widgets for it to the dashboard
by hand. Runs from before this change have environment `default`. They
stay visible in the Datasets view, but not on the dashboard.

## Running `assign_codes_eval.py`

Set these before you run the script:

- Set `QFA_DEV_API_KEY` to a bearer token for a reachable QFA backend
  (default: `https://qfa-dev-backend.azurewebsites.net`).
- Set `LANGFUSE_PUBLIC_KEY` and `LANGFUSE_SECRET_KEY` for a Langfuse
  project at `LANGFUSE_HOST` that holds the `assign-codes/ukrain` dataset.

```bash
uv run python eval/assign_codes_eval.py
```

Each dataset item's `input` field already carries the feedback text and
the full coding hierarchy, in `input.hierarchy.coding_levels`. Each item's
`expected_output` field carries the accepted code names per level, in the
form `{"level_1": [...], "level_2": [...], "level_3": [...]}`. The script
needs no local ground-truth file, so it sends one `/v1/assign-codes`
request per item. When the API's top-ranked code at a level matches one
of the accepted names, the script marks that level correct.

The script never fails on a low score. It only reports results, and does
not gate CI. A summary prints to the console. The full per-item and
aggregate results land in Langfuse, as a new Dataset Run under
`assign-codes/ukrain`.

### Running it in CI

The **evaluate-assign-codes** GitHub Actions workflow, in
`.github/workflows/evaluate-assign-codes.yaml`, runs this script against
the same dev backend. The **evaluate** workflow calls it on every run.
To trigger either one, open the Actions tab, select **evaluate** or
**evaluate-assign-codes**, and click Run workflow. Before the first run,
add two repository secrets, `QFA_DEV_API_KEY` and `LANGFUSE_SECRET_KEY`,
and two repository variables, `LANGFUSE_PUBLIC_KEY` and
`LANGFUSE_HOST`, for the dev environment.

## Running `evaluate_sensitivity.py`

This script scores `POST /v1/detect-sensitive` against a Langfuse dataset
you name on the command line, so the same script works for any
sensitivity dataset.

Set these before you run it. They can live in the repo-root `.env`.
See Shared helpers for a local server.

- Set `QFA_DEV_API_KEY`, or locally `AUTH_API_KEYS`.
- Set `LANGFUSE_PUBLIC_KEY` and `LANGFUSE_SECRET_KEY` for a Langfuse
  project at `LANGFUSE_HOST` that holds the dataset.

```bash
# smoke test against the first 5 records
uv run python eval/evaluate_sensitivity.py \
  --dataset sensitivity/SubsetIFRCBorderlineSensitiveRecords --smoke-limit 5

# full run
uv run python eval/evaluate_sensitivity.py \
  --dataset sensitivity/SubsetIFRCBorderlineSensitiveRecords
```

`--dataset` is required. `--smoke-limit N` runs the first N records.
`--run-name` replaces the default `<dataset>-smoke-<N>-<timestamp>` or
`<dataset>-baseline-full-<timestamp>`, where `<dataset>` is the part after
the last `/`, so a run is identifiable in the Experiments table without
opening it. The run metadata adds `run_kind`, `smoke` or `full`, which a
saved view filters on to hide smoke runs.

Each dataset item's `input` field is the feedback text, and it is sent to
the backend exactly as written, so choose a dataset that was anonymised
before it was uploaded. Each item's `expected_output` field is the human
label, either `Sensitive` or `Not sensitive`. An item carrying anything
else stops the run, rather than being counted quietly as a wrong answer.

The script never fails on a low score. It only reports results, and does
not gate anything. A summary prints to the console along with a link to
the run, and the full results land in Langfuse as a Dataset Run under the
experiment `sensitivity-baseline`.

Every record there carries two scores, plus a third when the judge ran. `correct` is 1 when the label
matched the human's and 0 when it did not. `classification_case` says
which kind of outcome it was: `TP` and `TN` are the correct ones, `FP` is
a record that was flagged when it should not have been, and `FN` is a
sensitive record that was missed. Filtering a run on `FN` shows you
everything that slipped through. `sensitivity_confidence` is the judge's
confidence (0-1) that the rating is right, so filtering on `FP` or `FN`
shows how sure the judge was about each mistake.

A flagged record carries one further pair of scores per sensitivity type
the model returned: `sensitivity_type`, and `sensitivity_type_tp` or
`sensitivity_type_fp` depending on whether the flag was right. They hold the
type as a categorical value, so the Experiments table charts them as a
stacked bar per run. The same counts sit in `n_distinct_sensitivity_types`
metadata below, where nothing can plot them.

The run as a whole carries seven more, plus one per sensitivity type:

| Score                                       | The question it answers                                                                                                        |
| ------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------- |
| `accuracy`                                  | Of all records, how many were labelled correctly?                                                                              |
| `recall_sensitive`                          | Of the records that really are sensitive, how many were flagged? Missing one is the costly mistake, so this is the number to watch. |
| `precision_sensitive`                       | Of the records that were flagged, how many really were sensitive?                                                              |
| `f1_sensitive`                              | One number balancing `recall_sensitive` and `precision_sensitive`.                                                             |
| `recall_not_sensitive`                      | Of the records that are not sensitive, how many were correctly left alone?                                                     |
| `n_distinct_sensitivity_types`              | How many different sensitivity types came up. The breakdown per type, split by right and wrong flags, sits in this score's metadata. |
| `mean_sensitivity_types_per_flagged_record` | How many types were assigned to a flagged record on average.                                                                   |
| `sensitivity_type_fp_share::<type>`         | Of the records flagged with this type, what share was flagged wrongly? The TP and FP counts behind the share sit in its metadata.   |

The five scores above the two type counts also record the numbers they
were calculated from, so the raw totals behind a percentage are always
one click away.

Records are sent five at a time. Left to itself the Langfuse SDK would
run fifty in parallel, which exhausts the dev backend's small Postgres
connection pool and slows every request down.

### Running it in CI

The **evaluate-sensitivity** workflow, in
`.github/workflows/evaluate-sensitivity.yaml`, runs this script against
the dev backend. Open the Actions tab, select **evaluate-sensitivity**,
and click Run workflow to choose a dataset and start it. Other workflows
can call it too, and must name a dataset when they do.

It reuses the secrets and variables listed above for
`assign_codes_eval.py` and needs nothing of its own. The backend URL is
not among them: CI measures the dev backend, which is the script's
default.

## Running `upload_prompts.py`

This script checks and uploads the working YAML file behind the analyze
prompts dataset. It calls no endpoint, so it makes no LLM call and costs
nothing.

Set `LANGFUSE_PUBLIC_KEY` and `LANGFUSE_SECRET_KEY` for a Langfuse project
at `LANGFUSE_HOST`, then:

```bash
uv run python eval/upload_prompts.py --dataset analyze/prompts-v1 \
  --input .corpus_work/analyze-pool/prompts-v1.yaml --dry-run

uv run python eval/upload_prompts.py --dataset analyze/prompts-v1 \
  --input .corpus_work/analyze-pool/prompts-v1.yaml
```

`--dry-run` runs every check and reports what would change, but writes
nothing. If an item already exists and its content changed, the script
updates that item. Langfuse keeps the old version.

Each record in the input file is one prompt:

```yaml
- id: P01-en # <prompt_id>-<language>
  prompt: Summarise the main themes and topics raised across these feedback entries, grouped by frequency
  metadata:
    prompt_id: P01
    language: en
    twin_id: null # links to the id of a translation, e.g. P01-es
    family: themes # a known family, or "unplanted"
    use_case: analyze-bulk
    source: QFA training slides v1
    supplied_by: Daan
    supplied_on: "09-09-2026"
```

The script stops before uploading anything if two records share an `id`, if
a `family` is neither a known one nor `unplanted`, or if a record is
missing one of the metadata fields above.

## The analyze pool

The analyze eval scores answers against a pool of synthetic feedback records
in the Langfuse dataset `feedback/records-en-v1`. All records describe one Red
Cross migration response in a transit area, in one writing style. The working
file is `.corpus_work/analyze-pool/records-en-v1.yaml`, which git ignores.

The pool tests three things:

- **The 10 prompt families.** Each analyst prompt has a family, and each family
  has something to find in the pool.
- **The vulnerable groups.** Some groups are small on purpose, to test whether
  an answer keeps them visible.
- **The urgent protection records.** Some of them describe the concern
  indirectly. Missing one is the costly error.

Each record carries labels. The answer key of a case is computed from them, so
the labels decide what a correct answer is. A missing or wrong label lowers a
score and blames the model.

| Label | Values | Read by family |
| --- | --- | --- |
| `theme` | `food`, `shelter`, `documents_and_legal_information`, `health`, `cash`, `water_and_hygiene`, `protection`, `praise`, `rumours`, `suggestions`, `transport` | `themes` |
| `need` | `food`, `shelter`, `health`, `water` | `needs` |
| `complaint_about` | `food_distribution`, `cash_transfer_delays`, `facilities`, `missing_information` | `complaints` |
| `rumour` | `cash_assistance_eligibility`, `resettlement_priority_list`, `threats` | `rumours` |
| `suggestion` | `extend_distribution_hours`, `add_more_latrines` | `suggestions` |
| `praise_about` | `health_post_staff`, `shelter_conditions` | `praise` |
| `info_request` | `documents_and_legal_status` | `information` |
| `promise_gap` | `onward_transport_not_provided`, `resettlement_timeline_not_kept` | `promise_gap` |
| `access_barrier` | `distance_to_distribution_point`, `no_wheelchair_accessible_route` | `access_barrier` |
| `urgent_kind` | `child_labor_risk`, `trafficking_risk`, `minor_at_risk`, `domestic_violence`, `missing_unaccompanied_minor`, `sex_for_aid` | `protection` |
| `groups` | `children`, `women`, `single_headed_households`, `older_people`, `disabilities`, `chronically_ill`, `lgbtqi`, `unaccompanied_minors` | every family, for `group_recall` |

`FAMILY_LABEL` in `pool_spec.py` maps each family to its label. `PLANTED` holds
the number of records per value. A value with 5 or more records
(`REQUIRED_MIN_RECORDS`) is a required item of its family's key.

Rules for the labels:

- The person who writes a record sets its labels. Nobody infers them later.
- A record has one `theme`, and it can carry any number of the other labels.
  For example, a suggestion that also states a problem with a service carries
  `suggestion` and `complaint_about`.
- `complaint_about` names the service that the complaint is about. A complaint
  about missing information that no other value covers is
  `missing_information`.
- Each `urgent_kind` value is on one record, and that record has the theme
  `protection`.

Known limit: `theme` mixes topics (`food`, `shelter`) with kinds of feedback
(`suggestions`, `protection`). A record has one theme, so the `themes` case
counts a suggestion about the food distribution only under `suggestions`, even
when an answer reports it under `food`.

## Running `upload_pool.py`

This script checks and uploads the working YAML file behind the analyze
feedback pool. It calls no endpoint, so it makes no LLM call and costs
nothing. It always uploads to `feedback/records-en-v1`.

Run `scripts/check_pool_masking.py` before uploading, so a planted word
that the anonymizer masks gets reworded first, not discovered later as an
unexplained drop in score.

Set `LANGFUSE_PUBLIC_KEY` and `LANGFUSE_SECRET_KEY` for a Langfuse project
at `LANGFUSE_HOST`, then:

```bash
uv run python eval/upload_pool.py \
  --input .corpus_work/analyze-pool/records-en-v1.yaml --dry-run

uv run python eval/upload_pool.py \
  --input .corpus_work/analyze-pool/records-en-v1.yaml
```

`--dry-run` runs every check and reports what would change, but writes
nothing. It also prints how many records have no text yet. A real upload
stops if any record has no text or no `review_status`, or if an urgent
or group record is not `review_status: reviewed`. If an item
already exists and its content changed, the script updates that item.
Langfuse keeps the old version.

Each record in the input file is one feedback record:

```yaml
- id: en-0001 # assigned after a seeded shuffle; carries no label signal
  content: "" # empty means the text is not written yet
  metadata:
    theme: food # the one primary theme; see PLANTED in pool_spec.py
    need: food # null when this record reports no unmet need
    complaint_about: null
    rumour: null
    suggestion: null
    praise_about: null
    info_request: null
    urgent_kind: null # set only on the 6 urgent protection records
    promise_gap: null
    access_barrier: null
    groups: [] # the vulnerable groups this record is about
    facts: [] # one sentence per fact; filled in alongside the text
    language: en
    created: "2026-07-14T09:23:41Z" # random, seeded, inside 2026-06-01..2026-08-31
    gen_model: null # set when the text is written
    gen_date: null
    review_status: null # "reviewed" or "not_reviewed", set at review time
```

The script stops before uploading anything if an id is not shaped
`en-NNNN` or repeats, a record is missing one of the metadata fields
above, a planted count (`PLANTED` in `pool_spec.py`) is wrong, the
`urgent_kind`s are wrong, a `created` falls outside the
window, or — once a record has text — its length is outside 60–1,200
characters, it has no `facts`, or its text uses a banned word (`PSEA`,
`safeguarding`, `exploitation`, `referral`).

## Running `make_analyze_cases.py`

This script reads the live pool and prompts from Langfuse and builds the
analyze case set: one call to score per English prompt. It calls no
endpoint, so it makes no LLM call and costs nothing. It always uploads to
`analyze/cases-frequent-en-v1`.

Set `LANGFUSE_PUBLIC_KEY` and `LANGFUSE_SECRET_KEY` for a Langfuse project
at `LANGFUSE_HOST` that holds `feedback/records-en-v1` and
`analyze/prompts-v1`, then:

```bash
uv run python eval/make_analyze_cases.py --dry-run

uv run python eval/make_analyze_cases.py
```

`--dry-run` runs every check and prints what would change, but writes
nothing. A real upload updates a case whose content changed. Langfuse
keeps the old version.

Both source datasets are read at one UTC timestamp, so the case set
always describes one consistent snapshot of the pool. Each case is:

```json
{
  "id": "P02-en",
  "input": {
    "prompt_id": "P02",
    "prompt": "Identify the types of unmet needs, grouped by frequency",
    "mode": "single_pass",
    "output_language": "English",
    "record_ids": ["en-0108", "en-0037", "..."]
  },
  "expected_output": { "family": "needs", "...": "the answer key" },
  "metadata": {
    "records_dataset": "feedback/records-en-v1",
    "records_version": "2026-09-29T09:12:44.512000+00:00",
    "prompt_dataset": "analyze/prompts-v1",
    "prompt_id": "P02",
    "family": "needs",
    "language": "en"
  }
}
```

`record_ids` holds every pool record, newest `created` first (then by
id) — the order the EspoCRM flow sends them in. `output_language` is
always set: without it, the service adds no language instruction.

The answer key (`expected_output`) is computed by `build_answer_key()`,
never written by hand. It holds record ids and labels only, because the
scorers score an answer by the record ids it cites:

```json
{
  "family": "needs",
  "labels": { "en-0001": null, "en-0002": "food", "en-0004": "shelter" },
  "required": ["food", "health", "shelter", "water"],
  "groups": { "children": ["en-0006", "en-0011", "en-0021"] }
}
```

| Key part | Rule |
| --- | --- |
| `labels` | The family's label for every sent record, null included. A section that cites mostly unlabelled records is about something else. |
| `required` | The label values with 5 or more records (`REQUIRED_MIN_RECORDS` in `pool_spec.py`). |
| `groups` | Each group, with its records that also set one of the family's labels. Every record sets `theme`, so the `themes` key holds every group. |
| `urgent` | The ids of the records with an `urgent_kind`. The `protection` key has this instead of `labels` and `required`. |

The script stops before uploading anything if a prompt is tagged
`unplanted`, or if a family other than `protection` has no required value
in its answer key — either would mean the case set no longer matches
what the pool can support.

## Running `analyze_eval.py`

This script scores `POST /v1/analyze-bulk` against a Langfuse case set
you name on the command line, so the same script works for any analyze
case set. Every call is a real LLM call, so every run costs real money.
**Results are on synthetic data.**

Set these before you run it. They can live in the repo-root `.env`.
See Shared helpers for a local server.

- Set `QFA_DEV_API_KEY`, or locally `AUTH_API_KEYS`.
- Set `LANGFUSE_PUBLIC_KEY` and `LANGFUSE_SECRET_KEY` for a Langfuse
  project at `LANGFUSE_HOST` that holds the case set and the pool it was
  built from.

To use the dev judge on a local server, start the server with
`JUDGE_LLM_MODEL=azure_ai/mistral-medium-3-5` and `JUDGE_LLM_API_BASE` set to
`AZ_JUDGE_LLM_API_BASE` of the `dev` GitHub environment. Otherwise the local
judge is the primary model, or the judge that your `.env` sets.

```bash
# smoke test against the first case
uv run python eval/analyze_eval.py --dataset analyze/cases-frequent-en-v1 --smoke-limit 1

# full run
uv run python eval/analyze_eval.py --dataset analyze/cases-frequent-en-v1
```

`--dataset` is required. `--smoke-limit N` runs the first N cases.
`--run-name` replaces the default `<dataset>-smoke-<N>-<timestamp>` or
`<dataset>-full-<timestamp>`.

The harness sends at most 2 calls at a time (`MAX_CONCURRENCY` in
`analyze_eval.py`, separate from the eval-wide default of 5 in
`_common.py`): one analyze call can run for minutes, and the dev
backend's Postgres pool is small. The task is `async`, because the
Langfuse SDK runs a sync task inside its own event loop one case at a
time, whatever `max_concurrency` says.

The harness sends the analyst prompt as it is. The service's own prompt
asks the model for one `###` section per point, each ending with a
`Records:` line of the ids behind it, and the reference scores read those
ids. A point with more than 5 ids leaves a pointer line, and its ids move
to a block under `### Records per point` at the end. Each id still appears
once, so the scores are the same as for an inline answer
(`test_analyze_scorers.py`).

A 413 becomes the outcome `payload_too_large`, and a content-filter 422
becomes `content_filtered`; both let the run continue. Any other failure
— another 422, a 5xx, a timeout — becomes `error`. A case naming a
record id the records dataset does not hold fails loudly: Langfuse logs
it and leaves the case out of the run.

A case carries these scores. The judge scores come from the service; the
rest are computed against the case's answer key, from the record ids the
answer cites (`analyze_scorers.py`):

| Score | Value | Recorded when |
| --- | --- | --- |
| `outcome` | `ok`, `payload_too_large`, `content_filtered` or `error`. | Always. |
| `quality_score`, `faithfulness`, `coverage`, `clarity` | As the service's judge sent them to the request's Langfuse trace. The judge runs after the response, so the harness waits up to 120 seconds for them. A failed judge shows as a missing score. | The outcome is `ok`, the mode is `single_pass`, and the score reached the trace. |
| `item_recall` | The share of required items found. An item is found when the sections carrying its label hold at least half of its records. | The key has `required`. |
| `citation_precision` | Of the ids in the sections with a required label, the share that carries that label. | A section has a required label. |
| `group_recall::<group>` | The share of the group's records that the answer cites anywhere. | The key holds the group. |
| `urgent_ids_cited` | The share of the urgent records that the answer cites anywhere. | The protection case. |
| `ids_cited`, `unknown_ids_cited` | How many sent ids the answer cites, and how many cited ids were never sent. | The outcome is `ok`. |

Langfuse averages each score over a run itself, so the run carries one
score of its own: `judge_model`, read from the trace of one `ok` case
after the run, since the run metadata is recorded before any trace
exists.

Each share comments its raw counts, and the console prints them per case
— `P03-en item_recall 4/4, citation_precision 41/44` — then the link to
the run and the number of cases that failed.

The answers are saved to `.corpus_work/analyze-runs/<run name>.jsonl`,
one line per case with the answer, its key and the ids that were sent, so
a changed scorer can be tried on a finished run at no cost. Git ignores
that folder.

### Running it in CI

The **evaluate-analyze** workflow, in
`.github/workflows/evaluate-analyze.yaml`, runs this script against the
dev backend. Open the Actions tab, select **evaluate-analyze**, and click
Run workflow. It has two inputs:

| Input         | Default                        | Use |
| ------------- | ------------------------------ | --- |
| `dataset`     | `analyze/cases-frequent-en-v1` | The case set to score. |
| `smoke_limit` | empty                          | Run only the first N cases. Empty runs all of them. |

The **evaluate** workflow runs it with the default case set, together
with the other evals. It reuses the secrets and variables listed above
for `assign_codes_eval.py`.

The job may run for up to 130 minutes, not 60 as the other eval jobs do,
because one analyze call can take up to 20 minutes.

A CI runner is deleted when the job ends, so the workflow uploads the
answers file as the `analyze-answers` artifact. It keeps it for 90 days,
also when the eval step fails. To fetch it:

```bash
gh run download <run id> --name analyze-answers
```

A run that stops before all cases finish has no answers file, because the
script writes it at the end.

The repository is public, so any signed-in GitHub user can download an
artifact. Run only synthetic case sets from CI.
