"""OAR-05 config/alias tests: synthetic config, fictional endpoints only."""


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
    MAX_CONFIG_BYTES,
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
        code, out, _ = self.run_cli(["doctor", "--llm", "mock"], {})
        self.assertEqual(code, 0)
        self.assertIn("alias=qwen", out)
        self.assertIn("selection=built-in-default", out)
        self.assertIn("mode=mock", out)

    def test_doctor_env_model_and_unknown_no_fallback(self):
        code, out, _ = self.run_cli(
            ["doctor", "--llm", "mock"], {"OAR_MODEL": "deepseek"}
        )
        self.assertEqual(code, 0)
        self.assertIn("alias=deepseek", out)
        self.assertIn("selection=environment", out)
        code, out, err = self.run_cli(
            ["doctor", "--llm", "mock", "--model", "nope"], {}
        )
        self.assertEqual(code, 2)
        self.assertIn("no fallback", out + err)

    def test_doctor_config_file_disabled_explicit(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "oar.json"
            path.write_text(json.dumps(SAMPLE))
            code, out, _ = self.run_cli(
                ["doctor", "--llm", "mock", "--config", str(path)], {}
            )
            self.assertEqual(code, 0)
            self.assertIn("alias=deepseek", out)
            self.assertIn("selection=config-default", out)
            code, out, err = self.run_cli(
                [
                    "doctor",
                    "--llm",
                    "mock",
                    "--config",
                    str(path),
                    "--model",
                    "legacy",
                ],
                {},
            )
            self.assertEqual(code, 2)
            self.assertIn("disabled", out + err)

    def test_doctor_live_still_unverified_and_secret_not_printed(self):
        code, out, err = self.run_cli(
            ["doctor"], {"OAR_QWEN_API_KEY": "synthetic-value"}
        )
        self.assertEqual(code, 2)
        # Built-in defaults have no endpoint; live fails closed (no mock fallback).
        self.assertIn("mode=live", out)
        self.assertNotIn("mode=mock", out)
        self.assertNotIn("synthetic-value", out + err)


class EndpointValidationTests(unittest.TestCase):
    def assert_endpoint_invalid(self, endpoint):
        raw = {"version": 1, "models": {"qwen": {"endpoint": endpoint}}}
        with self.assertRaises(ConfigError, msg=endpoint):
            parse_config(raw, source="test")

    def test_invalid_endpoints_normalized_to_config_error(self):
        for endpoint in [
            "https://gateway.example.invalid:99999/v1",   # port out of range
            "https://gateway.example.invalid:abc/v1",     # non-numeric port
            "https://gateway.example.invalid:0/v1",       # port zero
            "https://gateway.example.invalid:/v1",        # empty port
            "https://@gateway.example.invalid/v1",        # empty userinfo
            "https://:pw@gateway.example.invalid/v1",     # empty username
            "https://gateway.example.invalid/v1?",        # bare query delimiter
            "https://gateway.example.invalid/v1#",        # bare fragment delimiter
            "https://gateway.example.invalid/v1?#",
            "https://gateway .example.invalid/v1",        # whitespace
            "https://gateway.example.invalid/v1 ",        # trailing space
            "https://gateway.example.invalid/\tv1",       # control char
            "https://gateway.example.invalid/\x01v1",
            "https://[::1/v1",                            # malformed IPv6
            "https:///v1",                                # no host
        ]:
            with self.subTest(endpoint=endpoint):
                self.assert_endpoint_invalid(endpoint)

    def test_valid_endpoint_with_port_preserved_exactly(self):
        endpoint = "https://gateway.example.invalid:8443/v1"
        config = parse_config(
            {"version": 1, "models": {"qwen": {"endpoint": endpoint}}},
            source="test",
        )
        self.assertEqual(config.models["qwen"].endpoint, endpoint)


class StrictJsonTests(unittest.TestCase):
    def load_text(self, text):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "oar.json"
            path.write_text(text)
            return load_config(path, environ={})

    def assert_load_invalid(self, text):
        with self.assertRaises(ConfigError, msg=text[:80]):
            self.load_text(text)

    def test_duplicate_keys_rejected_top_and_nested(self):
        self.assert_load_invalid(
            '{"version": 1, "version": 1, "models": {"qwen": {}}}'
        )
        self.assert_load_invalid(
            '{"version": 1, "models": {"qwen": {"enabled": true,'
            ' "enabled": false}}}'
        )

    def test_nonstandard_constants_rejected(self):
        for const in ["NaN", "Infinity", "-Infinity"]:
            with self.subTest(const=const):
                self.assert_load_invalid(
                    '{"version": 1, "models": {"qwen":'
                    f' {{"timeout_seconds": {const}}}}}}}'
                )

    def test_version_must_be_integer_one(self):
        for version in [1.0, True, "1"]:
            with self.subTest(version=version):
                with self.assertRaises(ConfigError):
                    parse_config(
                        {"version": version, "models": {"qwen": {}}},
                        source="test",
                    )
        self.assert_load_invalid('{"version": 1.0, "models": {"qwen": {}}}')

    def test_trailing_newline_rejected_by_fullmatch(self):
        for raw in [
            {"version": 1, "models": {"qwen\n": {}}},
            {"version": 1, "default_model": "qwen\n", "models": {"qwen": {}}},
            {"version": 1, "models": {"qwen": {"api_key_env": "OAR_KEY\n"}}},
        ]:
            with self.subTest(raw=raw):
                with self.assertRaises(ConfigError):
                    parse_config(raw, source="test")

    def test_oversized_numbers_normalized(self):
        # Huge int timeout: math.isfinite would OverflowError.
        self.assert_load_invalid(
            '{"version": 1, "models": {"qwen": {"timeout_seconds": 1'
            + "0" * 400
            + "}}}"
        )
        # Beyond int max digits: json parser ValueError.
        self.assert_load_invalid(
            '{"version": 1, "models": {"qwen": {"timeout_seconds": 1'
            + "0" * 5000
            + "}}}"
        )
        with self.assertRaises(ConfigError):
            parse_config(
                {"version": 1, "models": {"qwen": {"timeout_seconds": 10**400}}},
                source="test",
            )

    def test_deeply_nested_json_normalized(self):
        self.assert_load_invalid("[" * 10000 + "]" * 10000)
        # Direct parse of deeply nested structure: secret scan is iterative.
        nested: object = {}
        for _ in range(5000):
            nested = [nested]
        with self.assertRaises(ConfigError):
            parse_config(
                {"version": 1, "models": {"qwen": {}}, "surprise": nested},
                source="test",
            )

    def test_bounded_read(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "oar.json"
            path.write_bytes(b" " * (MAX_CONFIG_BYTES + 100))
            with self.assertRaisesRegex(ConfigError, "exceeds"):
                load_config(path, environ={})
            # Valid file must load without read_bytes (bounded open/read).
            path.write_text(json.dumps(SAMPLE))
            with mock.patch.object(
                Path, "read_bytes", side_effect=AssertionError("unbounded")
            ):
                self.assertEqual(
                    load_config(path, environ={}).default_model, "deepseek"
                )


class EmptyEnvTests(unittest.TestCase):
    def test_empty_oar_model_rejected_no_fallback(self):
        for value in ["", "   "]:
            with self.subTest(value=value):
                with self.assertRaisesRegex(
                    ConfigError, "OAR_MODEL is set but empty.*no fallback"
                ):
                    resolve_model(parsed(), environ={"OAR_MODEL": value})

    def test_empty_oar_config_rejected_no_fallback(self):
        with self.assertRaisesRegex(
            ConfigError, "OAR_CONFIG is set but empty.*no fallback"
        ):
            load_config(environ={"OAR_CONFIG": ""})
        with self.assertRaises(ConfigError):
            load_config("", environ={})

    def test_unset_env_still_uses_defaults(self):
        self.assertEqual(load_config(environ={}).source, "built-in defaults")
        self.assertEqual(resolve_model(parsed(), environ={}).alias, "deepseek")


class PublicationConfigTests(unittest.TestCase):
    def test_omitted_publication_defaults_disabled(self):
        cfg = parsed()
        self.assertFalse(cfg.publication.inline_comments.enabled)
        self.assertEqual(cfg.publication.inline_comments.max_comments, 20)

    def test_explicit_false_and_true(self):
        disabled = parsed(
            publication={"inline_comments": {"enabled": False, "max_comments": 20}}
        )
        self.assertFalse(disabled.publication.inline_comments.enabled)
        enabled = parsed(
            publication={"inline_comments": {"enabled": True, "max_comments": 5}}
        )
        self.assertTrue(enabled.publication.inline_comments.enabled)
        self.assertEqual(enabled.publication.inline_comments.max_comments, 5)
        self.assertIsNone(enabled.publication.inline_comments.verified_contract)
        verified = parsed(
            publication={
                "inline_comments": {
                    "enabled": True,
                    "verified_contract": {
                        "server": "https://onedev.example.invalid",
                        "version": "16.8.0",
                    },
                }
            }
        )
        contract = verified.publication.inline_comments.verified_contract
        self.assertIsNotNone(contract)
        self.assertEqual(contract.server, "https://onedev.example.invalid")
        self.assertEqual(contract.version, "16.8.0")

    def test_invalid_inline_comment_settings(self):
        cases = [
            {"publication": {"inline_comments": {"enabled": "yes"}}},
            {"publication": {"inline_comments": {"max_comments": 0}}},
            {"publication": {"inline_comments": {"max_comments": True}}},
            {"publication": {"inline_comments": {"max_comments": 101}}},
            {"publication": {"inline_comments": {"unknown": 1}}},
            {
                "publication": {
                    "inline_comments": {
                        "verified_contract": {"server": "not-a-url"}
                    }
                }
            },
            {
                "publication": {
                    "inline_comments": {
                        "verified_contract": {
                            "server": "https://onedev.example.invalid/onedev",
                            "version": "16.8.0",
                        }
                    }
                }
            },
            {
                "publication": {
                    "inline_comments": {
                        "verified_contract": {
                            "server": "https://onedev.example.invalid?x=1",
                            "version": "16.8.0",
                        }
                    }
                }
            },
            {
                "publication": {
                    "inline_comments": {
                        "verified_contract": {
                            "server": "https://onedev.example.invalid#frag",
                            "version": "16.8.0",
                        }
                    }
                }
            },
            {
                "publication": {
                    "inline_comments": {
                        "verified_contract": {
                            "server": "https://[::1",
                            "version": "16.8.0",
                        }
                    }
                }
            },
            {
                "publication": {
                    "inline_comments": {
                        "verified_contract": {
                            "server": "https://onedev.example.invalid:99999",
                            "version": "16.8.0",
                        }
                    }
                }
            },
            {"publication": {"template_file": None}},
        ]
        for extra in cases:
            raw = json.loads(json.dumps(SAMPLE))
            raw.update(extra)
            with self.subTest(extra=extra):
                with self.assertRaises(ConfigError):
                    parse_config(raw, source="test")


class DoctorCliStrictTests(unittest.TestCase):
    def run_cli(self, argv, env):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, env, clear=True):
            with redirect_stdout(out), redirect_stderr(err):
                code = main(argv)
        return code, out.getvalue(), err.getvalue()

    def test_doctor_empty_env_vars_exit_2(self):
        code, out, err = self.run_cli(["doctor"], {"OAR_MODEL": ""})
        self.assertEqual(code, 2)
        self.assertIn("OAR_MODEL is set but empty", out + err)
        code, out, err = self.run_cli(["doctor"], {"OAR_CONFIG": ""})
        self.assertEqual(code, 2)
        self.assertIn("OAR_CONFIG is set but empty", out + err)

    def test_doctor_invalid_endpoint_and_duplicate_json_exit_2(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "oar.json"
            path.write_text(json.dumps(
                {"version": 1, "models": {"qwen": {
                    "endpoint": "https://gateway.example.invalid:99999"}}}
            ))
            code, out, err = self.run_cli(["doctor", "--config", str(path)], {})
            self.assertEqual(code, 2)
            self.assertIn("endpoint", out + err)
            path.write_text(
                '{"version": 1, "version": 1, "models": {"qwen": {}}}'
            )
            code, out, err = self.run_cli(["doctor", "--config", str(path)], {})
            self.assertEqual(code, 2)
            self.assertIn("duplicate key", out + err)


if __name__ == "__main__":
    unittest.main()
