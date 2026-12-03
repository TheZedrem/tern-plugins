# /// script
# requires-python = ">=3.10"
# dependencies = []
# ///
"""Tern sidebar for the local manual index."""

import json
import re
import shutil
import subprocess
import sys


def valid_name(name):
    return (re.fullmatch(r"[!-~]{1,255}", name) is not None
            and not name.startswith("-") and "/" not in name)


def apropos(prefix, *args):
    return subprocess.run(
        [*prefix, "apropos", *args], stdin=subprocess.DEVNULL, capture_output=True,
        encoding="utf-8", errors="replace", timeout=5,
    )


def unavailable(prefix):
    if not prefix:
        return None if shutil.which("apropos") else "Install apropos to search manual pages."
    if shutil.which("wsl.exe"):
        try:
            probe = apropos(prefix, "--version")
            if probe.returncode == 0 or "usage: apropos" in probe.stderr.lower():
                return None
        except (OSError, subprocess.TimeoutExpired):
            pass
    return "Manual search needs WSL with apropos installed in the default distribution."


def search(prefix, query):
    pages = []
    try:
        result = apropos(prefix, "--", query)
    except subprocess.TimeoutExpired:
        return pages, "Search timed out after 5 seconds."
    except (OSError, ValueError) as error:
        return pages, str(error)[:500]
    # man-db uses 16 for an empty result. Mandoc uses 5 for several errors.
    if result.returncode == 5 and result.stderr.strip().endswith(": nothing appropriate"):
        return pages, "No pages match"
    if result.returncode not in (0, 16):
        return pages, result.stderr.strip()[:500] or f"apropos exited with status {result.returncode}."
    for line in result.stdout.split("\n"):
        match = re.fullmatch(r"(.+?)\s*\(([^()]*)\)\s+-\s+(.*)", line.rstrip("\r"))
        if match:
            pages.append(match.groups())
    pages.sort(key=lambda page: page[0] != query)
    count = len(pages)
    if count > 200:
        return pages[:200], f"Showing 200 of {count} pages"
    if count == 0:
        return pages, "No pages match"
    return pages, "1 matching page" if count == 1 else f"{count} matching pages"


def text(value):
    return {"type": "text", "text": value}


def serve(source, sink):
    prefix = ["wsl.exe", "-e"] if sys.platform == "win32" else []
    revision = None
    terminal = False
    missing = None
    pages = []
    choices = {}
    selected = None
    generation = 0
    message = "Enter a page name or topic to search."

    def send(action):
        print(json.dumps(action), file=sink, flush=True)

    def draw():
        if revision is None:
            return
        if missing:
            items = [text(missing)]
        elif selected is None:
            choices.clear()
            items = [{"type": "input", "placeholder": "Search manual pages"}, text(message)]
            for index, (name, section, description) in enumerate(pages):
                row = {"type": "row", "text": f"{name[:255]} ({section[:16]})" if section is not None else name,
                       "detail": description[:320]}
                if valid_name(name) and (section is None or re.fullmatch("[a-z0-9]{1,16}", section)):
                    row["id"] = f"{generation}.{index}"
                    choices[row["id"]] = index
                items.append(row)
        else:
            name, section, description = pages[selected]
            items = [text(f"{name} ({section})" if section else name), text(description[:4096])]
            if terminal:
                argv = [*prefix, "man", *([section] if section else []), name]
                items.append({"type": "button", "id": "open", "label": "Open", "command": {
                    "action": "open_split", "argv": argv, "title": name,
                    "confirm_on_click": True, "revision": revision}})
            else:
                items.append(text("Open unavailable. Select a terminal and grant pane information in Plugins settings."))
            items.append({"type": "button", "id": "back", "label": "Back"})
        send({"action": "set_panel", "panel": "pages", "revision": revision, "items": items})

    for line in source:
        event = json.loads(line)
        kind = event.get("event")
        if kind == "command" and event.get("command") == "search":
            send({"action": "open_panel", "panel": "pages"})
        elif event.get("panel") == "pages":
            if kind == "panel_opened":
                missing = unavailable(prefix)
            elif kind == "panel_closed":
                revision = None
            elif kind == "panel_target":
                revision = event["revision"]
                terminal = bool(event.get("target"))
                draw()
            elif kind == "panel_input" and not missing and selected is None:
                query = event["text"]
                generation += 1
                pages = []
                message = "Searching…"
                draw()
                if query:
                    pages, message = search(prefix, query)
                    if valid_name(query):
                        pages.insert(0, (query, None, "Open by name"))
                else:
                    message = "Enter a page name or topic to search."
                draw()
            elif kind == "panel_action":
                ident = event["id"]
                if ident == "back":
                    selected = None
                elif selected is None and not missing and ident in choices:
                    selected = choices[ident]
                draw()
        send({"action": "ready"})


if __name__ == "__main__":
    sys.stdin.reconfigure(encoding="utf-8")
    serve(sys.stdin, sys.stdout)
