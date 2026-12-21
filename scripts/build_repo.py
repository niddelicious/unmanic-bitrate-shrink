#!/usr/bin/env python3
"""Validate the plugins in source/ and build the Unmanic plugin repository.

Layout (the same as Unmanic's unmanic-plugins template):

    config.json                    repository id, name and icon
    source/<plugin_id>/info.json   plugin metadata (id must match the directory name)
    source/<plugin_id>/plugin.py   plugin code
    source/<plugin_id>/...         description.md, changelog.md, icon.png, other modules

Output (what the `repo` branch holds and Unmanic reads):

    repo.json, repo.json.md5
    <plugin_id>/info.json, description.md, changelog.md, icon.*, fanart.*
    <plugin_id>/<plugin_id>-<version>.zip

Usage:
    python3 scripts/build_repo.py --check                  validate only
    python3 scripts/build_repo.py --out DIR [--base-url URL]

--out may already hold the published repository (a checkout of the `repo` branch).
Zips of older versions are kept. If a zip for the current version already exists but
its contents differ from source, the build fails: bump `version` in info.json.

Standard library only, so it runs on the CI runner without installing anything.
"""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import re
import shutil
import sys
import zipfile
from typing import Any, Dict, List, Tuple

ROOT = os.path.realpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
SOURCE = os.path.join(ROOT, "source")
# api.unmanic.app only accepts repositories on GitHub, so the published URLs point at the GitHub push mirror
# of this repository (niddelicious/unmanic-bitrate-shrink), not at git.nidde.nu.
DEFAULT_BASE_URL = "https://raw.githubusercontent.com/niddelicious/unmanic-bitrate-shrink/repo/"

REQUIRED_INFO = ("id", "name", "author", "version", "tags", "description", "compatibility", "priorities")
REQUIRED_CONFIG = ("id", "name")
VERSION_RE = re.compile(r"^\d+\.\d+\.\d+$")
ID_RE = re.compile(r"^[a-z0-9_]+$")
# Copied next to the zip so Unmanic can show them without downloading the plugin.
METADATA_PREFIXES = ("description.", "changelog.", "icon.", "fanart.")
# Never shipped inside a plugin zip.
FORBIDDEN = ("site-packages", "settings.json", "requirements.txt")
SKIP_DIRS = {"__pycache__", ".mypy_cache", ".ruff_cache", ".pytest_cache"}
SKIP_SUFFIXES = (".pyc", ".pyo", ".csv", ".tmp")
SKIP_NAMES = {"rejected.json", "bitrate_memory.json", "bitrate_presets.json", "history.sqlite", "converted.json",
              "space_saved.json", "skipped.db", "skipped.db-journal"}
ZIP_DATE = (1980, 1, 1, 0, 0, 0)  # fixed timestamps, so the same source gives the same zip


class BuildError(Exception):
    pass


def load_json(path: str) -> Any:
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError) as e:
        raise BuildError(f"{os.path.relpath(path, ROOT)}: {e}") from e


def plugin_files(plugin_dir: str) -> List[Tuple[str, str]]:
    """(absolute path, archive name) of every file that goes into the zip, sorted."""
    out: List[Tuple[str, str]] = []
    for root, dirs, files in os.walk(plugin_dir):
        dirs[:] = sorted(d for d in dirs if not d.startswith(".") and d not in SKIP_DIRS)
        for name in sorted(files):
            if name.startswith(".") or name in SKIP_NAMES or name.endswith(SKIP_SUFFIXES):
                continue
            path = os.path.join(root, name)
            out.append((path, os.path.relpath(path, plugin_dir).replace(os.sep, "/")))
    return out


def validate_plugin(plugin_id: str) -> Dict[str, Any]:
    plugin_dir = os.path.join(SOURCE, plugin_id)
    where = f"source/{plugin_id}"
    errors: List[str] = []
    if not ID_RE.match(plugin_id):
        errors.append("directory name must be lowercase letters, digits and underscores")
    if not os.path.isfile(os.path.join(plugin_dir, "plugin.py")):
        errors.append("missing plugin.py")
    if not os.path.isfile(os.path.join(plugin_dir, ".gitignore")):
        errors.append("missing .gitignore")
    for name in FORBIDDEN:
        if os.path.exists(os.path.join(plugin_dir, name)):
            errors.append(f"must not contain {name}")
    info_path = os.path.join(plugin_dir, "info.json")
    if not os.path.isfile(info_path):
        raise BuildError(f"{where}: missing info.json")
    info = load_json(info_path)
    if not isinstance(info, dict):
        raise BuildError(f"{where}/info.json: must be a JSON object")
    for key in REQUIRED_INFO:
        if key not in info:
            errors.append(f"info.json: missing '{key}'")
    if info.get("id") != plugin_id:
        errors.append(f"info.json: id '{info.get('id')}' must equal the directory name '{plugin_id}'")
    if not VERSION_RE.match(str(info.get("version", ""))):
        errors.append(f"info.json: version '{info.get('version')}' must be MAJOR.MINOR.PATCH")
    for key in ("name", "author", "tags", "description"):
        if key in info and (not isinstance(info[key], str) or not info[key].strip()):
            errors.append(f"info.json: '{key}' must be a non-empty string")
    compat = info.get("compatibility")
    if "compatibility" in info and (not isinstance(compat, list) or not all(isinstance(c, int) for c in compat)):
        errors.append("info.json: 'compatibility' must be a list of integers, e.g. [2]")
    prio = info.get("priorities")
    if "priorities" in info and (
        not isinstance(prio, dict) or not prio or not all(isinstance(v, int) for v in prio.values())
    ):
        errors.append("info.json: 'priorities' must map runner names to integers")
    if "platform" in info and not isinstance(info["platform"], list):
        errors.append("info.json: 'platform' must be a list, e.g. [\"all\"]")
    if errors:
        raise BuildError("\n".join(f"{where}: {e}" for e in errors))
    return info


def discover() -> Dict[str, Dict[str, Any]]:
    config = load_json(os.path.join(ROOT, "config.json"))
    for key in REQUIRED_CONFIG:
        if not isinstance(config, dict) or not config.get(key):
            raise BuildError(f"config.json: missing '{key}'")
    if not os.path.isdir(SOURCE):
        raise BuildError("source/ directory is missing")
    ids = sorted(d for d in os.listdir(SOURCE) if os.path.isdir(os.path.join(SOURCE, d)) and not d.startswith("."))
    if not ids:
        raise BuildError("source/ holds no plugins")
    problems: List[str] = []
    plugins: Dict[str, Dict[str, Any]] = {}
    for plugin_id in ids:
        try:
            plugins[plugin_id] = validate_plugin(plugin_id)
        except BuildError as e:
            problems.append(str(e))
    if problems:
        raise BuildError("\n".join(problems))
    return plugins


def make_zip(plugin_id: str) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for path, arcname in plugin_files(os.path.join(SOURCE, plugin_id)):
            zi = zipfile.ZipInfo(arcname, ZIP_DATE)
            zi.compress_type = zipfile.ZIP_DEFLATED
            zi.external_attr = 0o644 << 16
            with open(path, "rb") as f:
                z.writestr(zi, f.read())
    return buf.getvalue()


def zip_contents(data: bytes) -> Dict[str, bytes]:
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        return {n: z.read(n) for n in z.namelist() if not n.endswith("/")}


def build(out: str, base_url: str, plugins: Dict[str, Dict[str, Any]]) -> None:
    os.makedirs(out, exist_ok=True)
    # Drop plugins that were removed from source/ (directories with an info.json).
    for name in os.listdir(out):
        path = os.path.join(out, name)
        if name not in plugins and os.path.isfile(os.path.join(path, "info.json")):
            print(f"  removing {name}: no longer in source/")
            shutil.rmtree(path)
    for plugin_id, info in plugins.items():
        src = os.path.join(SOURCE, plugin_id)
        dest = os.path.join(out, plugin_id)
        os.makedirs(dest, exist_ok=True)
        zip_path = os.path.join(dest, f"{plugin_id}-{info['version']}.zip")
        data = make_zip(plugin_id)
        if os.path.exists(zip_path):
            with open(zip_path, "rb") as f:
                published = f.read()
            if zip_contents(published) != zip_contents(data):
                raise BuildError(
                    f"source/{plugin_id}: version {info['version']} is already published with different "
                    "contents. Bump 'version' in info.json."
                )
            print(f"  {plugin_id} {info['version']}: already published, unchanged")
        else:
            with open(zip_path, "wb") as f:
                f.write(data)
            print(f"  {plugin_id} {info['version']}: built {os.path.basename(zip_path)}")
        for name in sorted(os.listdir(src)):
            if name == "info.json" or name.startswith(METADATA_PREFIXES):
                shutil.copyfile(os.path.join(src, name), os.path.join(dest, name))

    config = load_json(os.path.join(ROOT, "config.json"))
    repo = {
        "repo": {
            "id": config["id"],
            "name": config["name"],
            "icon": config.get("icon", ""),
            "repo_data_directory": base_url,
            "repo_data_url": base_url + "repo.json",
        },
        "plugins": [plugins[p] for p in sorted(plugins)],
    }
    repo_json = os.path.join(out, "repo.json")
    with open(repo_json, "w", encoding="utf-8") as f:
        json.dump(repo, f, indent=4)
        f.write("\n")
    with open(repo_json, "rb") as f:
        checksum = hashlib.md5(f.read()).hexdigest()
    with open(repo_json + ".md5", "w", encoding="utf-8") as f:
        f.write(checksum)
    print(f"  wrote repo.json with {len(plugins)} plugin(s)")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--check", action="store_true", help="validate source/ and config.json only")
    parser.add_argument("--out", help="output directory (a checkout of the repo branch, or empty)")
    parser.add_argument("--base-url", default=DEFAULT_BASE_URL, help="public URL of the repo branch, ending in /")
    args = parser.parse_args()
    if not args.check and not args.out:
        parser.error("give --check or --out DIR")
    if not args.base_url.endswith("/"):
        parser.error("--base-url must end with /")
    try:
        plugins = discover()
        for plugin_id, info in plugins.items():
            print(f"  ok  {plugin_id} {info['version']}")
        if args.out:
            build(args.out, args.base_url, plugins)
    except BuildError as e:
        print(f"ERROR\n{e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
