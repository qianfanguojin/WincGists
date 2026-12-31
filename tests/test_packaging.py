"""Tests for the reproducible runtime packaging used by the release workflow."""

from __future__ import annotations

import copy
import hashlib
import importlib.util
import json
import tempfile
import unittest
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("wincgists_packaging", ROOT / "scripts" / "package.py")
assert SPEC and SPEC.loader
packaging = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(packaging)


class PackagingTests(unittest.TestCase):
    def test_builds_six_identical_deterministic_runtime_archives(self) -> None:
        expected = (ROOT / "plugins" / "wincgists" / "main.py").read_bytes().replace(b"\r\n", b"\n")
        with tempfile.TemporaryDirectory() as tmp:
            first = packaging.build_all(Path(tmp) / "first")
            second = packaging.build_all(Path(tmp) / "second")
            self.assertEqual([item["target"] for item in first], list(packaging.TARGETS))
            self.assertEqual(len(first), 6)
            self.assertEqual(
                {item["name"] for item in first},
                {f"wincgists-{target}.zip" for target in packaging.TARGETS},
            )
            self.assertEqual(len({item["sha256"] for item in first}), 1)
            self.assertEqual(
                [item["sha256"] for item in first],
                [item["sha256"] for item in second],
            )
            for item in first:
                path = item["path"]
                data = path.read_bytes()
                self.assertEqual(len(data), item["size"])
                self.assertEqual(hashlib.sha256(data).hexdigest(), item["sha256"])
                with zipfile.ZipFile(path) as bundle:
                    self.assertEqual(bundle.namelist(), ["main.py"])
                    info = bundle.getinfo("main.py")
                    self.assertEqual(info.compress_type, zipfile.ZIP_STORED)
                    self.assertEqual(info.date_time, packaging.TIMESTAMP)
                    self.assertEqual(info.create_system, 3)
                    self.assertEqual((info.external_attr >> 16) & 0o777, 0o755)
                    self.assertEqual(bundle.read("main.py"), expected)

    def test_manifest_matches_built_archives_and_winc_bin_command(self) -> None:
        manifest = json.loads((ROOT / "plugins" / "wincgists" / "plugin.json").read_text(encoding="utf-8"))
        with tempfile.TemporaryDirectory() as tmp:
            results = packaging.build_all(tmp)
        self.assertEqual(packaging.verify(manifest, results), [])
        self.assertEqual(manifest["platforms"], list(packaging.PLATFORMS))
        self.assertEqual(manifest["main"]["platforms"], list(packaging.PLATFORMS))
        self.assertEqual(set(manifest["main"]["binaries"]), set(packaging.TARGETS))
        for command in manifest["main"]["command"].values():
            self.assertIn("${plugin:dir}/.winc-bin/main.py", command)
        for item in results:
            entry = manifest["main"]["binaries"][item["target"]]
            self.assertEqual(entry["sha256"], item["sha256"])
            self.assertEqual(entry["size"], item["size"])
            self.assertEqual(
                entry["url"],
                f"https://github.com/qianfanguojin/WincGists/releases/download/"
                f"v{manifest['version']}/{item['name']}",
            )
        self.assertEqual(manifest["categories"], ["snippets", "tools"])

    def test_verify_reports_missing_mismatched_and_legacy_command_entries(self) -> None:
        manifest = json.loads((ROOT / "plugins" / "wincgists" / "plugin.json").read_text(encoding="utf-8"))
        with tempfile.TemporaryDirectory() as tmp:
            results = packaging.build_all(tmp)
        broken = copy.deepcopy(manifest)
        del broken["main"]["binaries"]["windows-x64"]
        broken["main"]["binaries"]["linux-x64"]["sha256"] = "0" * 64
        broken["main"]["command"]["windows"] = "python ${plugin:dir}/main.py"
        problems = packaging.verify(broken, results)
        self.assertTrue(any("missing windows-x64" in problem for problem in problems))
        self.assertTrue(any("linux-x64 sha256 differs" in problem for problem in problems))
        self.assertTrue(any("main.command.windows" in problem for problem in problems))

    def test_main_block_replacement_only_changes_main_and_stays_valid_json(self) -> None:
        original = (ROOT / "plugins" / "wincgists" / "plugin.json").read_bytes().decode("utf-8")
        manifest = json.loads(original)
        changed = copy.deepcopy(manifest)
        changed["main"]["binaries"]["windows-x64"]["sha256"] = "f" * 64
        updated = packaging.replace_main(original, changed["main"])
        self.assertEqual(json.loads(updated), changed)
        before_rest = original[original.index('  "contributes"'):]
        after_rest = updated[updated.index('  "contributes"'):]
        self.assertEqual(after_rest, before_rest)

    def test_extracted_archive_is_valid_python(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "dist"
            packaging.build_all(output)
            destination = Path(tmp) / "runtime"
            packaging.extract(output, destination)
            extracted = destination / "main.py"
            self.assertTrue(extracted.is_file())
            compile(extracted.read_text(encoding="utf-8"), str(extracted), "exec")


if __name__ == "__main__":
    unittest.main()
