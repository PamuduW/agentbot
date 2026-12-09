# Azure read MCP

`azure_read` lets agents read Azure resources: a storage account's firewall
rules and containers, an ACR's tier, an AKS cluster's power state,
subscription and subnets, a VM's power state, and more. With an AKS token it
also reads a cluster's pods, nodes, deployments and events.
`azure_devops_read` reads Azure DevOps: repositories, pull requests,
pipelines, builds and work items. Neither can change anything. Agents never
see the access tokens.

## How it works

1. You get access tokens (always Azure Resource Manager; AKS and Azure DevOps
   when you want them) and start the **broker** with them, from your own
   terminal.
2. The broker marks itself non-dumpable, so no other process of your user can
   trace it or read its memory or environment. It keeps the token in memory
   only: never in a file, an argument, an environment variable or a report.
3. It listens on `$XDG_RUNTIME_DIR/agentbot/azure.sock` (mode 600, only
   processes of your own user may connect) and sends only the fixed reads
   below, each to its own host: `management.azure.com`, the cluster's
   `*.azmk8s.io` API server, or `dev.azure.com/<organization>`.
4. The `agentbot_azure_read` and `agentbot_azure_devops_read` MCP servers in
   each client forward calls to the broker. They hold no token. With no broker
   running they still start and every call says Azure is locked.
5. The broker exits a minute before the first token expires (Azure access
   tokens normally last 60 to 90 minutes), or at once on `agentbot azure lock`.

## Unlock

Close agent sessions first, or use Azure Cloud Shell, because a signed-in
Azure CLI keeps a sign-in cache that an agent could copy.

```bash
az login
az account get-access-token --resource https://management.azure.com/ --query accessToken -o tsv \
  | agentbot azure unlock --stdin
az logout
```

To add AKS and Azure DevOps reads, mint all three tokens in one go:

```bash
az login
for resource in https://management.azure.com/ \
    6dae42f8-4368-4678-94ff-3960e28e3630 \
    499b84ac-1321-427f-aa17-267ca6975798; do
  az account get-access-token --resource "$resource" --query accessToken -o tsv
done | agentbot azure unlock --stdin --devops-org <organization>
az logout
```

`6dae42f8-…` is the AKS server application (the audience of every AKS
Microsoft Entra token); `499b84ac-…` is Azure DevOps. Leave out either line
you don't need; `--devops-org` goes with the Azure DevOps token.

From Azure Cloud Shell in the browser, run the `get-access-token` commands
there, copy each token, then run `agentbot azure unlock` locally: it asks for
each token with hidden input (press Enter on an empty prompt to finish).
Nothing is signed in on the laptop at all.

`unlock` checks the tokens before starting the broker: each must be for one of
the three services, all from one tenant, none expiring within a minute, and
an AKS token needs the ARM token beside it. It prints the services, the
tenant, a masked account name and the expiry time. It also refuses to run
when the Agentbot checkout has local changes or sits on a commit no remote
branch contains, so an edited copy of Agentbot cannot receive the token.

```bash
agentbot azure status   # unlocked until when, or locked
agentbot azure lock     # stop the broker now
```

`agentbot mcp status` shows `azure_read` and `azure_devops_read` as locked
(info) or unlocked.

## Azure Resource Manager tools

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

## AKS tools

Each takes `cluster_id`, the managed cluster's resource ID.

| Tool | Reads |
|---|---|
| `aks_namespaces` | Namespaces |
| `aks_nodes` | Nodes, with conditions and capacity |
| `aks_pods` | Pods: by default a summary of phase, ready containers, restarts, waiting reason (such as `CrashLoopBackOff`) and node |
| `aks_deployments` | Deployments and their replica status |
| `aks_events` | Recent events, optionally for one object |

To find the API server, the broker asks Azure for the cluster's user
credential (`listClusterUserCredential`, a POST it makes itself and no tool
can ask for). It keeps only the server address, which must be an
`*.azmk8s.io` host, and the CA certificate, which becomes the only CA the
connection trusts; the rest of the credential is dropped at once. Requests
then carry the AKS token, so Kubernetes RBAC applies as it does for
`kubectl`.

The cluster needs Microsoft Entra integration, and the laptop must reach its
API server: a private cluster needs the network path `kubectl` would use.
Secrets and ConfigMaps are never read, and exec, logs, port-forward and proxy
do not exist. Container `env` values, the
`kubectl.kubernetes.io/last-applied-configuration` annotation (a copy of the
whole manifest) and `managedFields` are removed from results.

## Azure DevOps tools

All are in the organization named at unlock; `project` and `repository` take
a name or ID.

| Tool | Reads |
|---|---|
| `devops_projects` | Projects |
| `devops_repositories` | Git repositories in a project |
| `devops_file` | One file at a branch |
| `devops_tree` | A folder, one level or recursively |
| `devops_commits` | Recent commits, optionally on one branch |
| `devops_pull_requests` | Pull requests by status, in a project or repository |
| `devops_pull_request` | One pull request, or its comment threads |
| `devops_pipelines` | Pipelines, or one pipeline's runs |
| `devops_builds` | Builds by definition, branch or status |
| `devops_build_log` | A build's timeline (steps, results, log IDs), or up to 5000 lines of one log |
| `devops_work_items` | Up to 200 work items by ID, with fields and links |
| `devops_wiql` | Work item IDs matching a WIQL `SELECT` query |

Microsoft also offers a remote Azure DevOps MCP server with a read-only
header. It needs each client to sign in itself, which puts a credential
within agents' reach, so the broker serves these reads instead.

## What is refused

- Any method but `GET`, except `POST` to the Resource Graph and WIQL query
  endpoints, and the broker's own credential call above.
- Any Azure DevOps organization but the one named at unlock.
- IDs outside `/subscriptions/<guid>/`, `..`, encoded slashes, query strings,
  absolute URLs, and type segments starting `list` or `regenerate`.
- Any host but `management.azure.com`, `dev.azure.com` and the cluster's own
  `*.azmk8s.io` server; redirects and returned URLs.
- Responses over 4 MiB.

Before a result leaves the broker, a non-empty string under a field named for
a password, secret, connection string or key is replaced with
`[redacted by agentbot: credential field]`.

## The remaining risk

Each token carries every right of the account that requested it, for its
service: an Azure DevOps token can push code, an AKS token can do whatever
the account's Kubernetes RBAC allows. The broker sends only the reads above,
but the protection depends on agents not obtaining a token:

| Threat | Result |
|---|---|
| An agent reads a token file | There is none. |
| An agent reads a cluster credential | It never leaves the broker. |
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

The suite covers token checks and classification, every operation's request
for all three services, each refused path form, the broker's final
host-and-method check, Kubernetes redaction and the pod summary, broker
responses against a fake transport (including the cluster CA flow), a real
socket round trip, the install check, and a started broker's protected
`/proc` entries.
Live acceptance runs on a machine with a real token (see the workspace plan).
