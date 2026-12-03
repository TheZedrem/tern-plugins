"""The Kubernetes plugin against the acceptance criteria of spec/kubernetes.md.

Two groups: the panel driven over the plugin protocol with a fake cluster,
and the real `Cluster` against a fake API server on 127.0.0.1. Nothing here
reads the user's kubeconfig or contacts a real cluster.

Run from the repository root:

    uv export --script plugins/kubernetes/main.py -o <tmp>/req.txt
    uv run --no-project --with-requirements <tmp>/req.txt python -m unittest discover -s tests -v
"""

import importlib.util
import json
import os
import queue
import re
import shutil
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock
from urllib.parse import urlsplit

# The kubernetes client reads KUBECONFIG once, when it is imported. Point it
# at a file that doesn't exist before anything can import it, so no code path
# falls back to the real kubeconfig.
SCRATCH = tempfile.mkdtemp(prefix="tern-kubernetes-tests-")
os.environ["KUBECONFIG"] = os.path.join(SCRATCH, "no-kubeconfig")

MAIN = Path(__file__).resolve().parent.parent / "plugins" / "kubernetes" / "main.py"
_spec = importlib.util.spec_from_file_location("tern_kubernetes_plugin", MAIN)
plugin = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(plugin)

WAIT = 10
PANEL = "pods"
LOCAL = {"kind": "local"}
SSH = {"kind": "ssh", "host": "ada@work", "args": ["-l", "ada", "work"]}
POD = "web-7d4b9c6f5-x2x8q"


def tearDownModule():
    shutil.rmtree(SCRATCH, ignore_errors=True)


# --- the plugin's side of the protocol -------------------------------------

class Wire:
    """The plugin's stdout: collects the actions it writes as JSON lines."""

    def __init__(self):
        self.arrived = threading.Condition()
        self.messages = []
        self.rest = ""

    def write(self, data):
        with self.arrived:
            *lines, self.rest = (self.rest + data).split("\n")
            self.messages.extend(json.loads(line) for line in lines if line.strip())
            self.arrived.notify_all()

    def flush(self):
        pass

    def wait(self, pick, what):
        """The first non-None `pick(messages)`, or a failure after WAIT seconds."""
        with self.arrived:
            if not self.arrived.wait_for(lambda: pick(self.messages) is not None, WAIT):
                raise AssertionError(f"The plugin sent no {what} within {WAIT} s; it sent {self.messages[-3:]}")
            return pick(self.messages)


def loading(message):
    items = message.get("items") or []
    return bool(items) and all(item.get("type") == "text" and "Loading" in item.get("text", "") for item in items)


class Plugin:
    """`serve` on a thread, fed events the way Tern writes them."""

    def __init__(self, test, cluster):
        self.wire = Wire()
        self.events = queue.Queue()
        self.revision = 0
        self.sent = 0
        self.shown = None
        self.thread = threading.Thread(
            target=plugin.serve, args=(iter(self.events.get, None), self.wire, cluster), daemon=True)
        self.thread.start()
        test.addCleanup(self.stop)

    def stop(self):
        self.events.put(None)
        self.thread.join(WAIT)

    def send(self, event, **fields):
        """Writes one event and waits for its `ready`. Returns where the
        plugin's answers to it start."""
        with self.wire.arrived:
            mark = len(self.wire.messages)
        self.sent += 1
        self.events.put(json.dumps({"api": 1, "event": event, "settings": {}, "panel": PANEL, **fields}) + "\n")
        self.wire.wait(lambda messages: True if any(m.get("action") == "ready" for m in messages[mark:]) else None,
                       f"`ready` after {event}")
        return mark

    def drawn(self, mark):
        """The items of the panel drawn after `mark`, past any "Loading…"."""
        def pick(messages):
            return next((m for m in messages[mark:] if m.get("action") == "set_panel" and not loading(m)), None)
        self.shown = self.wire.wait(pick, "panel")
        return self.shown["items"]

    def focus(self, target=LOCAL):
        """Another terminal became the active one."""
        self.revision += 1
        return self.drawn(self.send("panel_target", revision=self.revision, target=target))

    def open(self, target=LOCAL):
        self.send("panel_opened")
        return self.focus(target)

    def click(self, ident):
        return self.drawn(self.send("panel_action", id=ident))

    def type(self, value):
        return self.drawn(self.send("panel_input", text=value))

    def readies(self):
        with self.wire.arrived:
            return sum(1 for m in self.wire.messages if m.get("action") == "ready")

    def panels(self):
        with self.wire.arrived:
            return [m for m in self.wire.messages if m.get("action") == "set_panel"]


# --- reading a panel -------------------------------------------------------

def words(items):
    found = []
    for item in items:
        found += [item.get(key) for key in ("text", "detail", "label", "placeholder")]
        found += [entry.get("label") for entry in item.get("buttons") or []]
    return "\n".join(value for value in found if isinstance(value, str))


def line(row):
    return f'{row.get("text") or ""} | {row.get("detail") or ""}'


def rows(items, containing):
    return [item for item in items if item.get("type") == "row" and containing in (item.get("text") or "")]


def choice(items, containing):
    """The id of the one clickable row naming `containing`."""
    found = [row for row in rows(items, containing) if row.get("id")]
    if len(found) != 1:
        raise AssertionError(f"Expected one clickable row with {containing!r}, found {len(found)} in:\n{words(items)}")
    return found[0]["id"]


def button(items, label):
    """The id of the plain button `label`, standing alone or on a row."""
    for item in items:
        if item.get("type") == "button" and item.get("label") == label and "command" not in item:
            return item["id"]
        for entry in item.get("buttons") or []:
            if entry.get("label") == label:
                return entry["id"]
    raise AssertionError(f"No button {label!r} in:\n{words(items)}")


def has_button(items, label):
    try:
        button(items, label)
    except AssertionError:
        return False
    return True


def command_buttons(items):
    return [item for item in items if item.get("type") == "button" and "command" in item]


def command(items):
    found = command_buttons(items)
    if len(found) != 1:
        raise AssertionError(f"Expected one command button, found {len(found)} in:\n{words(items)}")
    return found[0]["command"]


def header(items):
    return line(items[0])


def preview(panel, items, pod, label):
    """From the pod list to the preview of `label` for `pod`."""
    items = panel.click(choice(items, pod))
    return panel.click(button(items, label))


# --- a cluster that is only data -------------------------------------------

def listed(name, ready="1/1", status="Running", restarts="0", age="5m"):
    return {"name": name, "ready": ready, "status": status, "restarts": restarts, "age": age}


def pod_object(name, containers=("app",), annotations=None, os_name=None):
    spec = {"nodeName": "node-a", "containers": [{"name": c, "image": f"registry.test/{c}:1"} for c in containers]}
    if os_name:
        spec["os"] = {"name": os_name}
    return {
        "metadata": {"name": name, "annotations": annotations or {}},
        "spec": spec,
        "status": {"podIP": "10.1.2.3", "startTime": "2026-12-01T08:00:00Z", "containerStatuses": [
            {"name": c, "restartCount": 0, "state": {"running": {}}} for c in containers]},
    }


class FakeCluster:
    """What `serve` asks of a cluster, answered from dictionaries, with
    every call recorded. A value that is an exception is raised."""

    def __init__(self, contexts=None, current="dev"):
        self.known = contexts if contexts is not None else [
            {"name": "dev", "cluster": "dev-cluster", "namespace": "team-a"},
            {"name": "staging", "cluster": "staging-cluster", "namespace": "stage"},
        ]
        self.current = current
        self.namespace_lists = {}
        self.pod_lists = {}
        self.pod_objects = {}
        self.calls = []

    def answer(self, value):
        if isinstance(value, Exception):
            raise value
        return value

    def contexts(self):
        self.calls.append(("contexts",))
        return [dict(entry) for entry in self.answer(self.known)], self.current

    def namespaces(self, context):
        self.calls.append(("namespaces", context))
        return list(self.answer(self.namespace_lists.get(context, [])))

    def pods(self, context, namespace):
        self.calls.append(("pods", context, namespace))
        return [dict(pod) for pod in self.answer(self.pod_lists.get((context, namespace), []))]

    def pod(self, context, namespace, name):
        self.calls.append(("pod", context, namespace, name))
        return self.answer(self.pod_objects.get(name, plugin.Failed("404 Not Found", 404)))

    def requests(self):
        """The calls that reach a cluster; reading the kubeconfig doesn't."""
        return [call for call in self.calls if call[0] != "contexts"]


def two_containers():
    cluster = FakeCluster()
    cluster.pod_lists[("dev", "team-a")] = [listed(POD)]
    cluster.pod_objects[POD] = pod_object(POD, ("app", "sidecar"))
    return cluster


class PanelTest(unittest.TestCase):
    def test_criterion_1_lists_the_current_contexts_pods_as_kubectl_shows_them(self):
        cluster = FakeCluster()
        cluster.pod_lists[("dev", "team-a")] = [
            listed("web-1", "1/1", "Running", "0", "3d"),
            listed("job-2", "0/2", "CrashLoopBackOff", "17", "41m"),
        ]
        items = Plugin(self, cluster).open()

        self.assertIn(("pods", "dev", "team-a"), cluster.calls)
        self.assertIn("dev", header(items))
        self.assertIn("team-a", header(items))
        for name, cells in (("web-1", ("1/1", "Running", "0", "3d")),
                            ("job-2", ("0/2", "CrashLoopBackOff", "17", "41m"))):
            (row,) = rows(items, name)
            for cell in cells:
                self.assertIn(cell, line(row))
        for label in ("Context", "Namespace", "Refresh"):
            self.assertTrue(has_button(items, label), label)
        self.assertEqual(1, sum(1 for item in items if item.get("type") == "input"))

    def test_criterion_1_a_context_without_a_namespace_uses_default(self):
        cluster = FakeCluster([{"name": "bare", "cluster": "c", "namespace": None}], current="bare")
        cluster.pod_lists[("bare", "default")] = [listed("web-1")]
        items = Plugin(self, cluster).open()

        self.assertEqual([("pods", "bare", "default")], cluster.requests())
        self.assertIn("bare", header(items))
        self.assertIn("default", header(items))
        self.assertEqual(1, len(rows(items, "web-1")))

    def test_criterion_1_an_unreachable_cluster_shows_the_reason_and_refresh(self):
        cluster = FakeCluster()
        cluster.pod_lists[("dev", "team-a")] = OSError("connection refused by dev.example.test")
        panel = Plugin(self, cluster)
        items = panel.open()

        self.assertIn("connection refused by dev.example.test", words(items))
        cluster.pod_lists[("dev", "team-a")] = [listed("web-1")]
        items = panel.click(button(items, "Refresh"))
        self.assertEqual(1, len(rows(items, "web-1")))

    def test_criterion_1_an_error_is_cut_at_500_characters(self):
        cluster = FakeCluster()
        cluster.pod_lists[("dev", "team-a")] = OSError("x" * 2000)
        items = Plugin(self, cluster).open()

        longest = max(re.findall("x+", words(items)), key=len)
        self.assertLessEqual(len(longest), 500)
        self.assertTrue(has_button(items, "Refresh"))

    def test_criterion_1_an_unreadable_kubeconfig_shows_the_reason_and_refresh(self):
        cluster = FakeCluster(contexts=OSError("kubeconfig is not valid YAML"))
        items = Plugin(self, cluster).open()

        self.assertIn("kubeconfig is not valid YAML", words(items))
        self.assertTrue(has_button(items, "Refresh"))
        self.assertEqual([], cluster.requests())

    def test_criterion_2_a_shown_preview_stays_on_its_context_after_use_context(self):
        cluster = two_containers()
        panel = Plugin(self, cluster)
        before = command(preview(panel, panel.open(), POD, "Shell"))["argv"]
        self.assertIn("--context=dev", before)
        self.assertIn("--namespace=team-a", before)

        # `kubectl config use-context staging` in a terminal.
        cluster.current = "staging"
        self.assertEqual(before, command(panel.focus())["argv"])
        items = panel.click(button(panel.shown["items"], "Refresh"))
        self.assertEqual(before, command(items)["argv"])
        self.assertIn("dev", header(items))
        for call in cluster.requests():
            self.assertEqual(("dev", "team-a"), call[1:3], call)

    def test_criterion_2_every_request_goes_to_the_context_and_namespace_shown(self):
        cluster = two_containers()
        cluster.pod_lists[("staging", "stage")] = [listed("api-1")]
        cluster.pod_objects["api-1"] = pod_object("api-1")
        panel = Plugin(self, cluster)
        items = panel.open()
        items = panel.click(button(items, "Context"))
        items = panel.click(choice(items, "staging"))
        self.assertIn("staging", header(items))
        self.assertIn("stage", header(items))
        seen = len(cluster.requests())

        argv = command(preview(panel, items, "api-1", "Follow logs"))["argv"]
        self.assertIn("--context=staging", argv)
        self.assertIn("--namespace=stage", argv)
        later = cluster.requests()[seen:]
        self.assertTrue(later)
        for call in later:
            self.assertEqual(("staging", "stage"), call[1:3], call)

    def test_criterion_3_choosing_a_context_lists_its_pods_in_its_own_namespace(self):
        cluster = FakeCluster()
        cluster.pod_lists[("dev", "team-a")] = [listed("web-1")]
        cluster.pod_lists[("staging", "stage")] = [listed("api-1")]
        panel = Plugin(self, cluster)
        items = panel.click(button(panel.open(), "Context"))

        for name, where in (("dev", "dev-cluster"), ("staging", "staging-cluster")):
            self.assertTrue(any(where in line(row) for row in rows(items, name)), f"{name} with its cluster")
        items = panel.click(choice(items, "staging"))

        self.assertEqual(("pods", "staging", "stage"), cluster.requests()[-1])
        self.assertEqual(1, len(rows(items, "api-1")))
        self.assertEqual([], rows(items, "web-1"))
        self.assertIn("staging", header(items))
        self.assertIn("stage", header(items))

    def test_criterion_3_choosing_a_namespace_lists_its_pods(self):
        cluster = FakeCluster()
        cluster.namespace_lists["dev"] = ["kube-system", "team-a", "team-b"]
        cluster.pod_lists[("dev", "team-b")] = [listed("worker-1")]
        panel = Plugin(self, cluster)
        items = panel.click(button(panel.open(), "Namespace"))

        self.assertIn(("namespaces", "dev"), cluster.calls)
        for name in ("kube-system", "team-a", "team-b"):
            choice(items, name)
        items = panel.click(choice(items, "team-b"))

        self.assertEqual(("pods", "dev", "team-b"), cluster.requests()[-1])
        self.assertEqual(1, len(rows(items, "worker-1")))
        self.assertIn("team-b", header(items))

    def test_criterion_3_a_forbidden_namespace_list_takes_a_typed_namespace(self):
        cluster = FakeCluster()
        cluster.namespace_lists["dev"] = plugin.Failed("403 Forbidden: namespaces is forbidden for user ada", 403)
        cluster.pod_lists[("dev", "team-b")] = [listed("worker-1")]
        panel = Plugin(self, cluster)
        items = panel.click(button(panel.open(), "Namespace"))

        self.assertIn("namespaces is forbidden for user ada", words(items))
        self.assertEqual(1, sum(1 for item in items if item.get("type") == "input"))
        items = panel.type("team-b")

        self.assertEqual(("pods", "dev", "team-b"), cluster.requests()[-1])
        self.assertEqual(1, len(rows(items, "worker-1")))
        self.assertIn("team-b", header(items))

    def test_flow_4_selecting_a_pod_shows_its_summary_and_the_four_actions(self):
        cluster = two_containers()
        panel = Plugin(self, cluster)
        items = panel.click(choice(panel.open(), POD))

        self.assertEqual(("pod", "dev", "team-a", POD), cluster.requests()[-1])
        shown = words(items)
        for expected in (POD, "node-a", "10.1.2.3", "2026-12-01T08:00:00Z",
                         "registry.test/app:1", "registry.test/sidecar:1", "running"):
            self.assertIn(expected, shown)
        for label in ("Shell", "Follow logs", "Describe", "YAML"):
            self.assertTrue(has_button(items, label), label)
        # A command only appears on the preview, behind a second click.
        self.assertEqual([], command_buttons(items))

    def test_flow_4_a_pod_that_is_gone_says_so(self):
        cluster = FakeCluster()
        cluster.pod_lists[("dev", "team-a")] = [listed(POD)]
        panel = Plugin(self, cluster)
        items = panel.click(choice(panel.open(), POD))

        self.assertIn("gone", words(items).lower())
        self.assertFalse(has_button(items, "Shell"))
        self.assertEqual([], command_buttons(items))

    def test_criterion_4_shell_previews_the_exact_command_for_the_first_container(self):
        panel = Plugin(self, two_containers())
        items = preview(panel, panel.open(), POD, "Shell")

        self.assertEqual(
            ["kubectl", "exec", "-it", "--context=dev", "--namespace=team-a", POD, "--container=app", "--", "/bin/sh"],
            command(items)["argv"])

    def test_criterion_4_clicking_the_sidecar_row_changes_the_container(self):
        panel = Plugin(self, two_containers())
        items = preview(panel, panel.open(), POD, "Shell")
        items = panel.click(choice(items, "sidecar"))

        self.assertEqual(
            ["kubectl", "exec", "-it", "--context=dev", "--namespace=team-a", POD, "--container=sidecar", "--",
             "/bin/sh"],
            command(items)["argv"])
        items = panel.click(choice(items, "app"))
        self.assertIn("--container=app", command(items)["argv"])

    def test_criterion_4_typing_another_shell_changes_the_executable(self):
        panel = Plugin(self, two_containers())
        preview(panel, panel.open(), POD, "Shell")
        items = panel.type("/bin/bash")

        self.assertEqual(
            ["kubectl", "exec", "-it", "--context=dev", "--namespace=team-a", POD, "--container=app", "--",
             "/bin/bash"],
            command(items)["argv"])

    def test_criterion_4_the_default_container_annotation_chooses_the_container(self):
        cluster = two_containers()
        cluster.pod_objects[POD] = pod_object(
            POD, ("app", "sidecar"), {"kubectl.kubernetes.io/default-container": "sidecar"})
        panel = Plugin(self, cluster)
        items = preview(panel, panel.open(), POD, "Shell")
        self.assertIn("--container=sidecar", command(items)["argv"])

        items = panel.click(choice(items, "app"))
        self.assertIn("--container=app", command(items)["argv"])
        self.assertNotIn("--container=sidecar", command(items)["argv"])

    def test_flow_5_a_windows_pod_gets_cmd_exe(self):
        cluster = two_containers()
        cluster.pod_objects[POD] = pod_object(POD, ("app",), os_name="windows")
        panel = Plugin(self, cluster)
        argv = command(preview(panel, panel.open(), POD, "Shell"))["argv"]

        self.assertEqual(["--", "cmd.exe"], argv[-2:])

    def test_criterion_5_follow_logs_shows_the_last_100_lines_of_a_container_and_follows(self):
        panel = Plugin(self, two_containers())
        items = preview(panel, panel.open(), POD, "Follow logs")
        argv = command(items)["argv"]

        self.assertEqual(["kubectl", "logs"], argv[:2])
        for expected in ("--context=dev", "--namespace=team-a", POD, "--container=app"):
            self.assertIn(expected, argv)
        joined = " ".join(argv)
        self.assertRegex(joined, r"--tail[= ]100\b")
        self.assertRegex(joined, r"(--follow|-f)\b")

        argv = command(panel.click(choice(items, "sidecar")))["argv"]
        self.assertIn("--container=sidecar", argv)

    def test_criterion_5_describe_and_yaml_name_the_pod_on_its_context_and_namespace(self):
        panel = Plugin(self, two_containers())
        pod = panel.click(choice(panel.open(), POD))

        argv = command(panel.click(button(pod, "Describe")))["argv"]
        self.assertEqual(["kubectl", "describe"], argv[:2])
        for expected in ("--context=dev", "--namespace=team-a"):
            self.assertIn(expected, argv)
        self.assertTrue(f"pod/{POD}" in argv or (POD in argv and {"pod", "pods", "po"} & set(argv)), argv)

        items = panel.click(button(panel.shown["items"], "Back"))
        items = panel.click(button(items, "YAML"))
        argv = command(items)["argv"]
        self.assertEqual(["kubectl", "get"], argv[:2])
        for expected in ("--context=dev", "--namespace=team-a"):
            self.assertIn(expected, argv)
        self.assertTrue(f"pod/{POD}" in argv or (POD in argv and {"pod", "pods", "po"} & set(argv)), argv)
        self.assertRegex(" ".join(argv), r"(--output[= ]|-o[= ]?)yaml\b")
        # Flow 6: the preview warns that the output holds the spec's environment variables.
        self.assertIn("environment variables", words(items))

    def test_criterion_5_every_command_button_is_a_click_confirmed_split_of_the_current_revision(self):
        panel = Plugin(self, two_containers())
        pod = panel.click(choice(panel.open(), POD))
        panel.focus()
        panel.focus()

        for label in ("Shell", "Follow logs", "Describe", "YAML"):
            with self.subTest(label):
                items = panel.click(button(pod, label))
                run = command(items)
                self.assertEqual("open_split", run["action"])
                self.assertIs(True, run["confirm_on_click"])
                self.assertEqual(panel.revision, run["revision"])
                self.assertEqual(panel.revision, panel.shown["revision"])
                self.assertEqual("kubectl", run["argv"][0])
                self.assertTrue(all(isinstance(arg, str) and arg for arg in run["argv"]))
                self.assertTrue(isinstance(run.get("title"), str) and run["title"])
                pod = panel.click(button(items, "Back"))

    def test_criterion_6_a_new_pane_gets_the_same_preview_with_its_own_revision(self):
        cluster = two_containers()
        panel = Plugin(self, cluster)
        first = preview(panel, panel.open(), POD, "Shell")
        first = panel.click(choice(first, "sidecar"))
        self.assertEqual(1, command(first)["revision"])
        asked = list(cluster.calls)

        again = panel.focus(SSH)

        self.assertEqual(2, panel.shown["revision"])
        self.assertEqual(2, command(again)["revision"])
        self.assertEqual(command(first)["argv"], command(again)["argv"])
        self.assertEqual(command(first)["action"], command(again)["action"])
        self.assertIs(True, command(again)["confirm_on_click"])
        self.assertEqual(asked, cluster.calls)

    def test_criterion_6_an_ssh_pane_shows_the_same_clusters_as_a_local_one(self):
        def opened(target):
            cluster = two_containers()
            panel = Plugin(self, cluster)
            items = panel.open(target)
            return words(items), cluster.calls, words(panel.click(button(items, "Context")))

        self.assertEqual(opened(LOCAL), opened(SSH))

    def test_flow_1_without_a_terminal_or_pane_info_the_panel_says_what_to_enable(self):
        cluster = two_containers()
        panel = Plugin(self, cluster)
        items = panel.open(None)

        self.assertEqual([], cluster.calls)
        self.assertEqual([], rows(items, POD))
        self.assertTrue(any(item.get("type") == "text" and item.get("text") for item in items))
        self.assertEqual(1, len(rows(panel.focus(LOCAL), POD)))

    def test_criterion_7_a_context_named_like_a_flag_is_only_the_value_of_context(self):
        odd = "--kubeconfig=/tmp/x"
        cluster = FakeCluster([{"name": "dev", "cluster": "dev-cluster", "namespace": "team-a"},
                               {"name": odd, "cluster": "odd-cluster", "namespace": None}])
        cluster.pod_lists[(odd, "default")] = [listed(POD)]
        cluster.pod_objects[POD] = pod_object(POD, ("app", "sidecar"))
        panel = Plugin(self, cluster)
        items = panel.click(button(panel.open(), "Context"))
        items = panel.click(choice(items, odd))
        self.assertEqual(("pods", odd, "default"), cluster.requests()[-1])

        pod = panel.click(choice(items, POD))
        for label in ("Shell", "Follow logs", "Describe", "YAML"):
            with self.subTest(label):
                items = panel.click(button(pod, label))
                argv = command(items)["argv"]
                self.assertEqual(1, argv.count(f"--context={odd}"))
                self.assertEqual([], [arg for arg in argv if arg.startswith("--kubeconfig")])
                self.assertEqual([f"--context={odd}"], [arg for arg in argv if "/tmp/x" in arg])
                pod = panel.click(button(items, "Back"))

    def test_criterion_7_a_context_with_an_esc_character_cant_be_chosen(self):
        cluster = FakeCluster([{"name": "dev", "cluster": "dev-cluster", "namespace": "team-a"},
                               {"name": "evil\x1b[31m", "cluster": "evil-cluster", "namespace": None}])
        panel = Plugin(self, cluster)
        items = panel.click(button(panel.open(), "Context"))

        choice(items, "dev")
        found = rows(items, "evil")
        self.assertEqual(1, len(found))
        self.assertFalse(found[0].get("id"))
        self.assertFalse(found[0].get("buttons"))

    def test_criterion_7_a_pod_with_an_invalid_name_is_listed_without_actions(self):
        cluster = FakeCluster()
        cluster.pod_lists[("dev", "team-a")] = [
            listed("web-1"), listed("Bad_Pod"), listed("-x; rm -rf ~"), listed("--all-namespaces")]
        items = Plugin(self, cluster).open()

        choice(items, "web-1")
        for name in ("Bad_Pod", "-x; rm -rf ~", "--all-namespaces"):
            with self.subTest(name):
                (row,) = rows(items, name)
                self.assertFalse(row.get("id"))
                self.assertFalse(row.get("buttons"))
        self.assertEqual([], command_buttons(items))

    def test_criterion_7_a_container_with_an_invalid_name_never_reaches_a_command(self):
        cluster = two_containers()
        cluster.pod_objects[POD] = pod_object(POD, ("--help", "app"))
        panel = Plugin(self, cluster)
        items = preview(panel, panel.open(), POD, "Shell")

        self.assertEqual([], [row for row in rows(items, "--help") if row.get("id")])
        for run in command_buttons(items):
            self.assertNotIn("--container=--help", run["command"]["argv"])
            self.assertNotIn("--help", run["command"]["argv"])

    def test_criterion_8_250_pods_show_200_and_the_filter_reaches_past_the_cut(self):
        cluster = FakeCluster()
        names = [f"api-{n:03}" for n in range(210)] + [f"web-{n:03}" for n in range(40)]
        cluster.pod_lists[("dev", "team-a")] = [listed(name) for name in names]
        panel = Plugin(self, cluster)
        items = panel.open()

        self.assertEqual(200, len(rows(items, "api-")) + len(rows(items, "web-")))
        self.assertIn("Showing 200 of 250 pods", words(items))

        items = panel.type("web")
        self.assertEqual(sorted(f"web-{n:03}" for n in range(40)), sorted(row["text"] for row in rows(items, "web-")))
        self.assertEqual([], rows(items, "api-"))
        self.assertNotIn("Showing 200 of", words(items))
        # The filter narrows the remembered list; it doesn't ask again.
        self.assertEqual([("pods", "dev", "team-a")], cluster.requests())

    def test_criterion_9_switching_panes_asks_nothing_and_a_new_pod_needs_refresh(self):
        cluster = FakeCluster()
        cluster.namespace_lists["staging"] = ["stage", "other"]
        cluster.pod_lists[("staging", "other")] = [listed("api-1")]
        panel = Plugin(self, cluster)
        items = panel.click(button(panel.open(), "Context"))
        items = panel.click(choice(items, "staging"))
        items = panel.click(button(items, "Namespace"))
        items = panel.click(choice(items, "other"))
        self.assertEqual(1, len(rows(items, "api-1")))
        asked = list(cluster.requests())

        cluster.pod_lists[("staging", "other")] = [listed("api-1"), listed("api-2")]
        for target in (SSH, LOCAL, SSH):
            items = panel.focus(target)
            self.assertEqual(asked, cluster.requests())
            self.assertIn("staging", header(items))
            self.assertIn("other", header(items))
            self.assertEqual(1, len(rows(items, "api-1")))
            self.assertEqual([], rows(items, "api-2"))

        items = panel.click(button(items, "Refresh"))
        self.assertEqual([*asked, ("pods", "staging", "other")], cluster.requests())
        self.assertEqual(1, len(rows(items, "api-2")))
        self.assertIn("staging", header(items))
        self.assertIn("other", header(items))

    def test_model_closing_and_opening_the_panel_asks_again_and_keeps_the_choice(self):
        cluster = FakeCluster()
        cluster.pod_lists[("staging", "stage")] = [listed("api-1")]
        panel = Plugin(self, cluster)
        items = panel.click(button(panel.open(), "Context"))
        panel.click(choice(items, "staging"))
        asked = list(cluster.requests())

        cluster.pod_lists[("staging", "stage")] = [listed("api-1"), listed("api-2")]
        panel.send("panel_closed")
        items = panel.open()

        self.assertEqual([*asked, ("pods", "staging", "stage")], cluster.requests())
        self.assertEqual(1, len(rows(items, "api-2")))
        self.assertIn("staging", header(items))

    def test_criterion_10_the_panel_starts_no_process(self):
        cluster = two_containers()
        cluster.namespace_lists["dev"] = ["team-a"]
        with mock.patch("subprocess.Popen") as started, mock.patch("os.system") as shelled:
            panel = Plugin(self, cluster)
            items = panel.open()
            panel.click(button(items, "Namespace"))
            items = panel.click(choice(panel.shown["items"], "team-a"))
            pod = panel.click(choice(items, POD))
            for label in ("Shell", "Follow logs", "Describe", "YAML"):
                pod = panel.click(button(panel.click(button(pod, label)), "Back"))
            panel.stop()

        started.assert_not_called()
        shelled.assert_not_called()

    def test_protocol_every_event_is_answered_with_one_ready(self):
        panel = Plugin(self, two_containers())
        items = panel.open()
        panel.click(choice(items, POD))
        panel.send("panel_action", id="no-such-button")
        panel.send("panel_input", text="ignored here")
        panel.send("settings_changed")
        panel.send("pane_opened", pane="p1")
        panel.focus(None)
        panel.send("panel_closed")
        panel.stop()

        self.assertFalse(panel.thread.is_alive())
        self.assertEqual(panel.sent, panel.readies())

    def test_protocol_every_drawing_is_one_tern_would_take(self):
        """Spec 0016: a panel names its revision, and one with a second
        input field is dropped whole."""
        cluster = two_containers()
        cluster.namespace_lists["dev"] = ["team-a"]
        panel = Plugin(self, cluster)
        items = panel.open()
        panel.click(button(items, "Context"))
        panel.click(choice(panel.shown["items"], "dev"))
        panel.click(button(panel.shown["items"], "Namespace"))
        items = panel.focus(SSH)
        items = panel.click(choice(items, "team-a"))
        items = panel.type("web")
        pod = panel.click(choice(items, POD))
        for label in ("Shell", "Follow logs", "Describe", "YAML"):
            pod = panel.click(button(panel.click(button(pod, label)), "Back"))

        for drawing in panel.panels():
            self.assertEqual(PANEL, drawing["panel"])
            self.assertIn(drawing["revision"], (1, 2))
            self.assertLessEqual(sum(1 for item in drawing["items"] if item.get("type") == "input"), 1)
            for item in drawing["items"]:
                self.assertIn(item.get("type"), ("text", "row", "button", "input", "log"))
                for entry in item.get("buttons") or []:
                    self.assertNotIn("command", entry)


# --- the real client against a fake API server ------------------------------

class Api:
    """An API server that records every request and answers the three
    reads the plugin is allowed, for the pods in `pods`."""

    def __init__(self, test, pods, forbid_namespaces=False):
        self.pods = pods
        self.forbid_namespaces = forbid_namespaces
        self.requests = []
        api = self

        class Handler(BaseHTTPRequestHandler):
            def answer(self):
                accept = self.headers.get("Accept", "")
                api.requests.append((self.command, self.path, accept))
                status, body = api.route(urlsplit(self.path).path, accept)
                data = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                if self.command != "HEAD":
                    self.wfile.write(data)

            do_GET = do_HEAD = do_POST = do_PUT = do_PATCH = do_DELETE = answer

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        test.addCleanup(self.server.server_close)
        test.addCleanup(self.server.shutdown)

    def route(self, path, accept):
        def status(code, reason, message):
            return code, {"kind": "Status", "apiVersion": "v1", "status": "Failure", "message": message,
                          "reason": reason, "code": code}

        if path == "/api/v1/namespaces":
            if self.forbid_namespaces:
                return status(403, "Forbidden", 'namespaces is forbidden: User "ada" cannot list resource '
                                                '"namespaces" in API group "" at the cluster scope')
            return 200, {"kind": "NamespaceList", "apiVersion": "v1",
                         "items": [{"metadata": {"name": name}} for name in self.pods]}
        match = re.fullmatch(r"/api/v1/namespaces/([^/]+)/pods", path)
        if match:
            pods = self.pods.get(match[1], [])
            if "as=Table" not in accept:
                # What a client gets that doesn't ask for kubectl's table:
                # objects, where the status the user knows isn't a field.
                return 200, {"kind": "PodList", "apiVersion": "v1", "items": [
                    {"metadata": {"name": pod[0]}, "status": {"phase": "Running"}} for pod in pods]}
            return 200, {
                "kind": "Table", "apiVersion": "meta.k8s.io/v1",
                "columnDefinitions": [{"name": name, "type": "string"} for name in (
                    "Name", "Ready", "Status", "Restarts", "Age", "IP", "Node")],
                "rows": [{"cells": [*pod, "10.1.2.3", "node-a"]} for pod in pods],
            }
        match = re.fullmatch(r"/api/v1/namespaces/([^/]+)/pods/([^/]+)", path)
        if match and any(pod[0] == match[2] for pod in self.pods.get(match[1], [])):
            return 200, {"kind": "Pod", "apiVersion": "v1", **pod_object(match[2], ("app", "sidecar"))}
        return status(404, "NotFound", f"{path} not found")

    def paths(self):
        return [urlsplit(path).path for _, path, _ in self.requests]


class ClusterTest(unittest.TestCase):
    """`Cluster` itself: its requests, and the kubeconfig it reads."""

    def setUp(self):
        self.folder = tempfile.mkdtemp(dir=SCRATCH)
        self.kubeconfig = os.path.join(self.folder, "config")
        environment = mock.patch.dict(os.environ, {
            "KUBECONFIG": self.kubeconfig, "NO_PROXY": "127.0.0.1,localhost", "no_proxy": "127.0.0.1,localhost"})
        environment.start()
        self.addCleanup(environment.stop)
        for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
            os.environ.pop(name, None)

        # Imported only now, with KUBECONFIG already on a scratch file. The
        # client froze its default location at import, so it is set per test.
        from kubernetes.config import kube_config
        self.assertNotIn(".kube", kube_config.KUBE_CONFIG_DEFAULT_LOCATION)
        location = mock.patch.object(kube_config, "KUBE_CONFIG_DEFAULT_LOCATION", self.kubeconfig)
        location.start()
        self.addCleanup(location.stop)

    def write_kubeconfig(self, servers, current="local"):
        """A kubeconfig with one context per server: `local` in namespace
        `team-a`, any other without a namespace. JSON is YAML."""
        config = {
            "apiVersion": "v1", "kind": "Config", "preferences": {},
            "clusters": [{"name": f"{name}-cluster", "cluster": {"server": api.url}}
                         for name, api in servers.items()],
            "users": [{"name": "ada", "user": {"token": "test-token"}}],
            "contexts": [{"name": name, "context": {
                "cluster": f"{name}-cluster", "user": "ada", **({"namespace": "team-a"} if name == "local" else {})}}
                for name in servers],
        }
        if current:
            config["current-context"] = current
        written = json.dumps(config, indent=2).encode()
        Path(self.kubeconfig).write_bytes(written)
        return written

    def test_criterion_1_the_pod_list_is_the_clusters_table(self):
        api = Api(self, {"team-a": [("web-1", "1/1", "Running", "0", "3d"),
                                    ("job-2", "0/2", "CrashLoopBackOff", "17 (2m ago)", "41m")]})
        self.write_kubeconfig({"local": api})
        items = Plugin(self, plugin.Cluster()).open()

        self.assertIn("local", header(items))
        self.assertIn("team-a", header(items))
        (row,) = rows(items, "job-2")
        for cell in ("0/2", "CrashLoopBackOff", "17", "41m"):
            self.assertIn(cell, line(row))
        (row,) = rows(items, "web-1")
        for cell in ("1/1", "Running", "3d"):
            self.assertIn(cell, line(row))
        (asked,) = [request for request in api.requests if request[1].startswith("/api/v1/namespaces/team-a/pods")]
        self.assertIn("as=Table", asked[2])

    def test_criterion_10_every_request_is_a_get_and_the_kubeconfig_is_unchanged(self):
        local = Api(self, {"team-a": [(POD, "2/2", "Running", "0", "3d")], "team-b": [("worker-1", "1/1", "Running", "0", "1h")]})
        other = Api(self, {"default": [("api-1", "1/1", "Running", "0", "9d")]})
        written = self.write_kubeconfig({"local": local, "other": other})

        with mock.patch("subprocess.Popen") as started:
            panel = Plugin(self, plugin.Cluster())
            items = panel.open()
            items = panel.click(button(items, "Namespace"))
            items = panel.click(choice(items, "team-b"))
            self.assertEqual(1, len(rows(items, "worker-1")))
            items = panel.click(button(items, "Namespace"))
            items = panel.click(choice(items, "team-a"))
            pod = panel.click(choice(items, POD))
            for label in ("Shell", "Follow logs", "Describe", "YAML"):
                items = panel.click(button(pod, label))
                self.assertIn("--context=local", command(items)["argv"])
                pod = panel.click(button(items, "Back"))
            items = panel.click(button(panel.click(button(pod, "Back")), "Refresh"))
            asked_of_other = list(other.requests)
            # Criterion 2: the other context's cluster is asked only once it is chosen.
            items = panel.click(button(items, "Context"))
            items = panel.click(choice(items, "other"))
            self.assertEqual(1, len(rows(items, "api-1")))
            panel.stop()

        self.assertEqual([], asked_of_other)
        self.assertIn("/api/v1/namespaces/default/pods", other.paths())
        for wanted in ("/api/v1/namespaces", "/api/v1/namespaces/team-a/pods", "/api/v1/namespaces/team-b/pods",
                       f"/api/v1/namespaces/team-a/pods/{POD}"):
            self.assertIn(wanted, local.paths())
        self.assertEqual({"GET"}, {method for method, _, _ in local.requests + other.requests})
        started.assert_not_called()
        # Criterion 2: choosing a context in the panel leaves the file as it was.
        self.assertEqual(written, Path(self.kubeconfig).read_bytes())
        self.assertEqual(["config"], os.listdir(self.folder))

    def test_criterion_3_a_403_on_namespaces_is_a_readable_error(self):
        api = Api(self, {"team-a": [], "team-b": [("worker-1", "1/1", "Running", "0", "1h")]}, forbid_namespaces=True)
        self.write_kubeconfig({"local": api})
        panel = Plugin(self, plugin.Cluster())
        items = panel.click(button(panel.open(), "Namespace"))

        shown = words(items)
        self.assertIn("403", shown)
        self.assertIn("namespaces is forbidden", shown)
        self.assertNotIn("Traceback", shown)
        self.assertNotIn("{", shown)
        self.assertEqual(1, sum(1 for item in items if item.get("type") == "input"))

        items = panel.type("team-b")
        self.assertEqual(1, len(rows(items, "worker-1")))
        self.assertEqual({"GET"}, {method for method, _, _ in api.requests})

    def test_flow_1_a_kubeconfig_without_a_current_context_lists_its_contexts(self):
        local = Api(self, {"team-a": [("web-1", "1/1", "Running", "0", "3d")]})
        other = Api(self, {"default": []})
        written = self.write_kubeconfig({"local": local, "other": other}, current=None)
        panel = Plugin(self, plugin.Cluster())
        items = panel.open()

        choice(items, "other")
        self.assertEqual([], local.requests + other.requests)
        items = panel.click(choice(items, "local"))
        self.assertEqual(1, len(rows(items, "web-1")))
        self.assertIn("team-a", header(items))
        self.assertEqual([], other.requests)
        self.assertEqual(written, Path(self.kubeconfig).read_bytes())

    def test_criterion_1_no_kubeconfig_shows_the_reason_and_refresh(self):
        items = Plugin(self, plugin.Cluster()).open()

        self.assertTrue(has_button(items, "Refresh"))
        self.assertTrue(any(item.get("type") == "text" and item.get("text") for item in items))
        self.assertFalse(os.path.exists(self.kubeconfig))

    def test_flow_4_a_pod_deleted_after_the_list_is_reported_as_gone(self):
        api = Api(self, {"team-a": [(POD, "1/1", "Running", "0", "3d")]})
        self.write_kubeconfig({"local": api})
        panel = Plugin(self, plugin.Cluster())
        items = panel.open()
        api.pods["team-a"] = []
        items = panel.click(choice(items, POD))

        self.assertIn("gone", words(items).lower())
        self.assertEqual([], command_buttons(items))


if __name__ == "__main__":
    unittest.main()
