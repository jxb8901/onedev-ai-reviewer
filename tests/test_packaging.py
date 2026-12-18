"""OAR-11 offline package build / install / exclusion tests."""


import hashlib
import importlib.util
import os
import subprocess
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
BUILDER = REPO_ROOT / "packaging" / "build_offline_tarball.py"


def _load_offline_builder():
    spec = importlib.util.spec_from_file_location(
        "oar_build_offline_tarball", str(BUILDER)
    )
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


offline_builder = _load_offline_builder()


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
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True,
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
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True,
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
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True,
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
                self.assertIn("dirty_override=0", meta)
                self.assertIn("evidence=git_tracked_allowlist", meta)
            finally:
                for path in created:
                    try:
                        path.unlink()
                    except OSError:
                        pass

    def test_dirty_override_test_only_and_labeled(self) -> None:
        env = dict(os.environ)
        env["OAR_PACKAGE_ALLOW_DIRTY"] = "1"

        with tempfile.TemporaryDirectory() as tmp:
            # CI-style version + dirty override must be refused.
            refuse_ci = subprocess.run(
                [
                    sys.executable,
                    str(BUILDER),
                    "--version",
                    "0.1.0-ci",
                    "--dist-dir",
                    str(Path(tmp) / "dist-ci"),
                ],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True,
                cwd=str(REPO_ROOT),
                env=env,
                timeout=60,
                check=False,
            )
            self.assertNotEqual(refuse_ci.returncode, 0)
            self.assertIn("test-only", refuse_ci.stderr)

            # SOURCE_COMMIT set (CI path) must refuse dirty override even
            # with a test version token.
            head = subprocess.run(
                ["git", "-C", str(REPO_ROOT), "rev-parse", "HEAD"],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True,
                check=True,
                timeout=30,
            ).stdout.strip()
            env_with_commit = dict(env)
            env_with_commit["SOURCE_COMMIT"] = head
            refuse_commit = subprocess.run(
                [
                    sys.executable,
                    str(BUILDER),
                    "--version",
                    "0.1.0-test-dirty",
                    "--dist-dir",
                    str(Path(tmp) / "dist-commit"),
                ],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True,
                cwd=str(REPO_ROOT),
                env=env_with_commit,
                timeout=60,
                check=False,
            )
            self.assertNotEqual(refuse_commit.returncode, 0)
            self.assertIn("SOURCE_COMMIT", refuse_commit.stderr)

            # Test-labeled dirty build is allowed and stamped clearly.
            env_test = dict(os.environ)
            env_test["OAR_PACKAGE_ALLOW_DIRTY"] = "1"
            env_test.pop("SOURCE_COMMIT", None)
            ok = subprocess.run(
                [
                    sys.executable,
                    str(BUILDER),
                    "--version",
                    "0.1.0-test-dirty",
                    "--dist-dir",
                    str(Path(tmp) / "dist-ok"),
                ],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True,
                cwd=str(REPO_ROOT),
                env=env_test,
                timeout=60,
                check=False,
            )
            self.assertEqual(ok.returncode, 0, ok.stdout + "\n" + ok.stderr)
            meta = (
                Path(tmp) / "dist-ok" / "oar-0.1.0-test-dirty-linux" / "PACKAGE_META.txt"
            ).read_text(encoding="utf-8")
            self.assertIn("dirty_override=1", meta)
            self.assertIn("evidence=dirty_worktree_test_only", meta)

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
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True,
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
                    str(root / "cfg-new"),
                    "--data-dir",
                    str(root / "data-new"),
                    "--log-dir",
                    str(root / "log-new"),
                    "--bin-dir",
                    str(bin_dir),
                ],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True,
                timeout=60,
                check=False,
            )
            self.assertEqual(refuse.returncode, 2, refuse.stdout + refuse.stderr)
            self.assertIn("without .oar-owned", refuse.stderr)

            # Fresh/empty external dirs may be claimed with .oar-owned.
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
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True,
                timeout=60,
                check=False,
            )
            self.assertEqual(
                install.returncode, 0, install.stdout + "\n" + install.stderr
            )
            self.assertTrue((prefix / ".oar-owned").is_file())
            self.assertTrue((config_dir / ".oar-owned").is_file())
            self.assertTrue((data_dir / ".oar-owned").is_file())
            self.assertTrue((log_dir / ".oar-owned").is_file())
            self.assertTrue((bin_dir / "oar").is_file())
            wrapper = (bin_dir / "oar").read_text(encoding="utf-8")
            self.assertIn("OAR_OWNED_WRAPPER", wrapper)

            existing = config_dir / "config.json"
            existing.write_text(
                '{"version":1,"models":{"qwen":{}}}\n', encoding="utf-8"
            )
            keep = data_dir / "knowledge" / "keep-me.md"
            keep.parent.mkdir(parents=True, exist_ok=True)
            keep.write_text("preserve\n", encoding="utf-8")

            smoke = subprocess.run(
                [str(bin_dir / "oar"), "--version"],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True,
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
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True,
                timeout=60,
                check=False,
            )
            self.assertEqual(clash.returncode, 2)
            self.assertIn("unrelated wrapper", clash.stderr)
            self.assertEqual(alien.read_text(encoding="utf-8"), "#!/bin/sh\necho alien\n")

            # Reinstall preserves operator config and already-owned markers.
            reinstall = subprocess.run(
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
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True,
                timeout=60,
                check=False,
            )
            self.assertEqual(
                reinstall.returncode, 0, reinstall.stdout + reinstall.stderr
            )
            self.assertEqual(
                existing.read_text(encoding="utf-8"),
                '{"version":1,"models":{"qwen":{}}}\n',
            )
            self.assertTrue(keep.is_file())
            self.assertTrue((config_dir / ".oar-owned").is_file())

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
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True,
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
            self.assertTrue(keep.is_file())
            self.assertTrue((config_dir / ".oar-owned").is_file())

            # Reinstall for purge checks; strip config marker → refuse, no rm.
            reinstall2 = subprocess.run(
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
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True,
                timeout=60,
                check=False,
            )
            self.assertEqual(
                reinstall2.returncode, 0, reinstall2.stdout + reinstall2.stderr
            )
            (config_dir / ".oar-owned").unlink()
            bad_purge = subprocess.run(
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
                    "--purge",
                ],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True,
                timeout=60,
                check=False,
            )
            self.assertNotEqual(bad_purge.returncode, 0)
            self.assertIn("missing .oar-owned", bad_purge.stderr)
            self.assertTrue(prefix.exists())
            self.assertTrue((bin_dir / "oar").is_file())
            self.assertTrue(existing.is_file())

            # Dangerous root path refused before any destructive action.
            dangerous_purge = subprocess.run(
                [
                    "bash",
                    str(stage / "uninstall.sh"),
                    "--prefix",
                    str(prefix),
                    "--bin-dir",
                    str(bin_dir),
                    "--config-dir",
                    "/etc",
                    "--data-dir",
                    str(data_dir),
                    "--log-dir",
                    str(log_dir),
                    "--purge",
                ],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True,
                timeout=60,
                check=False,
            )
            self.assertNotEqual(dangerous_purge.returncode, 0)
            self.assertIn("dangerous purge target", dangerous_purge.stderr)
            self.assertTrue(prefix.exists())
            self.assertTrue((bin_dir / "oar").is_file())

            # Restore marker and purge successfully.
            (config_dir / ".oar-owned").write_text(
                "oar_owned=1\nrole=config\n", encoding="utf-8"
            )
            good_purge = subprocess.run(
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
                    "--purge",
                ],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True,
                timeout=60,
                check=False,
            )
            self.assertEqual(
                good_purge.returncode,
                0,
                good_purge.stdout + "\n" + good_purge.stderr,
            )
            self.assertFalse(prefix.exists())
            self.assertFalse(config_dir.exists())
            self.assertFalse(data_dir.exists())
            self.assertFalse(log_dir.exists())

            # Regression: preexisting unowned nonempty external dir must not
            # receive .oar-owned; purge must then refuse with no deletions.
            foreign_cfg = root / "foreign-cfg"
            foreign_cfg.mkdir()
            foreign_file = foreign_cfg / "operator.json"
            foreign_file.write_text('{"keep":true}\n', encoding="utf-8")
            prefix2 = root / "opt-oar-2"
            bin2 = root / "bin-2"
            data2 = root / "data-oar-2"
            log2 = root / "log-oar-2"
            claim_install = subprocess.run(
                [
                    "bash",
                    str(stage / "install.sh"),
                    "--prefix",
                    str(prefix2),
                    "--config-dir",
                    str(foreign_cfg),
                    "--data-dir",
                    str(data2),
                    "--log-dir",
                    str(log2),
                    "--bin-dir",
                    str(bin2),
                ],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True,
                timeout=60,
                check=False,
            )
            self.assertEqual(
                claim_install.returncode,
                0,
                claim_install.stdout + "\n" + claim_install.stderr,
            )
            self.assertIn("preserving unowned nonempty", claim_install.stdout)
            self.assertFalse((foreign_cfg / ".oar-owned").exists())
            self.assertTrue((prefix2 / ".oar-owned").is_file())
            self.assertTrue((data2 / ".oar-owned").is_file())
            self.assertTrue((log2 / ".oar-owned").is_file())
            self.assertEqual(foreign_file.read_text(encoding="utf-8"), '{"keep":true}\n')

            claim_purge = subprocess.run(
                [
                    "bash",
                    str(stage / "uninstall.sh"),
                    "--prefix",
                    str(prefix2),
                    "--bin-dir",
                    str(bin2),
                    "--config-dir",
                    str(foreign_cfg),
                    "--data-dir",
                    str(data2),
                    "--log-dir",
                    str(log2),
                    "--purge",
                ],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True,
                timeout=60,
                check=False,
            )
            self.assertNotEqual(claim_purge.returncode, 0)
            self.assertIn("missing .oar-owned", claim_purge.stderr)
            self.assertTrue(prefix2.exists())
            self.assertTrue((bin2 / "oar").is_file())
            self.assertTrue(foreign_cfg.exists())
            self.assertTrue(foreign_file.is_file())
            self.assertTrue(data2.exists())
            self.assertTrue(log2.exists())


class AcceptancePackageIdentityTests(unittest.TestCase):
    """#40 designated acceptance package identity enforcement."""

    def test_designated_acceptance_version_detection(self) -> None:
        self.assertTrue(
            offline_builder.is_designated_acceptance_version("0.1.0.dev1")
        )
        self.assertTrue(
            offline_builder.is_designated_acceptance_version("0.1.0-rc1")
        )
        self.assertTrue(offline_builder.is_designated_acceptance_version("0.1.0"))
        self.assertFalse(
            offline_builder.is_designated_acceptance_version("0.1.0-ci")
        )
        self.assertFalse(
            offline_builder.is_designated_acceptance_version("0.1.0-test")
        )
        self.assertFalse(
            offline_builder.is_designated_acceptance_version("0.1.0.dev1-test")
        )

    def test_tree_versions_align_with_acceptance_document(self) -> None:
        file_version = (REPO_ROOT / "VERSION").read_text(encoding="utf-8").strip()
        runtime = offline_builder._read_runtime_version()
        self.assertEqual(file_version, runtime)
        self.assertTrue(
            offline_builder.is_designated_acceptance_version(file_version),
            "VERSION must be a designated acceptance package for this handoff",
        )
        doc = REPO_ROOT / offline_builder.acceptance_document_relpath(
            file_version
        )
        self.assertTrue(doc.is_file(), "missing {0}".format(doc))
        head = "\n".join(doc.read_text(encoding="utf-8").splitlines()[:80])
        self.assertIn(file_version, head)

    def test_acceptance_build_requires_source_commit(self) -> None:
        version = (REPO_ROOT / "VERSION").read_text(encoding="utf-8").strip()
        env = dict(os.environ)
        env.pop("SOURCE_COMMIT", None)
        env.pop("OAR_PACKAGE_ALLOW_DIRTY", None)
        with tempfile.TemporaryDirectory() as tmp:
            completed = subprocess.run(
                [
                    sys.executable,
                    str(BUILDER),
                    "--version",
                    version,
                    "--dist-dir",
                    str(Path(tmp) / "dist"),
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                universal_newlines=True,
                cwd=str(REPO_ROOT),
                env=env,
                timeout=60,
                check=False,
            )
        self.assertNotEqual(completed.returncode, 0)
        self.assertIn("SOURCE_COMMIT", completed.stderr)

    def test_acceptance_build_refuses_version_override_mismatch(self) -> None:
        env = dict(os.environ)
        env["SOURCE_COMMIT"] = "0" * 40
        with tempfile.TemporaryDirectory() as tmp:
            completed = subprocess.run(
                [
                    sys.executable,
                    str(BUILDER),
                    "--version",
                    "0.1.0.dev999",
                    "--dist-dir",
                    str(Path(tmp) / "dist"),
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                universal_newlines=True,
                cwd=str(REPO_ROOT),
                env=env,
                timeout=60,
                check=False,
            )
        self.assertNotEqual(completed.returncode, 0)
        combined = completed.stdout + "\n" + completed.stderr
        self.assertTrue(
            "must match VERSION" in combined or "does not match HEAD" in combined,
            combined,
        )

    def test_acceptance_package_contains_document_and_matching_meta(
        self,
    ) -> None:
        version = (REPO_ROOT / "VERSION").read_text(encoding="utf-8").strip()
        head = subprocess.run(
            ["git", "-C", str(REPO_ROOT), "rev-parse", "HEAD"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            universal_newlines=True,
            check=True,
            timeout=30,
        ).stdout.strip()
        env = dict(os.environ)
        env["SOURCE_COMMIT"] = head
        env.pop("OAR_PACKAGE_ALLOW_DIRTY", None)
        with tempfile.TemporaryDirectory() as tmp:
            dist = Path(tmp) / "dist"
            completed = subprocess.run(
                [
                    sys.executable,
                    str(BUILDER),
                    "--dist-dir",
                    str(dist),
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                universal_newlines=True,
                cwd=str(REPO_ROOT),
                env=env,
                timeout=120,
                check=False,
            )
            self.assertEqual(
                completed.returncode,
                0,
                completed.stdout + "\n" + completed.stderr,
            )
            archive = dist / "oar-{0}-linux.tar.gz".format(version)
            self.assertTrue(archive.is_file())
            digest = hashlib.sha256(archive.read_bytes()).hexdigest()
            listed = (
                dist / "oar-{0}-linux.tar.gz.sha256".format(version)
            ).read_text(encoding="utf-8").split()[0]
            self.assertEqual(digest, listed)
            doc_member = "oar-{0}-linux/docs/acceptance/{0}.md".format(version)
            with tarfile.open(archive, "r:gz") as tar:
                names = set(tar.getnames())
                self.assertIn(doc_member, names)
                self.assertNotIn(
                    "oar-{0}-linux/VERSION_NOTE.txt".format(version), names
                )
            meta = (
                dist / "oar-{0}-linux".format(version) / "PACKAGE_META.txt"
            ).read_text(encoding="utf-8")
            self.assertIn("package_version={0}".format(version), meta)
            self.assertIn("runtime_version={0}".format(version), meta)
            self.assertIn("source_commit={0}".format(head), meta)
            self.assertIn("package_kind=operator_acceptance", meta)
            self.assertIn(
                "acceptance_document=docs/acceptance/{0}.md".format(version),
                meta,
            )
            # Installed wrapper version identity via staged tree.
            stage = dist / "oar-{0}-linux".format(version)
            smoke = subprocess.run(
                [
                    sys.executable,
                    "-c",
                    "import sys; sys.path.insert(0, 'src'); "
                    "import oar; print('oar ' + oar.__version__)",
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                universal_newlines=True,
                cwd=str(stage),
                timeout=30,
                check=False,
            )
            self.assertEqual(smoke.returncode, 0, smoke.stderr)
            self.assertEqual(smoke.stdout.strip(), "oar {0}".format(version))


if __name__ == "__main__":
    unittest.main()
