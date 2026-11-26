# Pattern 1: Azure API Management in front of Unity Gateway

Apps outside Databricks keep calling the bank-wide APIM gateway. APIM forwards AI calls to
Databricks **Unity Gateway**, which governs the models behind it. Databricks-native
consumers (notebooks, jobs, Genie, agents, coding agents) call Unity Gateway directly.

```
 app (OpenAI / Anthropic SDK)                 Azure                                   Databricks
        │ api-key (APIM subscription)  ┌──────────────────────────────┐      ┌────────────────────────────────────┐
        └─────────────────────────────▶│ APIM  /unity-gateway/*       │      │ Unity Gateway  /ai-gateway/*       │
                                       │  product + key per app       │ OAuth│  model services (UC securables)    │
                                       │  coarse token limit per app  │ M2M  │   Claude (pay-per-token)           │
                                       │  request tags: app, cost ctr ├─────▶│   fallback: GPT on Foundry         │
                                       │  token metrics, gateway logs │  SP  │  EXECUTE grants, per-model limits  │
                                       │  streaming unbuffered        │      │  inference tables, usage, spend    │
                                       └──────────────────────────────┘      └────────────────────────────────────┘
```

Nothing customer-specific is in code. Everything lives in `config/pattern1.json`, which is
gitignored; only `config/pattern1.example.json` is tracked. Secrets never land in a file:
the service principal secret and APIM keys are printed as `export` statements for `eval`.

| Path | What it is |
|------|------------|
| `infra/main.bicep` | Adds to an **existing** APIM: a `/unity-gateway` API, a backend for `https://<workspace>/ai-gateway`, named values for the service principal, one product and subscription key per app (with an optional token limit), and an optional always-503 API for fallback tests |
| `infra/policies/unity-gateway-api.xml` | Gets and caches a Databricks OAuth token (client credentials), replaces the caller's credentials, adds `Databricks-Ai-Gateway-Request-Tags`, streams unbuffered, emits token metrics |
| `infra/policies/unity-gateway-product.xml` | Per-app tags and `llm-token-limit` |
| `infra/static-egress.bicep` | Optional: APIM v2 with VNet integration behind a NAT gateway, so all APIM egress uses one static IP that a workspace IP access list can allow |
| `pattern1.py` | `validate`, `sp`, `deploy-apim`, `setup-databricks`, `key`, `test`, `burst`, `usage`, `static-egress`, `allow-egress-ip`, `cleanup` |

## Who owns which control

Give each control one owner; the same control in both layers causes double blocking,
confusing 429s and duplicate logs.

| Control | Owner | Where to configure |
|---------|-------|--------------------|
| App onboarding, keys, developer portal | APIM (platform team) | `apim.consumers` |
| Coarse token limit per app | APIM | `apim.consumers[].tokens_per_minute` |
| Which models the gateway identity may call | Unity Gateway | grants from `setup-databricks` |
| Per-model limits, budgets, guardrails | Unity Gateway | `model_services[].rate_limits`, budgets, service policies |
| Routing, fallbacks, traffic split | Unity Gateway | `model_services[].destinations` / `fallback` |
| Payload logging (system of record) | Unity Gateway | `model_services[].inference_table` |
| Cost attribution per app / cost centre | Unity Gateway, from APIM's request tags | `apim.consumers[].tags` |

APIM does not retry 429s and has no circuit breaker on this backend, because Unity
Gateway owns fallbacks.

## Identity: two modes

Set `apim.auth_mode` in the config.

| | `key` | `entra-passthrough` (preferred) |
|---|---|---|
| App → APIM | APIM subscription key per app (`api-key` header) | Entra ID token for **Azure Databricks** (audience `2ff814a6-3304-4ab8-85cb-cd0e6f879c1d`), user (delegated) or app (client credentials) |
| What APIM checks | the key (APIM built-in) | tenant, audience, and that the client app (`azp`/`appid`) is onboarded to a consumer |
| APIM → Unity Gateway | APIM's own Databricks service principal (OAuth M2M, token cached in APIM) | the caller's token, **forwarded unchanged** |
| Who Unity Gateway sees | one service principal for all apps | the real user, or the app's own service principal |
| Per-user / per-app grants, rate limits, budgets in Unity Gateway | no (one identity) | **yes** |
| Per-app attribution | request tags from APIM | request tags from APIM **and** `requester` |
| APIM per-app token limit | per subscription key | per client app ID |
| Requirements | any workspace cloud | Azure Databricks; users and app service principals must exist in the workspace (automatic identity management or SCIM); app service principals need the `workspace-consume` entitlement |

Both modes add request tags (`app`, `cost_center`, `use_case`, `apim_consumer`,
`apim_caller_app`, `apim_caller_user`, `apim_request_id`). Callers can add their own
tags in the same header, but cannot override the `apim_*` or app tags.

On AWS or GCP workspaces an Entra token is not accepted directly; it needs a Databricks
account token federation policy (account admin), which this example does not set up.

## Prerequisites

- Python 3.9+, Azure CLI with Bicep, Databricks CLI v1.21+
- An existing APIM v2 instance and rights to deploy APIs, products and named values to it
- A Databricks profile with workspace admin (to create the service principal and its secret)
  and on the schema `USE CATALOG`, `USE SCHEMA`, `CREATE SERVICE` (and `CREATE TABLE` for
  inference tables); `MANAGE` on the catalog to grant `USE CATALOG`
- Network from APIM to the workspace: front-end Private Link from the APIM subnet, or, if the
  workspace uses IP access lists, a static APIM egress IP (`static-egress`)

## Run

```bash
cd unity-gateway
cp config/pattern1.example.json config/pattern1.json      # fill in
./pattern1.py validate

eval "$(./pattern1.py sp --new-secret)"   # creates/finds the service principal, exports UG_SP_CLIENT_ID + UG_SP_CLIENT_SECRET
#   put the printed application_id into service_principal.application_id
./pattern1.py deploy-apim                 # API, products, keys, named values on the existing APIM
./pattern1.py setup-databricks            # model services, fault-injection provider, grants

# only if the workspace has IP access lists and no Private Link:
./pattern1.py static-egress               # APIM v2 + VNet integration + NAT gateway
./pattern1.py allow-egress-ip --yes       # allow that IP in network.workspace_ip_access_list

./pattern1.py test                        # end-to-end through APIM

# entra-passthrough (Azure Databricks), e.g. with a second config file:
./pattern1.py --config config/pattern1-entra.json entra-daemon --new-secret   # test app: Entra app + workspace SP + entitlement
export FOUNDRY_API_KEY=...                                                     # only if provider_services creates a Foundry provider
./pattern1.py --config config/pattern1-entra.json deploy-apim
./pattern1.py --config config/pattern1-entra.json setup-databricks
eval "$(./pattern1.py --config config/pattern1-entra.json entra-daemon --new-secret)"
./pattern1.py --config config/pattern1-entra.json test
./pattern1.py burst --model <catalog>.<schema>.<service> --consumer app-low-quota
./pattern1.py usage                       # requests and tokens per app, from Unity Gateway
```

From an app:

```python
from openai import OpenAI
client = OpenAI(base_url="https://<apim>.azure-api.net/unity-gateway/mlflow/v1",
                api_key="unused", default_headers={"api-key": "<app's APIM key>"})
client.chat.completions.create(model="<catalog>.<schema>.claude-sonnet-p1",
                               messages=[{"role": "user", "content": "Hello"}])

# entra-passthrough: send an Entra token for Azure Databricks instead of the key
from azure.identity import DefaultAzureCredential
token = DefaultAzureCredential().get_token("2ff814a6-3304-4ab8-85cb-cd0e6f879c1d/.default").token
client = OpenAI(base_url="https://<apim>.azure-api.net/unity-gateway/mlflow/v1", api_key=token)
```

`/unity-gateway/mlflow/v1` is the unified API for any model service.
`/unity-gateway/openai/v1` and `/unity-gateway/anthropic` are the native APIs; use them only
with a model service whose destinations all speak that API (a Claude + GPT service exposes
only the unified API).

## Rotate and clean up

```bash
eval "$(./pattern1.py sp --new-secret)" && ./pattern1.py deploy-apim   # new secret into the APIM named value
./pattern1.py allow-egress-ip --remove --yes
./pattern1.py cleanup --yes
```

`cleanup` removes the model services, the fault-injection provider and everything this
example added to APIM. It keeps the service principal, the APIM service and any static
egress network.

## Validation record

Run on 2026-11-26: StandardV2 APIM in Sweden Central with VNet integration behind a NAT
gateway (static egress IP allowed in the workspace IP access list), calling a Databricks
workspace on AWS; pay-per-token models only. `./pattern1.py test`: 12/12 passed.

| Check | Result |
|-------|--------|
| APIM rejects a missing or wrong app key (401) | pass |
| APIM gets a Databricks OAuth token for its service principal and calls Unity Gateway with it | pass |
| Unified `chat/completions` and `responses` on a Claude model service with a GPT (Foundry) fallback | pass |
| Streaming through APIM (`buffer-response="false"`) ends with token usage | pass |
| Native OpenAI Responses (`system.ai.gpt-5-mini`) and native Anthropic Messages, plain and streaming (`system.ai.claude-sonnet-5-5`) | pass |
| Unity Gateway rejects a model service the service principal has no grant on (403 `PERMISSION_DENIED`) | pass |
| Fallback: the always-503 primary is skipped and the first fallback serves the request (inference table `destination_name`) | pass |
| APIM per-app token limit: APIM answers 429 itself; those requests never reach Unity Gateway | pass (8 of 24 rejected at 300 TPM) |
| Attribution: inference tables carry the APIM request tags (`app`, `cost_center`, `use_case`, `apim_subscription`, `apim_product`, `apim_request_id`) per request | pass |

Findings:

- **Network path first.** Without Private Link, the workspace IP access list blocks APIM.
  APIM Basic v2 publishes no fixed egress IP. Use front-end Private Link, or Standard/Premium
  v2 with VNet integration and a NAT gateway (`static-egress`). The SKU change plus VNet
  integration took about 31 minutes, and the IP access list change took about 2–5 minutes
  to apply everywhere.
- **The requester is the service principal.** With one shared service principal, Unity
  Gateway grants, limits and `requester` are per gateway, not per app or user. Per-app
  attribution comes from the request tags; per-app grants need one service principal per
  app; per-user governance needs the user's token passed through.
- **Mixed-provider model services expose only the unified API** (`mlflow/v1/*`). Apps on
  the native OpenAI or Anthropic SDK need a model service whose destinations all speak
  that API, or a `system.ai` model directly.
- Granting `USE CATALOG` to the service principal needs `MANAGE` on the catalog (an
  account or metastore admin task).

### Entra passthrough (`entra-passthrough`)

Run on 2026-11-26 against an Azure Databricks workspace, the same StandardV2 APIM, a user
token from `az` (client app Azure CLI) and an app-only token from a test Entra app.
`./pattern1.py test`: 10/10 passed.

| Check | Result |
|-------|--------|
| APIM rejects no token, and an Entra token for another audience (401) | pass |
| User token forwarded: unified chat, streaming with usage, native Anthropic Messages, a Foundry GPT model service | pass |
| App-only token forwarded: the app calls a model service granted to it | pass |
| Per-identity grants: a model service granted to the user but not the app is served to the user and refused to the app | pass (the app gets 404 `NOT_FOUND`: Unity Catalog hides a securable the principal has no privilege on) |
| Per-user rate limit in Unity Gateway applies to the real user (`USER_DEFAULT` 3/min) | pass (requests 4+ get 429 `REQUEST_LIMIT_EXCEEDED`) |
| APIM per-app token limit keyed by the client app ID | pass |

Findings:

- **Passthrough is what makes Unity Gateway per-user.** Grants, `USER_DEFAULT` limits and
  `requester` follow the real caller; with `key` mode they all collapse to APIM's service
  principal.
- **App service principals need an entitlement.** An Entra app added to the workspace as a
  service principal gets 403 "This API is disabled for users without the
  databricks-sql-access or workspace-access or workspace-consume entitlements" until it has
  one; `entra-daemon` adds `workspace-consume`.
- **Denied can look like missing.** Without any privilege on a model service the caller gets
  404 `NOT_FOUND`, not 403. Apps should treat both as "no access".
- **Inference tables need reachable UC storage.** On the Azure workspace used here, creating
  an inference table failed with "storage is not accessible: Azure Managed Identity
  Credential with Access Connector not found … IP access controls"; those runs used
  `system.ai_gateway.usage` instead. Check the catalog's storage access before enabling
  payload logging.
- **APIM quirk:** two APIs with the same display name in one APIM service make the ARM
  deployment fail with an opaque 502 (Bad Gateway HTML), not a conflict error.
- Not yet tested: a real Claude failure falling back to GPT (the always-503 test proves
  ordering only), budgets, and Entra tokens on AWS or GCP workspaces (token federation).
