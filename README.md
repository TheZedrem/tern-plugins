# tern-plugins

The official plugin registry of [Tern](https://github.com/TheZedrem/tern),
a terminal emulator. The plugins' sources are in [`plugins/`](plugins/);
the registry itself is published at

```
https://thezedrem.github.io/tern-plugins/
```

Tern has this address and the registry's public key built in. It
contacts the registry only after you enabled it in **Settings → Plugins →
Get new**.

## Plugins

| Plugin | What it does |
|---|---|
| [Docker](plugins/docker/README.md) | Containers and Compose projects of the active terminal's machine in the sidebar |
| [Man pages](plugins/man/README.md) | Search local manual pages and open a section in a terminal split. Uses the default WSL distribution on Windows |
| [Kubernetes](plugins/kubernetes/README.md) | Pods of a context and namespace in the sidebar, with a shell, logs, describe and YAML. Needs [uv](https://docs.astral.sh/uv/) |

A plugin is a program that runs with your rights. Tern lists a newly
installed plugin as disabled and shows its command line before you
enable it.

## Specs

Each plugin's behavior is pinned in [`spec/<id>.md`](spec/) before it is
built, in the format of Tern's specs and its `write-spec` skill. A
`spec NNNN` in them is one of [Tern's specs](https://github.com/TheZedrem/tern/tree/main/spec);
the tasks they name are in Tern's `tasks/`. `spec/` isn't part of any
published zip.

## What is published

```
index.yaml                       every plugin and version, with hash and signature
plugins/<id>/<version>.zip       the plugin's folder, plugin.yaml at the top
```

Every version is signed with the registry's Ed25519 key. The signature
is over the line `tern-plugin-v1 <id> <version> <sha256 of the zip>`,
without a line break, and Tern refuses a zip whose signature doesn't
match. The public key is in [`registry.pub`](registry.pub), as 64 hex
characters.

A published version never changes. A fix is a new version.

## Changing or adding a plugin

1. Edit the plugin in `plugins/<id>/`, or add a folder whose name is the
   plugin's `id`.
2. Raise `version` in its `plugin.yaml`. Keep it quoted (`"1.10"`), one to
   three numbers joined by dots. `description` and `author` are optional
   and shown in Tern's plugin browser.
3. Run `python3 tools/registry.py check` (needs PyYAML). It reads what is
   staged or committed in git, not untracked files.
4. Push to `main`.

The [workflow](.github/workflows/publish.yml) then packs each version
that has no release yet, signs it, keeps the zip and its signature as a
release named `<id>-<version>`, and rebuilds the site from all releases.
It fails if a version that is already published has other contents, or
if a new version isn't higher than the published ones.

Plugins that must be compiled can't be published yet: the workflow zips
the folder as it is in git. Every Python plugin is run by
[uv](https://docs.astral.sh/uv/) (`run: [uv, run, --script, main.py]`, the
same on every OS), so no system Python is needed. The Docker plugin still
runs on the system's Python until its next version. A plugin that needs
packages names them inline in the script and commits `uv lock --script main.py`'s
lockfile beside it, as the Kubernetes plugin does.

Tests are in [`tests/`](tests/), outside the plugins' folders so they
aren't published:

```sh
uv export --script plugins/kubernetes/main.py -o requirements.txt
uv run --no-project --with-requirements requirements.txt python -m unittest discover -s tests -v
```

## The signing key

The private key is the `REGISTRY_SIGNING_KEY` secret of the
`registry-signing` environment, which only `main` can use. It is never in
git and the workflow never prints it. One-time setup:

1. Create the key pair, in a folder that isn't synced or backed up
   anywhere you don't control:

   ```sh
   openssl genpkey -algorithm ed25519 -out signing-key.pem
   openssl pkey -in signing-key.pem -pubout -outform DER | tail -c 32 | od -An -tx1 | tr -d ' \n' > registry.pub
   ```

2. Commit `registry.pub`. The same 64 characters go into Tern's source.
3. In the repository's settings, create the environment
   `registry-signing`, limit its deployment branches to `main`, and add
   the contents of `signing-key.pem` as its secret `REGISTRY_SIGNING_KEY`.
4. Keep a copy of `signing-key.pem` in a password manager and delete the
   file. Without the key no new version can be published until a Tern
   release carries a new one.
5. Under **Pages**, set the source to **GitHub Actions**. Protect `main`
   so only the owner can push to it.

If the key leaks or is lost, Tern needs a release with a new public key,
and every published version needs a signature under the new key. The
workflow can't sign published versions again yet.
