"""Graceful switches use synthetic profiles and never call a live AGY."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import timedelta
import json
from pathlib import Path
import socket
import sqlite3
import sys
import tempfile
from threading import Event
from time import monotonic
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from uuid import uuid4

from agy_cli_manager import manager
from agy_cli_manager.relay import commands, coordination, decisions, graceful, quota, rules, runtime, server, shared
from agy_cli_manager.relay.sessions import Turn, TurnBlocked


@unittest.skipUnless(sys.platform.startswith("linux"), "Linux relay")
class GracefulTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.paths = manager.build_paths(Path(tmp.name))
        manager.ensure_layout(self.paths)
        state = dict(active="a", switch_mode="auto", credential_backend="file",
                     live_dir=str(self.paths.root / "live/.gemini"), accounts={})
        for name, value in (("a", 9), ("b", 90)):
            folder = manager.account_dir(self.paths, name) / ".gemini/antigravity-cli"
            folder.mkdir(parents=True)
            (folder / "antigravity-oauth-token").write_text(json.dumps({"token": {"access_token": name}}))
            state["accounts"][name] = dict(enabled=True, quota_pools_refreshed_at=manager.utc_now().isoformat(),
                usage_families={"gemini": {key: dict(status="known", value=value, reset_at="2099-01-01T00:00:00Z")
                                            for key in ("short", "weekly")}})
        manager.save_state(self.paths, state)
        shared.share_history(self.paths, apply=True)
        self.router = commands.Commands(self.paths, lambda prefix: [])
        self.calls = []
        self.started, self.release = Event(), Event()
        self.pool = ThreadPoolExecutor(3)
        self.addCleanup(self.pool.shutdown)
        self.addCleanup(self.release.set)
        fake = patch.object(server, "worker_turn", self.worker)
        fake.start()
        self.addCleanup(fake.stop)
        refresh = patch.object(manager, "_refresh_native_locked", side_effect=AssertionError("unexpected probe"))
        self.refresh = refresh.start()
        self.addCleanup(refresh.stop)

    def state(self):
        return manager.load_state(self.paths)

    def configure(self, wait="hold", **changes):
        state = self.state()
        state["relay_graceful"] = dict(mode="auto", family="gemini", window="weekly",
                                       wait=wait, threshold_percent=10.0)
        manager.save_state(self.paths, {**state, **changes})

    def local(self, suffix=""):
        return self.router.handle(str(uuid4()), "/relay switch" + suffix, str(uuid4()))

    def worker(self, binary, prompt, previous, env, *, turn, **kwargs):
        self.calls.append((Path(env["HOME"]).name, prompt))
        if prompt == "busy":
            self.started.set()
            self.assertTrue(self.release.wait(5))
        return str(uuid4()), "ok"

    def send(self, prompt, peer=None, failover=False):
        with closing(sqlite3.connect(":memory:")) as db:
            turn = Turn(db, str(uuid4()), str(uuid4()))
            _, reply = server.backend("fake", prompt, None, root=self.paths.root, turn=turn, peer=peer,
                                      failover=failover)
            self.assertEqual(db.execute("SELECT count(completed) FROM turns").fetchone(), (1,))
            return reply

    def busy(self, *, failover=False):
        task = self.pool.submit(self.send, "busy", None, failover)
        self.assertTrue(self.started.wait(2))
        return task

    def test_warning_without_switch_and_manual_command(self):
        self.assertEqual(self.send("one"), "ok")
        self.assertEqual(self.state()["active"], "a")
        message = self.router.switch_notice(None)
        self.assertIn("/relay switch", message)
        self.assertIn("9%", message)
        self.assertIsNone(self.router.switch_notice(None))
        self.assertIn("Use /relay", self.local(" unrecognized"))
        self.assertIn("complete", self.local())
        self.assertEqual(self.state()["active"], "b")
        self.assertEqual(self.send("two"), "ok")
        self.assertEqual(self.calls, [("a", "one"), ("b", "two")])
        history, = self.state()["switch_history"]
        self.assertEqual(history["trigger"], "relay-graceful")
        self.assertEqual(history["reason"], "manual")
        self.refresh.assert_not_called()

    def test_manual_request_while_busy_and_cancel(self):
        running = self.busy()
        self.assertIn("Waiting", self.local())
        self.assertIn("Waiting", self.local(" status"))
        self.assertEqual(runtime.status(self.paths, self.paths.root)["graceful_switch"], "waiting")
        request_id = self.state()[graceful.PENDING]["request_id"]
        self.assertIn("Waiting", self.local())
        self.assertEqual(request_id, self.state()[graceful.PENDING]["request_id"])
        self.assertIn("cancelled", self.local(" cancel"))
        self.release.set()
        self.assertEqual(running.result(timeout=3), "ok")
        self.assertEqual(self.state()["active"], "a")
        self.assertNotIn(graceful.PENDING, self.state())

    def test_switch_without_accounts_explains_setup_and_stops_locally(self):
        empty = manager.build_paths(self.paths.root / "empty")
        result = graceful.request(empty)
        self.assertEqual((result["status"], result["reason"]), ("blocked", "no_account"))
        self.assertIn("import-current", result["message"])
        self.assertIn("switch NAME", result["message"])
        with self.assertRaisesRegex(server.AccountError, "No saved accounts"):
            server.backend("fake", "local", None, root=empty.root)
        self.assertEqual(graceful.request(empty, cancel=True)["status"], "cancelled")
        self.assertEqual(self.calls, [])

    def test_no_standby_stops_all_workspaces_until_retry(self):
        state = self.state()
        state["accounts"]["b"]["enabled"] = False
        manager.save_state(self.paths, state)
        self.assertIn("No eligible standby", self.local())
        self.assertIn("Relay paused", self.local(" status"))
        report = runtime.status(self.paths, self.paths.root)
        self.assertEqual(report["graceful_switch"], "blocked")
        self.assertEqual(report["switch_blocked_reason"], "no_standby")
        self.assertFalse(report["switch_pending"])
        self.assertIn("Cached usage", self.router.handle(str(uuid4()), "/relay usage", str(uuid4())))
        self.router.handle(str(uuid4()), "/relay restart", str(uuid4()))
        for prompt in ("private", "/compact"):
            with self.assertRaisesRegex(TurnBlocked, "stayed local"):
                self.send(prompt, failover=True)
        with self.assertRaisesRegex(server.AccountError, "Relay paused"):
            server.backend("fake", "private", None, root=self.paths.root)
        self.assertEqual(server.active_profile(self.paths, for_history=True)[0].name, "live")
        self.assertEqual(self.state()["active"], "a")
        self.assertNotIn("private", self.paths.state_file.read_text())
        state = self.state()
        state["accounts"]["b"]["enabled"] = True
        manager.save_state(self.paths, state)
        with self.assertRaises(TurnBlocked):
            self.send("still paused")
        self.assertIn("complete", self.local())
        self.assertEqual(self.send("fresh"), "ok")
        self.assertEqual(self.calls, [("b", "fresh")])
        self.refresh.assert_not_called()

    def test_no_quota_does_not_invent_exhaustion_from_stale_data(self):
        state = self.state()
        standby = state["accounts"]["b"]
        standby["usage_families"]["gemini"]["short"]["value"] = 0
        standby["quota_pools_refreshed_at"] = (manager.utc_now() - timedelta(days=1)).isoformat()
        manager.save_state(self.paths, state)
        blocked = graceful.request(self.paths)
        self.assertEqual(blocked["reason"], "unverified")
        self.assertIsNone(blocked["reset_at"])
        self.assertIn("refresh-usage NAME", blocked["message"])
        state = self.state()
        state["accounts"]["b"]["quota_pools_refreshed_at"] = manager.utc_now().isoformat()
        manager.save_state(self.paths, state)
        blocked = graceful.request(self.paths)
        self.assertEqual(blocked["reason"], "no_quota")
        self.assertIn("2099-01-01", blocked["reset_at"])
        self.assertIn("out of Gemini quota", self.local(" status"))
        self.assertIn("cancelled", self.local(" cancel"))
        self.assertEqual(self.send("fresh"), "ok")
        self.assertEqual(self.calls, [("a", "fresh")])
        self.refresh.assert_not_called()

    def test_auto_rule_stops_before_generation_and_suppresses_same_reading_on_cancel(self):
        self.configure("idle")
        state = self.state()
        state["accounts"]["b"]["usage_families"]["gemini"]["weekly"]["value"] = 6
        manager.save_state(self.paths, state)
        for prompt in ("initial", "later"):
            with self.assertRaisesRegex(TurnBlocked, "enough Gemini quota"):
                self.send(prompt)
        record = graceful.status(self.state())
        self.assertEqual((record["reason"], record["trigger"]), ("low_quota", "threshold"))
        self.assertEqual(self.calls, [])
        self.assertIn("cancelled", self.local(" cancel"))
        self.assertEqual(self.send("fresh"), "ok")
        self.assertEqual(self.calls, [("a", "fresh")])

    def test_external_switch_clears_pause_but_cancel_does_not_override_zero(self):
        state = self.state()
        for account in state["accounts"].values():
            account["usage_families"]["gemini"]["weekly"]["value"] = 0
        manager.save_state(self.paths, state)
        self.assertIn("Relay paused", self.local())
        self.assertIn("cancelled", self.local(" cancel"))
        with self.assertRaises(server.QuotaBlocked):
            self.send("blocked")
        self.assertIn("Relay paused", self.local())
        state = self.state()
        state["accounts"]["b"]["usage_families"]["gemini"]["weekly"]["value"] = 80
        manager.save_state(self.paths, state)
        manager.switch_account(self.paths, "b")
        self.assertEqual(graceful.status(self.state())["status"], "idle")
        self.assertEqual(self.send("fresh"), "ok")
        self.assertEqual(self.calls, [("b", "fresh")])

    def test_automatic_switch_when_already_idle(self):
        self.configure()
        self.assertEqual(self.send("first"), "ok")
        self.assertEqual(self.calls, [("b", "first")])
        self.assertEqual(self.state()["switch_history"][0]["reason"], "threshold")

    def test_corrupt_pending_request_cannot_switch_or_block_new_prompts(self):
        state = self.state()
        state[graceful.PENDING] = {"source": "a", "target": "b", "automatic": False}
        manager.save_state(self.paths, state)
        self.assertEqual(graceful.status(state)["status"], "idle")
        self.assertEqual(self.send("one"), "ok")
        self.assertEqual(self.calls, [("a", "one")])
        self.assertNotIn(graceful.PENDING, self.state())

    def test_waits_for_worker_started_before_upgrade(self):
        import fcntl

        with coordination.admission(self.paths) as group:
            barrier = group.barrier
        with barrier.open("a+") as earlier:
            fcntl.flock(earlier, fcntl.LOCK_SH)
            self.assertEqual(graceful.request(self.paths)["status"], "waiting")
            self.assertEqual(self.state()["active"], "a")
        self.assertEqual(self.send("next"), "ok")
        self.assertEqual(self.calls, [("b", "next")])

    def test_automatic_disabled_by_manager(self):
        for change in ({"switch_mode": "manual"}, {"switch_mode": "auto", "quota_policy": {"enabled": False}}):
            self.configure(**change)
            self.assertEqual(self.send("one"), "ok")
            self.assertEqual(self.state()["active"], "a")
        self.assertEqual(self.state()["switch_history"], [])

    def test_explicit_request_still_works_in_manual_manager_mode(self):
        self.configure(switch_mode="manual", quota_policy={"configured": True, "enabled": False})
        self.assertEqual(self.send("one"), "ok")
        self.assertEqual(self.state()["active"], "a")
        self.assertEqual(graceful.request(self.paths)["status"], "switched")
        self.assertEqual(self.state()["active"], "b")

    def test_other_activation_discards_stale_graceful_request(self):
        # An owner exited before the request was fulfilled. The next manager
        # switch must retire the request even if the old account is used again.
        with coordination.admission(self.paths) as owner:
            with owner.running(SimpleNamespace(stop=None)):
                self.assertEqual(graceful.request(self.paths)["status"], "waiting")
        manager.switch_account(self.paths, "b")
        self.assertNotIn(graceful.PENDING, self.state())
        manager.switch_account(self.paths, "a")
        self.assertEqual(self.send("one"), "ok")
        self.assertEqual(self.calls, [("a", "one")])

    def test_wait_for_approval_without_interrupting(self):
        def permission(binary, prompt, previous, env, *, turn, peer, **kwargs):
            call = dict(name="demo", rawInput={"operation": "preview"})
            decision = decisions.permission(peer, self.paths.root, call, monotonic() + 5, stop=turn.stop)
            self.assertEqual(decision, "reject_once")
            return str(uuid4()), "ok"

        reader, writer = socket.socketpair()
        with reader, writer, patch.object(server, "worker_turn", permission):
            running = self.pool.submit(self.send, "review", reader)
            picker = decisions._line(writer, monotonic() + 3)
            self.assertIn("Waiting", self.local())
            self.assertEqual(self.state()["active"], "a")
            decisions._send(writer, {"picker": picker["id"], "answer": "A1: Deny"})
            self.assertEqual(running.result(timeout=3), "ok")
        self.assertEqual(self.state()["active"], "b")

    def test_returning_to_manual_releases_held_prompts(self):
        running = self.busy()
        self.configure()
        waiting = Event()
        original = graceful._wait_for_change

        def holding(*args):
            waiting.set()
            return original(*args)

        with patch.object(graceful, "_wait_for_change", holding):
            pending = self.pool.submit(self.send, "held")
            self.assertTrue(waiting.wait(2))
            rules.configure(self.paths, mode="manual")
            self.assertEqual(pending.result(timeout=3), "ok")
        self.release.set()
        self.assertEqual(running.result(timeout=3), "ok")
        self.assertEqual(self.calls, [("a", "busy"), ("a", "held")])
        self.assertEqual(self.state()["switch_history"], [])

    def test_cancel_does_not_rearm_on_same_low_reading(self):
        running = self.busy()
        self.configure("idle")
        self.send("other")
        self.assertEqual(graceful.request(self.paths, cancel=True)["status"], "cancelled")
        self.release.set()
        self.assertEqual(running.result(timeout=2), "ok")
        self.send("more")
        self.assertEqual(self.state()["active"], "a")

    def test_disconnect_during_hold_never_reaches_backend(self):
        running = self.busy()
        self.assertIn("Waiting", self.local())
        reader, writer = socket.socketpair()
        holding = Event()
        observe = graceful._waiting

        def observed(request):
            holding.set()
            return observe(request)

        with reader, writer, patch.object(graceful, "_waiting", observed):
            queued = self.pool.submit(self.send, "unsent", reader)
            self.assertTrue(holding.wait(2))
            writer.shutdown(socket.SHUT_WR)
            with self.assertRaisesRegex(TurnBlocked, "disconnected"):
                queued.result(timeout=2)
        self.release.set()
        self.assertEqual(running.result(timeout=3), "ok")
        self.assertEqual(self.calls, [("a", "busy")])
        self.assertEqual(self.state()["active"], "b")

    def test_last_turn_rechecks_standby_and_preserves_success(self):
        running = self.busy()
        self.assertIn("Waiting", self.local())
        with coordination.admission(self.paths):
            state = self.state()
            state["accounts"]["b"]["enabled"] = False
            manager.save_state(self.paths, state)
        self.release.set()
        self.assertEqual(running.result(timeout=3), "ok")
        self.assertEqual(self.state()["active"], "a")
        self.assertNotIn(graceful.PENDING, self.state())
        self.assertEqual(graceful.status(self.state())["status"], "blocked")
        with self.assertRaises(TurnBlocked):
            self.send("later")
        self.assertEqual(self.calls, [("a", "busy")])

    def test_quick_cancellation_after_standby_loss_does_not_release_old_input(self):
        running = self.busy()
        self.assertIn("Waiting", self.local())
        sleeping, wake = Event(), Event()

        def wait(*args):
            sleeping.set()
            self.assertTrue(wake.wait(5))

        with patch.object(graceful, "_wait_for_change", wait):
            held = self.pool.submit(self.send, "old")
            try:
                self.assertTrue(sleeping.wait(2))
                with coordination.admission(self.paths):
                    state = self.state()
                    state["accounts"]["b"]["enabled"] = False
                    manager.save_state(self.paths, state)
                self.release.set()
                self.assertEqual(running.result(timeout=3), "ok")
                self.assertIn("Relay paused", self.local(" status"))
                self.assertIn("cancelled", self.local(" cancel"))
            finally:
                wake.set()
            with self.assertRaisesRegex(TurnBlocked, "held message stayed local"):
                held.result(timeout=3)
        self.assertEqual(self.calls, [("a", "busy")])

    def test_credential_rollback_stops_held_and_new_prompts_until_explicit_retry(self):
        manager.switch_account(self.paths, "a")
        running = self.busy()
        self.assertIn("Waiting", self.local())
        waiting = Event()
        wait = graceful._wait_for_change
        copy = manager._copy_account_profile

        def holding(*args):
            waiting.set()
            return wait(*args)

        def fail_runtime(source, destination):
            if destination == self.paths.runtime_dir:
                raise OSError("synthetic private detail")
            copy(source, destination)

        with (patch.object(graceful, "_wait_for_change", holding),
              patch.object(manager, "_copy_account_profile", fail_runtime)):
            held = self.pool.submit(self.send, "held")
            self.assertTrue(waiting.wait(2))
            self.release.set()
            self.assertEqual(running.result(timeout=3), "ok")
            with self.assertRaisesRegex(TurnBlocked, "Relay paused"):
                held.result(timeout=3)
        state = self.state()
        self.assertEqual(state["active"], "a")
        self.assertNotIn(graceful.PENDING, state)
        self.assertNotIn("pending_relay_switch", state)
        self.assertEqual(graceful.status(state)["reason"], "activation_failed")
        self.assertNotIn("synthetic private detail", self.local(" status"))
        with self.assertRaisesRegex(TurnBlocked, "stayed local"):
            self.send("new")
        self.assertEqual(self.calls, [("a", "busy")])
        self.assertIn("complete", self.local())
        self.assertEqual(self.send("fresh"), "ok")
        self.assertEqual(self.calls, [("a", "busy"), ("b", "fresh")])

    def test_failure_before_credential_journal_survives_an_immediate_retry(self):
        running = self.busy()
        self.configure()
        waiting, wake = Event(), Event()

        def hold(*args):
            waiting.set()
            self.assertTrue(wake.wait(5))

        with patch.object(graceful, "_wait_for_change", hold):
            held = self.pool.submit(self.send, "old")
            try:
                self.assertTrue(waiting.wait(2))
                with patch.object(manager, "_activate_account_locked", side_effect=ValueError("failed")):
                    self.release.set()
                    self.assertEqual(running.result(timeout=3), "ok")
                self.assertEqual(graceful.status(self.state())["trigger"], "threshold")
                self.assertIn("complete", self.local())
            finally:
                wake.set()
            with self.assertRaisesRegex(TurnBlocked, "held message stayed local"):
                held.result(timeout=3)
        self.assertEqual(self.state()["active"], "b")
        self.assertEqual(self.calls, [("a", "busy")])

    def test_failed_final_state_save_restores_credentials_and_keeps_pause(self):
        manager.switch_account(self.paths, "a")
        save = manager.save_state

        def fail_commit(paths, state):
            if state["active"] == "b":
                raise OSError("state write failed")
            save(paths, state)

        with patch.object(manager, "save_state", fail_commit):
            result = graceful.request(self.paths)
        self.assertEqual(result["reason"], "activation_failed")
        state = self.state()
        self.assertEqual(state["active"], "a")
        self.assertEqual(state["switch_history"], [])
        self.assertNotIn("pending_relay_switch", state)
        token = manager.MANAGED_PROFILE_FILES[0]
        original = manager.account_dir(self.paths, "a") / ".gemini" / token
        for folder in (Path(state["live_dir"]), self.paths.runtime_dir / ".gemini"):
            self.assertEqual((folder / token).read_bytes(), original.read_bytes())
        with self.assertRaisesRegex(TurnBlocked, "Relay paused"):
            self.send("old")
        self.assertIn("cancelled", self.local(" cancel"))
        self.assertEqual(self.send("fresh"), "ok")
        self.assertEqual(self.calls, [("a", "fresh")])

    def test_two_failures_with_no_standby_stop_once_and_let_other_work_finish(self):
        rules.configure(self.paths, wait="idle")
        running = self.busy()
        self.assertIn("Waiting", self.local())
        both = Event()
        first = Event()

        def fail(binary, prompt, *args, **kwargs):
            if prompt == "first":
                first.set()
                self.assertTrue(both.wait(3))
            else:
                both.set()
            raise quota.WorkerFailure("quota")

        def exhausted(paths, *args, **kwargs):
            state = self.state()
            for account in state["accounts"].values():
                account["usage_families"]["gemini"]["weekly"]["value"] = 0
            manager.save_state(paths, state)

        self.refresh.side_effect = exhausted
        # Idle mode admits both workers while the switch waits on the first job.
        with (patch.object(server, "worker_turn", fail),
              patch.object(coordination.Group, "interrupt", side_effect=AssertionError("interrupted"))):
            failed = self.pool.submit(self.send, "first", None, True)
            self.assertTrue(first.wait(2))
            with self.assertRaisesRegex(server.AccountError, "Relay paused"):
                self.send("second", failover=True)
            with self.assertRaisesRegex(server.AccountError, "Relay paused"):
                failed.result(timeout=3)
            self.assertFalse(running.done())
            self.release.set()
            self.assertEqual(running.result(timeout=3), "ok")
        self.refresh.assert_called_once()
        self.assertEqual(self.state()["switch_history"], [])
        self.assertNotIn(graceful.PENDING, self.state())
        self.assertEqual(graceful.status(self.state())["trigger"], "quota")
        self.assertEqual(self.calls, [("a", "busy")])

    def test_recovery_before_idle_cancels_automatic_request(self):
        running = self.busy()
        self.configure("idle")
        self.send("other")
        self.assertIn(graceful.PENDING, self.state())
        with coordination.admission(self.paths):
            state = self.state()
            state["accounts"]["a"]["usage_families"]["gemini"]["weekly"]["value"] = 50
            manager.save_state(self.paths, state)
        self.release.set()
        self.assertEqual(running.result(timeout=3), "ok")
        self.assertNotIn(graceful.PENDING, self.state())
        self.assertEqual(self.state()["active"], "a")

    def test_failed_refresh_is_throttled_and_stale_data_cannot_trigger(self):
        self.configure()
        state = self.state()
        state["accounts"]["a"]["quota_pools_refreshed_at"] = (manager.utc_now() - timedelta(days=1)).isoformat()
        manager.save_state(self.paths, state)
        self.refresh.side_effect = ValueError("synthetic failure")
        self.send("one")
        self.send("two")
        self.assertEqual(self.state()["active"], "a")
        self.refresh.assert_called_once()

    def test_exhaustion_supersedes_pending_request_once(self):
        def fail(*args, **kwargs):
            self.started.set()
            self.assertTrue(self.release.wait(5))
            raise quota.WorkerFailure("quota")

        def exhausted(paths, *args, **kwargs):
            state = self.state()
            state["accounts"]["a"]["usage_families"]["gemini"]["weekly"]["value"] = 0
            manager.save_state(paths, state)

        self.refresh.side_effect = exhausted
        with patch.object(server, "worker_turn", fail):
            running = self.busy(failover=True)
            self.assertIn("Waiting", self.local())
            self.release.set()
            with self.assertRaisesRegex(server.AccountError, "switched"):
                running.result(timeout=3)
        self.assertNotIn(graceful.PENDING, self.state())
        switch, = self.state()["switch_history"]
        self.assertEqual((switch["trigger"], switch["active"]), ("relay", "b"))

    def test_exhaustion_without_failover_does_not_interrupt_graceful_wait(self):
        running = self.busy()
        self.configure("idle")

        def exhausted(paths, *args, **kwargs):
            state = self.state()
            state["accounts"]["a"]["usage_families"]["gemini"]["weekly"]["value"] = 0
            manager.save_state(paths, state)

        self.refresh.side_effect = exhausted
        with (patch.object(server, "worker_turn", side_effect=quota.WorkerFailure("quota")),
              patch.object(coordination.Group, "interrupt", side_effect=AssertionError("interrupted"))):
            with self.assertRaisesRegex(server.AccountError, "Review history"):
                self.send("failed", failover=False)
            self.assertEqual(self.state()["active"], "a")
            self.assertIn(graceful.PENDING, self.state())
            with self.assertRaises(server.QuotaBlocked):
                self.send("preflight", failover=True)
            self.refresh.assert_called_once()
        self.release.set()
        self.assertEqual(running.result(timeout=3), "ok")
        switch, = self.state()["switch_history"]
        self.assertEqual((switch["trigger"], switch["active"]), ("relay-graceful", "b"))
        self.assertEqual(self.calls, [("a", "busy")])
