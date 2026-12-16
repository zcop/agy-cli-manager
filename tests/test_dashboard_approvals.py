"""Review disposable operations through the dashboard and the real local socket."""
import curses
import socket
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from time import monotonic
from unittest.mock import Mock, patch
from uuid import uuid4

from agy_cli_manager import dashboard_approvals as panel, dashboard_dialog, manager
from agy_cli_manager.relay import decisions, runtime, server
from agy_cli_manager.relay.persistent import PersistentWorker


@unittest.skipUnless(sys.platform.startswith("linux"), "Linux relay")
class ApprovalTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.paths = manager.build_paths(Path(tmp.name))
        self.workspace = server.workspace_dir(self.paths.root)

    def show(self, *keys, size=(24, 80)):
        screen = Mock()
        screen.getmaxyx.return_value = size
        screen.getch.side_effect = keys
        result = panel.show(screen, self.paths, lambda *a, **kw: 0)
        return result, "\n".join(call.args[2] for call in screen.addstr.call_args_list)

    def test_list_and_refresh_never_claim_a_request(self):
        busy = runtime.Registration(self.workspace)
        other = runtime.Registration(self.workspace.parent / "remote")
        key = str(uuid4())
        row = dict(phase="confirmation", state="busy", confirmation_id=key,
                   confirmation_at="2026-01-01T02:03:04+00:00")
        with busy.active(), other.active(), patch.object(decisions, "review") as claim:
            busy.publish(row)
            other.publish(dict(row, confirmation_id=str(uuid4())))
            _, text = self.show(ord("r"), curses.KEY_DOWN, 27)
            self.assertIn("This folder", text)
            self.assertIn("Other folder", text)
            self.assertIn(f"#{key[:8]}   02:03:04", text)
            self.assertNotIn(key, text)
            claim.assert_not_called()
            other.publish(dict(row, confirmation_id="invalid"))
            busy.publish(dict(row, phase="review"))
            self.assertEqual(panel.pending(self.paths), [])
        busy.slot.touch()
        busy.publish(row)
        self.assertEqual(panel.pending(self.paths), [])

    def test_allow_once_and_cancel_use_the_selected_socket_only(self):
        with socket.socket(socket.AF_UNIX) as probe:
            try:
                probe.bind(str(self.paths.root / "probe"))
            except PermissionError:
                self.skipTest("Unix sockets unavailable")
        for keys, expected in (([10, 10], "cancelled"), ([10, 27], "cancelled"), ([10, 9, 10], "allow_once")):
            back, front = socket.socketpair()
            with (self.subTest(keys=keys), runtime.Registration(self.workspace).active() as reg,
                  ThreadPoolExecutor(1) as pool, back, front):
                worker = PersistentWorker(self.paths.root, reg)
                worker._busy = {"state": "busy", "request": str(uuid4())}
                operation = {"name": "demo", "rawInput": {"file": "a   b.txt"}}
                pending = pool.submit(decisions.permission, back, self.paths.root, operation,
                                      monotonic() + 5, worker._progress)
                picker = decisions._line(front, monotonic() + 2)
                decisions._send(front, {"picker": picker["id"], "answer": "A1: Review in manager"})
                notice = decisions._line(front, monotonic() + 2)["delta"]
                _, preview = self.show(27)
                self.assertNotIn("a   b.txt", preview)
                self.assertIn("#" + notice.split()[-1][:8], preview)
                result, text = self.show(*keys)
                self.assertIn("a   b.txt", text)
                self.assertEqual(pending.result(timeout=2), expected)
                self.assertEqual("Approval sent" in result, expected == "allow_once")
                self.assertEqual(panel.pending(self.paths), [])

    def test_mouse_selects_second_request_and_stale_review_never_falls_back(self):
        items = [panel.Approval(str(uuid4()), "02:00:00", True) for _ in range(2)]
        with (patch.object(panel, "pending", return_value=items),
              patch.object(dashboard_dialog, "click", side_effect=[(5, 5), (4, 23)]),
              patch.object(decisions, "review", side_effect=ValueError) as claim):
            result, _ = self.show(curses.KEY_MOUSE, curses.KEY_MOUSE)
        self.assertIn("unavailable", result)
        self.assertEqual(claim.call_count, 1)
        self.assertEqual(claim.call_args.args[1], items[1].key)

    def test_click_review_then_allow_once(self):
        item = panel.Approval(str(uuid4()), "02:00:00", True)
        with (patch.object(panel, "pending", return_value=[item]),
              patch.object(dashboard_dialog, "click", side_effect=[(4, 23), (54, 14)]),
              patch.object(decisions, "review", side_effect=lambda root, key, choose: choose("demo"))):
            result, text = self.show(curses.KEY_MOUSE, curses.KEY_MOUSE)
        self.assertIn("Approval sent", result)
        self.assertIn(f"Review request #{item.key[:8]}", text)

    def test_long_request_is_visible_before_allow_and_tiny_screen_cannot_approve(self):
        item = panel.Approval(str(uuid4()), "02:00:00", True)
        operation = "first" + "x" * 200 + "last"
        with (patch.object(panel, "pending", return_value=[item]),
              patch.object(decisions, "review", side_effect=lambda root, key, choose: choose(operation))):
            result, text = self.show(10, 9, 10, 27, size=(8, 42))
            self.assertIn("cancelled", result)
            self.assertIn("Read more", text)
            self.assertNotIn("[ Allow once ]", text)
            result, text = self.show(10, *[curses.KEY_NPAGE] * 4, 9, 10, size=(8, 42))
            self.assertIn("Approval sent", result)
            self.assertLess(text.index("last"), text.index("[ Allow once ]"))
            result, text = self.show(10, 9, 10, 27, size=(6, 28))
            self.assertNotIn("Approval sent", result)
            self.assertNotIn(operation, text)
