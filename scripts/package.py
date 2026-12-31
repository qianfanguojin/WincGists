#!/usr/bin/env python3
"""Build the WincGists runtime archives and keep plugin.json in sync.

Winc installs code plugins from a GitHub Release: each supported platform and
architecture needs a ZIP archive, and the manifest records its URL, byte size
and SHA-256. WincGists is pure Python, so every target carries the same
byte-for-byte reproducible archive containing ``main.py`` at its root.

Modes:
  (default)          build the six archives into the output directory
  --verify           build them and verify plugin.json main.binaries
  --update-manifest  build them and update plugin.json main.binaries
  --extract DIR      also extract the runtime payload (for local development)
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PLUGIN_DIR = ROOT / "plugins" / "wincgists"
MANIFEST = PLUGIN_DIR / "plugin.json"
REPOSITORY = "qianfanguojin/WincGists"
PLATFORMS = ("macos", "linux", "windows")
TARGETS = tuple(f"{platform}-{arch}" for platform in PLATFORMS for arch in ("arm64", "x64"))
ARCHIVE_PREFIX = "wincgists"
# ZIP epoch. A fixed timestamp, fixed modes, sorted entries and no compression
# make the archives identical on Windows and on GitHub's Linux runners.
TIMESTAMP = (1980, 1, 1, 0, 0, 0)
RUNTIME_SUFFIX = "${plugin:dir}/.winc-bin/main.py"


def archive_name(target: str) -> str:
    return f"{ARCHIVE_PREFIX}-{target}.zip"


def payload():
    """Yield (archive name, bytes, unix mode) for every runtime file."""
    source = PLUGIN_DIR / "main.py"
    # Git checks out LF on Linux; normalize a CRLF working copy on Windows so
    # the archive digest does not depend on core.autocrlf.
    data = source.read_bytes().replace(b"\r\n", b"\n")
    yield "main.py", data, 0o755


def build(target: str, output: str | Path) -> Path:
    output = Path(output)
    output.mkdir(parents=True, exist_ok=True)
    archive = output / archive_name(target)
    with zipfile.ZipFile(archive, "w") as bundle:
        for name, data, mode in payload():
            info = zipfile.ZipInfo(name, TIMESTAMP)
            info.create_system = 3
            info.external_attr = (0o100000 | mode) << 16
            info.compress_type = zipfile.ZIP_STORED
            bundle.writestr(info, data)
    return archive


def build_all(output: str | Path) -> list[dict]:
    results = []
    for target in TARGETS:
        archive = build(target, output)
        data = archive.read_bytes()
        results.append(
            {
                "target": target,
                "name": archive.name,
                "path": archive,
                "size": len(data),
                "sha256": hashlib.sha256(data).hexdigest(),
            }
        )
    return results


def render_binaries(results: list[dict], version: str) -> dict:
    return {
        item["target"]: {
            "url": (
                f"https://github.com/{REPOSITORY}/releases/download/"
                f"v{version}/{item['name']}"
            ),
            "sha256": item["sha256"],
            "size": item["size"],
        }
        for item in results
    }


def verify(manifest: dict, results: list[dict]) -> list[str]:
    problems: list[str] = []
    main = manifest.get("main", {})
    declared = main.get("binaries", {})
    built = {item["target"]: item for item in results}
    for target in TARGETS:
        item = built.get(target)
        entry = declared.get(target)
        if item is None:
            problems.append(f"missing built archive for {target}")
            continue
        if entry is None:
            problems.append(f"missing {target} in plugin.json main.binaries")
            continue
        expected = render_binaries([item], manifest["version"])[target]
        for field in ("url", "sha256", "size"):
            if entry.get(field) != expected[field]:
                problems.append(
                    f"{target} {field} differs: manifest {entry.get(field)!r}, "
                    f"built {expected[field]!r}"
                )
    for target in sorted(set(declared) - set(TARGETS)):
        problems.append(f"unexpected {target} in plugin.json main.binaries")
    for platform, command in (main.get("command") or {}).items():
        if RUNTIME_SUFFIX not in command:
            problems.append(
                f"main.command.{platform} does not start the downloaded runtime "
                f"({RUNTIME_SUFFIX})"
            )
    return problems


def _matching_brace(text: str, open_index: int) -> int:
    depth = 0
    in_string = False
    escaped = False
    for index in range(open_index, len(text)):
        char = text[index]
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            continue
        if char == '"':
            in_string = True
        elif char in "{[":
            depth += 1
        elif char in "}]":
            depth -= 1
            if depth == 0:
                return index
    raise ValueError("unterminated JSON object")


def replace_main(text: str, main: dict) -> str:
    """Replace only the top-level ``main`` block, leaving the rest untouched."""
    match = re.search(r'^  "main":\s*\{', text, flags=re.MULTILINE)
    if match is None:
        raise ValueError("plugin.json has no top-level main block")
    open_index = text.index("{", match.start())
    close_index = _matching_brace(text, open_index)
    dumped = json.dumps(main, ensure_ascii=False, indent=2).splitlines()
    # ``text[:open_index]`` already ends with ``  "main": ``; indent only the
    # continuation lines relative to the top-level property.
    replacement = dumped[0] + "\n" + "\n".join("  " + line for line in dumped[1:])
    return text[:open_index] + replacement + text[close_index + 1 :]


def update_manifest(results: list[dict]) -> None:
    manifest = json.loads(MANIFEST.read_text(encoding="utf-8"))
    manifest["main"]["platforms"] = list(PLATFORMS)
    manifest["main"]["binaries"] = render_binaries(results, manifest["version"])
    text = replace_main(MANIFEST.read_bytes().decode("utf-8"), manifest["main"])
    # Refuse to write if the textual replacement is not the intended JSON.
    if json.loads(text) != manifest:
        raise ValueError("refusing to write plugin.json: main block mismatch")
    MANIFEST.write_bytes(text.encode("utf-8"))


def extract(output: str | Path, destination: str | Path) -> None:
    destination = Path(destination)
    destination.mkdir(parents=True, exist_ok=True)
    archive = Path(output) / archive_name(TARGETS[0])
    with zipfile.ZipFile(archive) as bundle:
        for name in bundle.namelist():
            (destination / name).write_bytes(bundle.read(name))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("-o", "--output", default="dist", help="output directory (default: dist)")
    parser.add_argument("--json", action="store_true", help="print sizes and digests as JSON")
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--verify", action="store_true", help="verify plugin.json against the built archives")
    action.add_argument("--update-manifest", action="store_true", help="rewrite main.binaries in plugin.json")
    parser.add_argument("--extract", metavar="DIR", help="also extract runtime files for local development")
    args = parser.parse_args(argv)

    results = build_all(args.output)

    if args.update_manifest:
        update_manifest(results)
        print("Updated plugin.json main.binaries (version %s)" % json.loads(
            MANIFEST.read_text(encoding="utf-8"))["version"])
    if args.verify:
        problems = verify(json.loads(MANIFEST.read_text(encoding="utf-8")), results)
        if problems:
            for problem in problems:
                print("verify: " + problem, file=sys.stderr)
            return 1
        print("Verified plugin.json main.binaries against %d archives" % len(results))
    if args.extract:
        extract(args.output, args.extract)
        print("Extracted runtime files to %s" % args.extract)

    if args.json:
        print(json.dumps([{k: v for k, v in item.items() if k != "path"} for item in results], indent=2))
    elif not args.verify and not args.update_manifest:
        for item in results:
            print("%s  %d  %s" % (item["name"], item["size"], item["sha256"]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
