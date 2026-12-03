# /// script
# requires-python = ">=3.10"
# dependencies = ["kubernetes==37.0.3"]
# ///
"""Pods of one Kubernetes context and namespace for Tern's sidebar.

Tern's spec 0026 pins the behavior. The plugin only reads: it lists through
the cluster's API, and everything else is a `kubectl` command on a button
that the user clicks to run in a terminal split.
"""

import json
import os
import re
import sys
import threading
import unicodedata

PANEL = "pods"
SHOWN = 200
TIMEOUT = 12
# What Kubernetes accepts as the name of a namespace, pod or container.
NAME = re.compile(r"[a-z0-9]([-a-z0-9.]{0,251}[a-z0-9])?")
ACTIONS = {"shell": "Shell", "logs": "Follow logs", "describe": "Describe", "yaml": "YAML"}
# The columns `kubectl get pods` prints, computed by the cluster.
TABLE = "application/json;as=Table;v=v1;g=meta.k8s.io,application/json"


class Failed(Exception):
    """A query that gave no result, with the HTTP status if there was one."""

    def __init__(self, message, status=None):
        super().__init__(" ".join(str(message).split())[:500])
        self.status = status


class Cluster:
    """The kubeconfig and the clusters' APIs, through the kubernetes client.

    Imported on first use: the import takes a second, and the panel is
    already showing by then.
    """

    def contexts(self):
        """The kubeconfig's contexts and the name of the current one, if any."""
        from kubernetes.config.kube_config import KUBE_CONFIG_DEFAULT_LOCATION, KubeConfigMerger

        # Not `list_kube_config_contexts`: it fails on a kubeconfig without
        # a current context, which is when the list is needed most.
        merged = KubeConfigMerger(KUBE_CONFIG_DEFAULT_LOCATION).config
        if merged is None:
            raise Failed("No kubeconfig found (KUBECONFIG, else ~/.kube/config).")
        config = merged.value
        found = []
        for node in config.get("contexts") or []:
            entry = node.value
            details = entry.get("context") or {}
            found.append({"name": entry.get("name"), "cluster": details.get("cluster"),
                          "namespace": details.get("namespace")})
        return found, config.get("current-context") or None

    def get(self, context, path, names, accept="application/json", query=()):
        """The JSON a GET of `path` on `context`'s cluster answers with."""
        from kubernetes import config
        from kubernetes.client.exceptions import ApiException

        # `persist_config=False`: a token the client renews is never
        # written back, so the kubeconfig stays as the user left it.
        api = config.new_client_from_config(context=context, persist_config=False)
        try:
            request = api.param_serialize(
                "GET", path, path_params=names, query_params=list(query),
                header_params={"Accept": accept}, auth_settings=["BearerToken"])
            response = api.call_api(*request, _request_timeout=(5, TIMEOUT - 2))
            body, status, reason = response.read(), response.status, response.reason
        except ApiException as error:
            body, status, reason = error.body, error.status, error.reason
        finally:
            api.close()
        try:
            answer = json.loads(body) if body else {}
        except ValueError:
            answer = {}
        if not 200 <= (status or 0) < 300:
            said = answer.get("message") if isinstance(answer, dict) else None
            raise Failed(f"{status} {reason}: {said}" if said else f"{status} {reason}", status)
        return answer

    def namespaces(self, context):
        answer = self.get(context, "/api/v1/namespaces", {})
        return [item["metadata"]["name"] for item in answer.get("items") or []]

    def pods(self, context, namespace):
        """Each pod's name, ready count, status, restarts and age, as kubectl shows them."""
        table = self.get(context, "/api/v1/namespaces/{namespace}/pods", {"namespace": namespace},
                         accept=TABLE, query=[("includeObject", "None")])
        if table.get("kind") != "Table":
            raise Failed("The cluster didn't answer with a table of pods.")
        columns = [str(column.get("name", "")).lower() for column in table.get("columnDefinitions") or []]
        pods = []
        for row in table.get("rows") or []:
            cells = dict(zip(columns, row.get("cells") or []))
            pods.append({key: str(cells.get(key, "")) for key in ("name", "ready", "status", "restarts", "age")})
        return pods

    def pod(self, context, namespace, name):
        return self.get(context, "/api/v1/namespaces/{namespace}/pods/{name}",
                        {"namespace": namespace, "name": name})


def bounded(job):
    """`job`'s result, given up after TIMEOUT seconds.

    The client has no timeout for a kubeconfig's login helper, and one that
    waits for a browser never returns.
    """
    outcome = []

    def run():
        try:
            outcome.append((job(), None))
        except Exception as error:  # whatever the client or a helper raises
            outcome.append((None, error))

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    thread.join(TIMEOUT)
    if not outcome:
        raise Failed(f"No answer within {TIMEOUT} seconds.")
    result, error = outcome[0]
    if isinstance(error, Failed):
        raise error
    if error is not None:
        raise Failed(error) from error
    return result


def safe_argument(value):
    """Whether Tern would show `value` on a command button (its spec 0016)."""
    return (isinstance(value, str) and 0 < len(value.encode()) <= 2048
            and all(unicodedata.category(char) not in ("Cc", "Cf") for char in value))


def valid_name(value):
    return isinstance(value, str) and NAME.fullmatch(value) is not None


def text(value):
    return {"type": "text", "text": value}


def button(ident, label):
    return {"type": "button", "id": ident, "label": label}


def command(action, context, namespace, pod, container, shell):
    """The `kubectl` argv of `action`. Context and namespace are always in
    it, as the values of their flags, so no name is read as a flag and a
    later `kubectl config use-context` can't move the command."""
    where = [f"--context={context}", f"--namespace={namespace}"]
    return {
        "shell": ["kubectl", "exec", "-it", *where, pod, f"--container={container}", "--", shell],
        "logs": ["kubectl", "logs", *where, pod, f"--container={container}", "--tail=100", "--follow"],
        "describe": ["kubectl", "describe", "pod", *where, pod],
        "yaml": ["kubectl", "get", "pod", *where, pod, "--output=yaml"],
    }[action]


def container_rows(pod):
    statuses = {status.get("name"): status for status in (pod.get("status") or {}).get("containerStatuses") or []}
    rows = []
    for container in (pod.get("spec") or {}).get("containers") or []:
        status = statuses.get(container.get("name")) or {}
        state = next(iter(status.get("state") or {}), "unknown")
        detail = f'{container.get("image")} · {state} · {status.get("restartCount", 0)} restarts'
        rows.append({"type": "row", "text": f'Container {container.get("name")}', "detail": detail[:500]})
    return rows


class Panel:
    """What the panel shows, and the thread that asks the cluster for it.

    Events change the view and never wait for a cluster: the worker draws
    the newest view, and drops a drawing the user has moved on from.
    """

    def __init__(self, sink, cluster):
        self.sink = sink
        self.cluster = cluster
        self.changed = threading.Condition()
        self.generation = 0
        self.closed = False
        # The active terminal's revision, which every drawing and split
        # button carries, and whether there is a terminal to split.
        self.revision = None
        self.terminal = False
        # Answers kept until Refresh. Replaced, not cleared, so a query
        # still under way can't fill the new one with an old answer.
        self.cache = {}
        self.choices = {}
        self.context = None
        self.namespace = None
        self.view = "pods"
        self.filter = ""
        self.pod = None
        self.action = None
        self.container = None
        self.shell = None

    def send(self, action):
        self.sink.write(json.dumps(action) + "\n")
        self.sink.flush()

    def back_to_pods(self):
        self.view, self.pod, self.action, self.container, self.shell = "pods", None, None, None, None

    def handle(self, event):
        """Takes one event: changes the view and wakes the worker."""
        name = event.get("event")
        with self.changed:
            redraw = True
            if name == "panel_target":
                self.revision = event.get("revision")
                self.terminal = bool(event.get("target"))
            elif name in ("panel_opened", "panel_closed"):
                # Opening the panel asks the cluster again. Its
                # `panel_target` follows and draws.
                self.cache = {}
                redraw = False
                if name == "panel_closed":
                    self.revision = None
                    self.generation += 1
            elif name == "panel_action":
                redraw = self.clicked(event.get("id"))
            elif name == "panel_input":
                redraw = self.typed(event.get("text", ""))
            else:
                redraw = False
            if redraw and self.revision is not None:
                self.generation += 1
                self.changed.notify()
            self.send({"action": "ready"})

    def clicked(self, ident):
        if ident == "refresh":
            self.cache = {}
        elif ident == "back":
            if self.action:
                self.action = self.container = self.shell = None
            elif self.pod:
                self.pod = None
            else:
                self.view = "pods"
        elif ident in ("contexts", "namespaces"):
            self.back_to_pods()
            self.view = ident
        elif ident in ACTIONS and self.pod:
            self.action, self.container, self.shell = ident, None, None
        elif ident in self.choices:
            kind, value = self.choices[ident]
            if kind == "context":
                self.back_to_pods()
                self.context, self.namespace, self.filter = value, None, ""
            elif kind == "namespace":
                self.back_to_pods()
                self.namespace, self.filter = value, ""
            elif kind == "pod":
                self.pod = value
            elif kind == "container":
                self.container = value
        else:
            return False
        return True

    def typed(self, value):
        value = value.strip()
        if self.action == "shell":
            if not safe_argument(value):
                return False
            self.shell = value
        elif self.view == "namespaces":
            if not valid_name(value):
                self.send({"action": "notify", "text": "That isn't a valid namespace name."})
                return False
            self.back_to_pods()
            self.namespace, self.filter = value, ""
        elif self.view == "pods" and not self.pod:
            self.filter = value
        else:
            return False
        return True

    def close(self):
        with self.changed:
            self.closed = True
            self.changed.notify()

    def work(self):
        seen = 0
        while True:
            with self.changed:
                self.changed.wait_for(lambda: self.closed or self.generation != seen)
                if self.closed:
                    return
                seen = self.generation
                state = {key: getattr(self, key) for key in (
                    "revision", "terminal", "cache", "context", "namespace", "view", "filter",
                    "pod", "action", "container", "shell")}
                state["generation"] = seen
            choices = {}
            try:
                items = self.draw(state, choices)
            except Failed as error:
                items = [self.header(state), text(str(error))]
            with self.changed:
                if self.closed or self.generation != seen:
                    continue
                self.choices = choices
                # From its first drawing on, the panel stays on the context
                # it showed, whatever the kubeconfig's current one becomes.
                if self.context is None:
                    self.context, self.namespace = state["context"], state["namespace"]
                self.show(state, items)

    def show(self, state, items):
        self.send({"action": "set_panel", "panel": PANEL, "revision": state["revision"], "items": items})

    def fetch(self, state, key, job):
        cache = state["cache"]
        if key not in cache:
            with self.changed:
                if not self.closed and self.generation == state["generation"]:
                    self.show(state, [text("Loading…")])
            cache[key] = bounded(job)
        return cache[key]

    def header(self, state):
        buttons = [{"id": "refresh", "label": "Refresh"}]
        if state["pod"] or state["view"] != "pods":
            buttons.insert(0, {"id": "back", "label": "Back"})
        if not state["context"]:
            return {"type": "row", "text": "Kubernetes", "buttons": buttons}
        detail = f'Namespace {state["namespace"]}' if state["namespace"] else None
        return {"type": "row", "text": state["context"], "detail": detail, "buttons": buttons}

    def choice(self, state, choices, row, kind, value):
        row["id"] = f'{kind}-{state["generation"]}-{len(choices)}'
        choices[row["id"]] = (kind, value)
        return row

    def draw(self, state, choices):
        """The panel's items for `state`, filling in its context and
        namespace and the `choices` its rows stand for."""
        if not state["terminal"]:
            return [text("Select a terminal and enable “Read pane and SSH connection details” in Plugins settings.")]
        contexts, current = self.fetch(state, ("contexts",), self.cluster.contexts)
        known = {entry["name"]: entry for entry in contexts if isinstance(entry.get("name"), str)}
        wanted = state["context"] or current
        if state["view"] == "contexts" or wanted not in known:
            state["context"] = wanted if wanted in known else None
            return self.draw_contexts(state, choices, known, wanted)
        state["context"] = wanted
        state["namespace"] = state["namespace"] or known[wanted].get("namespace") or "default"
        if state["view"] == "namespaces":
            return self.draw_namespaces(state, choices)
        if state["pod"]:
            return self.draw_pod(state, choices)
        return self.draw_pods(state, choices)

    def draw_contexts(self, state, choices, known, wanted):
        items = [self.header(state)]
        if wanted and wanted not in known:
            items.append(text(f"The kubeconfig has no context {wanted}."))
        items.append(text("Contexts" if known else "The kubeconfig has no contexts."))
        for name, entry in known.items():
            row = {"type": "row", "text": name[:200], "detail": f'Cluster {entry.get("cluster")}'[:500]}
            if safe_argument(name):
                self.choice(state, choices, row, "context", name)
            else:
                row["detail"] = "This name can't be shown safely in a command."
            items.append(row)
        return items

    def draw_namespaces(self, state, choices):
        items = [self.header(state), {"type": "input", "placeholder": "Namespace name (press Enter)"}]
        try:
            names = self.fetch(state, ("namespaces", state["context"]),
                               lambda: self.cluster.namespaces(state["context"]))
        except Failed as error:
            return [*items, text(f"Could not list the namespaces: {error}")]
        valid = [name for name in names if valid_name(name)]
        items.append(text("Namespaces"))
        for name in valid[:SHOWN]:
            items.append(self.choice(state, choices, {"type": "row", "text": name}, "namespace", name))
        if len(valid) > SHOWN:
            items.append(text(f"Showing {SHOWN} of {len(valid)} namespaces."))
        return items

    def draw_pods(self, state, choices):
        context, namespace, wanted = state["context"], state["namespace"], state["filter"]
        pods = self.fetch(state, ("pods", context, namespace), lambda: self.cluster.pods(context, namespace))
        placeholder = f"Filter by name (now “{wanted}”; empty clears)" if wanted else "Filter by name (press Enter)"
        items = [self.header(state), button("contexts", "Context"), button("namespaces", "Namespace"),
                 {"type": "input", "placeholder": placeholder}]
        matching = [pod for pod in pods if wanted.lower() in pod["name"].lower()]
        for pod in matching[:SHOWN]:
            row = {"type": "row", "text": pod["name"][:253],
                   "detail": f'{pod["ready"]} · {pod["status"]} · restarts {pod["restarts"]} · {pod["age"]}'[:500]}
            if valid_name(pod["name"]):
                self.choice(state, choices, row, "pod", pod)
            items.append(row)
        if len(matching) > SHOWN:
            items.append(text(f"Showing {SHOWN} of {len(matching)} pods."))
        elif not matching:
            items.append(text(f"No pods match “{wanted}”." if wanted else "No pods in this namespace."))
        return items

    def draw_pod(self, state, choices):
        context, namespace, listed = state["context"], state["namespace"], state["pod"]
        name = listed["name"]
        items = [self.header(state), text(name)]
        try:
            pod = self.fetch(state, ("pod", context, namespace, name),
                             lambda: self.cluster.pod(context, namespace, name))
        except Failed as error:
            if error.status == 404:
                return [*items, text("This pod is gone. Go back and refresh the list.")]
            raise
        spec, status = pod.get("spec") or {}, pod.get("status") or {}
        if not state["action"]:
            fields = [("Status", f'{listed["status"]} · {listed["ready"]} ready'), ("Node", spec.get("nodeName")),
                      ("Pod IP", status.get("podIP")), ("Started", status.get("startTime"))]
            return [*items, *(button(key, label) for key, label in ACTIONS.items()),
                    *({"type": "row", "text": key, "detail": str(value)[:500]} for key, value in fields if value),
                    *container_rows(pod)]

        action = state["action"]
        label = ACTIONS[action]
        container = None
        if action in ("shell", "logs"):
            containers = [entry.get("name") for entry in spec.get("containers") or [] if valid_name(entry.get("name"))]
            annotations = (pod.get("metadata") or {}).get("annotations") or {}
            default = annotations.get("kubectl.kubernetes.io/default-container")
            container = next((name for name in (state["container"], default) if name in containers),
                             containers[0] if containers else None)
            if container is None:
                return [*items, text(f"{label} unavailable: the pod reports no container.")]
            if len(containers) > 1:
                for entry in containers:
                    row = {"type": "row", "text": entry, "detail": "Selected" if entry == container else None}
                    items.append(self.choice(state, choices, row, "container", entry))
        windows = (spec.get("os") or {}).get("name") == "windows"
        shell = state["shell"] or ("cmd.exe" if windows else "/bin/sh")
        argv = command(action, context, namespace, name, container, shell)
        title = f"{label} - {name[:48]}"
        if any(not safe_argument(arg) for arg in argv) or sum(len(arg.encode()) for arg in argv) > 4096:
            return [*items, text(f"{label} unavailable: Tern can't show this command.")]
        if action == "shell":
            items.append({"type": "input", "placeholder": "Other shell executable (press Enter)"})
        elif action == "yaml":
            items.append(text("The output includes the environment variables written in the pod's spec."))
        items.append({"type": "button", "id": "confirm", "label": label, "command": {
            "action": "open_split", "title": title, "revision": state["revision"], "argv": argv,
            "confirm_on_click": True}})
        return items


def serve(source, sink, cluster):
    panel = Panel(sink, cluster)
    threading.Thread(target=panel.work, daemon=True).start()
    try:
        for line in source:
            panel.handle(json.loads(line))
    finally:
        panel.close()


def private_stdin():
    """The event stream as a file of its own, with nothing left on fd 0.

    A login helper the client starts inherits fd 0, and would otherwise read
    Tern's events or wait on them.
    """
    source = os.fdopen(os.dup(0), encoding="utf-8")
    null = os.open(os.devnull, os.O_RDONLY)
    os.dup2(null, 0)
    os.close(null)
    return source


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    serve(private_stdin(), sys.stdout, Cluster())
