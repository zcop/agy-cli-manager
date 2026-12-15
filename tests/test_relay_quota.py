from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
import select
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from agy_cli_manager import manager
from agy_cli_manager.relay import coordination, graceful, quota, runtime, server, shared
from agy_cli_manager.relay.history import CONVERSATIONS
from agy_cli_manager.relay.sessions import Turn, list_sessions
from agy_cli_manager.relay.stream import response


@unittest.skipUnless(sys.platform.startswith("linux"), "Linux relay")
class QuotaTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.paths = manager.build_paths(root / "manager")
        manager.ensure_layout(self.paths)
        self.home = manager.account_dir(self.paths, "a")
        self.bin = root / "fake-worker"
        self.calls = root / "calls"
        self.bin.write_text(f"""#!{sys.executable}
import os, sys, json
from pathlib import Path
account = Path(os.environ['HOME']).name
if '--version' in sys.argv:
    print("1.5.30")
elif 'usage' in sys.argv:
    with open({str(self.calls)!r}, 'a') as log:
        print('usage', account, file=log)
    for name in ('5h', 'weekly'):
        print('Gemini Models', name, '0%' if account == 'a' else '85%', '2099-01-01T00:00:00Z', sep='\\t')
else:
    with open({str(self.calls)!r}, 'a') as log:
        print('worker', account, file=log)
    print(json.dumps(dict(event='result', result=dict(status='ERROR', error='Individual quota reached'))))
    sys.exit(1)
""")
        self.bin.chmod(0o700)
        state = {"active": "a", "live_dir": str(root / "live/.gemini"), "accounts": {},
                 "credential_backend": "file", "switch_mode": "auto"}
        for name in ("a", "b"):
            state["accounts"][name] = {"enabled": True, "usage_status": "known", "usage_value": 82}
            profile = manager.account_dir(self.paths, name) / ".gemini/antigravity-cli"
            profile.mkdir(parents=True)
            (profile / "antigravity-oauth-token").write_text(json.dumps({"token": {"access_token": name}}))
        manager.save_state(self.paths, state)
        shared.share_history(self.paths, apply=True)
        self.database = root / "sessions.sqlite"
        self.db = sqlite3.connect(self.database)
        self.addCleanup(self.db.close)
        self.turn = Turn(self.db, str(uuid4()), str(uuid4()))

    def run_turn(self, *, enabled=True):
        with self.assertRaises(server.AccountError) as failure:
            server.backend(self.bin, "private", None, root=self.paths.root, turn=self.turn, failover=enabled)
        return str(failure.exception)

    def test_confirmed_exhaustion_switches_once_without_replay(self):
        self.assertIn("switched", self.run_turn())
        state = manager.load_state(self.paths)
        self.assertEqual(state["active"], "b")
        self.assertEqual(state["switch_history"][-1]["request_id"], self.turn.request)
        self.assertEqual(list_sessions(self.database)[0]["pending_request"], self.turn.request)
        with self.assertRaises(server.TurnBlocked):
            server.backend(self.bin, "private", None, root=self.paths.root, turn=self.turn, failover=True)
        self.assertEqual(self.calls.read_text().splitlines(), ["worker a", "usage a", "usage b"])

    def test_manual_mode_and_duplicate_banner(self):
        manager.set_switch_mode(self.paths, "manual")
        self.assertIn("disabled", self.run_turn())
        with manager.manager_lock(self.paths):
            self.assertIn("already", quota.verify_locked(self.paths, self.home, self.bin, {}))
        self.assertEqual(manager.load_state(self.paths)["active"], "a")
        self.assertEqual(self.calls.read_text().splitlines(), ["worker a", "usage a"])

    def test_worker_exit_cannot_use_a_concurrent_quota_log_to_trigger_failover(self):
        front, _ = self.mapped_chat()
        log = self.home / ".gemini/antigravity-cli/cli.log"

        def crash(*args, **kwargs):
            log.write_text("Individual quota reached\n")
            raise quota.WorkerFailure("exited")

        with patch.object(server, "worker_turn", side_effect=crash) as worker:
            with self.assertRaises(server.BackendExited):
                self.send(front, failover=True, continuation_mode="tools")
            worker.assert_called_once()
        self.assertEqual(manager.load_state(self.paths)["active"], "a")
        self.assertFalse(self.calls.exists())
        self.assertIsNotNone(list_sessions(self.database)[0]["pending_request"])

    def mapped_chat(self):
        front, sid = str(uuid4()), str(uuid4())
        with self.db:
            self.db.execute("INSERT INTO sessions VALUES (?,?)", (front, sid))
        with closing(sqlite3.connect(self.home / CONVERSATIONS / (sid + ".db"))) as db, db:
            db.execute("CREATE TABLE steps (idx INTEGER PRIMARY KEY, step_type, status, step_payload)")
            db.execute("INSERT INTO steps VALUES (0,15,3,NULL)")
        return front, sid

    def send(self, front, *, failover=True, **options):
        with closing(sqlite3.connect(self.database)) as db:
            turn = Turn(db, front, str(uuid4()), resumed=True)
            return server.backend(self.bin, "task", None, root=self.paths.root, turn=turn,
                                  failover=failover, **options)

    def quota_events(self, sid, turn, *, tool=False, peers_ready=None):
        """Save the same native steps that the worker reports before exhaustion or interruption."""
        steps = [("user_input", 14, 3, b"\x12\x04task")]
        if tool:
            steps.extend([("agent_response", 15, 3, None), ("tool", 132, 2 if peers_ready else 3, None)])
        if not peers_ready:
            steps.append(("error_message", 17, 3, None))
        with closing(sqlite3.connect(self.home / CONVERSATIONS / (sid + ".db"))) as db, db:
            db.executemany("INSERT INTO steps VALUES (?,?,?,?)",
                           [(i, kind, status, payload) for i, (_, kind, status, payload) in enumerate(steps, 1)])
        yield dict(event="init", conversation_id=sid)
        for idx, (name, _, status, _) in enumerate(steps, 1):
            step = dict(conversation_id=sid, step_index=idx, step_type=name)
            if name == "tool":
                step.update(tool_name="write_file", tool_info={"name": "write_file"})
                yield dict(event="step_update", step_update=dict(step, state="ACTIVE"))
            if status == 3:
                yield dict(event="step_update", step_update=dict(step, state="DONE"))
        if peers_ready:
            peers_ready.wait()
            self.assertTrue(select.select([turn.stop], [], [], 4)[0])
            raise coordination.SwitchInterrupted
        yield dict(event="result", result=dict(status="ERROR", conversation_id=sid, response="",
                                                error="Individual quota reached"))

    def test_tool_continuation_is_independent_for_owner_and_peers(self):
        owner, peer, default = [self.mapped_chat() for _ in range(3)]
        idle_front, idle_sid = self.mapped_chat()
        idle = Turn(self.db, idle_front, str(uuid4()), resumed=True)
        idle.begin("a", shared=True)
        idle.complete(idle_sid)
        idle_history = self.home / CONVERSATIONS / (idle_sid + ".db")
        saved_history = idle_history.read_bytes()
        idle_query = "SELECT * FROM turns WHERE front=?"
        saved_turns = self.db.execute(idle_query, (idle_front,)).fetchall()
        ready = threading.Barrier(3, timeout=5)
        calls = []

        def worker(binary, prompt, sid, env, *, turn, **kwargs):
            account = Path(env["HOME"]).name
            calls.append((account, sid, prompt))
            if account == "b":
                return sid, "done"
            events = self.quota_events(sid, turn, tool=True, peers_ready=None if sid == owner[1] else ready)
            return response(events, sid, turn)

        with patch.object(server, "worker_turn", worker), ThreadPoolExecutor(2) as pool:
            opted_in = pool.submit(self.send, peer[0], continuation_mode="tools")
            unchanged = pool.submit(self.send, default[0])
            ready.wait()
            self.assertEqual(self.send(owner[0], continuation_mode="tools"), (owner[1], "done"))
            self.assertEqual(opted_in.result(timeout=5), (peer[1], "done"))
            with self.assertRaisesRegex(server.AccountError, "interrupted"):
                unchanged.result(timeout=5)
        self.assertCountEqual(calls, [("a", owner[1], "task"), ("a", peer[1], "task"), ("a", default[1], "task"),
                                      ("b", owner[1], "continue"), ("b", peer[1], "continue")])
        self.assertEqual(self.calls.read_text().splitlines(), ["usage a", "usage b"])
        sessions = {row["conversation_id"]: row for row in list_sessions(self.database)}
        for _, sid in (owner, peer):
            self.assertEqual(sessions[sid]["account"], "b")
            self.assertEqual(sessions[sid]["completed_turns"], 1)
            self.assertIsNone(sessions[sid]["pending_request"])
        self.assertTrue(sessions[default[1]]["pending_request"])
        # The exact call list above excludes the idle chat, even on the replacement account.
        self.assertEqual(sessions[idle_sid]["frontend_id"], idle_front)
        self.assertEqual(self.db.execute(idle_query, (idle_front,)).fetchall(), saved_turns)
        self.assertEqual(idle_history.read_bytes(), saved_history)

    def test_automatic_continuation_keeps_the_original_task_limit(self):
        front, sid = self.mapped_chat()
        calls = []

        def worker(binary, prompt, previous, env, *, turn, timeout, **kwargs):
            calls.append((Path(env["HOME"]).name, prompt))
            if prompt == "task":
                clock.return_value += 25
                return response(self.quota_events(sid, turn), sid, turn)
            clock.return_value += 5
            timeout.check()
            self.fail("Continuation received a fresh time limit")

        with (patch("agy_cli_manager.relay.stream.monotonic", return_value=10) as clock,
              patch.object(server, "worker_turn", worker),
              self.assertRaisesRegex(server.AccountError, "timed out")):
            self.send(front, task_timeout_seconds=30)
        self.assertEqual(calls, [("a", "task"), ("b", "continue")])
        row, = list_sessions(self.database)
        self.assertTrue(row["pending_request"])
        self.assertEqual(row["account"], "b")

    def test_continuation_off_switches_without_continuing_saved_text(self):
        front, sid = self.mapped_chat()

        def worker(binary, prompt, previous, env, *, turn, **kwargs):
            self.assertEqual((Path(env["HOME"]).name, previous, prompt), ("a", sid, "task"))
            return response(self.quota_events(sid, turn), sid, turn)

        with patch.object(server, "worker_turn", worker), self.assertRaisesRegex(server.AccountError, "switched"):
            self.send(front, continuation_mode="off")
        self.assertEqual(manager.load_state(self.paths)["active"], "b")
        row, = list_sessions(self.database)
        self.assertTrue(row["pending_request"])
        self.assertEqual(row["account"], "a")

    def test_no_automatic_continue_if_replacement_lacks_the_selected_model(self):
        front, sid = self.mapped_chat()
        model = "gemini-4-neon-high"
        managed = server.ManagedWorker(self.bin, self.paths.root, catalog_account="a", model_ids=(model,))

        def worker(binary, prompt, previous, env, *, turn, **kwargs):
            self.assertEqual((Path(env["HOME"]).name, previous, prompt), ("a", sid, "task"))
            return response(self.quota_events(sid, turn), sid, turn)

        catalogs = [{model: "Gemini 4 Neon (High)"}, {"gemini-test": "Other"}]
        with (patch.object(server, "worker_turn", side_effect=worker) as run,
              patch.object(server.model_catalog, "get_catalog", side_effect=catalogs) as check,
              self.assertRaisesRegex(server.AccountError, "does not offer")):
            self.send(front, choices={"model": model}, check_model=managed.check_model)
        run.assert_called_once()
        self.assertEqual([call.args[1].name for call in check.call_args_list], ["a", "b"])
        self.assertEqual(manager.load_state(self.paths)["active"], "b")
        row, = list_sessions(self.database)
        self.assertTrue(row["pending_request"])
        self.assertEqual(row["account"], "a")

    def test_simultaneous_limits_and_new_turn_during_switch(self):
        first, second, queued = [self.mapped_chat() for _ in range(3)]
        both = threading.Barrier(2, timeout=4)
        switching, proceed = threading.Event(), threading.Event()
        calls = []
        activate = manager._activate_account_locked

        def paused_activation(*args, **kwargs):
            switching.set()
            self.assertTrue(proceed.wait(4))
            return activate(*args, **kwargs)

        def worker(binary, prompt, sid, env, *, turn, **kwargs):
            account = Path(env["HOME"]).name
            calls.append((account, sid, prompt))
            if account == "b":
                return sid, "done"
            try:
                return response(self.quota_events(sid, turn), sid, turn)
            except quota.WorkerFailure:
                both.wait()
                raise

        with (patch.object(server, "worker_turn", worker),
              patch.object(manager, "_activate_account_locked", paused_activation), ThreadPoolExecutor(3) as pool):
            running = [pool.submit(self.send, front) for front, _ in (first, second)]
            self.assertTrue(switching.wait(5))
            later = pool.submit(self.send, queued[0])
            try:
                self.assertFalse(later.done())
                self.assertEqual(len(calls), 2)
            finally:
                proceed.set()
            for result, (_, sid) in zip([*running, later], (first, second, queued)):
                self.assertEqual(result.result(timeout=5), (sid, "done"))
        self.assertCountEqual(calls, [("a", first[1], "task"), ("a", second[1], "task"),
                                      ("b", first[1], "continue"), ("b", second[1], "continue"),
                                      ("b", queued[1], "task")])
        self.assertEqual(len(manager.load_state(self.paths)["switch_history"]), 1)
        self.assertEqual(self.calls.read_text().splitlines(), ["usage a", "usage b"])
        self.assertTrue(all(row["account"] == "b" and not row["pending_request"]
                            for row in list_sessions(self.database)))

    def test_interrupted_peer_requires_its_own_opt_in(self):
        front, sid = self.mapped_chat()
        started = threading.Event()

        def worker(binary, prompt, previous, env, *, turn, **kwargs):
            if previous == sid:
                self.assertIsNone(turn.checkpoint)
                started.set()
                self.assertTrue(select.select([turn.stop], [], [], 4)[0])
                raise coordination.SwitchInterrupted
            raise quota.WorkerFailure("quota")

        with patch.object(server, "worker_turn", worker), ThreadPoolExecutor(1) as pool:
            result = pool.submit(self.send, front, failover=False)
            self.assertTrue(started.wait(3))
            with self.assertRaisesRegex(server.TurnBlocked, "busy"):
                self.send(front)
            self.assertIn("switched", self.run_turn())
            with self.assertRaisesRegex(server.AccountError, "interrupted"):
                result.result(timeout=4)
        self.assertEqual(manager.load_state(self.paths)["active"], "b")
        self.assertTrue(all(row["pending_request"] for row in list_sessions(self.database)))

    def test_finished_peer_does_not_continue_when_switch_notice_arrives(self):
        front, sid = self.mapped_chat()
        started, finished = threading.Event(), threading.Event()
        activate = manager._activate_account_locked
        calls = []

        def worker(binary, prompt, previous, env, *, turn, **kwargs):
            if previous != sid:
                raise quota.WorkerFailure("quota")
            calls.append(prompt)
            started.set()
            self.assertTrue(select.select([turn.stop], [], [], 4)[0])
            # The terminal response won the race with the retirement notice.
            finished.set()
            return sid, "finished"

        def switch(*args, **kwargs):
            self.assertTrue(finished.is_set())
            return activate(*args, **kwargs)

        with (patch.object(server, "worker_turn", worker),
              patch.object(manager, "_activate_account_locked", switch), ThreadPoolExecutor(1) as pool):
            result = pool.submit(self.send, front)
            self.assertTrue(started.wait(3))
            self.assertIn("switched", self.run_turn())
            self.assertEqual(result.result(timeout=4), (sid, "finished"))
        self.assertEqual(calls, ["task"])
        row, = [item for item in list_sessions(self.database) if item["conversation_id"] == sid]
        self.assertEqual(row["completed_turns"], 1)
        self.assertIsNone(row["pending_request"])
        self.assertEqual(row["account"], "a")

    def test_unconfirmed_worker_shutdown_keeps_current_profile(self):
        import fcntl

        with coordination.admission(self.paths) as group:
            barrier = group.barrier
        with barrier.open("a+") as busy:
            fcntl.flock(busy, fcntl.LOCK_SH)
            with patch.object(coordination, "monotonic", side_effect=[0, 6]):
                self.assertIn("shutdown", self.run_turn())
        self.assertEqual(manager.load_state(self.paths)["active"], "a")
        self.assertTrue(list_sessions(self.database)[0]["pending_request"])

    def test_one_writer_per_chat_and_ordinary_switch_excluded(self):
        import fcntl

        _, sid = self.mapped_chat()
        with coordination.admission(self.paths) as owner:
            owner.claim(sid)
            with owner.running(self.turn):
                with self.paths.lock_file.open("a+") as manager_lock, self.assertRaises(BlockingIOError):
                    fcntl.flock(manager_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                for _ in range(2):
                    with coordination.admission(self.paths) as other, self.assertRaisesRegex(server.TurnBlocked, "busy"):
                        other.claim(sid)
                with coordination.admission(self.paths) as other:
                    other.claim(str(uuid4()))
        with coordination.admission(self.paths) as other:
            other.claim(sid)
        self.assertIsNone(self.turn.stop)
        self.assertEqual(list(owner.directory.iterdir()), [])
        self.assertEqual(list((owner.root / "writers").iterdir()), [])

    def test_cached_zero_waits_for_worker_failure_before_verifying_exhaustion(self):
        state = manager.load_state(self.paths)
        state["accounts"]["a"]["usage_value"] = 0
        manager.save_state(self.paths, state)
        self.assertIn("switched", self.run_turn())
        state = manager.load_state(self.paths)
        self.assertEqual(state["active"], "b")
        switch, = state["switch_history"]
        self.assertEqual(switch["reason"], "quota")
        self.assertEqual(list_sessions(self.database)[0]["pending_request"], self.turn.request)
        self.assertEqual(self.calls.read_text().splitlines(), ["worker a", "usage a", "usage b"])

    def test_no_candidate_retains_active(self):
        manager.set_enabled(self.paths, "b", False)
        with patch.object(coordination.Group, "interrupt", side_effect=AssertionError("unexpected interrupt")):
            self.assertIn("retained", self.run_turn())
        state = manager.load_state(self.paths)
        self.assertEqual(state["active"], "a")
        self.assertEqual(state["switch_history"], [])
        self.assertEqual(graceful.status(state)["trigger"], "quota")
        self.assertEqual(list_sessions(self.database)[0]["pending_request"], self.turn.request)
        with self.assertRaisesRegex(server.TurnBlocked, "Relay paused"):
            server.backend(self.bin, "another chat", None, root=self.paths.root, failover=True,
                           turn=Turn(self.db, str(uuid4()), str(uuid4())))
        self.assertEqual(self.calls.read_text().splitlines(), ["worker a", "usage a"])

    def test_zero_with_no_standby_still_allows_the_active_account_to_finish(self):
        state = manager.load_state(self.paths)
        state["accounts"]["a"]["usage_value"] = 0
        state["accounts"]["b"]["enabled"] = False
        manager.save_state(self.paths, state)
        with patch.object(server, "worker_turn", return_value=(str(uuid4()), "ok")) as worker:
            _, reply = server.backend(self.bin, "task", None, root=self.paths.root, turn=self.turn, failover=True)
        worker.assert_called_once()
        self.assertEqual(worker.call_args.args[1], "task")
        self.assertEqual(reply, "ok")
        self.assertFalse(self.calls.exists())
        self.assertEqual(graceful.status(manager.load_state(self.paths))["status"], "idle")
        self.assertIsNone(list_sessions(self.database)[0]["pending_request"])

    def test_no_opt_in_no_switch(self):
        self.assertIn("no remaining", self.run_turn(enabled=False))
        state = manager.load_state(self.paths)
        self.assertEqual(state["active"], "a")
        self.assertEqual(graceful.status(state)["status"], "idle")

    def test_auto_refresh_off(self):
        manager.update_features(self.paths, {"auto-refresh": False})
        self.assertIn("refresh-usage", self.run_turn())
        self.assertEqual(self.calls.read_text().splitlines(), ["worker a"])

    def test_selected_pool_does_not_trigger(self):
        state = manager.load_state(self.paths)
        state["quota_policy"] = {"configured": True, "enabled": True, "pools": ["Unrelated"]}
        manager.save_state(self.paths, state)
        self.assertIn("do not trigger", self.run_turn())
        self.assertEqual(manager.load_state(self.paths)["active"], "a")

    def test_failed_activation(self):
        with patch.object(manager, "_activate_account_locked", side_effect=ValueError("private")):
            self.assertIn("blocked", self.run_turn())
        state = manager.load_state(self.paths)
        self.assertEqual(state["active"], "a")
        self.assertEqual(graceful.status(state)["reason"], "activation_failed")
        self.assertEqual(graceful.status(state)["trigger"], "quota")
        with self.assertRaisesRegex(server.TurnBlocked, "Relay paused"):
            server.backend(self.bin, "new", None, root=self.paths.root, failover=True,
                           turn=Turn(self.db, str(uuid4()), str(uuid4())))
        self.assertEqual(self.calls.read_text().splitlines(), ["worker a", "usage a", "usage b"])

    def test_process_exit_between_live_and_runtime_copy(self):
        manager.switch_account(self.paths, "a")
        program = """
import os, sqlite3, sys
from pathlib import Path
from agy_cli_manager import manager
from agy_cli_manager.relay import server
from agy_cli_manager.relay.sessions import Turn
copy = manager._copy_account_profile
def interrupt(source, target):
    copy(source, target)
    os._exit(73)
manager._copy_account_profile = interrupt
turn = Turn(sqlite3.connect(sys.argv[3]), sys.argv[4], sys.argv[5])
server.backend(Path(sys.argv[1]), "private", None, root=Path(sys.argv[2]), turn=turn, failover=True)
"""
        child = subprocess.run([sys.executable, "-B", "-c", program, self.bin, self.paths.root,
                                self.database, self.turn.front, self.turn.request], timeout=15)
        self.assertEqual(child.returncode, 73)
        state = manager.load_state(self.paths)
        token = manager.MANAGED_PROFILE_FILES[0]
        live = Path(state["live_dir"]) / token
        saved = self.paths.runtime_dir / ".gemini" / token
        self.assertNotEqual(live.read_bytes(), saved.read_bytes())
        self.assertEqual(state["active"], "a")
        self.assertEqual(state["pending_relay_switch"]["request_id"], self.turn.request)
        status = runtime.status(self.paths, self.database.parent)
        self.assertTrue(status["switch_pending"])
        self.assertEqual(status["pending_relay_target"], "b")
        self.assertEqual(status["switch_blocked_reason"], "unconfirmed")
        self.assertEqual(graceful.request(self.paths, cancel=True)["status"], "blocked")
        self.assertIn("switch NAME", manager.format_status(self.paths))
        with self.assertRaisesRegex(server.AccountError, "switch NAME"):
            server.backend(self.bin, "other", None, root=self.paths.root)
        for action in (manager.apply_active, manager.capture_active_credential,
                       lambda paths: manager.set_credential_backend(paths, "auto"),
                       lambda paths: manager.rotate_after_failure(paths, "quota")):
            with self.assertRaisesRegex(ValueError, "switch NAME"):
                action(self.paths)
        with patch.object(manager, "_copy_account_profile", side_effect=OSError):
            with self.assertRaises(OSError):
                manager.switch_account(self.paths, "b")
        self.assertTrue(manager.load_state(self.paths)["pending_relay_switch"])
        manager.switch_account(self.paths, "b")
        state = manager.load_state(self.paths)
        self.assertNotIn("pending_relay_switch", state)
        self.assertEqual(state["active"], "b")
        self.assertEqual(live.read_bytes(), saved.read_bytes())
        self.assertEqual(state["switch_history"][-1]["outcome"], "recovered")
        self.assertEqual(server.active_profile(self.paths, for_turn=True)[0].name, "b")
        self.assertEqual(list_sessions(self.database)[0]["pending_request"], self.turn.request)
        with self.assertRaises(server.TurnBlocked):
            self.run_turn()
        self.assertEqual(self.calls.read_text().splitlines(), ["worker a", "usage a", "usage b"])

    def test_normal_copy_failure_rolls_back_and_clears_marker(self):
        manager.switch_account(self.paths, "a")
        copy = manager._copy_account_profile

        def fail_runtime(source, target):
            if target == self.paths.runtime_dir:
                raise OSError("copy failed")
            copy(source, target)

        with patch.object(manager, "_copy_account_profile", side_effect=fail_runtime):
            self.assertIn("blocked", self.run_turn())
        state = manager.load_state(self.paths)
        self.assertNotIn("pending_relay_switch", state)
        self.assertEqual(state["active"], "a")
        token = manager.MANAGED_PROFILE_FILES[0]
        self.assertEqual((Path(state["live_dir"]) / token).read_bytes(),
                         (self.home / ".gemini" / token).read_bytes())

    def test_interruption_after_commit_does_not_undo_switch(self):
        save = manager.save_state

        def interrupt(paths, state):
            save(paths, state)
            if state["active"] == "b":
                raise KeyboardInterrupt

        with patch.object(manager, "save_state", side_effect=interrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.run_turn()
        state = manager.load_state(self.paths)
        self.assertEqual(state["active"], "b")
        self.assertNotIn("pending_relay_switch", state)
        token = manager.MANAGED_PROFILE_FILES[0]
        self.assertEqual((Path(state["live_dir"]) / token).read_bytes(),
                         (manager.account_dir(self.paths, "b") / ".gemini" / token).read_bytes())

    def test_log_offsets_exclude_history(self):
        log = self.home / ".gemini/antigravity-cli/cli.log"
        log.write_text("weekly quota reached\n")
        offsets = quota.log_offsets(self.home)
        self.assertFalse(quota.new_quota_event(self.home, offsets))
        with log.open("a") as out:
            out.write("Individual quota reached\n")
        self.assertTrue(quota.new_quota_event(self.home, offsets))
        self.assertFalse(quota.new_quota_event(self.home, None))

    def test_other_errors_are_not_quota(self):
        for error, kind in [("HTTP 429", "rate_limit"), ("503", "overload"), ("UNAUTHENTICATED", "auth")]:
            with self.assertRaises(quota.WorkerFailure) as exc:
                response([{"event": "error", "error": {"message": error}}], None)
            self.assertEqual(str(exc.exception), kind)
            quota.failure_message(self.paths, self.home, self.bin, {}, kind)
        self.assertFalse(self.calls.exists())
