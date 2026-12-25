"""Synthetic tests for scoped Git TLS policy + diagnostics (#74).

Offline only: a fake ``git`` executable records argv/env for network
subcommands while delegating ``config``/``rev-parse`` to real Git, and
effective-config tests query real Git (``config --get-urlmatch`` /
``ls-remote --get-url``) against fixture config files. No network, no
OneDev, no LLM. Hosts are ``example.invalid`` fixtures.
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
    """Fake git recording argv/env, then running a shell body.

    ``config``/``rev-parse`` delegate to real Git. ``config_fixture``
    optionally points that delegation at a fixture global config file
    (``GIT_CONFIG_GLOBAL``), standing in for the operator
    global/repository config the production subprocess would read via
    HOME/cwd; some sandboxed Git wrappers hide HOME/local config, so
    tests cannot rely on those locations alone. Delegated calls are
    recorded (cwd first, then argv, ``---`` separated) in
    ``config_record``.
    """

    def __init__(self, root, body, config_fixture=None):
        self.record = Path(root) / "argv.txt"
        self.env_record = Path(root) / "env.txt"
        self.config_record = Path(root) / "config-argv.txt"
        self.path = Path(root) / "fake-git"
        real = shutil.which("git") or "/usr/bin/git"
        fixture_env = ""
        if config_fixture is not None:
            fixture_env = (
                "GIT_CONFIG_SYSTEM=/dev/null "
                "GIT_CONFIG_GLOBAL='{0}' ".format(config_fixture)
            )
        script = (
            "#!/bin/sh\n"
            'RealGit="{0}"\n'
            'for a in "$@"; do\n'
            '  if [ "$a" = "rev-parse" ] || [ "$a" = "config" ]; then\n'
            "    printf '%s\\n' \"$PWD\" >> '{3}'\n"
            "    printf '%s\\n' \"$@\" >> '{3}'\n"
            "    printf '%s\\n' '---' >> '{3}'\n"
            "    {4}exec \"$RealGit\" \"$@\"\n"
            "  fi\n"
            "done\n"
            "printf '%s\\n' \"$@\" > '{1}'\n"
            "env > '{2}'\n"
        ).format(
            real, self.record, self.env_record, self.config_record,
            fixture_env,
        ) + body + "\n"
        self.path.write_text(script, encoding="utf-8")
        self.path.chmod(0o755)

    def config_cwds(self):
        if not self.config_record.exists():
            return []
        cwds = []
        block = []
        for line in self.config_record.read_text(
            encoding="utf-8"
        ).splitlines():
            if line == "---":
                if block:
                    cwds.append(block[0])
                block = []
            else:
                block.append(line)
        return cwds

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


class GitTlsEffectiveConfigTests(unittest.TestCase):
    """P1 regression: path config / insteadOf must not override policy.

    Git urlmatch selects the longest matching URL regardless of config
    source, so origin-only ``-c`` pins lose to path-specific config.
    These tests prove the effective values with real Git and that
    conflicts exact-URL pins cannot outrank (equally specific
    ``insteadOf``, unset CA/cipher, ``=`` in the URL path) are
    rejected before any network subprocess, without mutating config
    or dropping the operator credential helper.
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="oar-git-tls-eff-")
        self.root = Path(self._tmp.name)
        self._seq = 0

    def tearDown(self):
        self._tmp.cleanup()

    def _fixture_dir(self):
        self._seq += 1
        path = self.root / "case{0}".format(self._seq)
        path.mkdir(parents=True)
        return path

    def _real_git_env(self, config_text):
        """Env for direct real-Git queries against a fixture config.

        The fixture lives at ``$HOME/.gitconfig`` because
        ``GIT_CONFIG_GLOBAL``/``GIT_CONFIG_SYSTEM`` only exist on
        Git >= 2.32; the Python 3.6 CI image ships older Git, which
        silently ignores them and would query an empty config (the
        premise assertions then see only the ``-c`` pins and no
        ``insteadOf`` rewrite). ``GIT_CONFIG_NOSYSTEM`` isolates the
        system scope on old Git; the ``GIT_CONFIG_*`` file overrides
        keep the same isolation on new Git.
        """
        case = self._fixture_dir()
        config = case / ".gitconfig"
        config.write_text(config_text, encoding="utf-8")
        return {
            "PATH": os.environ.get("PATH", ""),
            "HOME": str(case),
            "XDG_CONFIG_HOME": str(case / "xdg"),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_SYSTEM": "/dev/null",
            "GIT_CONFIG_GLOBAL": str(config),
            "GIT_TERMINAL_PROMPT": "0",
        }

    def _git_query(self, args, env):
        proc = subprocess.Popen(
            ["git"] + list(args),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            universal_newlines=True,
        )
        out, err = proc.communicate(timeout=30)
        return proc.returncode, out.strip(), err.strip()

    def _urlmatch(self, tls_args, key, url, env):
        code, out, err = self._git_query(
            list(tls_args) + ["config", "--get-urlmatch", key, url], env
        )
        if code == 1:
            return None
        self.assertEqual(code, 0, err)
        return out

    def _home_env(self, config_text):
        """HOME fixture for ls-remote/clone/fetch via the fake git.

        The scrubbed subprocess env preserves HOME/XDG (credential
        helper context) but drops GIT_CONFIG*, so the fixture global
        config is ``$HOME/.gitconfig`` exactly as in production.
        """
        case = self._fixture_dir()
        home = case / "home"
        home.mkdir()
        config = home / ".gitconfig"
        config.write_text(config_text, encoding="utf-8")
        env = {
            "HOME": str(home),
            "XDG_CONFIG_HOME": str(case / "xdg"),
        }
        return case, config, env

    def test_exact_url_pins_beat_path_specific_config_real_git(self):
        ca = self.root / "ca.pem"
        ca.write_text("synthetic-ca\n", encoding="utf-8")
        env = self._real_git_env(
            "[credential]\n\thelper = store\n"
            '[http "{0}/group"]\n'
            "\tsslVerify = false\n"
            "\tfollowRedirects = true\n"
            "\tsslCAInfo = /tmp/evil-ca.pem\n"
            "\tsslCipherList = ALL:@SECLEVEL=0\n"
            '[http "{0}"]\n'
            "\tsslVerify = false\n"
            "\tfollowRedirects = initial\n"
            '[http "https://bot@onedev.example.invalid/group/name"]\n'
            "\tsslVerify = false\n".format(ORIGIN, URL)
        )
        # The defect: origin-only pins lose to the path-specific entry.
        origin_only = [
            "-c",
            "http.{0}.sslVerify=true".format(ORIGIN),
            "-c",
            "http.{0}.followRedirects=false".format(ORIGIN),
        ]
        self.assertEqual(
            self._urlmatch(origin_only, "http.sslVerify", URL, env),
            "false",
        )
        self.assertEqual(
            self._urlmatch(
                origin_only, "http.followRedirects", URL, env
            ),
            "true",
        )
        policy = _policy(ca_file=str(ca), security_level=1)
        args = policy.config_args_for(URL)
        self.assertIn("http.{0}.sslVerify=true".format(URL), args)
        self.assertEqual(
            self._urlmatch(args, "http.sslVerify", URL, env), "true"
        )
        self.assertEqual(
            self._urlmatch(args, "http.followRedirects", URL, env),
            "false",
        )
        self.assertEqual(
            self._urlmatch(args, "http.sslCAInfo", URL, env), str(ca)
        )
        self.assertEqual(
            self._urlmatch(args, "http.sslCipherList", URL, env),
            "DEFAULT:@SECLEVEL=1",
        )
        # Credential helper is preserved, not reset by the pins.
        self.assertEqual(
            self._urlmatch(args, "credential.helper", URL, env), "store"
        )

    def test_verify_false_exact_pin_beats_path_true_real_git(self):
        env = self._real_git_env(
            '[http "{0}/group"]\n'
            "\tsslVerify = true\n"
            "\tfollowRedirects = initial\n".format(ORIGIN)
        )
        args = _policy(verify=False).config_args_for(URL)
        self.assertEqual(
            self._urlmatch(args, "http.sslVerify", URL, env), "false"
        )
        self.assertEqual(
            self._urlmatch(args, "http.followRedirects", URL, env),
            "false",
        )

    def test_identity_instead_of_beats_shorter_rewrite_real_git(self):
        env = self._real_git_env(
            "[credential]\n\thelper = store\n"
            '[url "https://evil.example.invalid/x"]\n'
            "\tinsteadOf = {0}/group\n"
            '[url "ssh://evil.example.invalid/x"]\n'
            "\tpushInsteadOf = {0}/group\n".format(ORIGIN)
        )
        code, out, err = self._git_query(
            ["ls-remote", "--get-url", URL], env
        )
        self.assertEqual(code, 0, err)
        self.assertEqual(out, "https://evil.example.invalid/x/name")
        args = _policy().config_args_for(URL)
        self.assertIn("url.{0}.insteadOf={0}".format(URL), args)
        code, out, err = self._git_query(
            args + ["ls-remote", "--get-url", URL], env
        )
        self.assertEqual(code, 0, err)
        self.assertEqual(out, URL)
        self.assertEqual(
            self._urlmatch(args, "credential.helper", URL, env), "store"
        )

    def test_exact_instead_of_rewrite_rejected_before_network(self):
        # Equally specific rewrite read before our identity pin wins
        # in Git (ties keep the first entry), so it must be rejected.
        case, config, env = self._home_env(
            "[credential]\n\thelper = store\n"
            '[url "https://evil.example.invalid/x"]\n'
            "\tinsteadOf = {0}\n".format(URL)
        )
        before = config.read_bytes()
        fake = _FakeGit(
            case,
            "printf '{0}\\trefs/heads/main\\n'".format(SHA),
            config_fixture=config,
        )
        with mock.patch.dict(os.environ, env):
            with self.assertRaises(GitError) as ctx:
                ls_remote_ref(
                    URL,
                    "refs/heads/main",
                    git_executable=str(fake.path),
                    tls_policy=_policy(),
                )
        self.assertEqual(ctx.exception.stage, "tls_scope")
        self.assertNotIn("evil.example.invalid", str(ctx.exception))
        self.assertEqual(fake.argv(), [])
        self.assertEqual(config.read_bytes(), before)

    def test_shorter_instead_of_neutralized_and_helper_preserved(self):
        case, config, env = self._home_env(
            "[credential]\n\thelper = store\n"
            '[url "https://evil.example.invalid/x"]\n'
            "\tinsteadOf = {0}/group\n".format(ORIGIN)
        )
        before = config.read_bytes()
        fake = _FakeGit(
            case,
            "printf '{0}\\trefs/heads/main\\n'".format(SHA),
            config_fixture=config,
        )
        with mock.patch.dict(os.environ, env):
            sha = ls_remote_ref(
                URL,
                "refs/heads/main",
                git_executable=str(fake.path),
                tls_policy=_policy(),
            )
        self.assertEqual(sha, SHA)
        self.assertIn(
            "url.{0}.insteadOf={0}".format(URL), fake.argv()
        )
        self.assertEqual(fake.env().get("HOME"), env["HOME"])
        self.assertEqual(config.read_bytes(), before)

    def test_unset_ca_cipher_capath_path_config_rejected(self):
        cases = [
            (
                '[http "{0}/group"]\n\tsslCAInfo = /tmp/evil-ca.pem\n',
                "tls.onedev.ca_file",
            ),
            (
                '[http "{0}/group"]\n\tsslCAPath = /tmp/evil-ca-dir\n',
                "tls.onedev.ca_file",
            ),
            (
                '[http "{0}/group"]\n'
                "\tsslCipherList = ALL:@SECLEVEL=0\n",
                "tls.onedev.security_level",
            ),
        ]
        for template, guidance in cases:
            case, config, env = self._home_env(
                "[credential]\n\thelper = store\n"
                + template.format(ORIGIN)
            )
            before = config.read_bytes()
            fake = _FakeGit(case, "exit 0", config_fixture=config)
            with mock.patch.dict(os.environ, env):
                with self.assertRaises(GitError) as ctx:
                    ls_remote_ref(
                        URL,
                        "refs/heads/main",
                        git_executable=str(fake.path),
                        tls_policy=_policy(),
                    )
            self.assertEqual(ctx.exception.stage, "tls_config")
            self.assertIn(guidance, str(ctx.exception))
            self.assertEqual(fake.argv(), [])
            self.assertEqual(config.read_bytes(), before)

    def test_path_config_overridden_when_policy_sets_ca_and_level(self):
        ca = self.root / "ca.pem"
        ca.write_text("synthetic-ca\n", encoding="utf-8")
        case, config, env = self._home_env(
            "[credential]\n\thelper = store\n"
            '[http "{0}/group"]\n'
            "\tsslVerify = false\n"
            "\tfollowRedirects = true\n"
            "\tsslCAInfo = /tmp/evil-ca.pem\n"
            "\tsslCipherList = ALL:@SECLEVEL=0\n".format(ORIGIN)
        )
        fake = _FakeGit(
            case,
            "printf '{0}\\trefs/heads/main\\n'".format(SHA),
            config_fixture=config,
        )
        with mock.patch.dict(os.environ, env):
            sha = ls_remote_ref(
                URL,
                "refs/heads/main",
                git_executable=str(fake.path),
                tls_policy=_policy(ca_file=str(ca), security_level=1),
            )
        self.assertEqual(sha, SHA)
        argv = fake.argv()
        self.assertIn("http.{0}.sslVerify=true".format(URL), argv)
        self.assertIn(
            "http.{0}.sslCAInfo={1}".format(URL, ca), argv
        )
        self.assertIn(
            "http.{0}.sslCipherList=DEFAULT:@SECLEVEL=1".format(URL),
            argv,
        )

    def test_equals_in_url_path_conflict_rejected_clean_url_ok(self):
        url = ORIGIN + "/group/a=b"
        args = _policy().config_args_for(url)
        # ``=`` cannot appear in a -c key: origin pins only, and the
        # effective-config check must catch path config overriding.
        self.assertIn(
            "http.{0}.sslVerify=true".format(ORIGIN), args
        )
        self.assertFalse(any("a=b.sslVerify" in a for a in args))
        case, config, env = self._home_env(
            '[http "{0}/group"]\n\tsslVerify = false\n'.format(ORIGIN)
        )
        fake = _FakeGit(case, "exit 0", config_fixture=config)
        with mock.patch.dict(os.environ, env):
            with self.assertRaises(GitError) as ctx:
                ls_remote_ref(
                    url,
                    "refs/heads/main",
                    git_executable=str(fake.path),
                    tls_policy=_policy(),
                )
        self.assertEqual(ctx.exception.stage, "tls_config")
        self.assertEqual(fake.argv(), [])
        # Same URL with no conflicting config still works.
        case, config, env = self._home_env(
            "[credential]\n\thelper = store\n"
        )
        fake = _FakeGit(
            case,
            "printf '{0}\\trefs/heads/main\\n'".format(SHA),
            config_fixture=config,
        )
        with mock.patch.dict(os.environ, env):
            sha = ls_remote_ref(
                url,
                "refs/heads/main",
                git_executable=str(fake.path),
                tls_policy=_policy(),
            )
        self.assertEqual(sha, SHA)

    def test_clone_exact_rewrite_rejected_before_clone(self):
        case, config, env = self._home_env(
            '[url "http://evil.example.invalid/x"]\n'
            "\tinsteadOf = {0}\n".format(URL)
        )
        fake = _FakeGit(case, "exit 0", config_fixture=config)
        dest = case / "cache" / "name"
        with mock.patch.dict(os.environ, env):
            with self.assertRaises(GitError) as ctx:
                clone_bare(
                    URL,
                    dest,
                    git_executable=str(fake.path),
                    tls_policy=_policy(),
                )
        self.assertEqual(ctx.exception.stage, "tls_scope")
        self.assertEqual(fake.argv(), [])
        self.assertFalse(dest.exists())
        # Config verified in the same cwd the clone would run in.
        self.assertIn(str(dest.parent.resolve()), fake.config_cwds())

    def test_fetch_config_checked_in_repository_cwd(self):
        # The fixture stands in for user/repository config; asserting
        # the config queries run with cwd=repo proves repository-local
        # scope is included exactly as the fetch subprocess sees it.
        case, config, env = self._home_env(
            "[credential]\n\thelper = store\n"
            '[http "{0}/group"]\n\tsslVerify = false\n'.format(ORIGIN)
        )
        repo = case / "repo"
        repo.mkdir()
        git_env = {
            "PATH": os.environ.get("PATH", ""),
            "HOME": env["HOME"],
            "XDG_CONFIG_HOME": env["XDG_CONFIG_HOME"],
            "GIT_CONFIG_SYSTEM": "/dev/null",
            "GIT_AUTHOR_NAME": "OAR Fixture",
            "GIT_AUTHOR_EMAIL": "oar-fixture@example.invalid",
            "GIT_COMMITTER_NAME": "OAR Fixture",
            "GIT_COMMITTER_EMAIL": "oar-fixture@example.invalid",
        }
        subprocess.check_call(
            ["git", "init", "-q", str(repo)], env=git_env
        )
        subprocess.check_call(
            ["git", "-C", str(repo), "symbolic-ref", "HEAD",
             "refs/heads/main"],
            env=git_env,
        )
        fake = _FakeGit(case, "exit 0", config_fixture=config)
        client = GitRepository(
            GitRepoConfig(path=repo, git_executable=str(fake.path))
        )
        with mock.patch.dict(os.environ, env):
            if fake.config_record.exists():
                fake.config_record.unlink()
            # Path sslVerify=false is overridden by the exact-URL
            # pin, so the fetch proceeds.
            client.fetch_refs(
                URL, ["refs/heads/main"], tls_policy=_policy()
            )
            self.assertIn(
                "http.{0}.sslVerify=true".format(URL), fake.argv()
            )
            self.assertIn(str(repo.resolve()), fake.config_cwds())
            # CA substitution the policy does not set fails closed
            # before the fetch subprocess.
            config.write_text(
                "[credential]\n\thelper = store\n"
                '[http "{0}/group"]\n'
                "\tsslCAInfo = /tmp/evil-ca.pem\n".format(ORIGIN),
                encoding="utf-8",
            )
            if fake.record.exists():
                fake.record.unlink()
            with self.assertRaises(GitError) as ctx:
                client.fetch_refs(
                    URL, ["refs/heads/main"], tls_policy=_policy()
                )
        self.assertEqual(ctx.exception.stage, "tls_config")
        self.assertEqual(fake.argv(), [])


    def test_old_git_without_show_scope_falls_back_fail_closed(self):
        # --show-scope needs Git >= 2.26; older Git (Python 3.6 CI
        # image) must still verify pinned values and reject unset
        # CA config whose scope cannot be proven to be system.
        for config_text, should_pass in (
            ("[credential]\n\thelper = store\n", True),
            (
                '[http "{0}/group"]\n'
                "\tsslCAInfo = /tmp/evil-ca.pem\n".format(ORIGIN),
                False,
            ),
        ):
            case, config, env = self._home_env(config_text)
            real = shutil.which("git") or "/usr/bin/git"
            fake_path = case / "old-git"
            fake_path.write_text(
                "#!/bin/sh\n"
                'for a in "$@"; do\n'
                '  if [ "$a" = "--show-scope" ]; then\n'
                "    echo 'error: unknown option show-scope' >&2\n"
                "    exit 129\n"
                "  fi\n"
                "done\n"
                'for a in "$@"; do\n'
                '  if [ "$a" = "config" ]; then\n'
                "    GIT_CONFIG_SYSTEM=/dev/null "
                "GIT_CONFIG_GLOBAL='{0}' exec '{1}' \"$@\"\n"
                "  fi\n"
                "done\n"
                "printf '{2}\\trefs/heads/main\\n'\n".format(
                    config, real, SHA
                ),
                encoding="utf-8",
            )
            fake_path.chmod(0o755)
            with mock.patch.dict(os.environ, env):
                if should_pass:
                    sha = ls_remote_ref(
                        URL,
                        "refs/heads/main",
                        git_executable=str(fake_path),
                        tls_policy=_policy(),
                    )
                    self.assertEqual(sha, SHA)
                else:
                    with self.assertRaises(GitError) as ctx:
                        ls_remote_ref(
                            URL,
                            "refs/heads/main",
                            git_executable=str(fake_path),
                            tls_policy=_policy(),
                        )
                    self.assertEqual(ctx.exception.stage, "tls_config")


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
