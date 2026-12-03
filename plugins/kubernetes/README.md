# Kubernetes sidebar

Open the Kubernetes panel to list the pods of one context and namespace
from this machine's kubeconfig. Pick a pod to open a shell in it, follow
its logs, or read its `describe` or YAML in a terminal split. The plugin
only reads: nothing it offers changes the cluster or your kubeconfig.

## Requirements

- [uv](https://docs.astral.sh/uv/) on `PATH`. Tern starts the plugin with
  `uv run --script main.py`. The first start downloads the plugin's
  Python packages (the official `kubernetes` client and what it needs)
  from PyPI, pinned with their hashes in `main.py.lock`; later starts use
  uv's cache. uv also fetches a Python 3.10+ if none is installed.
- `kubectl` on `PATH`, for the splits.
- A kubeconfig: `KUBECONFIG` as Tern sees it, else `~/.kube/config`.

## Install

1. In **Settings → Plugins → Get new**, install **Kubernetes**. Without
   the registry, click **Open plugins folder** on the Plugins tab and
   copy this whole `kubernetes` folder there. Then enable it.
2. Grant **Read pane and SSH connection details** (`pane_info`) and
   **Request opening terminal tabs or splits** (`open_tab`). The plugin
   uses the first only because a split opens beside the active terminal;
   it shows the same clusters for every pane, SSH panes included.
3. Open **Kubernetes** in the sidebar.

## Using it

The header names the context and namespace everything below belongs to.
The panel starts on the kubeconfig's current context and that context's
namespace, or `default`.

- **Context** lists the kubeconfig's contexts. Choosing one changes the
  panel only; it never runs `kubectl config use-context`.
- **Namespace** lists the cluster's namespaces. If you may not list
  them, type the namespace's name into the field.
- The field above the pods filters them by a part of their name. Up to
  200 pods are shown.
- **Refresh** asks the cluster again. There is no background polling, and
  switching panes asks nothing.

Select a pod for its status, node, IP and containers, then:

- **Shell** runs `kubectl exec -it … -- /bin/sh` (`cmd.exe` for a Windows
  pod). Type another executable into the field if the image has no
  `/bin/sh`.
- **Follow logs** shows the last 100 lines and follows.
- **Describe** and **YAML** print once. YAML includes the environment
  variables written in the pod's spec.

A pod with several containers lists them for Shell and Follow logs. Each
action shows its whole command on a button; clicking that button opens
the split. Every command names its context and namespace
(`--context=… --namespace=…`), so switching kubectl's context in a
terminal can't redirect a command the panel shows.

## Logging in

A kubeconfig that logs in through a helper (`aws`, `gke-gcloud-auth-plugin`,
`kubelogin`) runs that helper for each query. A helper that waits for a
browser or a prompt can't answer here: the panel gives up after 12
seconds. Run any `kubectl` command in a terminal to log in, then
**Refresh**.
