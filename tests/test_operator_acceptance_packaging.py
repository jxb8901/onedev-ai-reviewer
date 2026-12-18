"""Strict operator handoff packaging tests (#40); synthetic repository only."""

import hashlib
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path

BUILDER = Path(__file__).resolve().parents[1] / "packaging" / "build_offline_tarball.py"
VERSION = "0.1.0.dev1"
STEM = "oar-" + VERSION + "-linux"
GUIDE = "docs/acceptance/" + VERSION + ".md"
GUIDE_TEXT = (
    "# OAR 0.1.0.dev1 Manual Acceptance\n\n"
    "## Acceptance checklist\n\n"
    "| ID | Status |\n|---|---|\n| A01 | PENDING |\n\n## Sign-off\n"
)


class OperatorAcceptancePackageTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "repo"
        self.root.mkdir()
        self.dist = Path(tmp.name) / "dist"
        files = {
            "VERSION": VERSION + "\n",
            "src/oar/__init__.py": '__version__ = "' + VERSION + '"\n',
            "src/oar/cli.py": "# synthetic CLI\n",
            "src/oar/http.py": "# synthetic HTTP\n",
            "src/oar/compat.py": "# synthetic compatibility\n",
            "packaging/install.sh": "#!/bin/sh\n",
            "packaging/uninstall.sh": "#!/bin/sh\n",
            "LICENSE": "synthetic license\n",
            "CHANGELOG.md": "## [" + VERSION + "]\n",
            "docs/install.md": "# Install\n",
            "docs/acceptance.md": "# Acceptance\n",
            GUIDE: GUIDE_TEXT,
            "tests/fixture.txt": "tracked but not packaged\n",
        }
        for rel, body in files.items():
            self.write(rel, body)
        shutil.copyfile(str(BUILDER), str(self.root / "packaging/build_offline_tarball.py"))
        self.git("init", "-q")
        self.git("config", "user.name", "OAR synthetic test")
        self.git("config", "user.email", "oar-test@example.invalid")
        self.git("config", "commit.gpgsign", "false")
        self.commit()

    def write(self, rel, body):
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body, encoding="utf-8")

    def git(self, *args):
        result = subprocess.run(
            ["git", "-C", str(self.root)] + list(args),
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            universal_newlines=True, check=True, timeout=30,
        )
        return result.stdout.strip()

    def commit(self):
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "synthetic fixture")
        self.head = self.git("rev-parse", "HEAD")

    def run_builder(self, *args, **kwargs):
        env = dict(os.environ)
        env.pop("OAR_PACKAGE_ALLOW_DIRTY", None)
        env.pop("SOURCE_COMMIT", None)
        if kwargs.get("source", True):
            env["SOURCE_COMMIT"] = kwargs.get("source_commit", self.head)
        if kwargs.get("dirty_override"):
            env["OAR_PACKAGE_ALLOW_DIRTY"] = "1"
        return subprocess.run(
            [sys.executable, str(self.root / "packaging/build_offline_tarball.py"),
             "--dist-dir", str(self.dist)] + list(args),
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            universal_newlines=True, cwd=str(self.root), env=env, timeout=60,
        )

    def assert_rejected(self, result, expected):
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertIn(expected, result.stderr)
        self.assertFalse((self.dist / (STEM + ".tar.gz")).exists())

    def test_verified_package_identity_guide_checksum_and_no_overwrite(self):
        # Untracked synthetic data is never included.
        self.write("docs/private-untracked.txt", "SYNTHETIC ONLY")
        built = self.run_builder("--acceptance")
        self.assertEqual(built.returncode, 0, built.stdout + built.stderr)
        archive = self.dist / (STEM + ".tar.gz")
        checksum = self.dist / (STEM + ".tar.gz.sha256")
        original = archive.read_bytes()
        self.assertEqual(hashlib.sha256(original).hexdigest() + "  " + archive.name,
                         checksum.read_text(encoding="utf-8").strip())
        with tarfile.open(str(archive), "r:gz") as tar:
            names = tar.getnames()
            self.assertIn(STEM + "/" + GUIDE, names)
            self.assertNotIn(STEM + "/docs/private-untracked.txt", names)
            self.assertNotIn(STEM + "/VERSION_NOTE.txt", names)
            self.assertNotIn(STEM + "/tests/fixture.txt", names)
            meta = tar.extractfile(STEM + "/PACKAGE_META.txt").read().decode("utf-8")
            self.assertIn("package_version=" + VERSION + "\n", meta)
            self.assertIn("runtime_version=" + VERSION + "\n", meta)
            self.assertIn("source_commit=" + self.head + "\n", meta)
            self.assertIn("dirty_override=0\n", meta)
            self.assertIn("purpose=operator_acceptance\n", meta)
            self.assertIn("acceptance_document=" + GUIDE + "\n", meta)
            self.assertEqual(tar.extractfile(STEM + "/" + GUIDE).read().decode("utf-8"),
                             GUIDE_TEXT)
        second = self.run_builder("--acceptance")
        self.assertNotEqual(second.returncode, 0)
        self.assertIn("refuses to overwrite", second.stderr)
        self.assertEqual(archive.read_bytes(), original)

    def test_missing_or_wrong_source_commit(self):
        self.assert_rejected(self.run_builder("--acceptance", source=False),
                             "requires SOURCE_COMMIT")
        self.assert_rejected(self.run_builder("--acceptance", source_commit="0" * 40),
                             "does not match HEAD")

    def test_dirty_tracked_even_outside_package_and_dirty_override(self):
        self.write("tests/fixture.txt", "dirty tracked file")
        self.assert_rejected(self.run_builder("--acceptance"), "clean tracked checkout")
        self.assert_rejected(self.run_builder("--acceptance", dirty_override=True),
                             "forbids dirty override")

    def test_version_mismatch(self):
        self.assert_rejected(self.run_builder("--acceptance", "--version", "0.1.0.dev2"),
                             "VERSION/runtime/archive mismatch")
        self.write("src/oar/__init__.py", '__version__ = "0.1.0.dev0"\n')
        self.commit()
        self.assert_rejected(self.run_builder("--acceptance"), "VERSION/runtime/archive mismatch")

    def test_untracked_or_mismatched_guide(self):
        self.git("rm", GUIDE)
        self.commit()
        self.write(GUIDE, GUIDE_TEXT)
        self.assert_rejected(self.run_builder("--acceptance"), "requires tracked guide")
        self.write(GUIDE, "# wrong guide\n")
        self.commit()
        self.assert_rejected(self.run_builder("--acceptance"), "guide identity/checklist missing")

    def test_changelog_and_ordinary_build_guard(self):
        self.assert_rejected(self.run_builder(), "requires --acceptance")
        self.write("CHANGELOG.md", "## [0.1.0.dev0]\n")
        self.commit()
        self.assert_rejected(self.run_builder("--acceptance"), "matching changelog version")
