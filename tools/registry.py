#!/usr/bin/env python3
"""Builds Tern's official plugin registry.

The format is Tern's spec 0024: `index.yaml` and one
`plugins/<id>/<version>.zip` per published version, each signed with the
registry's Ed25519 key. A version is packed and signed once and then
kept as a GitHub release; the site is put together from the releases, so
a published zip never changes.

    registry.py check                    the plugins in git are publishable
    registry.py pack <released> <out>    zip the versions not released yet
    registry.py sign <out>               sign those zips (SIGNING_KEY_FILE)
    registry.py site <released> <site>   the site, from every release

Plugins are read from git's index, not from the folder: what isn't
tracked isn't published.
"""

import base64
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
PUBLIC_KEY = ROOT / "registry.pub"

# Tern's limits (spec 0024). A zip that breaks one would publish fine and
# then fail on every user's machine.
MAX_ZIP = 64 << 20
MAX_UNPACKED = 256 << 20
MAX_ENTRIES = 2000
MAX_INDEX = 1 << 20
MAX_MANIFEST = 64 << 10

ID = re.compile(r"[a-z0-9_-]{1,64}")
VERSION = re.compile(r"\d{1,9}(\.\d{1,9}){0,2}")
OSES = ("linux", "windows", "macos")
DEVICES = {"con", "prn", "aux", "nul"} | {
    f"{name}{n}" for name in ("com", "lpt") for n in range(1, 10)
}


def fail(message):
    raise SystemExit(f"error: {message}")


def ordered(version):
    """As Tern compares versions: number by number, so 1.4 equals 1.4.0."""
    numbers = [int(part) for part in version.split(".")]
    return tuple(numbers + [0] * (3 - len(numbers)))


def manifest(text, where):
    """What the registry needs of a `plugin.yaml`. Tern runs its own, full
    check of the manifest when it installs the zip."""
    if len(text) > MAX_MANIFEST:
        fail(f"{where}: plugin.yaml is larger than 64 KiB")
    try:
        raw = yaml.safe_load(text)
    except yaml.YAMLError as error:
        fail(f"{where}: plugin.yaml isn't valid YAML: {error}")
    if not isinstance(raw, dict):
        fail(f"{where}: plugin.yaml isn't a mapping")

    api, plugin_id, version = raw.get("api"), raw.get("id"), raw.get("version")
    if type(api) is not int or api < 1:
        fail(f"{where}: `api` isn't a number")
    if not isinstance(plugin_id, str) or not ID.fullmatch(plugin_id):
        fail(f"{where}: `id` isn't 1 to 64 of a-z, 0-9, `-` and `_`")
    # Unquoted, YAML reads 1.10 as the number 1.1.
    if not isinstance(version, str) or not VERSION.fullmatch(version):
        fail(f'{where}: `version` must be quoted, one to three numbers joined by dots ("1.4")')

    def text_of(key, limit, needed=False):
        value = raw.get(key)
        if value is None and not needed:
            return None
        value = str(value).strip() if isinstance(value, (str, int, float)) else ""
        if not value or len(value) > limit or not value.isprintable():
            fail(f"{where}: `{key}` must be 1 to {limit} printable characters")
        return value

    name = text_of("name", 64, needed=True)
    if name.lower() == "tern":
        fail(f"{where}: `name` is Tern's own")

    run = raw.get("run")
    is_command = lambda value: (
        isinstance(value, list) and value and all(isinstance(arg, str) and arg for arg in value)
    )
    if is_command(run):
        systems = None
    elif isinstance(run, dict) and run and set(run) <= set(OSES) and all(map(is_command, run.values())):
        systems = [system for system in OSES if system in run]
    else:
        fail(f"{where}: `run` must be a command line, or one per OS (linux, windows, macos)")

    return {
        "id": plugin_id,
        "name": name,
        "description": text_of("description", 200),
        "author": text_of("author", 64),
        "version": version,
        "api": api,
        "os": systems,
    }


def bad_name(name):
    """Why Tern would refuse a zip with this entry name, or None."""
    for part in re.split(r"[/\\]", name):
        if part in ("", ".", ".."):
            return "has an empty, `.` or `..` part"
        if ":" in part or any(ord(c) < 32 or ord(c) == 127 for c in part):
            return "has a `:` or a control character"
        if part[-1] in ". ":
            return "has a part that ends in a dot or a space"
        if part.split(".")[0].rstrip().lower() in DEVICES:
            return "is a Windows device name"
    return None


def check_names(names, where):
    if len(names) > MAX_ENTRIES:
        fail(f"{where}: more than {MAX_ENTRIES} entries")
    seen = set()
    for name in names:
        if reason := bad_name(name):
            fail(f"{where}: `{name}` {reason}")
        if name.lower() in seen:
            fail(f"{where}: `{name}` is there twice, ignoring case")
        seen.add(name.lower())


def git(*args):
    return subprocess.run(["git", "-C", str(ROOT), *args], check=True, capture_output=True).stdout


def tracked(plugin_id):
    """The plugin's files as committed: {name: (executable, bytes)}."""
    prefix = f"plugins/{plugin_id}/"
    files = {}
    for record in git("ls-files", "-s", "-z", "--", prefix).split(b"\0"):
        if not record:
            continue
        meta, path = record.split(b"\t", 1)
        mode, blob, _stage = meta.decode().split()
        name = path.decode()[len(prefix):]
        if mode not in ("100644", "100755"):
            fail(f"{prefix}{name}: only plain files can be published, not links or submodules")
        files[name] = (mode == "100755", git("cat-file", "blob", blob))
    return files


def plugins():
    """Every plugin in git, checked: {id: (manifest, files)}."""
    folders = sorted({
        path.decode().split("/")[1]
        for path in git("ls-files", "-z", "--", "plugins/").split(b"\0")
        if path.count(b"/") >= 2
    })
    found, names = {}, {}
    for folder in folders:
        where = f"plugins/{folder}"
        files = tracked(folder)
        if "plugin.yaml" not in files:
            fail(f"{where}: no plugin.yaml")
        check_names(list(files), where)
        if sum(len(data) for _, data in files.values()) > MAX_UNPACKED:
            fail(f"{where}: larger than 256 MiB")
        about = manifest(files["plugin.yaml"][1].decode("utf-8", "replace"), where)
        if about["id"] != folder:
            fail(f"{where}: `id` differs from the folder's name")
        if other := names.get(about["name"].lower()):
            fail(f"{where}: plugins/{other} has the same name")
        names[about["name"].lower()] = folder
        found[folder] = (about, files)
    return found


def digests(files):
    return {name: (executable, hashlib.sha256(data).hexdigest()) for name, (executable, data) in files.items()}


def packed(files):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for name in sorted(files):
            executable, data = files[name]
            entry = zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
            entry.create_system = 3  # Unix, so the mode below is read
            entry.external_attr = (0o100755 if executable else 0o100644) << 16
            entry.compress_type = zipfile.ZIP_DEFLATED
            archive.writestr(entry, data)
    if buffer.tell() > MAX_ZIP:
        fail("a zip is larger than 64 MiB")
    return buffer.getvalue()


def unpacked(path):
    """A zip's files, {name: (executable, bytes)}, checked as Tern checks
    them before it unpacks."""
    if path.stat().st_size > MAX_ZIP:
        fail(f"{path.name}: larger than 64 MiB")
    files = {}
    with zipfile.ZipFile(path) as archive:
        entries = archive.infolist()
        check_names([entry.filename.rstrip("/") for entry in entries], path.name)
        if sum(entry.file_size for entry in entries) > MAX_UNPACKED:
            fail(f"{path.name}: larger than 256 MiB unpacked")
        for entry in entries:
            mode = entry.external_attr >> 16
            if mode & 0o170000 == 0o120000:
                fail(f"{path.name}: `{entry.filename}` is a link")
            if not entry.is_dir():
                files[entry.filename] = (bool(mode & 0o111), archive.read(entry))
    return files


def released_versions(released):
    """{id: [versions]} from the `<id>-<version>.zip` files in a folder."""
    versions = {}
    for path in sorted(released.glob("*.zip")):
        plugin_id, _, version = path.stem.rpartition("-")
        if not ID.fullmatch(plugin_id) or not VERSION.fullmatch(version):
            fail(f"{path.name}: not named <id>-<version>.zip")
        versions.setdefault(plugin_id, []).append(version)
    return versions


def pack(released, out):
    out.mkdir(parents=True, exist_ok=True)
    published = released_versions(released)
    for plugin_id, (about, files) in plugins().items():
        version = about["version"]
        name = f"{plugin_id}-{version}"
        if version in published.get(plugin_id, []):
            if digests(unpacked(released / f"{name}.zip")) != digests(files):
                fail(f"plugins/{plugin_id}: {version} is published with other contents. Raise `version`")
            continue
        newest = max(published.get(plugin_id, []), key=ordered, default=None)
        if newest and ordered(version) <= ordered(newest):
            fail(f"plugins/{plugin_id}: {version} isn't higher than the published {newest}")
        (out / f"{name}.zip").write_bytes(packed(files))
        print(f"packed {name}")


def signed_line(plugin_id, version, sha256):
    """What a version's signature signs: no line break at the end."""
    return f"tern-plugin-v1 {plugin_id} {version} {sha256}".encode("ascii")


def openssl(*args, data=None):
    return subprocess.run(["openssl", *args], input=data, capture_output=True)


def public_key():
    if not PUBLIC_KEY.exists():
        fail("registry.pub is missing: see README, \"The signing key\"")
    key = PUBLIC_KEY.read_text().strip()
    if not re.fullmatch(r"[0-9a-f]{64}", key):
        fail("registry.pub isn't 64 hex characters")
    return key


def verified(key, line, signature):
    # A raw Ed25519 public key in the wrapping openssl reads.
    der = bytes.fromhex("302a300506032b6570032100" + key)
    pem = b"-----BEGIN PUBLIC KEY-----\n" + base64.b64encode(der) + b"\n-----END PUBLIC KEY-----\n"
    with tempfile.TemporaryDirectory() as folder:
        for name, data in (("key", pem), ("line", line), ("signature", signature)):
            Path(folder, name).write_bytes(data)
        return openssl(
            "pkeyutl", "-verify", "-pubin", "-inkey", f"{folder}/key", "-rawin",
            "-in", f"{folder}/line", "-sigfile", f"{folder}/signature",
        ).returncode == 0


def sign(out):
    zips = sorted(out.glob("*.zip"))
    if not zips:
        print("nothing new to sign")
        return
    key_file = os.environ.get("SIGNING_KEY_FILE")
    if not key_file:
        fail("SIGNING_KEY_FILE isn't set")
    key = public_key()
    public = openssl("pkey", "-in", key_file, "-pubout", "-outform", "DER")
    if public.returncode != 0:
        fail("the signing key can't be read")
    if public.stdout[-32:].hex() != key:
        fail("the signing key isn't the one registry.pub names")
    for path in zips:
        plugin_id, _, version = path.stem.rpartition("-")
        line = signed_line(plugin_id, version, hashlib.sha256(path.read_bytes()).hexdigest())
        with tempfile.NamedTemporaryFile() as message:
            message.write(line)
            message.flush()
            result = openssl("pkeyutl", "-sign", "-inkey", key_file, "-rawin", "-in", message.name)
        if result.returncode != 0 or len(result.stdout) != 64 or not verified(key, line, result.stdout):
            fail(f"{path.name}: signing failed")
        path.with_suffix(".sig").write_text(result.stdout.hex() + "\n")
        print(f"signed {path.stem}")


def site(released, target):
    key = public_key()
    entries = {}
    for plugin_id, versions in released_versions(released).items():
        for version in versions:
            name = f"{plugin_id}-{version}"
            path = released / f"{name}.zip"
            signature_file = path.with_suffix(".sig")
            if not signature_file.exists():
                fail(f"release {name} has no signature: delete the release and run again")
            signature = signature_file.read_text().strip()
            files = unpacked(path)
            if "plugin.yaml" not in files:
                fail(f"{path.name}: no plugin.yaml at its top level")
            about = manifest(files["plugin.yaml"][1].decode("utf-8", "replace"), path.name)
            if (about["id"], about["version"]) != (plugin_id, version):
                fail(f"{path.name}: its plugin.yaml names {about['id']} {about['version']}")
            data = path.read_bytes()
            sha256 = hashlib.sha256(data).hexdigest()
            if not re.fullmatch(r"[0-9a-f]{128}", signature) or not verified(
                key, signed_line(plugin_id, version, sha256), bytes.fromhex(signature)
            ):
                fail(f"{path.name}: its signature isn't valid under registry.pub")
            folder = target / "plugins" / plugin_id
            folder.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(path, folder / f"{version}.zip")
            entries.setdefault(plugin_id, []).append(
                about | {"sha256": sha256, "size": len(data), "signature": signature}
            )

    # Strings go out as JSON, which is YAML too, so no text can break out
    # of its field.
    quoted = json.dumps
    lines = ["registry: 1", "name: Tern plugins", "plugins:" if entries else "plugins: []"]
    for plugin_id in sorted(entries):
        versions = sorted(entries[plugin_id], key=lambda entry: ordered(entry["version"]), reverse=True)
        lines.append(f"  - id: {plugin_id}")
        for key_name in ("name", "description", "author"):
            if versions[0][key_name]:
                lines.append(f"    {key_name}: {quoted(versions[0][key_name])}")
        lines.append("    versions:")
        for entry in versions:
            lines.append(f"      - version: {quoted(entry['version'])}")
            lines.append(f"        api: {entry['api']}")
            if entry["os"]:
                lines.append(f"        os: [{', '.join(entry['os'])}]")
            # Quoted: hex of digits and one `e` would read as a number.
            lines.append(f"        sha256: {quoted(entry['sha256'])}")
            lines.append(f"        size: {entry['size']}")
            lines.append(f"        signature: {quoted(entry['signature'])}")
    index = "\n".join(lines) + "\n"
    if len(index.encode()) > MAX_INDEX:
        fail("index.yaml is larger than 1 MiB")
    target.mkdir(parents=True, exist_ok=True)
    (target / "index.yaml").write_text(index, encoding="utf-8", newline="\n")
    print(f"site: {sum(map(len, entries.values()))} versions of {len(entries)} plugins")


def main(args):
    match args:
        case ["check"]:
            for plugin_id, (about, _) in plugins().items():
                print(f"ok {plugin_id} {about['version']}")
        case ["pack", released, out]:
            pack(Path(released), Path(out))
        case ["sign", out]:
            sign(Path(out))
        case ["site", released, target]:
            site(Path(released), Path(target))
        case _:
            fail(__doc__)


if __name__ == "__main__":
    main(sys.argv[1:])
