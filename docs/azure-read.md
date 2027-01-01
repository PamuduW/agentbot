# Azure read MCP

`azure_read` lets agents read Azure resources: a storage account's firewall
rules and containers, an ACR's tier, an AKS cluster's power state,
subscription and subnets, a VM's power state, and more.
`azure_devops_read` reads Azure DevOps in every organization and project your
account can see: repositories, pull requests, pipelines and builds. Neither
can change anything. Agents never see the access tokens.

A third entry, `azure_aks_read`, reads inside AKS clusters (pods, nodes,
deployments, events). It is **off by default**; see
[AKS cluster reads](#aks-cluster-reads-off-by-default).

## How it works

1. You get access tokens (Azure Resource Manager, and Azure DevOps when you
   want it) and start the **broker** with them, from your own terminal.
2. The broker marks itself non-dumpable, so no other process of your user can
   trace it or read its memory or environment. It keeps the token in memory
   only: never in a file, an argument, an environment variable or a report.
3. With an Azure DevOps token, it first lists the organizations your account
   belongs to (see [Azure DevOps tools](#azure-devops-tools)).
   A Mac cannot hide a process that way; see [On a Mac](#on-a-mac).
4. It listens on `$XDG_RUNTIME_DIR/agentbot/azure.sock` (mode 600, only
   processes of your own user may connect) and sends only the fixed reads
   below, each to its own host: `management.azure.com` or
   `dev.azure.com/<organization>`.
5. The `agentbot_azure_read` and `agentbot_azure_devops_read` MCP servers in
   each client forward calls to the broker. They hold no token. With no broker
   running they still start and every call says Azure is locked.
6. The broker exits a minute before the first token expires (Azure access
   tokens normally last 60 to 90 minutes), or at once on `agentbot azure lock`.

## Unlock

Close agent sessions first, or use Azure Cloud Shell, because a signed-in
Azure CLI keeps a sign-in cache that an agent could copy.

```bash
az login
for resource in https://management.azure.com/ \
    499b84ac-1321-427f-aa17-267ca6975798; do
  az account get-access-token --resource "$resource" --query accessToken -o tsv
done | agentbot azure unlock --stdin
az logout
```

`https://management.azure.com/` is Azure Resource Manager; `499b84ac-…` is
Azure DevOps's fixed application ID, the same in every tenant. Each token
works for its own service only. For Azure Resource Manager alone, leave out
the second line.

From Azure Cloud Shell in the browser, run the `get-access-token` commands
there, copy each token, then run `agentbot azure unlock` locally: it asks for
each token with hidden input (press Enter on an empty prompt to finish).
Nothing is signed in on the laptop at all.

`unlock` checks the tokens before starting the broker: each must be for one of
the services, all from one tenant, none expiring within a minute. It prints
the services, the Azure DevOps organizations it found, the tenant, a masked
account name and the expiry time. It also refuses to run when the Agentbot
checkout has local changes or sits on a commit no remote branch contains, so
an edited copy of Agentbot cannot receive the token.

```bash
agentbot azure status   # unlocked until when, or locked
agentbot azure lock     # stop the broker now
```

`agentbot mcp status` shows each Azure entry as locked (info), unlocked, or
unlocked without the token it needs.

## On a Mac

macOS has no equivalent of a non-dumpable process, but it lets nobody except
root open a process of another user. So there the broker is a small service
that runs under a hidden account of its own, `_agentbot_azure`. Set it up once,
with an administrator's password:

```bash
agentbot azure setup    # again after an update, when `azure status` says so
agentbot azure remove   # the service, its files and its account
```

Setup copies the broker and its Python packages to
`/Library/Application Support/Agentbot/azure-<your user number>`, where only root can
change them, and registers the service with the system. It refuses a checkout
that `unlock` would refuse. After that, `unlock`, `lock` and `status` work as
above and need no administrator. The system starts the service when something
connects to `/var/run/agentbot-azure-<your user number>.sock`, which only your user can
open. The service answers only you, and exits on `lock`, before the token
expires, or after 30 seconds without a token.

Two differences remain. The service uses the Python that Agentbot uses, such as
Homebrew's, which belongs to you: a program of yours that changed that Python
could reach the next token, as one that changes Agentbot's `.venv` could on
Linux. And `agentbot azure unlock` itself holds the token for a moment under
your account; to read it there, a program needs a debugger, which macOS asks an
administrator to allow. The service uses the system's proxy settings, not proxy
variables from your shell.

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

AKS power state, subscription and subnets come from here, with the Resource
Manager token; they do not need `azure_aks_read`.

When `api_version` is omitted, the broker uses the newest stable version the
resource provider lists, falling back to the nearest parent type for a child
such as `instanceView`.

## Azure DevOps tools

At unlock the broker lists the organizations your account belongs to, with
two reads it makes itself on `app.vssps.visualstudio.com` (the signed-in
profile, then the organizations it is a member of). No tool can reach that
host. To limit Azure DevOps to particular organizations instead, or if that
listing fails, name them:

```bash
... | agentbot azure unlock --stdin --devops-org contoso --devops-org fabrikam
```

Every tool except `devops_organizations` takes an optional `organization`.
It may be left out when there is only one; otherwise the call must name one,
and the broker refuses any organization not on the list. `project` and
`repository` take a name or ID. An organization with no projects you can see
just returns an empty list.

| Tool | Reads |
|---|---|
| `devops_organizations` | The organizations found at unlock (no request) |
| `devops_projects` | Projects you can see in an organization |
| `devops_repositories` | Git repositories in a project |
| `devops_file` | One file at a branch |
| `devops_tree` | A folder, one level or recursively |
| `devops_commits` | Recent commits, optionally on one branch |
| `devops_pull_requests` | Pull requests by status, in a project or repository |
| `devops_pull_request` | One pull request, or its comment threads |
| `devops_pipelines` | Pipelines, or one pipeline's runs |
| `devops_builds` | Builds by definition, branch or status |
| `devops_build_log` | A build's timeline (steps, results, log IDs), or up to 5000 lines of one log |

Work items are not read. `devops_work_items` and `devops_wiql` were removed on
2026-12-09 because Azure Boards is not used. Adding them back means restoring
the two operations and the one `POST` exception the broker allowed for
`/{organization}/{project}/_apis/wit/wiql`; a WIQL query only reads, but it is
a `POST`.

Microsoft also offers a remote Azure DevOps MCP server with a read-only
header. It needs each client to sign in itself, which puts a credential
within agents' reach, so the broker serves these reads instead.

## AKS cluster reads (off by default)

`azure_aks_read` reads inside a cluster. Each tool takes `cluster_id`, the
managed cluster's resource ID.

| Tool | Reads |
|---|---|
| `aks_namespaces` | Namespaces |
| `aks_nodes` | Nodes, with conditions and capacity |
| `aks_pods` | Pods: by default a summary of phase, ready containers, restarts, waiting reason (such as `CrashLoopBackOff`) and node |
| `aks_deployments` | Deployments and their replica status |
| `aks_events` | Recent events, optionally for one object |

**Why it is off.** It was not needed when Azure access was set up
(2026-12-09), and the cluster API servers may only be reachable over VPN. Its
catalog entry is `opt_in`: install and update never register it, so its tools
cost no context and cannot be tried by mistake. The code and tests stay.

**To turn it on:**

1. Unlock with the AKS token as well; `6dae42f8-…` is the AKS server
   application, the audience of every AKS Microsoft Entra token:

   ```bash
   az login
   for resource in https://management.azure.com/ \
       6dae42f8-4368-4678-94ff-3960e28e3630 \
       499b84ac-1321-427f-aa17-267ca6975798; do
     az account get-access-token --resource "$resource" --query accessToken -o tsv
   done | agentbot azure unlock --stdin
   az logout
   ```

2. Register the entry once on each machine, then restart the clients:

   ```bash
   agentbot mcp setup --select azure_aks_read --targets claude codex cursor --yes
   ```

An AKS token needs the Resource Manager token beside it. Without an AKS token
every call answers that AKS is not unlocked, and nothing is sent.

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

## What is refused

- Any method but `GET`, except `POST` to the Resource Graph query endpoint and
  the broker's own AKS credential call above. Azure DevOps is `GET` only.
- Any Azure DevOps organization the account does not belong to, or that
  `--devops-org` did not name.
- IDs outside `/subscriptions/<guid>/`, `..`, encoded slashes, query strings,
  absolute URLs, and type segments starting `list` or `regenerate`.
- Any host but `management.azure.com`, `dev.azure.com`, the cluster's own
  `*.azmk8s.io` server and, for the two organization reads at unlock only,
  `app.vssps.visualstudio.com`; redirects and returned URLs.
- Responses over 4 MiB.

Before a result leaves the broker, a non-empty string under a field named for
a password, secret, connection string or key is replaced with
`[redacted by agentbot: credential field]`.

## The remaining risk

Each token carries every right of the account that requested it, for its
service: an Azure DevOps token can push code in any of the account's
organizations, an AKS token can do whatever the account's Kubernetes RBAC
allows. The broker sends only the reads above, but the protection depends on
agents not obtaining a token:

| Threat | Result |
|---|---|
| An agent reads a token file | There is none. |
| An agent reads a cluster credential | It never leaves the broker. |
| An agent reads the broker's memory or environment | Blocked: non-dumpable, not the agent's child, token not in its environment. On a Mac: a process of another user. |
| An agent reads the memory of `agentbot azure unlock` | Blocked on Linux: it is non-dumpable before it reads a token. On a Mac: see [On a Mac](#on-a-mac). |
| An agent asks the broker for a write | Refused: no such operation exists. |
| An agent kills the broker or fakes the socket | Denial of service only; a fake broker has no token. |
| An agent copies the az sign-in cache while you are signed in | Possible during that window; unlock with no agent running, or use Cloud Shell. |
| An agent edits Agentbot so the next unlock leaks the token | Reduced: unlock refuses local changes and unpublished commits. A deliberate, disguised change is not caught. |
| An agent with root (`sudo`) | Not protected. Check that `sudo -n true` fails. |

A mistaken read can bring data from any organization or project the account
can see into an agent's context; it cannot change anything there.

A Reader-only identity removes the risk; the broker needs no change for it.

## Validation

```bash
python3 -m unittest tests.test_azure_read -v
```

The suite covers token checks and classification, every operation's request
for all three services, each refused path form, organization discovery and
the per-call organization check, the broker's final host-and-method check,
Kubernetes redaction and the pod summary, broker responses against a fake
transport (including the cluster CA flow), a real socket round trip, the
install check, the opt-in AKS entry, and a started broker's protected
`/proc` entries. `tests/native/azure_service.sh` sets the Mac service up on a
GitHub runner, tries to reach its memory as the owner, and removes it again.
Live acceptance runs on a machine with a real token (see the workspace plan).
