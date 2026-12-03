"""Drive the man panel over spec 0016 with a controlled apropos index."""

import importlib.util
import json
import queue
import subprocess
import sys
import threading
import unittest
from pathlib import Path
from unittest import mock


MAIN = Path(__file__).resolve().parents[1] / "plugins" / "man" / "main.py"
spec = importlib.util.spec_from_file_location("tern_man_plugin", MAIN)
plugin = importlib.util.module_from_spec(spec)
spec.loader.exec_module(plugin)


def visible(item):
    return " ".join(item.get(key, "") for key in ("text", "detail", "label"))


class Panel:
    def __init__(self, case):
        self.events = queue.Queue()
        self.panels = queue.Queue()
        self.pending = ""
        self.thread = threading.Thread(target=plugin.serve, args=(iter(self.events.get, None), self), daemon=True)
        self.thread.start()
        case.addCleanup(self.close)

    def write(self, text):
        *lines, self.pending = (self.pending + text).split("\n")
        for line in lines:
            message = json.loads(line)
            if message["action"] == "set_panel":
                self.panels.put(message)

    def flush(self):
        pass

    def close(self):
        self.events.put(None)
        self.thread.join(3)

    def send(self, event, **fields):
        self.events.put(json.dumps({"api": 1, "event": event, "settings": {}, "panel": "pages", **fields}))

    def drawn(self, revision=1):
        while True:
            message = self.panels.get(timeout=3)
            if message.get("revision") == revision:
                return message["items"]

    def open(self):
        self.send("panel_opened")
        self.send("panel_target", revision=1, target={"kind": "local"})
        return self.drawn()

    def search(self, text):
        self.send("panel_input", text=text)
        while True:
            items = self.drawn()
            if not any("Searching" in visible(item) for item in items):
                return items

    def click(self, item):
        self.send("panel_action", id=item["id"])
        return self.drawn()


class ManTests(unittest.TestCase):
    def setUp(self):
        self.which = self.enterContext(mock.patch("shutil.which", side_effect=lambda name: name))
        self.enterContext(mock.patch.object(sys, "platform", "linux"))
        self.run_program = self.enterContext(mock.patch("subprocess.run"))
        self.result()

    def result(self, stdout="", stderr="", code=0):
        self.run_program.return_value = subprocess.CompletedProcess([], code, stdout, stderr)

    def assert_command(self, items, argv, revision=1):
        commands = [item["command"] for item in items if item.get("type") == "button" and "command" in item]
        self.assertEqual(len(commands), 1)
        command = commands[0]
        self.assertEqual(command["action"], "open_split")
        self.assertEqual(command["argv"], argv)
        self.assertEqual(command["revision"], revision)
        self.assertIs(command["confirm_on_click"], True)

    def assert_search(self, argv):
        args, kwargs = self.run_program.call_args
        self.assertEqual(args[0], argv)
        self.assertFalse(kwargs.get("shell", False))
        self.assertEqual(kwargs.get("timeout"), 5)

    def test_exact_matches_first_and_ssh_focus_keeps_the_local_command(self):
        panel = Panel(self)
        self.assertTrue(any(item["type"] == "input" for item in panel.open()))
        self.run_program.assert_not_called()
        self.result("other (1) - Related tool\ncrontab (1) - Edit jobs\ncrontab (5) - File format\n")
        items = panel.search("crontab")
        rows = [item for item in items if item["type"] == "row"]
        self.assertIn("crontab", visible(rows[0]))
        for row, name, description in zip(rows[-3:], ["crontab", "crontab", "other"],
                                          ["Edit jobs", "File format", "Related tool"], strict=True):
            self.assertIn(name, visible(row))
            self.assertIn(description, visible(row))
        self.assert_command(panel.click(rows[-2]), ["man", "5", "crontab"])
        panel.send("panel_target", revision=2, target={"kind": "ssh", "host": "remote", "args": ["remote"]})
        self.assert_command(panel.drawn(2), ["man", "5", "crontab"], revision=2)
        self.assert_search(["apropos", "--", "crontab"])
        self.assertEqual(self.run_program.call_count, 1)

    def test_empty_man_db_index_keeps_typed_name(self):
        panel = Panel(self)
        panel.open()
        self.result(stderr="ls: nothing appropriate.", code=16)
        items = panel.search("ls")
        self.assertTrue(any("no pages match" in visible(item).lower() for item in items))
        row, = [item for item in items if item["type"] == "row"]
        self.assert_command(panel.click(row), ["man", "ls"])

    def test_result_count_reports_uncapped_total(self):
        panel = Panel(self)
        panel.open()
        self.result("".join(f"page{i} (7) - local topic\n" for i in range(300)))
        items = panel.search("local topic")
        rows = [item for item in items if item["type"] == "row"]
        self.assertEqual(len(rows), 200)
        self.assertIn("page199", visible(rows[-1]))
        self.assertTrue(any("Showing 200 of 300 pages" in visible(item) for item in items))

    def test_option_like_input_and_untrusted_index_entries(self):
        panel = Panel(self)
        panel.open()
        self.result("a/b (1) - Path\n-bad (5) - Flag\npage (BAD) - Section\n")
        for query in ("--help", "-k"):
            with self.subTest(query=query):
                items = panel.search(query)
                self.assert_search(["apropos", "--", query])
                for description in ("Path", "Flag", "Section"):
                    item, = [item for item in items if description in visible(item)]
                    self.assertFalse(item.get("id") or item.get("command") or item.get("buttons"))
                self.assertFalse(any(item.get("id") for item in items if item["type"] == "row"))

    def test_windows_uses_default_wsl_and_a_single_name_argument(self):
        sys.platform = "win32"
        panel = Panel(self)
        self.assertTrue(any(item["type"] == "input" for item in panel.open()))
        self.result("crontab (5) - File format\n")
        items = panel.search("crontab")
        self.assert_search(["wsl.exe", "-e", "apropos", "--", "crontab"])
        row, = [item for item in items if "File format" in visible(item)]
        self.assert_command(panel.click(row), ["wsl.exe", "-e", "man", "5", "crontab"])

    def test_windows_without_a_distribution_explains_missing_wsl(self):
        sys.platform = "win32"
        self.result(code=0xFFFFFFFF, stderr="Windows Subsystem for Linux has no installed distributions.")
        items = Panel(self).open()
        self.assertFalse(any(item["type"] == "input" for item in items))
        self.assertTrue(any("wsl" in visible(item).lower() for item in items))

    def test_search_failure_bounds_stderr(self):
        panel = Panel(self)
        panel.open()
        self.result(code=2, stderr="x" * 550)
        text = "\n".join(map(visible, panel.search("query words")))
        self.assertIn("x" * 499, text)
        self.assertNotIn("x" * 501, text)

    def test_timed_out_search_reports_timeout(self):
        panel = Panel(self)
        panel.open()
        self.run_program.side_effect = subprocess.TimeoutExpired(["apropos"], 5)
        text = "\n".join(map(visible, panel.search("query words")))
        self.assertRegex(text.lower(), r"timed? out|timeout|5 seconds|too long")

    def test_linux_without_apropos_has_no_search(self):
        self.which.side_effect = None
        self.which.return_value = None
        items = Panel(self).open()
        self.assertFalse(any(item["type"] == "input" for item in items))
        self.assertTrue(any("apropos" in visible(item).lower() for item in items))
        self.run_program.assert_not_called()


if __name__ == "__main__":
    unittest.main()
