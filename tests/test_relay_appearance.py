"""Only native color preferences can leave a disposable relay home."""
import json
import os
from pathlib import Path
import tempfile
import unittest

from agy_cli_manager.relay import appearance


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
        with appearance.track(self.root, self.folder) as capture:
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
        with appearance.track(self.root, self.folder) as capture:
            self.status.write_text('{"enterpriseOnboardingComplete":true,"consumerOnboardingComplete":true}')
            self.settings.write_text(json.dumps(dict(colors, model="other", trustedWorkspaces=["private"],
                                                     hooks={"action": "private"}, autoApprove=True)))
            self.assertTrue(capture())
            self.assertEqual(self.saved.stat().st_mode & 0o777, 0o600)
            self.assertEqual(json.loads(self.saved.read_text()), dict(colors, enterpriseOnboardingComplete=True))
            other = self.root / "second"
            other.mkdir()
            with appearance.track(self.root, other) as pending:
                self.assertIsNone(pending)
                self.assertEqual(json.loads((other / "settings.json").read_text()), colors)
                self.assertEqual(json.loads((other / "cache/onboarding.json").read_text()),
                                 {"enterpriseOnboardingComplete": True})
                (other / "settings.json").write_text('{"colorScheme":"light"}')
        self.assertEqual(json.loads(self.saved.read_text())["colorScheme"], "light")

    def test_ignore_links_malformed_or_partial_writes_and_keep_default_scheme(self):
        with appearance.track(self.root, self.folder) as capture:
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
