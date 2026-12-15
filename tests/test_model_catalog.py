"""Explicit discovery uses a fake models executable and disposable profile homes."""
from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from agy_cli_manager import cli, manager, model_catalog


class ModelRowsTests(unittest.TestCase):
    def test_parse_exact_model_rows_in_first_seen_order(self):
        rows = ["Loading models...", "status\tready", "user-name\tprivate@example.com",
                "gemini-4-neon-high\tGemini 4 Neon (High)\r", "gemini-4-neon-high\tDuplicate",
                "--dangerous-flag\tInvalid", "gpt-invalid\tLine\tExtra", "gpt-control\tHidden\x1b[3m",
                "model/other\tInvalid", "gpt-5.5\tGPT 5.5", "x-" + "a" * 127 + "\tInvalid",
                "gpt-long\t" + "a" * 129, "gpt-empty\t", "new-provider_1\tFuture (Beta+)"]
        self.assertEqual(list(model_catalog.parse_catalog("\n".join(rows)).items()), [
            ("gemini-4-neon-high", "Gemini 4 Neon (High)"), ("gpt-5.5", "GPT 5.5"),
            ("new-provider_1", "Future (Beta+)"),
        ])
        self.assertEqual(model_catalog.parse_catalog("no usable rows"), {})
        many = "\n".join(f"model-{i}\tModel {i}" for i in range(150))
        self.assertEqual(len(model_catalog.parse_catalog(many)), 128)


@unittest.skipUnless(sys.platform.startswith("linux"), "Linux saved profiles")
class ModelCatalogTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.paths = manager.build_paths(Path(tmp.name) / "test manager")
        self.a = manager.account_dir(self.paths, "first")
        self.b = manager.account_dir(self.paths, "second")
        for home in (self.a, self.b):
            token = home / ".gemini" / manager.MANAGED_PROFILE_FILES[0]
            token.parent.mkdir(parents=True)
            token.write_text("private file")
        self.binary = Path(tmp.name) / "fake agy"
        self.script("""
import os, sys
assert sys.argv[1:] == ["models"] and sys.stdin.read() == ""
assert os.environ["HOME"] == os.getcwd()
assert "GEMINI_API_KEY" not in os.environ
name = os.path.basename(os.getcwd())
print("private-progress\\tPrivate text", file=sys.stderr)
print("model-" + name + "\\tDemo model")
""")

    def script(self, body):
        self.binary.write_text(f"#!{sys.executable}\n" + body)
        self.binary.chmod(0o700)

    def catalog(self, home, **options):
        return model_catalog.get_catalog(self.paths, home, self.binary, {"HOME": str(home)}, **options)

    def models_command(self, *options):
        argv = ["agy-cli-manager", "--root", str(self.paths.root), "models", "first",
                "--agy-binary", str(self.binary), *options]
        with patch.object(sys, "argv", argv), redirect_stdout(io.StringIO()) as output:
            self.assertEqual(cli.main(), 0)
        return output.getvalue()

    def test_manager_preserves_ids_and_parses_display_labels_without_progress(self):
        self.script("""
import sys
print("loading models...", file=sys.stderr)
print("progress")
print("gemini-4-neon-high\\tGemini 4 Neon (High)")
""")
        payload = json.loads(self.models_command("--json"))
        self.assertEqual(payload["count"], 1)
        self.assertEqual(payload["models"], [dict(id="gemini-4-neon-high", name="Gemini 4 Neon (High)",
                                                provider="Gemini", family="4 Neon", variant="High")])
        self.assertEqual(self.models_command(), "account: first\ngemini-4-neon-high\tGemini 4 Neon (High)\n")

    def test_manager_keeps_legacy_labels_without_guessing_ids(self):
        self.script('import sys; print("loading", file=sys.stderr); print("Gemini 3.1 Pro (Low)")')
        payload = json.loads(self.models_command("--json"))
        self.assertEqual(payload["models"], [dict(name="Gemini 3.1 Pro (Low)", provider="Gemini",
                                                family="3.1 Pro", variant="Low")])
        self.assertEqual(self.models_command(), "account: first\nGemini 3.1 Pro (Low)\n")

    def test_manager_does_not_treat_stderr_or_malformed_tsv_as_legacy_labels(self):
        for script in ('import sys; print("progress", file=sys.stderr)', 'print("id\\tinvalid@example.com")'):
            self.script(script)
            with self.subTest(script=script), self.assertRaisesRegex(ValueError, "no usable model"):
                manager.list_models(self.paths, "first", agy_binary=str(self.binary))

    def test_cache_is_private_and_scoped_to_the_saved_profile(self):
        with (patch.dict(os.environ, GEMINI_API_KEY="private environment"),
              patch.object(manager, "manager_lock", side_effect=AssertionError("unexpected manager lock"))):
            self.assertEqual(self.catalog(self.a), {"model-first": "Demo model"})
            self.assertEqual(self.catalog(self.b), {"model-second": "Demo model"})
        with patch("subprocess.Popen", side_effect=AssertionError("unnecessary probe")):
            self.assertIn("model-first", self.catalog(self.a))
            self.assertIn("model-second", self.catalog(self.b))
        files = list(self.paths.runtime_dir.glob("models-*.tsv"))
        self.assertEqual(len(files), 2)
        for path in files:
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            self.assertNotIn("private", path.read_text().lower())
            self.assertNotIn(str(self.paths.root), path.read_text())

    def test_force_expiry_credential_and_binary_replacement_invalidate_cache(self):
        with patch.object(model_catalog, "_discover", wraps=model_catalog._discover) as probe:
            self.catalog(self.a)
            self.catalog(self.a, refresh=True)
            path, = self.paths.runtime_dir.glob("models-*.tsv")
            os.utime(path, (1, 1))
            self.catalog(self.a)
            token = self.a / ".gemini" / manager.MANAGED_PROFILE_FILES[0]
            token.write_text("new credential")
            self.catalog(self.a)
            self.script('print("model-new\\tUpdated model")')
            self.assertEqual(self.catalog(self.a), {"model-new": "Updated model"})
            self.assertEqual(probe.call_count, 5)

    def test_cache_write_failure_keeps_successful_result_and_previous_file(self):
        self.catalog(self.a)
        path, = self.paths.runtime_dir.glob("models-*.tsv")
        original = path.read_bytes()
        with (patch.object(model_catalog, "_discover", return_value={"model-new": "New"}),
              patch.object(os, "replace", side_effect=OSError("read only"))):
            self.assertEqual(self.catalog(self.a, refresh=True), {"model-new": "New"})
        self.assertEqual(path.read_bytes(), original)
        self.assertEqual(list(self.paths.runtime_dir.iterdir()), [path])

    def test_probe_does_not_cache_under_a_replaced_credential(self):
        def replace_token(home, binary, env):
            (home / ".gemini" / manager.MANAGED_PROFILE_FILES[0]).write_text("changed")
            return {"model-old": "Previous"}

        with patch.object(model_catalog, "_discover", side_effect=replace_token):
            self.catalog(self.a)
        self.assertFalse(self.paths.runtime_dir.exists())
        self.assertEqual(self.catalog(self.a), {"model-first": "Demo model"})

    def test_failures_are_bounded_and_do_not_return_diagnostics(self):
        for script in ('print("private message")', 'print("model-demo\\tPrivate"); raise SystemExit(2)',
                       'print("model-demo\\tPrivate"); print("X" * 100000)',
                       'import time; time.sleep(30)'):
            self.script(script)
            with self.subTest(script=script), patch.object(model_catalog, "_TIMEOUT", .5):
                with self.assertRaisesRegex(ValueError, "Could not load models") as error:
                    self.catalog(self.a)
                self.assertNotIn("private", str(error.exception).lower())
                self.assertNotIn(str(self.binary), str(error.exception))
        self.assertFalse(self.paths.runtime_dir.exists())
