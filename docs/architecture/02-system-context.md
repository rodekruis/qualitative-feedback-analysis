# System context

The qfa-backend runs as a single FastAPI service. This page shows what surrounds it.

## Diagram

```mermaid
flowchart LR
    crm["EspoCRM<br/>(scripts/espo_crm/)"]
    kobo["KoboToolbox"]

    subgraph appsvc["Azure App Service"]
        app["qfa-backend<br/>FastAPI + uvicorn"]
        presidio["Presidio + spaCy<br/>(in-process)"]
        app --- presidio
    end

    kv["Azure Key Vault<br/>(llm-api-key, auth-api-keys, …)"]
    pg[("PostgreSQL<br/>(usage tracking)")]
    litellm["LiteLLM"]
    azureoai["Azure OpenAI"]
    azureai["Azure AI<br/>(Mistral, etc.)"]
    other["OpenAI / Anthropic / …"]

    crm -->|HTTPS + Bearer auth| app
    kobo -->|REST service, Bearer auth| app
    app -->|write-back of codes| kobo
    kv -.->|secret references<br/>at startup| appsvc
    app -->|asyncpg + AAD token| pg
    app -->|tenacity retry,<br/>anonymised input| litellm
    app -->|judge calls only<br/>(optional 2nd connection)| litellm
    litellm -.->|model-prefix routing| azureoai
    litellm -.->|model-prefix routing| azureai
    litellm -.->|model-prefix routing| other
```

## External neighbours

| System | Direction | Notes |
|---|---|---|
| **EspoCRM** | inbound | The primary integration. Calls the analyze/summarize/assign-codes endpoints via small server-side scripts in `scripts/espo_crm/`. Auth: bearer token (see [API key management](../operations/auth-management.md)). |
| **KoboToolbox** | both | A Kobo REST service calls `/v1/kobo/assign-codes`; QFA reads the form and writes the codes back through the Kobo API of `KOBO_SERVER_URL` with the token from the call. See [KoboToolbox coding](../integrations/kobo.md) and [ADR-028](../adr/028-kobo-assign-codes-write-back.md). |
| **LiteLLM** | outbound | A library that routes to the actual LLM provider based on the model string prefix (`azure/…`, `azure_ai/…`, `openai/…`, `anthropic/…`). Configured by `LLM_MODEL`, `LLM_API_KEY`, `LLM_API_BASE`, `LLM_API_VERSION`. A second, optional connection configured by `JUDGE_LLM_*` serves judge calls only; unset fields inherit from `LLM_*` (except the API version, which each connection picks from its own model prefix), so it may differ from the primary in model and route alone. |
| **PostgreSQL** | outbound | Stores one row per LLM call for cost / token / latency reporting (table `llm_calls`). Auth is either password-based (`DB_AUTH_MODE=password`) or AAD token (`DB_AUTH_MODE=entra`). |
| **Presidio + spaCy** | in-process | PII detection runs inside the app container — no network hop. |
| **Azure App Service** | hosting | Runs the container. The `entrypoint.sh` script runs DB migrations before `uvicorn` binds (multi-replica-safe via Postgres advisory lock). |
| **Azure Key Vault** | startup-time | Secrets (`llm-api-key`, `llm-api-base`, `auth-api-keys`) reach the App Service via Key Vault references. The container never sees the vault directly. |

## Out of scope for this diagram

- **GitHub Actions / Terraform.** The CI/CD pipeline provisions everything above; see [Infrastructure bootstrap](../operations/bootstrap.md) and [Set up a new environment](../operations/setup-new-env.md).
- **Observability backends.** Logs currently go to stdout / App Service log streams; no APM is wired up.
