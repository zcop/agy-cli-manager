"""Local decision protocol checks. No live accounts or real operations."""
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import socket
import sys
import tempfile
from time import monotonic
import unittest
from unittest.mock import patch
from uuid import uuid4

from agy_cli_manager.relay import coordination, decisions, runtime

CALL = {"name": "demo", "rawInput": {"operation": "preview"}}
ARGS = {"questions": [{"question": "Color?", "options": ["Blue", "Green"]}]}


@unittest.skipUnless(sys.platform.startswith("linux"), "Linux relay")
class DecisionTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.pool = ThreadPoolExecutor(1)
        self.addCleanup(self.pool.shutdown)
        self.peer, self.front = socket.socketpair()
        self.front.settimeout(2)
        self.addCleanup(self.peer.close)
        self.addCleanup(self.front.close)
        self.reader = self.front.makefile("rb")
        self.addCleanup(self.reader.close)

    def send(self, value, *, wrong=False):
        message = json.loads(self.reader.readline())
        key = str(uuid4()) if wrong else message["id"]
        decisions._send(self.front, {"picker": key, "answer": value})
        return message["picker"]["questions"][0]

    def permission(self, timeout=3):
        with socket.socket(socket.AF_UNIX) as probe:
            try:
                probe.bind(str(self.root / "probe"))
            except PermissionError:
                self.skipTest("Unix sockets unavailable")
        return self.pool.submit(decisions.permission, self.peer, self.root, CALL, monotonic() + timeout)

    def test_exact_single_choice_only(self):
        for value, expected in [("Green", "Green"), ("User Skipped", None), ("Blue\nA2: Green", None),
                                ("Allow once", None), ("", None)]:
            result = self.pool.submit(decisions.ask, self.peer, ARGS, monotonic() + 3)
            self.send("A1: " + value)
            self.assertEqual(result.result(), expected)

    def test_stale_reply_and_disconnect(self):
        result = self.pool.submit(decisions.ask, self.peer, ARGS, monotonic() + 3)
        self.send("A1: Green", wrong=True)
        with self.assertRaises(ValueError):
            result.result()
        result = self.pool.submit(decisions.ask, self.peer, ARGS, monotonic() + 3)
        self.reader.readline()
        self.front.shutdown(socket.SHUT_RDWR)
        with self.assertRaises(ConnectionAbortedError):
            result.result()

    def test_unsupported_questions(self):
        for options in ([], ["A"], ["A", "A"], ["A", "B\nC"], ["User Skipped", "Allow once"]):
            with self.assertRaises(ValueError):
                decisions.ask(self.peer, {"questions": [{"question": "Pick", "options": options}]}, monotonic())

    def test_cancel_pending_permission_and_confirmation(self):
        with socket.socket(socket.AF_UNIX) as probe:
            try:
                probe.bind(str(self.root / "probe"))
            except PermissionError:
                self.skipTest("Unix sockets unavailable")
        for confirm in (False, True):
            request = str(uuid4())
            peer, front = socket.socketpair()
            with runtime.Registration(self.root).active() as reg, peer, front:
                with reg.cancellable(request, peer), reg.worker(123, request):
                    future = self.pool.submit(decisions.permission, peer, self.root, CALL, monotonic() + 3)
                    question = decisions._line(front, monotonic() + 2)
                    if confirm:
                        decisions._send(front, {"picker": question["id"], "answer": "A1: Allow once"})
                        self.assertIn("relay confirm", decisions._line(front, monotonic() + 2)["delta"])
                    with self.assertRaises(ValueError):
                        runtime.cancel(self.root, str(uuid4()))
                    runtime.cancel(self.root, request)
                    if confirm:
                        self.assertEqual(future.result(timeout=1), "cancelled")
                    else:
                        with self.assertRaises(ConnectionAbortedError):
                            future.result(timeout=1)
                    self.assertFalse(list((self.root / "relay/confirm").iterdir()))

    def test_deny_requires_no_confirmation(self):
        future = self.permission()
        question = self.send("A1: Deny")
        self.assertIn("preview", question["question"])
        self.assertEqual(future.result(), "reject_once")
        self.assertFalse(list((self.root / "relay/confirm").iterdir()))

    def test_switch_aborts_pending_picker_and_confirmation(self):
        for confirm in (False, True):
            stop, trigger = socket.socketpair()
            with stop, trigger:
                future = self.pool.submit(decisions.permission, self.peer, self.root, CALL, monotonic() + 3, stop=stop)
                question = json.loads(self.reader.readline())
                if confirm:
                    decisions._send(self.front, {"picker": question["id"], "answer": "A1: Allow once"})
                    self.assertIn("relay confirm", json.loads(self.reader.readline())["delta"])
                trigger.sendall(b"switch")
                with self.assertRaises(coordination.SwitchInterrupted):
                    future.result(timeout=1)
            self.assertFalse(list((self.root / "relay/confirm").iterdir()))

    def test_picker_alone_does_not_authorize(self):
        future = self.permission(timeout=.3)
        self.send("A1: Allow once")
        self.assertIn("relay confirm", json.loads(self.reader.readline())["delta"])
        self.assertEqual(future.result(), "cancelled")
        self.assertFalse(list((self.root / "relay/confirm").iterdir()))

    def test_host_confirmation_is_single_use(self):
        future = self.permission()
        self.send("A1: Allow once")
        key = json.loads(self.reader.readline())["delta"].split()[-1]
        with patch.object(sys.stdin, "isatty", return_value=True), patch.object(sys.stdout, "isatty", return_value=True), \
                patch("builtins.input", return_value="ALLOW"), patch("builtins.print"):
            self.assertTrue(decisions.confirm(self.root, key))
            self.assertEqual(future.result(), "allow_once")
            with self.assertRaises(ValueError):
                decisions.confirm(self.root, key)

    def test_cli_opt_in(self):
        from agy_cli_manager import cli
        argv = ["agy-cli-manager", "--root", str(self.root), "relay", "run", "--decisions", "--failover"]
        with patch("sys.argv", argv), patch("agy_cli_manager.relay.server.main", return_value=0) as start:
            self.assertEqual(cli.main(), 0)
            start.assert_called_once_with([], root=self.root, decisions=True, failover=True)
