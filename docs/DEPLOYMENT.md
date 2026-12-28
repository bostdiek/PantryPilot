---
title: Deployment & Local Development Guide
description: Local development, Azure deployment, and infrastructure API lifecycle guidance for PantryPilot.
---

This project uses Docker Compose with environment-specific overrides and a Makefile for common workflows.

For dev-only Azure same-site hosting and the session-candidate rollout, use the
[dev custom-domain runbook](dev-custom-domains.md). DNS/TLS bootstrap is separate
from routine deployment; do not use a main deployment to overwrite the session
candidate without scheduling its redeployment.

## Prerequisites

- Docker Desktop: <https://www.docker.com/products/docker-desktop/>
- uv (Python package & env manager): <https://docs.astral.sh/uv/>
- Node.js & npm: <https://nodejs.org/> and <https://docs.npmjs.com/>

These tools let you run the full stack locally and work on backend (Python) and frontend (React) code.

## Local Development (Docker Compose)

- Start services (development): `make dev` (uses `.env.dev` + `docker-compose.dev.yml`)
- Start services (production): `make prod` (alias for `ENV=prod make up`, uses `.env.prod` + `docker-compose.prod.yml`)
- View logs: `make logs`
- Stop services: `make down`

Notes:

- Backend API is exposed under `/api/v1`. Swagger UI is available at `/api/v1/docs` and Redoc at `/api/v1/redoc`.
- Database migrations run automatically during startup; see below for manual control.

## Database Migrations

- Apply migrations (current ENV): `make migrate`
- Validate Alembic migrations on a temporary DB: `make check-migrations`
- Reset development DB (destructive): see `make reset-db` targets in the Makefile.

## Code Quality & Tests (local)

You can run these from the project root via Makefile shortcuts:

- Lint all: `make lint`
- Type-check all: `make type-check`
- Tests (backend + frontend): `make test`
- Backend coverage (HTML at `apps/backend/htmlcov/index.html`): use the VS Code task "Test: Run with Coverage" or run the backend coverage command directly.

Backend-only (optional, via uv):

- Lint: `cd apps/backend && uv run ruff check .`
- Type-check: `cd apps/backend && uv run mypy -p api -p core -p crud -p dependencies -p models -p schemas`
- Tests: `cd apps/backend && uv run pytest`

Frontend-only (optional, via npm):

- Type-check: `cd apps/frontend && npm run type-check`
- Tests: `cd apps/frontend && npm test`

## Images & Runtime

- Backend image: multi-stage with `uv` and `gunicorn+uvicorn` workers
- Frontend image: Vite static build served behind Nginx
- Reverse proxy: Nginx configuration in `nginx/`

### Immutable backend releases

The image workflow tags each backend build with its full source commit SHA and
publishes the resulting OCI digest as a workflow artifact. Dev and production
deployments consume that exact digest, pass it to Bicep, and use a revision
suffix derived from the source SHA, deployment run number, and run attempt;
neither Bicep nor the deployment workflow uses the mutable `dev` or `prod` tags.

Deployment waits for the expected Container Apps revision to become healthy,
routes 100% of ingress traffic to it, checks the active revision's image
reference, and verifies that `/api/v1/version` reports the triggering commit
SHA. A failed identity, readiness, or traffic check fails the deployment.
Container Apps retains prior inactive revisions for activation. Automatic ACR
purge is disabled because age-based cleanup can delete images still referenced
by revisions. Images accumulate until a reference-aware retention policy is in
place; verify revision references before any manual cleanup.

Manual workflow dispatch requires the exact `sha256:...` image digest from the
target environment's build and its full source commit SHA. Dispatch **Deploy to
Prod** from `production` and **Deploy to Dev** from `main`, not from the
historical source ref. Do not dispatch **Deploy to Prod** from `main`: it would
apply that branch's unreleased deployment scripts and infrastructure to production.
The workflow checks the image's source commit label and baked-in
build identity, uses that commit's migrations and frontend, and uses the
selected workflow branch's deployment scripts and infrastructure. Production
also requires the selected source commit to be in the history of `production`.
These metadata checks do not prove the image implements the version endpoint; the
post-deployment check verifies its response. SHA tags are for traceability and
may move on a rebuild.

An older migration tree cannot deploy against a database revision it does not
recognize. Do not use manual deployment as a rollback around that check; use
the assessed retained-revision procedure below instead.

### First environment: registry before image

The normal workflows require an existing database, Key Vault and Container App;
they are not a first-environment bootstrap. Before deploying the full Bicep
template, create the resource group and the registry using the same environment,
location and suffix that the full deployment will use. For example, after
selecting the correct subscription and substituting the approved values:

```bash
az group create --name "$RESOURCE_GROUP" --location "$AZURE_LOCATION"
ACR_NAME="pantrypilotacr${ENVIRONMENT}${AZURE_UNIQUE_SUFFIX}"
az deployment group create --resource-group "$RESOURCE_GROUP" \
  --template-file infra/modules/acr.bicep \
  --parameters name="$ACR_NAME" location="$AZURE_LOCATION" sku=Basic
az acr show --name "$ACR_NAME" --query loginServer -o tsv
```

Configure the environment's `ACR_NAME`, `ACR_LOGIN_SERVER` and Azure OIDC
credentials and grant the build identity registry push access. Run **Build
Container Images** for that environment and record the commit and digest. A
successful build on `main` or `production` can automatically start its
deployment workflow, so use an approved window and make sure existing
environments are protected before triggering it.

The full template cannot create a fresh backend directly: the app references
Key Vault secrets using its system-assigned identity, but the role assignment
depends on that app's identity. Bootstrap the identity before applying the
full template. This procedure has not been validated in a fresh Azure
environment; use an approved window and stop if any step fails.

1. Deploy `infra/modules/keyvault.bicep` with the full template's vault name
   `ppkv${ENVIRONMENT}${AZURE_UNIQUE_SUFFIX}`, location and RBAC enabled.
   Create a workload-profiles-enabled Container Apps environment named
   `pantrypilot-env-${ENVIRONMENT}-${AZURE_UNIQUE_SUFFIX}` in the same resource
   group and location.
2. Create `pantrypilot-backend-${ENVIRONMENT}` in that environment with a
   system-assigned identity and the digest-pinned backend image. Use registry
   credentials as the full template does, no ingress, no Key Vault references
   or secret-referencing environment variables, and a harmless command such as
   `sleep infinity` instead of starting the application. Do not send traffic to
   this bootstrap revision.
3. Assign **Key Vault Secrets User** at the vault scope to the app's
   system-assigned principal. Use the same assignment name as the full
   template, `guid(vault.id, app.name, 'Key Vault Secrets User')`, so it
   updates the existing assignment rather than attempting a conflicting one.
   For example, deploy this temporary Bicep template in the resource group,
   passing the vault and app names:

   ```bicep
   param vaultName string
   param appName string
   resource vault 'Microsoft.KeyVault/vaults@2026-02-01' existing = {
     name: vaultName
   }
   resource app 'Microsoft.App/containerApps@2024-10-02-preview' existing = {
     name: appName
   }
   resource access 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
     name: guid(vault.id, app.name, 'Key Vault Secrets User')
     scope: vault
     properties: {
       roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', '4633458b-17de-408a-b874-0445c86b69e6')
       principalId: app.identity.principalId
       principalType: 'ServicePrincipal'
     }
   }
   ```

4. Allow the role assignment to propagate. Apply the full Bicep template with
   the same names, location, selected digest and a unique revision suffix. It
   provisions the database and vault secrets and replaces the bootstrap app
   configuration, including external ingress and automatic traffic to the new
   revision. Complete database migrations, verify the app can read its secrets
   and the revision is healthy, and configure required domain bindings before
   relying on it or using normal deployments.

See the first-environment and hosting prerequisites in
[authentication sessions](authentication-sessions.md) and
[dev custom domains](dev-custom-domains.md). Never substitute a mutable tag.

### Roll back without changing the database

First assess the retained backend revision and matching frontend against the
current database schema, secrets, configuration and domain bindings; take and
verify an appropriate backup. Do not downgrade or stamp Alembic merely to
publish older code. If compatible, copy the retained revision to a new revision
in an approved window, without invoking the deployment workflow or migrations:

```bash
az containerapp revision copy --resource-group "$RESOURCE_GROUP" \
  --name "$CONTAINER_APP_NAME" --from-revision "$KNOWN_GOOD_REVISION" \
  --revision-suffix "$UNIQUE_ROLLBACK_SUFFIX"
```

Confirm the copied revision's digest, provisioning and health, actual ingress
traffic, API version, and matching frontend. Check existing configuration and
secret references before copying; a revision can contain older settings. This
procedure has not been validated against a live Single-mode rollout. Stop if
the required image is unavailable or compatibility cannot be established.

## Environment Configuration

- Set `CORS_ORIGINS` appropriately (e.g., dev `http://localhost:5173`)
- Configure database credentials in `.env.dev` and `.env.prod`

See the root `README.md` for an overview and quick-start commands, and `docs/API_DESIGN.md` for API details.

## Azure Infrastructure API Versions

The deployment workflows use `infra/main.bicep` directly. Keep Bicep as the
source of truth; generated ARM JSON under `infra/` is ignored by Git.

| Resource family | Management API version | Retirement addressed |
|---|---|---|
| PostgreSQL server, configurations, databases, firewall rules | `2025-08-01` (stable) | `2023-06-01-preview` retires January 30, 2027 |
| Key Vault vaults and ARM-managed secrets | `2026-02-01` (stable) | Control-plane versions before `2026-02-01` retire February 27, 2027 |

These are management API updates, not a PostgreSQL engine upgrade or a data
migration. PostgreSQL remains version 15. Resource names, database names,
permissions, firewall settings, backups and secret references are unchanged.
Key Vault RBAC remains explicitly configured rather than relying on the newer
API's default.

The separate January 31, 2027 retirement of Key Vault `2026-03-01-preview`
does not match any explicitly selected API in this repository. Container Apps
uses managed Key Vault secret references; deployment and migration scripts read
secrets through Azure CLI. Keep Azure CLI current, and check other clients
separately because management and secret-access APIs have independent versions.

### Local Compilation

Use a recent Bicep release with the target resource schemas. Compilation was
validated with Bicep `0.48.1`; older releases such as `0.39.26` report `BCP081`
for Key Vault `2026-02-01`. Upgrade rather than suppressing missing-type warnings:

```bash
az bicep upgrade
az bicep build --file infra/main.bicep
az bicep build --file infra/modules/postgresql.bicep
az bicep build --file infra/modules/keyvault.bicep
```

These commands compile locally and regenerate ignored JSON; they do not deploy
or require database credentials. Do not edit or commit the generated files.

### Before Deploying an API Update

1. Select the intended Azure subscription and use the existing environment's
   resource group and parameter file. Preserve the environment's current suffixes,
   resource names and settings.
2. Provide the required environment variables through your existing secure
   deployment process, including `BACKEND_IMAGE` as a full ACR digest reference
   and `BACKEND_REVISION_SUFFIX` as a unique suffix containing the source SHA.
   Do not substitute validation-only credentials in a real deployment.
3. Run a what-if for development first:

   ```bash
   az deployment group what-if \
     --resource-group "<existing-development-resource-group>" \
     --template-file infra/main.bicep \
     --parameters infra/parameters/main.dev.bicepparam
   ```

4. Review the result for unintended replacements, deletions, permission changes
   or network changes. Stop and investigate any such changes before deployment.
5. After an approved development deployment, verify database connectivity,
   recipe reads, managed secret access and migrations. Repeat what-if with the
   existing production resource group and `main.prod.bicepparam` before an
   approved production rollout.

Local compilation alone does not confirm Azure provider acceptance or runtime
health. No live what-if or rollout is implied by these instructions.

References:

- [PostgreSQL API lifecycle](https://learn.microsoft.com/en-us/rest/api/postgresql/preview-api-lifecycle)
- [Supported PostgreSQL APIs](https://learn.microsoft.com/en-us/azure/postgresql/flexible-server/release-notes-api)
- [Key Vault API migration and retirement guidance](https://learn.microsoft.com/en-us/azure/key-vault/general/migrate-api-version)
- [Key Vault RBAC defaults](https://learn.microsoft.com/en-us/azure/key-vault/general/access-control-default)

## Azure OpenAI Setup

PantryPilot supports Azure OpenAI as an alternative to Google Gemini for all AI features including chat, recipe extraction, embeddings, and context generation.

### Option 1: Bicep Deployment (Recommended)

The Bicep infrastructure includes Azure OpenAI provisioning with all required model deployments:

1. Enable Azure OpenAI in parameters:
   ```bash
   # In infra/parameters/main.dev.bicepparam or main.prod.bicepparam
   param deployAzureOpenAI = true
   ```

2. Deploy infrastructure:
   ```bash
   az deployment group create \
     --resource-group pantrypilot-rg \
     --template-file infra/main.bicep \
     --parameters infra/parameters/main.dev.bicepparam
   ```

3. Get the deployment outputs:
   ```bash
   az deployment group show \
     --resource-group pantrypilot-rg \
     --name main \
     --query properties.outputs
   ```

### Option 2: Manual Azure CLI

1. Create Azure OpenAI resource:
   ```bash
   az cognitiveservices account create \
     --name pantrypilot-openai \
     --resource-group pantrypilot-rg \
     --kind OpenAI \
     --sku S0 \
     --location eastus
   ```

2. Deploy required models:
   ```bash
   # Chat/completion model (gpt-4o-mini)
   az cognitiveservices account deployment create \
     --name pantrypilot-openai \
     --resource-group pantrypilot-rg \
     --deployment-name gpt-4o-mini \
     --model-name gpt-4o-mini \
     --model-version "2024-07-18" \
     --model-format OpenAI \
     --sku-capacity 10 \
     --sku-name Standard

   # Multimodal model for image extraction (gpt-4o)
   az cognitiveservices account deployment create \
     --name pantrypilot-openai \
     --resource-group pantrypilot-rg \
     --deployment-name gpt-4o \
     --model-name gpt-4o \
     --model-version "2024-08-06" \
     --model-format OpenAI \
     --sku-capacity 5 \
     --sku-name Standard

   # Embedding model for semantic search
   az cognitiveservices account deployment create \
     --name pantrypilot-openai \
     --resource-group pantrypilot-rg \
     --deployment-name text-embedding-3-small \
     --model-name text-embedding-3-small \
     --model-version "1" \
     --model-format OpenAI \
     --sku-capacity 50 \
     --sku-name Standard
   ```

3. Get endpoint and API key:
   ```bash
   # Endpoint
   az cognitiveservices account show \
     --name pantrypilot-openai \
     --resource-group pantrypilot-rg \
     --query properties.endpoint -o tsv

   # API Key
   az cognitiveservices account keys list \
     --name pantrypilot-openai \
     --resource-group pantrypilot-rg \
     --query key1 -o tsv
   ```

### Configure Environment

Add to your `.env.dev` or `.env.prod`:

```bash
LLM_PROVIDER=azure_openai
AZURE_OPENAI_ENDPOINT=https://your-resource.openai.azure.com/
AZURE_OPENAI_API_KEY=your-api-key
AZURE_OPENAI_API_VERSION=2024-10-01-preview

# Model deployments (Azure OpenAI deployment names)
CHAT_MODEL=gpt-4o-mini                    # Chat, recipe extraction, titles
TEXT_MODEL=gpt-4o-mini                    # Text-only generation
MULTIMODAL_MODEL=gpt-4o                   # Image-based recipe extraction
EMBEDDING_MODEL=text-embedding-3-small    # Semantic search
```

### Verify Configuration

Start the backend and check logs for:
```
INFO: Using Azure OpenAI chat model: gpt-4o-mini
INFO: Using Azure OpenAI for embeddings: text-embedding-3-small
INFO: Using Azure OpenAI text model: gpt-4o-mini
```

### Optional direct OpenAI chat experiment

For local development, add the following to `.env.dev` at the repository root:

```bash
CHAT_PROVIDER_OVERRIDE=openai
OPENAI_API_KEY=your-openai-api-key
OPENAI_CHAT_MODEL=gpt-6-luna
OPENAI_CHAT_REASONING_EFFORT=low
```

Use an OpenAI API key with model access and billing enabled; keep it in the
untracked environment file or a secret store, never in source control. Restart
alone does not pick up changes to `.env.dev`, because Docker Compose sets the
environment only when it creates the container. After changing these settings,
recreate the backend:

```bash
docker compose --env-file .env.dev -f docker-compose.yml -f docker-compose.dev.yml \
  up -d --force-recreate backend
```

Direct chat sends conversation history and context to OpenAI and incurs API
charges. Reasoning effort accepts `none`, `low`, `medium`, `high`, or `xhigh`;
choose a value supported by the model. The Responses API is used for chat only.
Keep the existing provider, model, and credentials configured for extraction,
titles, recipe context, and embeddings; no migration or re-embedding is needed.

For a backend started directly from `apps/backend`, pass
`--env-file ../../.env.dev` to `uv run` so it reads the same file, and stop and
start that process after changing it.

For Azure dev or production deployments through GitHub Actions:

1. Add `OPENAI_API_KEY` as a secret in the GitHub `dev` or `prod` environment.
2. Set that environment's `CHAT_PROVIDER_OVERRIDE` variable to `openai`.
   Optionally set `OPENAI_CHAT_MODEL` and `OPENAI_CHAT_REASONING_EFFORT`; they
   default to `gpt-6-luna` and `low`.
3. Run **Deploy to Dev** or **Deploy to Prod**. The workflow writes the secret
   to Key Vault and configures the backend's managed-identity secret reference.
   The workflow rejects an enabled override without a key, or with an invalid
   reasoning effort, before migrations. While the override is disabled, an
   invalid `OPENAI_CHAT_REASONING_EFFORT` can't block deployment or backend
   startup; a blank value defaults to `low`.

The override is disabled by default. To roll back locally, remove
`CHAT_PROVIDER_OVERRIDE` from `.env.dev` and recreate the backend container with
the `--force-recreate` command above (a plain `docker compose restart` keeps the
old value and continues sending chat to OpenAI). For Azure, clear the GitHub
environment variable and redeploy to that environment. The selected provider
applies to all turns after the backend is recreated, including existing
conversations whose history is replayed to that provider. Disabling the override
removes only the `OPENAI_*` environment settings; while the `OPENAI_API_KEY`
GitHub secret remains, the Container App secret and Key Vault secret are kept,
because Container Apps cannot delete a secret that the active revision still
references. To remove the key entirely, delete the GitHub secret after the
rollback deployment has finished and redeploy again; the Key Vault secret
remains until explicitly rotated or deleted. Missing or rejected credentials
and model access errors are reported rather than falling back.

Development Docker builds can use local package registries without changing CI
or production defaults. Set `UV_DEFAULT_INDEX` and `NPM_CONFIG_REGISTRY` in the
root `.env.dev` to the appropriate proxy URLs. The backend explicitly syncs using
a temporary proxy lock inside the container, leaving the repository lockfile
unchanged. Container-side Make targets (migrations, `check-migrations`, dev user
creation, embedding backfills) run through `apps/backend/scripts/uv-run.sh`, which
skips the sync whenever a proxy is configured, so those commands don't rewrite
`uv.lock` either. They reuse the virtual environment the backend synced at startup,
so after changing dependencies, start or recreate the backend before running them.
