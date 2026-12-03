# Man pages

Open **Man pages** in the sidebar or choose **Man: Search manual pages**
in the palette. Enter a name or topic to search with `apropos`. Select a
result by section, then choose **Open** to read it in a terminal split
with your usual pager. The first row also lets you try a name directly
when the manual index is empty or out of date.

Install `uv` on your PATH. The script uses the Python standard library.
On first use, uv may download Python if a compatible interpreter is
missing. Searches use the local manual index and stay in memory.

On Linux and macOS, install `apropos`, `man` and the manual pages you
want on this machine. On Windows, install them in your default WSL
distribution. Focusing an SSH pane still searches this machine's pages.
Grant pane information so Tern can identify the active terminal, and the
open-tab right so it can open the selected page in a split.
