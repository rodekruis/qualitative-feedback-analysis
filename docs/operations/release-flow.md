# Release flow

How application code and infrastructure changes reach `dev`, `staging`, and `prd`.

For the *runtime* picture (what runs once a release is live), see [Deployment: runtime overview](deployment.md). To find out what is *currently* live in each environment, see [Check deployed versions](check-deployed-versions.md). For first-time provisioning, see [Infrastructure bootstrap](bootstrap.md) and [Set up a new environment](setup-new-env.md).

## App releases — promotion at a glance

```mermaid
stateDiagram-v2
    direction LR
    state "GitHub draft release created<br/>Auto-deployed to dev" as Dev
    state "Release published<br/>Auto-deployed to staging (only if latest)" as Published
    state "Deployed to prd" as Prd
    state "Ephemeral deployment to dev" as Ephemeral

    [*] --> Dev: Run Release workflow
    Dev --> Published: Click Publish on draft release
    Published --> Prd: Run Promote to prd
    [*] --> Ephemeral: Run Build from commit
```

Three human actions drive the whole flow: run the Release workflow, click Publish on the draft release, and run Promote to prd. Publishing is the sign-off that dev validation passed *and* the trigger for two auto-deploys — the click fires `auto-staging-on-publish.yaml` (deploys the same digest to staging) and `docs.yaml` (publishes the Sphinx docs to GitHub Pages), both with no extra workflow run. **Both auto-deploys are guarded**: they only run when the published release is the *latest* version, so finalizing an older draft has no deploy side effects (see [Publishing an older draft](#publishing-an-older-draft-to-finalize-it) and [ADR-016](../adr/016-guard-auto-deploy-on-publish.md)). The same image digest flows through all three app-runtime states — no rebuilds between environments.

**Another way onto `dev`: Build from commit.** The forward flow above is not the only route into `dev`. **Build from commit** with `deploy_to_dev: true` builds an ephemeral image from any branch, tag, or SHA and deploys it straight to `dev` — no release cut, no promotion. It pushes an `ephemeral-*` ACR tag and has no GitHub release, so that image is a dead end: it *cannot* flow onward to staging or prd. Use it to try an in-flight feature branch in `dev`; run **Promote to dev** with a released tag to return `dev` to the normal flow. See [Testing a feature branch in dev without cutting a release](#testing-a-feature-branch-in-dev-without-cutting-a-release).

> [!IMPORTANT]
> Infrastructure changes ride a separate track from application releases. Every path that deploys a release, automatic or manual, applies Terraform for the target environment first. See [Infrastructure changes](#infrastructure-changes) below for the details.

### Normal release (e.g. v0.4.0)

1. Human runs **Release** from the Actions tab. CI runs, version bumps to v0.4.0, image builds, gets pushed to Azure Container Registry (ACR) as `qfa-backend:v0.4.0`, registry digest captured, draft release v0.4.0 created with the digest in its body, dev App Service updated to run that digest. Total: one click. From here on, every deploy path re-resolves the digest from ACR at deploy time. It then checks that digest against the release body, instead of trusting the release body alone (see [ADR-025](../adr/025-registry-derived-deploy-digest.md)).
2. Human pokes around in dev. Finds nothing wrong.
3. Human goes to the Releases page and clicks **Publish** on the v0.4.0 draft. Publishing the release automatically fires `auto-staging-on-publish.yaml` (deploys the same digest to staging) and `docs.yaml` (publishes the Sphinx docs to GitHub Pages) — the click is both the sign-off that dev validation passed *and* the trigger for those two auto-deploys. Because v0.4.0 is the latest release, the latest-release guard lets both proceed.
4. Final smoke testing in staging.
5. Human runs **Promote to prd** with input `v0.4.0`. The Verify job checks "published and not pre-release", then deploys the same digest to prd. (There is no required-reviewer gate — see the note below.)

> [!NOTE]
> **Production has no required-reviewer gate.** `promote-to-prd.yaml` enforces only "published and not a pre-release"; deployment then proceeds. The `prd` GitHub environment is *not* configured with required reviewers (none is defined in Terraform). This is a deliberate choice for a small team — a reviewer gate that cannot be serviced quickly would block rollbacks during incidents. If the team grows, add required reviewers to the `prd` environment as an extra gate (see [ADR-016](../adr/016-guard-auto-deploy-on-publish.md)).

> [!NOTE]
> The manual `Promote to dev` and `Promote to staging` workflows exist as **secondary** paths — used to restore an environment to a specific released tag outside the normal forward flow. Typical uses: re-point dev back to a release after an ephemeral feature-branch build (see below), roll staging back to a prior release, or re-stage an older release for re-validation. They are not part of the normal forward flow.

### Rollback (e.g. v0.4.0 → v0.3.7)

1. Human runs **Promote to prd** with input `v0.3.7`. Verify passes (v0.3.7 is published and final). App Service is repointed to v0.3.7's digest, which is still sitting in ACR. Done. Manual promotion is deliberately **version-unguarded** — deploying an *older* version is the whole point of a rollback, so the latest-release guard (which only governs the automatic publish path) does not apply here.

### Publishing an older draft to finalize it

Sometimes you want to publish an old *draft* release purely to make it visible /
finalized in the release history — without deploying that old version anywhere.

1. Human clicks **Publish** on an old draft (e.g. `v0.3.0`) while a newer release
   (`v0.6.0`) already exists.
2. `auto-staging-on-publish.yaml` and `docs.yaml` each run their **latest-release
   guard** (`_is-latest-release.yaml`). The guard compares `v0.3.0` against all
   release tags (drafts included) using a semver-aware comparison and finds it is
   *not* the latest.
3. Both auto-deploys are **skipped** — staging and the docs site are untouched.
   Each workflow run stays green and posts a warning + job summary explaining that
   nothing deployed and how to deploy `v0.3.0` deliberately if that was actually
   intended (via **Promote to staging** / **Promote to prd** / a manual **Docs**
   dispatch).

If the guard cannot determine the latest release (e.g. an unparseable tag), it
**fails closed**: the run goes red and nothing deploys. See
[ADR-016](../adr/016-guard-auto-deploy-on-publish.md) for the rationale.

### Testing a feature branch in dev without cutting a release

1. Human runs **Build from commit** with `ref: feat/some-experiment` and `deploy_to_dev: true`. An ephemeral image gets built and pushed as `qfa-backend:ephemeral-feat-some-experiment-<sha>`, dev gets updated to that digest. No release is created — so the image cannot enter the promotion pipeline. To get back to a real release, run **Promote to dev** with the latest released tag.

## Documentation publishing

The Sphinx docs (built by `make docs`, sources under `docs/`) are published to GitHub Pages at <https://rodekruis.github.io/qualitative-feedback-analysis/>.

The `docs.yaml` workflow (`.github/workflows/docs.yaml`) builds the docs on every push as a CI gate so doc-rot is caught early, but only deploys to Pages in two cases:

- **Release published — and only if it is the latest release.** When a draft release is published (the same click that fires the staging deploy in the app flow above), the docs site is rebuilt from the published commit and pushed live — *provided* the latest-release guard confirms it is the newest version. Publishing an older draft to finalize it does **not** rebuild the site (it would regress the docs to an old commit); the deploy is skipped with a warning. This keeps the public docs aligned with the latest released version.
- **Manual dispatch.** Run the `Docs` workflow from the Actions tab to push a one-off update — useful for doc-only fixes between releases. Manual dispatch is **not** guarded (it is a trusted, deliberate action).

The published site reflects releases, not `main`. A merge to `main` triggers a build (so a broken doc PR fails CI) but does not deploy — the published site only moves forward when a release is cut or a human dispatches the workflow.

The security brief is published as a standalone page at <https://rodekruis.github.io/qualitative-feedback-analysis/security-brief.html> — share this URL with external readers. It updates with the rest of the site, so it reflects the latest release, not what runs in production until that release is promoted to prd. The build stamps the brief with the release version and publish date. Edit `docs/security-brief.html` in the same PR as any change to a claim it makes; CI only checks that the model names match the Terraform defaults. The draft release notes remind the releaser to check the brief before clicking Publish.

> [!NOTE]
> First-time setup requires enabling Pages in repo Settings → Pages with **Source: GitHub Actions**. Without that, the first `deploy-pages` step fails with a 404. This is a one-time repo setting, not a per-deploy step.

## Infrastructure changes

Terraform manages infrastructure such as Azure App Service, Key Vault, and managed identities. `plan` runs automatically on every PR and push that touches `infra/`. `apply` runs manually through the Actions tab, or automatically as the last step before every deploy. This means a release cannot reach an environment ahead of the infrastructure it depends on. Every path that puts a release into an environment applies Terraform for that environment first:

- `dev`: `release.yaml` (automatic, on every release cut) and Promote to dev (manual).
- `staging`: `auto-staging-on-publish.yaml` (automatic, on publish) and Promote to staging (manual).
- `prd`: Promote to prd, its only path.

For deployed environments, PostgreSQL application authentication is Entra-only, through a managed identity token flow (password authentication is disabled on the server). Database migrations in production run through `python -m qfa.cli.migrate`, invoked by `entrypoint.sh`, so Alembic uses the lock-managed connection and the Entra-capable authentication path.

### Applying an infra change

1. Open a PR that touches `infra/`. CI runs `terraform plan` automatically, so reviewers can see the proposed diff. The automated plan runs against the `dev` workspace only. A diff against `staging` or `prd` needs a manual `workflow_dispatch` run.
2. Merge the PR to `main`. Plan runs again on `main` as a check. Nothing applies yet.
3. To apply the change immediately, without waiting for a release, run the `Terraform` workflow from the Actions tab with the target `environment` and `command: apply`.
4. Otherwise, the next release or promotion to that environment applies the change automatically, before it deploys.

### Changing the LLM model for an environment

Each environment picks its models through variables on its GitHub environment (Settings → Environments → the environment → Environment variables). The `Terraform` workflow passes them to the App Service:

| GitHub variable | App setting | When unset |
|---|---|---|
| `AZ_LLM_MODEL` | `LLM_MODEL` | Terraform stops with an error. |
| `AZ_JUDGE_LLM_MODEL` | `JUDGE_LLM_MODEL` | The judge connection is off, and judge calls run on `AZ_LLM_MODEL` ([ADR-020](../adr/020-mistral-medium-as-judge-model.md)). |
| `AZ_JUDGE_LLM_API_BASE` | `JUDGE_LLM_API_BASE` | The judge uses the primary endpoint. |

To change a model:

1. Deploy the model in the environment's Azure AI Foundry resource as **Data Zone Standard (EU)**, so data stays in the EU. The value to use is `azure/<deployment name>` for Azure OpenAI models and `azure_ai/<deployment name>` for other models, such as Mistral.
2. If `src/qfa/resources/model_prices.yaml` has no entry for that value, add one in a PR and release it to the environment first. Without it, calls are recorded at zero cost. Use the EU Data Zone prices from the [Azure OpenAI pricing page](https://azure.microsoft.com/pricing/details/azure-openai/), and list the model under both its plain and its dated name (for example `azure/gpt-6.1-sol` and `azure/gpt-6.1-sol-2026-09-29`), because LiteLLM prices a call by the name Azure returns.
3. Set the variable, for example: `gh variable set AZ_LLM_MODEL --env dev --repo rodekruis/qualitative-feedback-analysis --body "azure/gpt-6.1-sol"`.
4. Run the `Terraform` workflow from the Actions tab with that `environment` and `command: plan`. The App Service diff should show only the changed model setting. Stop if it shows anything else.
5. Run it again with `command: apply`. The App Service restarts with the new model.
6. Run an analysis and check, in Langfuse or the `llm_calls` table, that calls use the new model and have a cost above zero.
7. For `prd`, set the matching default in `infra/variables.tf` in a PR. The docs and the security brief describe these defaults, and a test fails until they name the new model. The `Terraform` workflow warns while `prd` runs a model that differs from the defaults.

To roll back, set the variable back to the previous value and repeat steps 4 and 5. Change one environment at a time: `dev`, then `staging`, then `prd`.

An `azure_ai/` primary model also needs the environment's `llm-api-base` Key Vault secret pointed at `https://<resource>.services.ai.azure.com/models`. ADR-020 keeps the judge in a different model family from the primary model, so check the judge before moving the primary to the judge's family.

You don't set an API version. The app picks it from the model's provider: Azure OpenAI's dateless `v1` for `azure/` models, `2024-05-01-preview` for `azure_ai/` models, separately for the primary model and the judge ([ADR-026](../adr/026-azure-api-version-by-model-provider.md)). Only set the Terraform variable `llm_api_version` if a model needs something else.

## GitHub environments and variables

GitHub environments (`dev`, `prd`) and their required Actions variables are managed by Terraform — see [Infrastructure bootstrap](bootstrap.md).
