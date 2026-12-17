"""OAR-05 config/alias tests: synthetic config, fictional endpoints only."""

from __future__ import annotations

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
    builtin_config,
    load_config,
    parse_config,
    resolve_model,
)

SAMPLE = {
    "version": 1,
    "default_model": "deepseek",
    "models": {
        "qwen": {
            "enabled": True,
            "model_id": None,
            "endpoint": "https://gateway.example.invalid/v1",
            "api_key_env": "OAR_QWEN_API_KEY",
            "context_limit_tokens": None,
            "timeout_seconds": 30,
        },
        "deepseek": {"enabled": True, "api_key_env": "OAR_DEEPSEEK_API_KEY"},
        "legacy": {"enabled": False},
    },
}


def parsed(**overrides):
    raw = json.loads(json.dumps(SAMPLE))
    raw.update(overrides)
    return parse_config(raw, source="test")


class PrecedenceTests(unittest.TestCase):
    def test_explicit_beats_env_config_and_builtin(self):
        sel = resolve_model(parsed(), explicit="qwen", environ={"OAR_MODEL": "deepseek"})
        self.assertEqual((sel.alias, sel.source), ("qwen", "explicit"))

    def test_env_beats_config_default(self):
        sel = resolve_model(parsed(), environ={"OAR_MODEL": "qwen"})
        self.assertEqual((sel.alias, sel.source), ("qwen", "environment"))

    def test_config_default_beats_builtin(self):
        sel = resolve_model(parsed(), environ={})
        self.assertEqual((sel.alias, sel.source), ("deepseek", "config-default"))

    def test_builtin_default_without_config(self):
        sel = resolve_model(builtin_config(), environ={})
        self.assertEqual((sel.alias, sel.source), ("qwen", "built-in-default"))


class NoFallbackTests(unittest.TestCase):
    def test_unknown_explicit_fails_no_fallback(self):
        with self.assertRaisesRegex(ConfigError, "unknown model alias 'nope'.*no fallback"):
            resolve_model(parsed(), explicit="nope", environ={})

    def test_disabled_explicit_fails_no_fallback(self):
        with self.assertRaisesRegex(ConfigError, "disabled.*no fallback"):
            resolve_model(parsed(), explicit="legacy", environ={})

    def test_unknown_env_fails(self):
        with self.assertRaises(ConfigError):
            resolve_model(parsed(), environ={"OAR_MODEL": "nope"})

    def test_disabled_config_default_fails(self):
        with self.assertRaisesRegex(ConfigError, "disabled"):
            resolve_model(parsed(default_model="legacy"), environ={})

    def test_unknown_config_default_fails(self):
        with self.assertRaisesRegex(ConfigError, "unknown"):
            resolve_model(parsed(default_model="ghost"), environ={})

    def test_blank_explicit_fails(self):
        with self.assertRaises(ConfigError):
            resolve_model(parsed(), explicit="  ", environ={})


class ValidationTests(unittest.TestCase):
    def assert_invalid(self, raw):
        with self.assertRaises(ConfigError):
            parse_config(raw, source="test")

    def test_invalid_configs(self):
        cases = [
            [],
            {"version": 2, "models": {"qwen": {}}},
            {"models": {"qwen": {}}},
            {"version": 1, "models": {}},
            {"version": 1, "models": {"qwen": {}}, "surprise": True},
            {"version": 1, "models": {"Bad Alias": {}}},
            {"version": 1, "models": {"qwen": {"enabled": "yes"}}},
            {"version": 1, "models": {"qwen": {"unknown": 1}}},
            {"version": 1, "models": {"qwen": {"endpoint": "http://x.example.invalid"}}},
            {"version": 1, "models": {"qwen": {"endpoint": "https://user:pw@gateway.example.invalid"}}},
            {"version": 1, "models": {"qwen": {"endpoint": "https://gateway.example.invalid/?k=1"}}},
            {"version": 1, "models": {"qwen": {"api_key_env": "lowercase"}}},
            {"version": 1, "models": {"qwen": {"context_limit_tokens": 0}}},
            {"version": 1, "models": {"qwen": {"context_limit_tokens": True}}},
            {"version": 1, "models": {"qwen": {"timeout_seconds": 0}}},
            {"version": 1, "models": {"qwen": {"timeout_seconds": float("inf")}}},
            {"version": 1, "models": {"qwen": {"model_id": ""}}},
            {"version": 1, "default_model": "Bad", "models": {"qwen": {}}},
        ]
        for raw in cases:
            with self.subTest(raw=raw):
                self.assert_invalid(raw)

    def test_literal_secret_rejected_without_echoing_value(self):
        raw = {"version": 1, "models": {"qwen": {"api_key": "synthetic-secret-value"}}}
        with self.assertRaises(ConfigError) as ctx:
            parse_config(raw, source="test")
        self.assertNotIn("synthetic-secret-value", str(ctx.exception))
        self.assertIn("api_key_env", str(ctx.exception))

    def test_nested_literal_secret_rejected(self):
        raw = json.loads(json.dumps(SAMPLE))
        raw["models"]["qwen"]["token"] = "synthetic"
        self.assert_invalid(raw)


class SecretTests(unittest.TestCase):
    def test_secret_read_from_env_only_and_redacted(self):
        config = parsed()
        model = config.models["qwen"]
        self.assertEqual(
            model.secret_from_env({"OAR_QWEN_API_KEY": "synthetic-value"}),
            "synthetic-value",
        )
        summary = json.dumps(config.redacted_summary())
        self.assertIn("<redacted>", summary)
        self.assertNotIn("synthetic-value", summary)
        self.assertNotIn("synthetic-value", repr(config))

    def test_missing_secret_names_variable_not_value(self):
        model = parsed().models["qwen"]
        with self.assertRaisesRegex(ConfigError, "OAR_QWEN_API_KEY.*not set"):
            model.secret_from_env({})

    def test_no_env_name_means_no_secret(self):
        self.assertIsNone(parsed().models["legacy"].secret_from_env({}))


class LoadTests(unittest.TestCase):
    def write(self, directory, text):
        path = Path(directory) / "oar.json"
        path.write_text(text)
        return path

    def test_explicit_path_and_env_path_and_builtin(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = self.write(tmp, json.dumps(SAMPLE))
            self.assertEqual(load_config(path, environ={}).default_model, "deepseek")
            self.assertEqual(
                load_config(environ={"OAR_CONFIG": str(path)}).default_model, "deepseek"
            )
            self.assertEqual(load_config(environ={}).source, "built-in defaults")

    def test_missing_and_malformed_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(ConfigError):
                load_config(Path(tmp) / "nope.json", environ={})
            bad = self.write(tmp, "{not json")
            with self.assertRaisesRegex(ConfigError, "not valid JSON"):
                load_config(bad, environ={})

    def test_sample_config_file_is_valid_and_fictional(self):
        sample = Path(__file__).resolve().parents[1] / "config.example.json"
        if not sample.exists():
            self.skipTest("sample not in this tree")
        config = load_config(sample, environ={})
        self.assertIn("example.invalid", config.models["qwen"].endpoint)
        sel = resolve_model(config, environ={})
        self.assertEqual(sel.alias, "qwen")
        with self.assertRaisesRegex(ConfigError, "disabled"):
            resolve_model(config, explicit="deepseek", environ={})


class DoctorCliTests(unittest.TestCase):
    def run_cli(self, argv, env):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, env, clear=True):
            with redirect_stdout(out), redirect_stderr(err):
                code = main(argv)
        return code, out.getvalue(), err.getvalue()

    def test_doctor_builtin_default(self):
        code, out, _ = self.run_cli(["doctor"], {})
        self.assertEqual(code, 0)
        self.assertIn("model_alias: qwen (selection: built-in-default)", out)
        self.assertIn("mode=mock", out)

    def test_doctor_env_model_and_unknown_no_fallback(self):
        code, out, _ = self.run_cli(["doctor"], {"OAR_MODEL": "deepseek"})
        self.assertEqual(code, 0)
        self.assertIn("model_alias: deepseek (selection: environment)", out)
        code, _, err = self.run_cli(["doctor", "--model", "nope"], {})
        self.assertEqual(code, 2)
        self.assertIn("no fallback", err)

    def test_doctor_config_file_disabled_explicit(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "oar.json"
            path.write_text(json.dumps(SAMPLE))
            code, out, _ = self.run_cli(["doctor", "--config", str(path)], {})
            self.assertEqual(code, 0)
            self.assertIn("model_alias: deepseek (selection: config-default)", out)
            code, _, err = self.run_cli(
                ["doctor", "--config", str(path), "--model", "legacy"], {}
            )
            self.assertEqual(code, 2)
            self.assertIn("disabled", err)

    def test_doctor_live_still_unverified_and_secret_not_printed(self):
        code, out, err = self.run_cli(
            ["doctor", "--llm", "live"], {"OAR_QWEN_API_KEY": "synthetic-value"}
        )
        self.assertEqual(code, 2)
        self.assertIn("mode=unverified", out)
        self.assertNotIn("synthetic-value", out + err)


if __name__ == "__main__":
    unittest.main()
