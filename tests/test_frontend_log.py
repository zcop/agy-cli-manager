from pathlib import Path
import os
import unittest

from agy_cli_manager.relay.frontend_log import DiagnosticBuffer, frontend_logs


@unittest.skipUnless(hasattr(os, "mkfifo"), "Linux frontend")
class FrontendLogTests(unittest.TestCase):
    def test_only_expected_readonly_errors_are_deduplicated(self):
        with frontend_logs(["--mode", "plan"]) as (args, buffer):
            self.assertEqual(args[2:], ["--mode", "plan"])
            with open(args[1], "wb") as writer:
                writer.write((b"stager.go:117] open /antigravity-cli/conversations/a.tmp: read-only file system\n"
                              b"errorreport.go:287] open /antigravity-cli/conversations/b.tmp: read-only file system\n"
                              b"TRAJ_STORAGE_V1_READONLY: failed\n"
                              b"stager.go:117] /settings: read-only file system\n"
                              b"other error\n") * 1000)
        contents = buffer.snapshot().decode()
        self.assertEqual(contents.count("suppressing repeated"), 2)
        self.assertEqual(contents.count("/settings"), 1000)
        self.assertEqual(contents.count("other error"), 1000)

    def test_overflow_and_shutdown_with_open_writer(self):
        with frontend_logs([], limit=128) as (args, buffer):
            pipe = Path(args[1])
            writer = pipe.open("wb", buffering=0)
            self.addCleanup(writer.close)
            writer.write(b"x" * 2048 + b"\nlast message")
        self.assertFalse(pipe.exists())
        self.assertEqual(buffer.snapshot(), (b"x" * 2048 + b"\nlast message")[-128:])

    def test_ring_wraps_and_retains_newest_bytes(self):
        buffer = DiagnosticBuffer(11)
        expected = b""
        for chunk in (b"one", b"two", b"three", b"four", b"five", bytes(range(256)), b"end"):
            buffer.append(chunk)
            expected = (expected + chunk)[-11:]
            self.assertEqual(buffer.snapshot(), expected)

    def test_default_capacity(self):
        data = bytes(range(251)) * 5000
        with frontend_logs([]) as (args, buffer):
            with open(args[1], "wb") as writer:
                writer.write(data)
        self.assertEqual(buffer.snapshot(), data[-512 * 1024:])

    def test_explicit_destination(self):
        for options in (["--log-file", "custom"], ["--log-file=custom"]):
            with frontend_logs(options) as (args, buffer):
                self.assertEqual(args, options)
                self.assertIsNone(buffer)
