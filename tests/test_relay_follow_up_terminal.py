"""Test host-only input routing without interacting with an AGY terminal."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
import os
import socket
import sys
import unittest
from unittest.mock import Mock, patch

from agy_cli_manager.relay import follow_up_dialog, local_terminal


@unittest.skipUnless(sys.platform.startswith("linux"), "Linux relay")
class FollowUpTerminalTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.terminal = terminal = local_terminal.Terminal.__new__(local_terminal.Terminal)
        terminal.immediate, terminal.pending = True, b""
        terminal.receiver, terminal.sender = self.pair()
        self.addCleanup(terminal._close_input)
        terminal.resize = Mock()
        terminal._read_output = Mock(return_value=b"")
        terminal._display = Mock()
        self.frontend = Mock()
        self.frontend.poll.return_value = None
        self.stack.enter_context(patch.object(local_terminal, "_foreground", return_value=True))
        self.stack.enter_context(patch.object(local_terminal.tty, "setraw"))
        self.dialog = self.stack.enter_context(patch.object(follow_up_dialog, "compose"))

    def pair(self):
        a, b = socket.socketpair(type=socket.SOCK_SEQPACKET)
        a.settimeout(2)
        b.settimeout(2)
        return self.stack.enter_context(a), self.stack.enter_context(b)

    def offer(self):
        peer, client = self.pair()
        with client:
            socket.send_fds(self.terminal.sender, [b"F"], [client.fileno()])
        try:
            self.terminal._review(self.frontend)
        except PermissionError:
            self.skipTest("Receiving Unix sockets blocked by sandbox")
        return peer

    def type_bytes(self, data):
        read, write = os.pipe()
        with os.fdopen(write, "wb", 0) as source, os.fdopen(read, "rb", 0) as keyboard:
            source.write(data)
            original = os.read
            def read_keys(fd, size):
                return original(keyboard.fileno() if fd == 0 else fd, size)
            with (patch.object(os, "read", side_effect=read_keys),
                  patch.object(local_terminal.select, "select", return_value=([0], [], []))):
                self.terminal._input(self.frontend)
            data = self.terminal.pending
            self.terminal.pending = b""
            return data

    def test_native_input_remains_intact_before_and_during_an_offer(self):
        self.assertEqual(self.type_bytes(b"draft"), b"draft")
        self.offer()
        for data in (b" already started\r", b"/", b"model\r", b"search\r", b"!", b"help\r", b"@", b"file\r",
                     b"\x1b[A", b"\x1b[I", b"\x03"):
            self.assertEqual(self.type_bytes(data), data)
        self.dialog.assert_not_called()
        self.offer()
        self.assertEqual(self.type_bytes(b"\x1b[I"), b"\x1b[I")
        self.assertEqual(self.type_bytes("界".encode()), b"")
        self.assertEqual(self.dialog.call_args.args[0], "界")

    def test_split_paste_and_partial_native_line_never_go_to_the_backend(self):
        self.assertEqual(self.type_bytes(b"first\rnext"), b"first\rnext")
        self.offer()
        for data in (b" line\r", b"\x1b[200~one\r", b"a" * 4096, b"two\n", b"three\x1b[2",
                     b"01~", b"more", b"\r"):
            self.assertEqual(self.type_bytes(data), data)
        self.dialog.assert_not_called()
        self.assertEqual(self.type_bytes(b"x"), b"")
        self.assertEqual(self.dialog.call_args.args[0], "x")

    def test_unsupported_terminal_cannot_enable_direct_input(self):
        import curses

        self.terminal.immediate = False
        with patch.object(curses, "setupterm", side_effect=curses.error()):
            self.assertFalse(self.terminal.enable_immediate())
        self.assertFalse(self.terminal.immediate)

    def test_queue_ignores_offers(self):
        self.terminal.immediate = False
        peer = self.offer()
        self.assertIsNone(self.terminal.follow_up)
        self.assertEqual(peer.recv(1), b"")
        self.assertEqual(self.type_bytes(b"draft\r"), b"draft\r")
        self.dialog.assert_not_called()

    def test_cancel_preserves_offer_and_replays_buffered_output_verbatim(self):
        peer = self.offer()
        self.terminal._read_output.side_effect = [b"part one", b" part two", b""]
        self.dialog.side_effect = lambda initial, active, deliver: self.assertTrue(active())
        self.terminal._compose(self.frontend, "a")
        self.terminal._display.assert_called_once_with(b"part one part two")
        self.terminal.resize.assert_called_once()
        self.assertIsNotNone(self.terminal.follow_up)
        self.terminal._close_input()
        self.assertEqual(peer.recv(1), b"")

    def test_one_packet_cannot_reach_the_native_editor_or_be_sent_twice(self):
        with ThreadPoolExecutor(1) as pool:
            for reply, result in ((b"1", "sent"), (b"0", "closed"), (None, "unknown")):
                peer = self.offer()
                def respond():
                    with peer:
                        data = peer.recv(4096)
                        if reply:
                            peer.send(reply)
                            self.assertEqual(peer.recv(1), b"")
                        return data
                future = pool.submit(respond)
                def send(initial, active, deliver):
                    self.assertEqual(deliver("/relay switch"), "closed")
                    self.assertTrue(active())
                    self.assertEqual(deliver("a ✓"), result)
                    self.assertFalse(active())
                    self.assertEqual(deliver("again"), "closed")
                self.dialog.side_effect = send
                self.terminal._compose(self.frontend, "a")
                self.assertEqual(future.result(timeout=3), "a ✓".encode())
                self.assertEqual(self.terminal.pending, b"")
                self.assertIsNone(self.terminal.follow_up)

    def test_closed_or_replaced_offer_cannot_deliver_a_draft(self):
        old = self.offer()
        def change_task(initial, active, deliver):
            self.assertTrue(active())
            self.offer()
            self.assertFalse(active())
            self.assertEqual(deliver("old draft"), "closed")
        self.dialog.side_effect = change_task
        self.terminal._compose(self.frontend, "a")
        self.assertEqual(old.recv(1), b"")
        self.frontend.poll.return_value = 0
        self.dialog.side_effect = lambda initial, active, deliver: self.assertFalse(active())
        self.terminal._compose(self.frontend, "b")
