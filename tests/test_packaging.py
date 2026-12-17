"""OAR-11 offline package build / install / exclusion tests."""

from __future__ import annotations

import hashlib
import os
import subprocess
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
BUILDER = REPO_ROOT / "packaging" / "build_offline_tarball.py"


class OfflineTarballTests(unittest.TestCase):
    def test_build_excludes_sensitive_and_includes_runtime(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            dist = Path(tmp) / "dist"
            env = dict(os.environ)
            env["SOURCE_COMMIT"] = "synthetic-commit"
            completed = subprocess.run(
                [
                    sys.executable,
                    str(BUILDER),
                    "--version",
                    "0.1.0-test",
                    "--dist-dir",
                    str(dist),
                ],
                capture_output=True,
                text=True,
                cwd=str(REPO_ROOT),
                env=env,
                timeout=60,
                check=False,
            )
            self.assertEqual(
                completed.returncode,
                0,
                completed.stdout + "\n" + completed.stderr,
            )
            archive = dist / "oar-0.1.0-test-linux.tar.gz"
            checksum_file = dist / "oar-0.1.0-test-linux.tar.gz.sha256"
            self.assertTrue(archive.is_file())
            self.assertTrue(checksum_file.is_file())

            digest = hashlib.sha256(archive.read_bytes()).hexdigest()
            listed = checksum_file.read_text(encoding="utf-8").split()[0]
            self.assertEqual(digest, listed)

            with tarfile.open(archive, "r:gz") as tar:
                names = set(tar.getnames())
            # Required payload.
            self.assertIn("oar-0.1.0-test-linux/src/oar/cli.py", names)
            self.assertIn("oar-0.1.0-test-linux/install.sh", names)
            self.assertIn("oar-0.1.0-test-linux/uninstall.sh", names)
            self.assertIn("oar-0.1.0-test-linux/docs/install.md", names)
            self.assertIn("oar-0.1.0-test-linux/docs/acceptance.md", names)
            self.assertIn(
                "oar-0.1.0-test-linux/samples/acceptance/synthetic.patch", names
            )
            self.assertIn("oar-0.1.0-test-linux/VERSION", names)
            self.assertIn("oar-0.1.0-test-linux/LICENSE", names)
            # Exclusions.
            joined = "\n".join(names)
            self.assertNotIn("/.git/", "/" + joined + "/")
            self.assertNotIn(".github/", joined)
            self.assertNotIn("/tests/", joined)
            self.assertNotIn("__pycache__", joined)
            self.assertNotIn(".env", joined)

    def test_install_preserves_existing_config_and_uninstall_keeps_data(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # Build a minimal staged package by copying allowlisted pieces.
            stage = root / "pkg"
            subprocess.run(
                [
                    sys.executable,
                    str(BUILDER),
                    "--version",
                    "0.1.0-test",
                    "--dist-dir",
                    str(root / "dist"),
                ],
                check=True,
                cwd=str(REPO_ROOT),
                capture_output=True,
                text=True,
                timeout=60,
            )
            archive = root / "dist" / "oar-0.1.0-test-linux.tar.gz"
            with tarfile.open(archive, "r:gz") as tar:
                tar.extractall(root / "extracted")
            stage = root / "extracted" / "oar-0.1.0-test-linux"

            prefix = root / "opt-oar"
            config_dir = root / "etc-oar"
            data_dir = root / "data-oar"
            log_dir = root / "log-oar"
            bin_dir = root / "bin"
            config_dir.mkdir(parents=True)
            existing = config_dir / "config.json"
            existing.write_text('{"version":1,"models":{"qwen":{}}}\n', encoding="utf-8")
            marker = data_dir / "knowledge" / "keep-me.md"
            marker.parent.mkdir(parents=True)
            marker.write_text("preserve\n", encoding="utf-8")

            install = subprocess.run(
                [
                    "bash",
                    str(stage / "install.sh"),
                    "--prefix",
                    str(prefix),
                    "--config-dir",
                    str(config_dir),
                    "--data-dir",
                    str(data_dir),
                    "--log-dir",
                    str(log_dir),
                    "--bin-dir",
                    str(bin_dir),
                ],
                capture_output=True,
                text=True,
                timeout=60,
                check=False,
            )
            self.assertEqual(
                install.returncode, 0, install.stdout + "\n" + install.stderr
            )
            self.assertTrue((bin_dir / "oar").is_file())
            self.assertEqual(
                existing.read_text(encoding="utf-8"),
                '{"version":1,"models":{"qwen":{}}}\n',
            )
            # Wrapper smoke.
            smoke = subprocess.run(
                [str(bin_dir / "oar"), "--version"],
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
            self.assertEqual(smoke.returncode, 0, smoke.stderr)
            self.assertIn("oar ", smoke.stdout)

            uninstall = subprocess.run(
                [
                    "bash",
                    str(stage / "uninstall.sh"),
                    "--prefix",
                    str(prefix),
                    "--bin-dir",
                    str(bin_dir),
                    "--config-dir",
                    str(config_dir),
                    "--data-dir",
                    str(data_dir),
                    "--log-dir",
                    str(log_dir),
                ],
                capture_output=True,
                text=True,
                timeout=60,
                check=False,
            )
            self.assertEqual(
                uninstall.returncode,
                0,
                uninstall.stdout + "\n" + uninstall.stderr,
            )
            self.assertFalse(prefix.exists())
            self.assertTrue(existing.is_file())
            self.assertTrue(marker.is_file())


if __name__ == "__main__":
    unittest.main()
