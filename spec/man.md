---
status: implemented
phase: 5
tasks: [T-130]
related: [kubernetes.md, spec 0016, spec 0028, spec 0018, spec 0020, spec 0024, OQ-048]
---

# Spec: Man pages plugin

Pins what the optional man pages plugin does: search this machine's
manual pages from the sidebar and open one in a terminal split, in the
user's own `man` and pager. It is a plugin of the official registry and
uses spec 0016's protocol as it is; Tern's code doesn't change. The
choices made on the owner's behalf are in OQ-048.

## Problem & goal

Reading a man page today means leaving the command half typed, or
opening a tab, typing `man`, and guessing the name and section
(`man 5 crontab`, not `man crontab`). Finding the page for a topic means
remembering `apropos`.

Done means: with the panel open, the user types a word, sees the
matching pages with their sections and one-line descriptions, and one
click opens the page in a split next to the pane they were working in.

## Scope

**In scope:**

- A sidebar panel with a search field; results from `apropos` of this machine (on Windows, of the default WSL distribution)
- Per result: name, section and description; one click opens `man <section> <name>` in a split
- A palette command that opens the panel

**Out of scope** (and where it lives):

- The man pages of an SSH pane's host: considered, not committed (OQ-048 (2))
- Rendering a page inside the sidebar: never; the split runs the user's `man` and pager, with their search and width
- Looking up the command under the prompt: *Later*; it needs `terminal_read`, confirmed on every use
- `tldr`, online manuals, or anything else over the network: never
- Windows' own help (`Get-Help`, `/?`): *Later*, if asked for

## Design

### Affected areas

- `plugins/man/` in the registry repository `TheZedrem/tern-plugins` (`plugin.yaml`, `main.py`, `man.svg`, `README.md`), its tests in that repository's `tests/`
- Tern: `README.md` and `spec/architecture.md` §Roadmap name the plugin. No code

### Model

- **Run by `uv`, standard library only.** Every official plugin runs
  through `uv` for now (owner, 2026-12-03): `run` is
  `[uv, run, --script, main.py]` on every OS, and `main.py`'s inline
  header names its Python version and no packages.
- **This machine's pages, for every pane [load-bearing].** Linux runs
  `apropos` and `man` from `PATH`. Windows runs them in the default WSL
  distribution through `wsl.exe -e`, with no shell in between. An SSH
  or WSL pane changes nothing: the panel shows the same pages.
- **Search is `apropos`.** Submitting the field runs
  `apropos -- <text>` (argv, no shell) and lists its `name (section) - description`
  lines, an exact name match first, then in `apropos`'s order, at most
  200 with a line saying how many matched. A query taking over 5 s is
  given up with a message. Results stay in memory until the next search.
- **The typed name always gets a row [load-bearing].** When the text is
  a valid page name, the first row opens `man <text>` even if `apropos`
  didn't list it, since its index (`mandb`) is often stale or never built.
  `man` then reports a missing page in the split.
- **Names are untrusted [load-bearing].** A page name is 1–255 printable
  ASCII characters without whitespace or `/` (man reads a name with `/` as
  a file) and not starting with `-`; a section is 1–16 of `a-z0-9`. An
  `apropos` line that fails either is listed without a button. The typed
  text reaches `apropos` only after `--`.
- **Opening is one click on the shown command [load-bearing].** A
  result's row selects it; the preview shows the button carrying the
  whole argv (`man 5 crontab`, on Windows `wsl.exe -e man 5 crontab`) as
  an `open_split` with `confirm_on_click` (spec 0020). The plugin itself
  only runs `apropos`.

### Flows

1. **Open the panel** (sidebar or the palette's `Man: Search manual pages`):
   the search field and a hint line. No `apropos` (Linux) or no WSL
   distribution (Windows): a line saying what is missing, and no field.
2. **Search:** "Searching…", then the rows. Nothing matched: "No pages
   match", plus the typed-name row when the text is a valid name.
   `apropos` failing otherwise: its stderr, cut at 500 characters.
3. **Select a result:** the name, section and description, then the
   Open button with its argv, and Back.
4. **Open:** the split runs `man`, which pages with the user's
   `MANPAGER`/`PAGER` at the split's width. Quitting the pager ends the
   process; the split then behaves as any finished command (spec 0002).
5. **The active pane changed before the click:** Tern refuses the stale
   button by its revision (spec 0016), and the plugin redraws the same
   preview for the new pane.
6. **Open unavailable:** without a terminal target, the preview shows the
   reason in place of Open. With a target but without the `open_tab`
   right, Tern disables Open and shows the missing right (spec 0016).

### Startup impact

Nothing. The plugin starts when its panel is first shown or its command
runs.

### Platform notes

- Linux (Wayland): `apropos` and `man` from `PATH` (man-db or mandoc;
  only the `name (section) - description` line format is relied on).
- Windows 11: no native man pages, so everything goes through
  `wsl.exe -e` into the default distribution. Without WSL or a distro the
  panel says so. A minimized distro (Ubuntu's WSL image unminimized or
  not) may lack pages; `man` says so in the split.
- macOS: `apropos` and `man` exist; no extra path (compile-only platform,
  and this plugin compiles nothing).
- `uv` must be on `PATH`; no system Python is needed. Without `uv` the
  plugin doesn't start, and Tern shows spec 0016's failed-spawn notice;
  the README says so.

### Security & privacy

- **Stored:** nothing. Search results live in the plugin's memory.
- **Network:** none by the plugin. `uv`'s first start downloads a
  managed Python when the machine has none that fits; the README says so.
- **Trust boundaries:** spec 0016's Tern ↔ plugin boundary, unchanged.
  `apropos` output is untrusted text: it reaches a command line only as a
  checked name and section inside an argv Tern shows in full.
- **Residual:** none beyond spec 0016's.

## Acceptance criteria

1. Searching `crontab` lists `crontab (1)` and `crontab (5)` with their descriptions, exact matches first; clicking `crontab (5)` then Open opens a split showing the file format page, with no Allow bar.
2. On Windows 11 with a WSL distribution, the same search works and the Open button shows `wsl.exe -e man 5 crontab`; without any distribution, the panel names the missing WSL and offers no search.
3. With the `apropos` index empty, searching `ls` shows "No pages match" and a row opening `man ls`, which shows the page.
4. A search matching 300 pages shows 200 and "Showing 200 of 300 pages".
5. Typing `-k` or `--help` as the search runs `apropos -- -k` (or `-- --help`) and offers no typed-name row; an `apropos` line whose name contains `/` or starts with `-` is listed without a button.
6. The split takes the split's width: a page opened in a narrow split wraps to it, and `/` searching inside the pager works.
7. With an SSH pane focused, the panel lists the same pages as with a local one, and Open runs this machine's `man` in a local split.
8. Launching Tern with the sidebar closed starts neither `uv` nor the plugin, and the plugin starts no process other than `apropos`.

## Open questions

None. The owner accepted OQ-048 as written and approved this spec on 2026-12-03.
