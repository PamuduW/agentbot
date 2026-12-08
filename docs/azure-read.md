# Azure read MCP

`azure_read` lets agents read Azure resources: a storage account's firewall
rules and containers, an ACR's tier, an AKS cluster's power state,
subscription and subnets, a VM's power state, and more. It cannot change
anything. Agents never see the access token.

## How it works

1. You get an Azure Resource Manager access token and start the **broker**
   with it, from your own terminal.
2. The broker marks itself non-dumpable, so no other process of your user can
   trace it or read its memory or environment. It keeps the token in memory
   only: never in a file, an argument, an environment variable or a report.
3. It listens on `$XDG_RUNTIME_DIR/agentbot/azure.sock` (mode 600, only
   processes of your own user may connect) and sends only the ten fixed reads
   below to `https://management.azure.com`.
4. The `agentbot_azure_read` MCP server in each client forwards calls to the
   broker. It holds no token. With no broker running it still starts and
   every call says Azure is locked.
5. The broker exits a minute before the token expires (Azure access tokens
   normally last 60 to 90 minutes), or at once on `agentbot azure lock`.

## Unlock

Close agent sessions first, or use Azure Cloud Shell, because a signed-in
Azure CLI keeps a sign-in cache that an agent could copy.

```bash
az login
az account get-access-token --resource https://management.azure.com/ --query accessToken -o tsv \
  | agentbot azure unlock --stdin
az logout
```

From Azure Cloud Shell in the browser, run the middle command without the
pipe, copy the token, then run `agentbot azure unlock` locally: it asks for
the token with hidden input. Nothing is signed in on the laptop at all.

`unlock` checks the token before starting the broker: it must be for Azure
Resource Manager, carry a tenant, and not expire within a minute. It prints
the tenant, a masked account name and the expiry time. It also refuses to run
when the Agentbot checkout has local changes or sits on a commit no remote
branch contains, so an edited copy of Agentbot cannot receive the token.

```bash
agentbot azure status   # unlocked until when, or locked
agentbot azure lock     # stop the broker now
```

`agentbot mcp status` shows `azure_read` as locked (info) or unlocked.

## Tools

| Tool | Reads |
|---|---|
| `azure_subscriptions` | Subscriptions the account can read |
| `azure_resource_groups` | Resource groups in a subscription |
| `azure_resources` | Resources in a subscription or group, filtered by type, name or one tag |
| `azure_resource_get` | One resource, or one read-only child path, by ID |
| `azure_resource_graph_query` | A Resource Graph KQL query across subscriptions |
| `azure_activity_log` | Management events for the last 1 to 168 hours |
| `azure_role_assignments` | Role assignments at a scope |
| `azure_advisor_recommendations` | Advisor recommendations |
| `azure_resource_health` | Current availability status |
| `azure_metrics` | Metric definitions, or named metrics over a window |

Examples for `azure_resource_get`:

| Question | Resource ID and child path | Field |
|---|---|---|
| Storage firewall | storage account | `properties.networkAcls` |
| Storage containers | storage account, `blobServices/default/containers` | `value[].name` |
| ACR tier | registry | `sku.name` |
| AKS running or stopped, subnets | managed cluster | `properties.powerState`, `agentPoolProfiles[].vnetSubnetID` |
| VM running or stopped | virtual machine, `instanceView` | `statuses[]` `PowerState/...` |

When `api_version` is omitted, the broker uses the newest stable version the
resource provider lists, falling back to the nearest parent type for a child
such as `instanceView`.

## What is refused

- Any method but `GET`, except `POST` to the Resource Graph query endpoint.
- IDs outside `/subscriptions/<guid>/`, `..`, encoded slashes, query strings,
  absolute URLs, and type segments starting `list` or `regenerate`.
- Any host but `management.azure.com`, redirects and returned URLs.
- Responses over 4 MiB.

Before a result leaves the broker, a non-empty string under a field named for
a password, secret, connection string or key is replaced with
`[redacted by agentbot: credential field]`.

## The remaining risk

The token carries every Azure right of the account that requested it. The
broker sends only the reads above, but if the account can change resources,
the token can too, and the protection depends on agents not obtaining it:

| Threat | Result |
|---|---|
| An agent reads a token file | There is none. |
| An agent reads the broker's memory or environment | Blocked: non-dumpable, not the agent's child, token not in its environment. |
| An agent asks the broker for a write | Refused: no such operation exists. |
| An agent kills the broker or fakes the socket | Denial of service only; a fake broker has no token. |
| An agent copies the az sign-in cache while you are signed in | Possible during that window; unlock with no agent running, or use Cloud Shell. |
| An agent edits Agentbot so the next unlock leaks the token | Reduced: unlock refuses local changes and unpublished commits. A deliberate, disguised change is not caught. |
| An agent with root (`sudo`) | Not protected. Check that `sudo -n true` fails. |

A Reader-only identity removes the risk; the broker needs no change for it.

## Validation

```bash
python3 -m unittest tests.test_azure_read -v
```

The suite covers token checks, every operation's request, each refused path
form, broker responses against a fake Azure transport, a real socket round
trip, the install check, and a started broker's protected `/proc` entries.
Live acceptance runs on a machine with a real token (see the workspace plan).
