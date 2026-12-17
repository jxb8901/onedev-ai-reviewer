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
    def test_refuse_mismatched_source_commit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env = dict(os.environ)
            env["SOURCE_COMMIT"] = "0" * 40
            completed = subprocess.run(
                [
                    sys.executable,
                    str(BUILDER),
                    "--version",
                    "0.1.0-test",
                    "--dist-dir",
                    str(Path(tmp) / "dist"),
                ],
                capture_output=True,
                text=True,
                cwd=str(REPO_ROOT),
                env=env,
                timeout=60,
                check=False,
            )
            self.assertNotEqual(completed.returncode, 0)
            self.assertIn("does not match HEAD", completed.stderr)

    def test_build_excludes_untracked_secret_and_symlinks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            dist = Path(tmp) / "dist"
            # Plant untracked secret + symlink that must never be packed.
            secret = REPO_ROOT / "samples" / ".secret-untracked-for-test"
            link = REPO_ROOT / "samples" / "acceptance" / "leak.link"
            created = []
            try:
                secret.write_text("SYNTHETIC-SECRET-DO-NOT-PACK\n", encoding="utf-8")
                created.append(secret)
                if link.exists() or link.is_symlink():
                    link.unlink()
                link.symlink_to(Path("..") / secret.name)
                created.append(link)

                env = dict(os.environ)
                # Verified builds require SOURCE_COMMIT to match HEAD when set.
                head = subprocess.run(
                    ["git", "-C", str(REPO_ROOT), "rev-parse", "HEAD"],
                    capture_output=True,
                    text=True,
                    check=True,
                    timeout=30,
                ).stdout.strip()
                env["SOURCE_COMMIT"] = head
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
                digest = hashlib.sha256(archive.read_bytes()).hexdigest()
                listed = checksum_file.read_text(encoding="utf-8").split()[0]
                self.assertEqual(digest, listed)

                with tarfile.open(archive, "r:gz") as tar:
                    names = set(tar.getnames())
                    for member in tar.getmembers():
                        self.assertFalse(
                            member.issym() or member.islnk(),
                            member.name,
                        )
                joined = "\n".join(names)
                self.assertIn("oar-0.1.0-test-linux/src/oar/cli.py", names)
                self.assertIn("oar-0.1.0-test-linux/install.sh", names)
                self.assertIn("oar-0.1.0-test-linux/PACKAGE_META.txt", names)
                self.assertNotIn(".secret-untracked-for-test", joined)
                self.assertNotIn("leak.link", joined)
                self.assertNotIn("SYNTHETIC-SECRET", joined)
                self.assertNotIn("/.git/", joined)
                self.assertNotIn(".github/", joined)
                self.assertNotIn("/tests/", joined)
                meta = (dist / "oar-0.1.0-test-linux" / "PACKAGE_META.txt").read_text(
                    encoding="utf-8"
                )
                self.assertIn("runtime_version=", meta)
                self.assertIn(f"source_commit={head}", meta)
            finally:
                for path in created:
                    try:
                        path.unlink()
                    except OSError:
                        pass

    def test_install_marker_preserves_config_and_refuses_foreign_prefix(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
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
            existing.write_text(
                '{"version":1,"models":{"qwen":{}}}\n', encoding="utf-8"
            )
            marker = data_dir / "knowledge" / "keep-me.md"
            marker.parent.mkdir(parents=True)
            marker.write_text("preserve\n", encoding="utf-8")

            # Foreign prefix without ownership marker must be refused.
            foreign = root / "foreign-prefix"
            foreign.mkdir()
            (foreign / "not-oar.txt").write_text("nope\n", encoding="utf-8")
            refuse = subprocess.run(
                [
                    "bash",
                    str(stage / "install.sh"),
                    "--prefix",
                    str(foreign),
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
            self.assertEqual(refuse.returncode, 2, refuse.stdout + refuse.stderr)
            self.assertIn("without .oar-owned", refuse.stderr)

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
            self.assertTrue((prefix / ".oar-owned").is_file())
            self.assertTrue((bin_dir / "oar").is_file())
            wrapper = (bin_dir / "oar").read_text(encoding="utf-8")
            self.assertIn("OAR_OWNED_WRAPPER", wrapper)
            self.assertEqual(
                existing.read_text(encoding="utf-8"),
                '{"version":1,"models":{"qwen":{}}}\n',
            )
            smoke = subprocess.run(
                [str(bin_dir / "oar"), "--version"],
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
            self.assertEqual(smoke.returncode, 0, smoke.stderr)
            self.assertIn("oar ", smoke.stdout)

            # Unrelated wrapper must not be overwritten.
            alien_bin = root / "alien-bin"
            alien_bin.mkdir()
            alien = alien_bin / "oar"
            alien.write_text("#!/bin/sh\necho alien\n", encoding="utf-8")
            alien.chmod(0o755)
            clash = subprocess.run(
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
                    str(alien_bin),
                ],
                capture_output=True,
                text=True,
                timeout=60,
                check=False,
            )
            self.assertEqual(clash.returncode, 2)
            self.assertIn("unrelated wrapper", clash.stderr)
            self.assertEqual(alien.read_text(encoding="utf-8"), "#!/bin/sh\necho alien\n")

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

            # Purge of dangerous /etc-like basename without 'oar' refused.
            bad_purge = subprocess.run(
                [
                    "bash",
                    str(stage / "uninstall.sh"),
                    "--prefix",
                    str(root / "empty-owned"),
                    "--bin-dir",
                    str(root / "empty-bin"),
                    "--config-dir",
                    str(root / "etc"),
                    "--data-dir",
                    str(data_dir),
                    "--log-dir",
                    str(log_dir),
                    "--purge",
                ],
                capture_output=True,
                text=True,
                timeout=60,
                check=False,
            )
            # May fail earlier on missing marker / dangerous path; never 0.
            self.assertNotEqual(bad_purge.returncode, 0)


if __name__ == "__main__":
    unittest.main()
