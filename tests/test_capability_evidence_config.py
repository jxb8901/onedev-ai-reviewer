"""Issue #67 configured per-alias capability evidence. Synthetic only."""

from __future__ import print_function

import hashlib
import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from oar.cli import main
from oar.config import (
    ConfigError,
    load_config,
    parse_config,
    resolve_configured_capability_evidence_path,
)
from oar.telemetry import MAX_CAPABILITY_EVIDENCE_BYTES


SRC = "a" * 40
TGT = "b" * 40
BASE = "c" * 40
DIFF = "diff --git a/app.py b/app.py\n+print('synthetic')\n"
SECRET = "synthetic-capability-secret-value"


def capability_payload(alias="qwen", **matrix):
    body = {
        "short_completion": "verified_supported",
        "native_tools": "unknown",
        "json_fallback": "unknown",
        "reasoning_field": "present",
        "reasoning_continuation": "unknown",
        "reasoning_continuation_native": "unknown",
        "reasoning_continuation_json": "unknown",
        "usage": "verified_supported",
    }
    body.update(matrix)
    return {
        "kind": "capability_probe",
        "alias": alias,
        "selected_protocol": "none",
        "matrix": body,
    }


def mock_cli_args(diff_file, extra=None):
    args = [
        "review",
        "--mode",
        "mock",
        "--project",
        "group/name",
        "--pr-number",
        "7",
        "--source-sha",
        SRC,
        "--target-sha",
        TGT,
        "--merge-base-sha",
        BASE,
        "--diff-file",
        str(diff_file),
        "--changed-path",
        "app.py",
        "--diff-complete",
    ]
    if extra:
        args.extend(extra)
    return args


def live_cli_args(config, extra=None):
    args = [
        "review",
        "--project",
        "group/name",
        "--pr-number",
        "7",
        "--config",
        str(config),
        "--repo",
        "/nonexistent-oar-capability-repo",
    ]
    if extra:
        args.extend(extra)
    return args


class CapabilityEvidenceConfigTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.diff = self.root / "synthetic.patch"
        self.diff.write_text(DIFF, encoding="utf-8")
        self._old_cwd = os.getcwd()
        self.addCleanup(os.chdir, self._old_cwd)

    def _write_evidence(self, path, alias="qwen", **matrix):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(capability_payload(alias=alias, **matrix)),
            encoding="utf-8",
        )
        return path

    def _write_config(
        self,
        *,
        qwen_evidence=None,
        deepseek_evidence=None,
        default_model="qwen",
        profile_model=None,
        tool_protocol="none",
        extra_models=None,
    ):
        models = {
            "qwen": {"enabled": True, "capability_evidence": qwen_evidence},
            "deepseek": {
                "enabled": True,
                "capability_evidence": deepseek_evidence,
            },
        }
        if extra_models:
            models.update(extra_models)
        raw = {
            "version": 1,
            "default_model": default_model,
            "models": models,
        }
        if profile_model is not None or tool_protocol != "none":
            profiles = self.root / "profiles"
            profiles.mkdir(exist_ok=True)
            profile = {
                "version": 1,
                "id": "java-service",
                "default_model": profile_model or default_model,
                "tool_protocol": tool_protocol,
            }
            (profiles / "java-service.json").write_text(
                json.dumps(profile) + "\n", encoding="utf-8"
            )
            raw["profiles"] = {
                "root": str(profiles),
                "default": "java-service",
            }
        config_path = self.root / "config.json"
        config_path.write_text(json.dumps(raw, indent=2) + "\n", encoding="utf-8")
        return config_path

    def _run(self, argv, cwd=None):
        out, err = io.StringIO(), io.StringIO()
        old = os.getcwd()
        try:
            if cwd is not None:
                os.chdir(str(cwd))
            with redirect_stdout(out), redirect_stderr(err):
                code = main(argv)
        finally:
            os.chdir(old)
        return code, out.getvalue(), err.getvalue()

    def test_optional_path_parsed_and_null_default(self):
        parsed = parse_config(
            {
                "version": 1,
                "models": {
                    "qwen": {"capability_evidence": "capabilities/qwen.json"},
                    "deepseek": {"capability_evidence": None},
                },
            },
            source="test",
        )
        self.assertEqual(
            parsed.models["qwen"].capability_evidence, "capabilities/qwen.json"
        )
        self.assertIsNone(parsed.models["deepseek"].capability_evidence)
        omitted = parse_config(
            {"version": 1, "models": {"qwen": {}}}, source="test"
        )
        self.assertIsNone(omitted.models["qwen"].capability_evidence)

    def test_invalid_capability_evidence_path_rejected(self):
        with self.assertRaises(ConfigError):
            parse_config(
                {
                    "version": 1,
                    "models": {"qwen": {"capability_evidence": ""}},
                },
                source="test",
            )
        with self.assertRaises(ConfigError):
            parse_config(
                {
                    "version": 1,
                    "models": {"qwen": {"capability_evidence": 12}},
                },
                source="test",
            )

    def test_relative_path_resolves_against_config_dir_not_cwd(self):
        evidence = self._write_evidence(
            self.root / "capabilities" / "qwen.json", alias="qwen"
        )
        config_path = self._write_config(
            qwen_evidence="capabilities/qwen.json"
        )
        other = self.root / "other-cwd"
        other.mkdir()
        os.chdir(str(other))
        config = load_config(config_path, environ={})
        resolved = resolve_configured_capability_evidence_path(config, "qwen")
        self.assertEqual(resolved, evidence)

    def test_absolute_configured_path_is_kept(self):
        evidence = self._write_evidence(self.root / "abs-qwen.json")
        config_path = self._write_config(qwen_evidence=str(evidence))
        config = load_config(config_path, environ={})
        resolved = resolve_configured_capability_evidence_path(config, "qwen")
        self.assertEqual(resolved, evidence)

    def test_configured_paths_auto_selected_for_both_aliases(self):
        self._write_evidence(self.root / "capabilities" / "qwen.json", "qwen")
        self._write_evidence(
            self.root / "capabilities" / "deepseek.json", "deepseek"
        )
        config_path = self._write_config(
            qwen_evidence="capabilities/qwen.json",
            deepseek_evidence="capabilities/deepseek.json",
        )
        other = self.root / "unrelated"
        other.mkdir()
        for alias in ("qwen", "deepseek"):
            code, out, err = self._run(
                mock_cli_args(
                    self.diff,
                    extra=[
                        "--debug",
                        "--config",
                        str(config_path),
                        "--model",
                        alias,
                    ],
                ),
                cwd=other,
            )
            self.assertEqual(code, 0, err)
            self.assertIn("review_capability:", err)
            self.assertIn("alias={0}".format(alias), err)
            self.assertIn("source=probe", err)
            self.assertNotIn("review_capability:", out)

    def test_profile_env_and_cli_model_select_matching_evidence(self):
        self._write_evidence(self.root / "qwen.json", "qwen")
        self._write_evidence(self.root / "deepseek.json", "deepseek")
        config_path = self._write_config(
            qwen_evidence="qwen.json",
            deepseek_evidence="deepseek.json",
            default_model="qwen",
            profile_model="deepseek",
        )
        code, out, err = self._run(
            mock_cli_args(
                self.diff,
                extra=["--debug", "--config", str(config_path)],
            )
        )
        self.assertEqual(code, 0, err)
        self.assertIn("alias=deepseek", err)
        self.assertIn("source=probe", err)

        env = dict(os.environ)
        env.pop("OAR_MODEL", None)
        with mock.patch.dict(os.environ, {"OAR_MODEL": "qwen"}, clear=False):
            code, out, err = self._run(
                mock_cli_args(
                    self.diff,
                    extra=["--debug", "--config", str(config_path)],
                )
            )
        self.assertEqual(code, 0, err)
        self.assertIn("alias=qwen", err)

        code, out, err = self._run(
            mock_cli_args(
                self.diff,
                extra=[
                    "--debug",
                    "--config",
                    str(config_path),
                    "--model",
                    "qwen",
                ],
            )
        )
        self.assertEqual(code, 0, err)
        self.assertIn("alias=qwen", err)

    def test_cli_override_wins_and_invalid_override_does_not_fall_back(self):
        configured = self._write_evidence(self.root / "qwen.json", "qwen")
        override = self._write_evidence(
            self.root / "override-qwen.json",
            "qwen",
            usage="unknown",
        )
        config_path = self._write_config(qwen_evidence=str(configured))
        code, out, err = self._run(
            mock_cli_args(
                self.diff,
                extra=[
                    "--debug",
                    "--config",
                    str(config_path),
                    "--capability-evidence",
                    str(override),
                ],
            )
        )
        self.assertEqual(code, 0, err)
        self.assertIn("usage=unknown", err)

        missing = self.root / "missing-override.json"
        code, out, err = self._run(
            mock_cli_args(
                self.diff,
                extra=[
                    "--config",
                    str(config_path),
                    "--capability-evidence",
                    str(missing),
                ],
            )
        )
        self.assertEqual(code, 2)
        self.assertEqual(out, "")
        self.assertIn("regular file", err)
        self.assertNotIn("source=probe", err)

    def test_no_cross_alias_fallback(self):
        self._write_evidence(self.root / "deepseek.json", "deepseek")
        config_path = self._write_config(
            qwen_evidence=None,
            deepseek_evidence="deepseek.json",
        )
        code, out, err = self._run(
            mock_cli_args(
                self.diff,
                extra=["--debug", "--config", str(config_path), "--model", "qwen"],
            )
        )
        self.assertEqual(code, 0, err)
        self.assertIn("source=absent", err)
        self.assertNotIn("alias=deepseek", err)

    def test_mismatch_and_invalid_configured_evidence_fail_closed(self):
        self._write_evidence(self.root / "wrong.json", "deepseek")
        config_path = self._write_config(qwen_evidence="wrong.json")
        code, out, err = self._run(
            mock_cli_args(
                self.diff, extra=["--config", str(config_path)]
            )
        )
        self.assertEqual(code, 2)
        self.assertEqual(out, "")
        self.assertIn("does not match the selected model", err)

        bad = self.root / "bad.json"
        bad.write_text("{not json", encoding="utf-8")
        config_path = self._write_config(qwen_evidence="bad.json")
        code, out, err = self._run(
            mock_cli_args(
                self.diff, extra=["--config", str(config_path)]
            )
        )
        self.assertEqual(code, 2)
        self.assertIn("not valid JSON", err)

    def test_missing_oversized_and_nonregular_configured_evidence_fail(self):
        config_path = self._write_config(qwen_evidence="missing.json")
        code, out, err = self._run(
            mock_cli_args(
                self.diff, extra=["--config", str(config_path)]
            )
        )
        self.assertEqual(code, 2)
        self.assertIn("regular file", err)

        oversized = self.root / "oversized.json"
        oversized.write_bytes(b"{" + b"a" * (MAX_CAPABILITY_EVIDENCE_BYTES + 8))
        config_path = self._write_config(qwen_evidence="oversized.json")
        code, out, err = self._run(
            mock_cli_args(
                self.diff, extra=["--config", str(config_path)]
            )
        )
        self.assertEqual(code, 2)
        self.assertIn("exceeds size limit", err)

        directory = self.root / "evidence-dir"
        directory.mkdir()
        config_path = self._write_config(qwen_evidence="evidence-dir")
        code, out, err = self._run(
            mock_cli_args(
                self.diff, extra=["--config", str(config_path)]
            )
        )
        self.assertEqual(code, 2)
        self.assertIn("regular file", err)

        fifo = self.root / "evidence.fifo"
        os.mkfifo(str(fifo))
        config_path = self._write_config(qwen_evidence="evidence.fifo")
        code, out, err = self._run(
            mock_cli_args(
                self.diff, extra=["--config", str(config_path)]
            )
        )
        self.assertEqual(code, 2)
        self.assertIn("regular file", err)

    def test_none_without_evidence_stays_single_shot(self):
        config_path = self._write_config()
        code, out, err = self._run(
            mock_cli_args(
                self.diff,
                extra=["--debug", "--config", str(config_path)],
            )
        )
        self.assertEqual(code, 0, err)
        self.assertIn("status: COMPLETED", out)
        self.assertIn("protocol=none", err)
        self.assertIn("source=absent", err)

    def test_mock_json_protocol_does_not_require_evidence(self):
        config_path = self._write_config(tool_protocol="json")
        skill_root = Path(__file__).resolve().parents[1] / "samples" / "skills"
        code, out, err = self._run(
            mock_cli_args(
                self.diff,
                extra=[
                    "--debug",
                    "--config",
                    str(config_path),
                    "--skill-root",
                    str(skill_root),
                    "--skill-optional",
                    "python-style",
                ],
            )
        )
        self.assertEqual(code, 0, err)
        self.assertIn("status: COMPLETED", out)
        self.assertIn("protocol=json", err)
        self.assertIn("source=absent", err)
        self.assertNotIn("requires verified #30 capability evidence", err)

    def test_live_json_and_native_fail_closed_without_verified_evidence(self):
        config_path = self._write_config(tool_protocol="json")
        code, out, err = self._run(live_cli_args(config_path))
        self.assertEqual(code, 2)
        self.assertEqual(out, "")
        self.assertIn("requires verified #30 capability evidence", err)
        self.assertNotIn("live review failed", err)

        config_path = self._write_config(tool_protocol="native")
        code, out, err = self._run(live_cli_args(config_path))
        self.assertEqual(code, 2)
        self.assertIn("requires verified #30 capability evidence", err)

        self._write_evidence(
            self.root / "qwen.json", "qwen", json_fallback="unknown"
        )
        config_path = self._write_config(
            qwen_evidence="qwen.json", tool_protocol="json"
        )
        code, out, err = self._run(live_cli_args(config_path))
        self.assertEqual(code, 2)
        self.assertIn("requires verified #30 capability evidence", err)

    def test_live_json_configured_verified_evidence_passes_protocol_gate(self):
        self._write_evidence(
            self.root / "qwen.json",
            "qwen",
            json_fallback="verified_supported",
        )
        config_path = self._write_config(
            qwen_evidence="qwen.json", tool_protocol="json"
        )
        code, out, err = self._run(live_cli_args(config_path))
        self.assertEqual(code, 2)
        self.assertNotIn("requires verified #30 capability evidence", err)
        self.assertIn("live review failed", err)

    def test_live_none_without_evidence_is_not_blocked_by_protocol_gate(self):
        config_path = self._write_config()
        code, out, err = self._run(live_cli_args(config_path))
        self.assertEqual(code, 2)
        self.assertNotIn("requires verified #30 capability evidence", err)

    def test_doctor_validates_configured_evidence_offline(self):
        self._write_evidence(
            self.root / "capabilities" / "qwen.json",
            "qwen",
            json_fallback="verified_supported",
        )
        config_path = self._write_config(
            qwen_evidence="capabilities/qwen.json"
        )
        before = hashlib.sha256(config_path.read_bytes()).hexdigest()
        other = self.root / "doctor-cwd"
        other.mkdir()
        code, out, err = self._run(
            [
                "doctor",
                "--llm",
                "mock",
                "--check",
                "config",
                "--config",
                str(config_path),
            ],
            cwd=other,
        )
        after = hashlib.sha256(config_path.read_bytes()).hexdigest()
        self.assertEqual(code, 0, out + err)
        self.assertEqual(before, after)
        self.assertIn("capability_evidence alias=qwen source=config", out)
        self.assertIn("json_fallback=verified_supported", out)
        self.assertNotIn(SECRET, out)
        self.assertNotIn("capability_probe", out)

        payload = capability_payload("qwen")
        payload["matrix"]["reasoning_content"] = SECRET
        bad = self.root / "secret-evidence.json"
        bad.write_text(json.dumps(payload), encoding="utf-8")
        config_path = self._write_config(qwen_evidence="secret-evidence.json")
        before = hashlib.sha256(config_path.read_bytes()).hexdigest()
        code, out, err = self._run(
            [
                "doctor",
                "--llm",
                "mock",
                "--check",
                "config",
                "--config",
                str(config_path),
            ]
        )
        after = hashlib.sha256(config_path.read_bytes()).hexdigest()
        self.assertEqual(code, 2)
        self.assertEqual(before, after)
        combined = out + err
        self.assertIn("must not contain raw prompts or reasoning", combined)
        self.assertNotIn(SECRET, combined)

    def test_explicit_cli_evidence_keeps_existing_validation(self):
        path = self._write_evidence(self.root / "cli-qwen.json", "qwen")
        code, out, err = self._run(
            mock_cli_args(
                self.diff,
                extra=["--debug", "--capability-evidence", str(path)],
            )
        )
        self.assertEqual(code, 0, err)
        self.assertIn("source=probe", err)

        mismatch = self._write_evidence(
            self.root / "cli-deepseek.json", "deepseek"
        )
        code, out, err = self._run(
            mock_cli_args(
                self.diff,
                extra=["--capability-evidence", str(mismatch)],
            )
        )
        self.assertEqual(code, 2)
        self.assertIn("does not match the selected model", err)


if __name__ == "__main__":
    unittest.main()
