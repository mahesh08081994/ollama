# Deploying to Azure

## What you need

- An Azure subscription, the Azure CLI, and `azd`
- Docker, for building the images
- A Claude credential: either a subscription token from `claude setup-token`,
  or an Anthropic API key

## Deploy

```bash
cd jobpilot
azd auth login
azd up
```

`azd` prompts for an environment name, a region and the Postgres password,
then provisions and deploys. First run takes about ten minutes, most of it
Postgres.

### Then set the Claude credential

It is deliberately not in any template, parameter file or deployment log:

```bash
# subscription mode: generate the token on your own machine first
claude setup-token

az keyvault secret set \
  --vault-name <AZURE_KEY_VAULT_NAME from the azd output> \
  --name claude-credential \
  --value '<the token, or your API key>'

az containerapp revision restart -n jobpilot-api -g <resource group>
az containerapp revision restart -n jobpilot-worker -g <resource group>
```

Check it:

```bash
curl https://<api fqdn>/api/status/claude
```

That endpoint makes a real call, so it costs a few tokens. `/api/status` is
free and shows the mode, the model and the remaining budget.

## Sign-in

By default there is no authentication, and `REQUIRE_AUTH` follows that — the
API would lock everyone out otherwise. **Anyone with the URL is you.** That is
acceptable only while you are the only person who knows it.

To add Entra ID sign-in:

```bash
az ad app create --display-name jobpilot --sign-in-audience AzureADMyOrg
azd env set AUTH_CLIENT_ID <appId>
azd up
```

Container Apps then validates the token itself and passes the signed-in
principal to the API in a header. The API never handles a token, and with
`REQUIRE_AUTH=true` a request arriving with no principal is rejected rather
than falling back to the owner account.

## Configuration

Set with `azd env set NAME value`, then `azd up`.

| Setting | Default | Notes |
|---|---|---|
| `CLAUDE_GATEWAY_MODE` | `cli` | `cli` for the subscription, `api` for a key. See LIMITS.md |
| `CLAUDE_MODEL` | `claude-opus-5-5` | Per-agent overrides in `config.py` |
| `APPLY_DRY_RUN_ONLY` | `true` | Fill and screenshot, never submit. Leave on until you trust it |
| `COMPANY_BOARDS` | empty | e.g. `greenhouse:stripe,lever:netflix,ashby:ramp` |
| `AUTH_CLIENT_ID` | empty | Entra app registration; empty means no sign-in |

Without `COMPANY_BOARDS` or an aggregator credential, discovery still runs
against the credential-free sources (Remotive, Arbeitnow, Himalayas, Jobicy,
The Muse). The Start button explains what is configured and what is not.

## What it costs

Roughly, for one person, in a cheap region:

| Resource | Monthly |
|---|---|
| Postgres Flexible Server, B1ms | ~$13 |
| Container Apps — API always on | ~$10 |
| Container Apps — worker and web, scale to zero | ~$1–3 |
| Container Registry, Basic | ~$5 |
| Storage, Key Vault, Log Analytics | ~$2 |
| **Total** | **~$30–35** |

Plus Claude: nothing beyond your Pro subscription in `cli` mode, or per-token
in `api` mode.

To cut it: stop the Postgres server when you are not using it (`az postgres
flexible-server stop`), and set the API's `minReplicas` to 0 if you can live
with a cold start losing an in-flight SSE stream.

## Hardening

The template leaves two things open for a single-user deployment. Close them
if anyone else will use it:

- **Postgres accepts connections from Azure services** (`0.0.0.0` firewall
  rule), because Container Apps egress IPs are not fixed. The fix is to put
  the Container Apps environment and the server on the same VNet with a
  private endpoint, then delete that rule from `modules/postgres.bicep`.
- **Ingress CORS allows any origin** on the API, which is convenient while the
  web app's URL is not yet known. Narrow `allowedOrigins` to the web app's
  FQDN once it is.

## Operating it

```bash
# logs
az containerapp logs show -n jobpilot-worker -g <rg> --follow

# is anything stuck?
curl https://<api fqdn>/api/status        # queue depth, budget, counts

# force a worker restart
az containerapp revision restart -n jobpilot-worker -g <rg>
```

If a run appears stuck, it will not stay that way: a run in a working state
with no live worker lease is swept and marked finished the next time its
section is polled, with a message saying it is safe to start again. Nothing is
left half-applied, because every change waits for your approval first.

## Updating

```bash
azd deploy api      # one service
azd up              # infrastructure and all three
```

The schema is applied on API startup and every statement is idempotent, so a
deploy that adds a column needs no migration step.
