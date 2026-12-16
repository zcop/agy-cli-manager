"""Relay colors and the current folder's explicit frontend trust are independent."""
from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from agy_cli_manager import cli
from agy_cli_manager.relay import frontend_preferences, server


@unittest.skipUnless(hasattr(os, "O_NOFOLLOW"), "Linux relay")
class AppearanceTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.saved = self.root / "relay/appearance.json"
        self.saved.parent.mkdir()
        self.folder = self.root / "first"
        self.folder.mkdir()
        self.settings = self.folder / "settings.json"
        self.status = self.folder / "cache/onboarding.json"

    def test_only_completed_gateway_setup_persists(self):
        with frontend_preferences.track(self.root, self.folder) as capture:
            self.assertFalse(self.status.exists())
            self.assertFalse(capture())
            self.settings.write_text('{"colorScheme":"dark"}')
            for value in (False, 1, "true", None):
                self.status.write_text(json.dumps({"enterpriseOnboardingComplete": value,
                                                   "consumerOnboardingComplete": True, "onboardingComplete": True}))
                self.assertFalse(capture())
        self.assertFalse(self.saved.exists())

    def test_next_terminal_inherits_colors_while_first_chat_remains_open(self):
        colors = dict(colorScheme="adaptive", darkColorScheme="tokyo night", lightColorScheme="light")
        with frontend_preferences.track(self.root, self.folder) as capture:
            self.status.write_text('{"enterpriseOnboardingComplete":true,"consumerOnboardingComplete":true}')
            self.settings.write_text(json.dumps(dict(colors, model="other", trustedWorkspaces=["private"],
                                                     hooks={"action": "private"}, autoApprove=True)))
            self.assertTrue(capture())
            self.assertEqual(self.saved.stat().st_mode & 0o777, 0o600)
            self.assertEqual(json.loads(self.saved.read_text()), dict(colors, enterpriseOnboardingComplete=True))
            other = self.root / "second"
            other.mkdir()
            with frontend_preferences.track(self.root, other) as pending:
                self.assertIsNone(pending)
                self.assertEqual(json.loads((other / "settings.json").read_text()), colors)
                self.assertEqual(json.loads((other / "cache/onboarding.json").read_text()),
                                 {"enterpriseOnboardingComplete": True})
                (other / "settings.json").write_text('{"colorScheme":"light"}')
        self.assertEqual(json.loads(self.saved.read_text())["colorScheme"], "light")

    def test_immediate_native_queue_preference_applies_only_to_this_launch(self):
        with frontend_preferences.track(self.root, self.folder, immediate=True) as capture:
            self.assertEqual(json.loads(self.settings.read_text()), {"queuedMessages": "send-immediately"})
            self.assertFalse(capture())
            self.status.write_text('{"enterpriseOnboardingComplete":true}')
            self.assertTrue(capture())
        self.assertEqual(json.loads(self.saved.read_text()), {"enterpriseOnboardingComplete": True})
        other = self.root / "queued"
        other.mkdir()
        with frontend_preferences.track(self.root, other):
            self.assertEqual(json.loads((other / "settings.json").read_text()), {})

    def test_ignore_links_malformed_or_partial_writes_and_keep_default_scheme(self):
        with frontend_preferences.track(self.root, self.folder) as capture:
            self.status.write_text('{"enterpriseOnboardingComplete":true}')
            self.settings.symlink_to(self.status)
            self.assertFalse(capture())
            self.settings.unlink()
            for data in ('{', '{"colorScheme":"../private"}', '{"colorScheme":false}', ' ' * 150000 + '{}'):
                self.settings.write_text(data)
                self.assertFalse(capture())
            self.assertFalse(self.saved.exists())
            self.settings.write_text('{}')
        self.assertEqual(json.loads(self.saved.read_text()), {"enterpriseOnboardingComplete": True})


@unittest.skipUnless(hasattr(os, "O_NOFOLLOW"), "Linux relay")
class WorkspaceTrustTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.project = self.root / "test project"
        self.project.mkdir()
        self.folder = self.root / "frontend"
        self.folder.mkdir()
        self.settings = self.folder / "settings.json"
        self.workspace = self.state(self.project)
        self.marker = self.workspace / "frontend-trust.json"

    def state(self, directory):
        with patch.object(Path, "cwd", return_value=directory):
            workspace = server.workspace_dir(self.root)
        workspace.mkdir(parents=True, exist_ok=True)
        return workspace

    def chat(self, directory):
        self.settings.unlink(missing_ok=True)
        return frontend_preferences.track(self.root, self.folder, workspace=self.state(directory), project=directory)

    def accept(self):
        with self.chat(self.project):
            self.assertFalse(self.settings.exists())
            self.settings.write_text(json.dumps({"trustedWorkspaces": [str(self.project)], "autoApprove": True,
                                                 "model": "other", "private": "secret"}))

    def test_only_the_same_directory_inherits_an_explicit_decision(self):
        self.accept()
        self.assertEqual(self.marker.stat().st_mode & 0o777, 0o600)
        self.assertNotIn(str(self.project), self.marker.read_text())
        with self.chat(self.project):
            self.assertEqual(json.loads(self.settings.read_text()), {"trustedWorkspaces": [str(self.project)]})
        child = self.project / "nested"
        child.mkdir()
        for other in (child, self.project.parent):
            with self.chat(other):
                self.assertFalse(self.settings.exists())
        self.project.rename(self.root / "old")
        self.project.mkdir()
        with self.chat(self.project):
            self.assertFalse(self.settings.exists())

    def test_refusal_unrelated_list_and_changed_project_never_grant_trust(self):
        for value in ([], ["/work"], [str(self.project.parent)], [str(self.project), "/other"], True):
            with self.chat(self.project):
                self.settings.write_text(json.dumps({"trustedWorkspaces": value}))
            self.assertFalse(self.marker.exists())
        with self.chat(self.project):
            self.settings.write_text(json.dumps({"trustedWorkspaces": [str(self.project)]}))
            self.project.rename(self.root / "moved")
            self.project.mkdir()
        self.assertFalse(self.marker.exists())

    def test_reset_during_an_open_trusted_chat_stays_revoked(self):
        self.accept()
        argv = ["agy-cli-manager", "--root", str(self.root), "relay", "forget-trust", "--json"]
        with self.chat(self.project), patch.object(Path, "cwd", return_value=self.project), patch.object(sys, "argv", argv):
            for expected in (True, False):
                with redirect_stdout(io.StringIO()) as out:
                    self.assertEqual(cli.main(), 0)
                    self.assertEqual(json.loads(out.getvalue()), {"removed": expected})
        self.assertFalse(self.marker.exists())
