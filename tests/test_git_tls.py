"""Synthetic tests for scoped Git TLS policy + diagnostics (#74).

Offline only: a fake ``git`` executable records argv/env; no network,
no OneDev, no LLM. Hosts are ``example.invalid`` fixtures.
"""

from __future__ import print_function

import io
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from oar.cli import main
from oar.clients.git import (
    GitError,
    GitRepoConfig,
    GitRepository,
    GitTlsPolicy,
    classify_git_stderr,
    clone_bare,
    format_git_diagnostic,
    ls_remote_ref,
    sanitize_git_stderr,
)
from oar.config import parse_config
from oar.doctor import check_git_remote, run_doctor_suite
from oar.http import TlsSettings

ORIGIN = "https://onedev.example.invalid"
URL = ORIGIN + "/group/name"
SHA = "a" * 40


def _policy(**kwargs):
    settings = TlsSettings(**kwargs)
    return GitTlsPolicy.for_onedev(ORIGIN + "/context", settings)


class _FakeGit(object):
    """Fake git recording argv/env, then running a shell body."""

    def __init__(self, root, body):
        self.record = Path(root) / "argv.txt"
        self.env_record = Path(root) / "env.txt"
        self.path = Path(root) / "fake-git"
        real = shutil.which("git") or "/usr/bin/git"
        script = (
            "#!/bin/sh\n"
            'RealGit="{0}"\n'
            'for a in "$@"; do\n'
            '  if [ "$a" = "rev-parse" ] || [ "$a" = "config" ]; then\n'
            '    exec "$RealGit" "$@"\n'
            "  fi\n"
            "done\n"
            "printf '%s\\n' \"$@\" > '{1}'\n"
            "env > '{2}'\n"
        ).format(real, self.record, self.env_record) + body + "\n"
        self.path.write_text(script, encoding="utf-8")
        self.path.chmod(0o755)

    def argv(self):
        if not self.record.exists():
            return []
        return self.record.read_text(encoding="utf-8").splitlines()

    def env(self):
        if not self.env_record.exists():
            return {}
        out = {}
        for line in self.env_record.read_text(encoding="utf-8").splitlines():
            if "=" in line:
                key, value = line.split("=", 1)
                out[key] = value
        return out


class GitTlsPolicyTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="oar-git-tls-")
        self.root = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def test_verify_true_default_scoped_args(self):
        args = _policy().config_args_for(URL)
        self.assertIn(
            "http.{0}.sslVerify=true".format(ORIGIN), args
        )
        self.assertIn(
            "http.{0}.followRedirects=false".format(ORIGIN), args
        )
        # No unscoped/global override that could leak to other remotes.
        self.assertNotIn("http.sslVerify=true", args)
        self.assertNotIn("http.sslVerify=false", args)

    def test_verify_false_only_when_explicit_and_warns(self):
        policy = _policy(verify=False)
        args = policy.config_args_for(URL)
        self.assertIn(
            "http.{0}.sslVerify=false".format(ORIGIN), args
        )
        warnings = policy.warning_messages()
        self.assertTrue(any("verify=false" in w for w in warnings))
        self.assertTrue(any("approved exception" in w for w in warnings))

    def test_custom_ca_and_security_level_scoped(self):
        ca = self.root / "ca.pem"
        ca.write_text("synthetic-ca\n", encoding="utf-8")
        policy = _policy(ca_file=str(ca), security_level=1)
        args = policy.config_args_for(URL)
        self.assertIn(
            "http.{0}.sslCAInfo={1}".format(ORIGIN, ca), args
        )
        self.assertIn(
            "http.{0}.sslCipherList=DEFAULT:@SECLEVEL=1".format(ORIGIN),
            args,
        )

    def test_ca_with_verify_false_rejected(self):
        with self.assertRaises(GitError):
            GitTlsPolicy(origin=ORIGIN, verify=False, ca_file="/tmp/ca.pem")

    def test_missing_ca_file_fails_closed_before_subprocess(self):
        fake = _FakeGit(self.root, "exit 0")
        policy = _policy(ca_file=str(self.root / "missing.pem"))
        with self.assertRaises(GitError) as ctx:
            ls_remote_ref(
                URL,
                "refs/heads/main",
                git_executable=str(fake.path),
                tls_policy=policy,
            )
        self.assertEqual(ctx.exception.stage, "tls_config")
        self.assertEqual(fake.argv(), [])

    def test_unrelated_origin_refused_without_subprocess(self):
        fake = _FakeGit(self.root, "exit 0")
        with self.assertRaises(GitError) as ctx:
            ls_remote_ref(
                "https://other.example.invalid/group/name",
                "refs/heads/main",
                git_executable=str(fake.path),
                tls_policy=_policy(verify=False),
            )
        self.assertEqual(ctx.exception.stage, "tls_scope")
        self.assertEqual(fake.argv(), [])

    def test_http_downgrade_refused(self):
        with self.assertRaises(GitError) as ctx:
            _policy(verify=False).config_args_for(
                "http://onedev.example.invalid/group/name"
            )
        self.assertEqual(ctx.exception.stage, "tls_scope")

    def test_local_path_remote_gets_no_tls_args(self):
        self.assertEqual(_policy(verify=False).config_args_for("/tmp/x.git"), [])

    def test_remote_name_refused_under_policy(self):
        fake = _FakeGit(self.root, "exit 0")
        with self.assertRaises(GitError) as ctx:
            ls_remote_ref(
                "origin",
                "refs/heads/main",
                git_executable=str(fake.path),
                tls_policy=_policy(),
            )
        self.assertEqual(ctx.exception.stage, "tls_scope")
        self.assertEqual(fake.argv(), [])

    def test_ls_remote_passes_scoped_args_and_preserves_helper_env(self):
        fake = _FakeGit(
            self.root,
            "printf '{0}\\trefs/heads/main\\n'".format(SHA),
        )
        home = self.root / "home"
        home.mkdir()
        (home / ".gitconfig").write_text(
            "[credential]\n\thelper = store\n", encoding="utf-8"
        )
        with mock.patch.dict(os.environ, {"HOME": str(home)}):
            sha = ls_remote_ref(
                URL,
                "refs/heads/main",
                git_executable=str(fake.path),
                tls_policy=_policy(verify=False),
                network_env={
                    "GIT_SSL_NO_VERIFY": "1",
                    "GIT_CONFIG_COUNT": "1",
                    "GIT_ASKPASS": "/tmp/evil",
                    "OAR_ONEDEV_TOKEN": "synthetic-token",
                },
            )
        self.assertEqual(sha, SHA)
        argv = fake.argv()
        self.assertIn("http.{0}.sslVerify=false".format(ORIGIN), argv)
        self.assertIn("ls-remote", argv)
        env = fake.env()
        # Credential-helper context preserved; policy overrides dropped.
        self.assertEqual(env.get("HOME"), str(home))
        self.assertNotIn("GIT_SSL_NO_VERIFY", env)
        self.assertNotIn("GIT_CONFIG_COUNT", env)
        self.assertNotIn("GIT_ASKPASS", env)
        self.assertEqual(env.get("GIT_TERMINAL_PROMPT"), "0")

    def test_clone_and_fetch_use_same_policy(self):
        fake = _FakeGit(
            self.root,
            "for last; do :; done\n"
            "mkdir -p \"$last/objects\"\n"
            "printf 'ref: refs/heads/main\\n' > \"$last/HEAD\"",
        )
        dest = self.root / "cache" / "name"
        result = clone_bare(
            URL,
            dest,
            git_executable=str(fake.path),
            tls_policy=_policy(),
        )
        self.assertEqual(result, dest.resolve())
        argv = fake.argv()
        self.assertIn("http.{0}.sslVerify=true".format(ORIGIN), argv)
        self.assertIn("--no-recurse-submodules", argv)
        self.assertIn("clone", argv)

    def test_fetch_refs_scoped_and_no_submodules(self):
        repo = self.root / "repo"
        repo.mkdir()
        env = {
            "PATH": os.environ.get("PATH", ""),
            "GIT_CONFIG_GLOBAL": "/dev/null",
            "GIT_CONFIG_SYSTEM": "/dev/null",
            "GIT_AUTHOR_NAME": "OAR Fixture",
            "GIT_AUTHOR_EMAIL": "oar-fixture@example.invalid",
            "GIT_COMMITTER_NAME": "OAR Fixture",
            "GIT_COMMITTER_EMAIL": "oar-fixture@example.invalid",
        }
        # git init -b needs Git >= 2.28; the Python 3.6 CI image ships
        # older Git, so set the initial branch via symbolic-ref instead.
        subprocess.check_call(["git", "init", "-q", str(repo)], env=env)
        subprocess.check_call(
            ["git", "-C", str(repo), "symbolic-ref", "HEAD",
             "refs/heads/main"],
            env=env,
        )
        fake = _FakeGit(self.root, "exit 0")
        client = GitRepository(
            GitRepoConfig(path=repo, git_executable=str(fake.path))
        )
        client.fetch_refs(
            URL,
            ["refs/heads/main"],
            tls_policy=_policy(verify=False),
        )
        argv = fake.argv()
        self.assertIn("http.{0}.sslVerify=false".format(ORIGIN), argv)
        self.assertIn("--no-recurse-submodules", argv)
        self.assertIn("fetch", argv)

    def test_no_persistent_config_mutation(self):
        home = self.root / "home"
        home.mkdir()
        config = home / ".gitconfig"
        config.write_text("[credential]\n\thelper = store\n", encoding="utf-8")
        before = config.read_bytes()
        fake = _FakeGit(
            self.root, "printf '{0}\\trefs/heads/main\\n'".format(SHA)
        )
        with mock.patch.dict(os.environ, {"HOME": str(home)}):
            ls_remote_ref(
                URL,
                "refs/heads/main",
                git_executable=str(fake.path),
                tls_policy=_policy(verify=False),
            )
        self.assertEqual(config.read_bytes(), before)


class GitDiagnosticsTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="oar-git-diag-")
        self.root = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def test_classification_matrix(self):
        cases = [
            (b"SSL certificate problem: EE certificate key too weak", "tls"),
            (b"fatal: Authentication failed for 'https://x'", "authentication"),
            (b"remote: 403 Forbidden", "authorization"),
            (b"Could not resolve host: onedev.example.invalid", "dns"),
            (b"Failed to connect to host port 443", "connectivity"),
            (b"Operation timed out after 15000 ms", "timeout"),
            (b"fatal: couldn't find remote ref refs/heads/x", "missing_ref"),
            (b"fatal: something entirely different", "unknown"),
            (b"", "unknown"),
        ]
        for stderr, expected in cases:
            self.assertEqual(classify_git_stderr(stderr), expected, stderr)

    def test_sanitize_strips_credentials_and_bounds(self):
        raw = (
            b"fatal: unable to access "
            b"'https://bot:synthetic-secret@onedev.example.invalid/x"
            b"?token=synthetic-token': SSL certificate problem "
            b"Authorization: Bearer synthetic-bearer " + b"x" * 5000
        )
        out = sanitize_git_stderr(raw, secrets_list=("synthetic-secret",))
        self.assertNotIn("synthetic-secret", out)
        self.assertNotIn("synthetic-token", out)
        self.assertNotIn("synthetic-bearer", out)
        self.assertLessEqual(len(out), 2000)
        self.assertIn("SSL certificate problem", out)

    def test_ls_remote_tls_failure_diagnostic(self):
        fake = _FakeGit(
            self.root,
            "printf \"fatal: unable to access '%s': SSL certificate "
            "problem: EE certificate key too weak\\n\" "
            "'https://bot:synthetic-secret@onedev.example.invalid/group/name' >&2\n"
            "exit 128",
        )
        with self.assertRaises(GitError) as ctx:
            ls_remote_ref(
                URL,
                "refs/heads/main",
                git_executable=str(fake.path),
                tls_policy=_policy(),
            )
        exc = ctx.exception
        self.assertEqual(exc.stage, "ls_remote")
        self.assertEqual(exc.git_exit_code, 128)
        self.assertEqual(exc.classification, "tls")
        self.assertEqual(exc.command, "ls-remote")
        self.assertEqual(exc.remote, URL)
        self.assertEqual(exc.ref, "refs/heads/main")
        diag = format_git_diagnostic(
            exc, secrets_list=("synthetic-secret",)
        )
        self.assertIn("classification=tls", diag)
        self.assertIn("EE certificate key too weak", diag)
        self.assertNotIn("synthetic-secret", diag)
        public = exc.public_dict()
        self.assertEqual(public["classification"], "tls")
        self.assertNotIn("stderr", public)
        trusted = exc.trusted_dict()
        self.assertNotIn("synthetic-secret", trusted["stderr"])

    def test_missing_ref_classification(self):
        fake = _FakeGit(self.root, "exit 0")
        with self.assertRaises(GitError) as ctx:
            ls_remote_ref(
                URL,
                "refs/heads/gone",
                git_executable=str(fake.path),
                tls_policy=_policy(),
            )
        self.assertEqual(ctx.exception.classification, "missing_ref")


class DoctorGitCheckTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="oar-doctor-git-")
        self.root = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def _config(self, verify):
        return parse_config(
            {
                "version": 1,
                "models": {"qwen": {}},
                "tls": {"onedev": {"verify": verify}},
            },
            source="synthetic",
        )

    def test_default_suite_excludes_git_probe(self):
        report = run_doctor_suite(llm_mode="mock")
        self.assertEqual(
            [c.name for c in report.checks],
            ["prereq", "config", "llm", "onedev"],
        )

    def test_git_check_ok_uses_policy_and_warns(self):
        fake = _FakeGit(
            self.root, "printf '{0}\\trefs/heads/main\\n'".format(SHA)
        )
        result = check_git_remote(
            config=self._config(False),
            project="group/name",
            environ={"OAR_ONEDEV_URL": ORIGIN},
            git_executable=str(fake.path),
        )
        self.assertTrue(result.ok, result.detail)
        self.assertIn("ls-remote ok", result.detail)
        self.assertIn("WARN", result.detail)
        self.assertIn("verify=false", result.detail)
        self.assertIn(
            "http.{0}.sslVerify=false".format(ORIGIN), fake.argv()
        )

    def test_git_check_tls_failure_sanitized(self):
        fake = _FakeGit(
            self.root,
            "printf 'fatal: SSL certificate problem: EE certificate "
            "key too weak token=synthetic-token\\n' >&2\n"
            "exit 128",
        )
        result = check_git_remote(
            config=self._config(True),
            project="group/name",
            environ={
                "OAR_ONEDEV_URL": ORIGIN,
                "OAR_ONEDEV_USER": "bot",
                "OAR_ONEDEV_TOKEN": "synthetic-token",
            },
            git_executable=str(fake.path),
        )
        self.assertFalse(result.ok)
        self.assertIn("classification=tls", result.detail)
        self.assertNotIn("synthetic-token", result.detail)

    def test_git_check_requires_project_and_base_url(self):
        result = check_git_remote(
            config=self._config(True),
            project=None,
            environ={"OAR_ONEDEV_URL": ORIGIN},
        )
        self.assertFalse(result.ok)
        result = check_git_remote(
            config=self._config(True), project="group/name", environ={}
        )
        self.assertFalse(result.ok)
        self.assertIn("OAR_ONEDEV_URL", result.detail)

    def test_cli_git_check_requires_project(self):
        err = io.StringIO()
        with redirect_stderr(err):
            code = main(["doctor", "--check", "git", "--llm", "mock"])
        self.assertEqual(code, 2)
        self.assertIn("--project", err.getvalue())

    def test_cli_project_without_git_check_rejected(self):
        err = io.StringIO()
        with redirect_stderr(err):
            code = main(
                ["doctor", "--llm", "mock", "--project", "group/name"]
            )
        self.assertEqual(code, 2)
        self.assertIn("--check git", err.getvalue())

    def test_cli_git_check_end_to_end(self):
        fake = _FakeGit(
            self.root, "printf '{0}\\trefs/heads/main\\n'".format(SHA)
        )
        config_path = self.root / "config.json"
        config_path.write_text(
            json.dumps(
                {
                    "version": 1,
                    "models": {"qwen": {}},
                    "tls": {"onedev": {"verify": False}},
                }
            ),
            encoding="utf-8",
        )
        out = io.StringIO()
        env = {"OAR_ONEDEV_URL": ORIGIN, "PATH": os.environ.get("PATH", "")}
        with mock.patch.dict(os.environ, env, clear=True):
            with redirect_stdout(out):
                code = main(
                    [
                        "doctor",
                        "--check",
                        "git",
                        "--project",
                        "group/name",
                        "--config",
                        str(config_path),
                        "--git",
                        str(fake.path),
                    ]
                )
        self.assertEqual(code, 0, out.getvalue())
        self.assertIn("check git: ok", out.getvalue())


if __name__ == "__main__":
    unittest.main()
