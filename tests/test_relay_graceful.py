"""Graceful switches use synthetic profiles and never call a live AGY."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import timedelta
import io
import json
from pathlib import Path
import select
import socket
import sqlite3
import sys
import tempfile
from threading import Barrier, Event
from time import monotonic
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from uuid import uuid4

from agy_cli_manager import manager
from agy_cli_manager.relay import commands, coordination, decisions, graceful, quota, rules, runtime, server, shared
from agy_cli_manager.relay.display import ChatStream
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

    def set_pools(self, active, standby):
        state = self.state()
        for account, readings in (("a", active), ("b", standby)):
            pools = manager._parse_usage_pools("\n".join(
                f"{name}\t{window}\t{value}%\t2099-01-01T00:00:00Z"
                for name, value in readings.items() for window in ("5h", "weekly")
            ))
            state["accounts"][account].update(
                quota_pools=pools, usage_families=manager._families_from_pools(pools),
                quota_pools_refreshed_at=manager.utc_now().isoformat())
        manager.save_state(self.paths, state)

    def local(self, suffix=""):
        return self.router.handle(str(uuid4()), "/relay switch" + suffix, str(uuid4()))

    def worker(self, binary, prompt, previous, env, *, turn, **kwargs):
        self.calls.append((Path(env["HOME"]).name, prompt))
        if prompt == "busy":
            self.started.set()
            self.assertTrue(self.release.wait(5))
        return str(uuid4()), "ok"

    def send(self, prompt, peer=None, failover=False, *, progress=None):
        with closing(sqlite3.connect(":memory:")) as db:
            turn = Turn(db, str(uuid4()), str(uuid4()))
            _, reply = server.backend("fake", prompt, None, root=self.paths.root, turn=turn, peer=peer,
                                      failover=failover, progress=progress)
            self.assertEqual(db.execute("SELECT count(completed) FROM turns").fetchone(), (1,))
            return reply

    def busy(self, *, failover=False):
        task = self.pool.submit(self.send, "busy", None, failover)
        self.assertTrue(self.started.wait(2))
        return task

    def held_prompt(self, *, failover=False):
        waiting = Event()
        wait = graceful._wait_for_change

        def holding(*args):
            waiting.set()
            return wait(*args)

        with patch.object(graceful, "_wait_for_change", holding):
            task = self.pool.submit(self.send, "held", failover=failover)
            self.assertTrue(waiting.wait(2))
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

    def test_immediate_switch_resumes_only_interrupted_opted_in_work(self):
        self.configure("immediate")
        manager.update_quota_policy(self.paths, pools=["Argon"])
        standby = {"Gemini Models": 90, "Argon": 90}
        self.set_pools({"Gemini Models": 9, "Argon": 60}, standby)
        database = self.paths.root / "sessions.sqlite"
        chats = [(str(uuid4()), str(uuid4())) for _ in range(3)]
        opted_in, manual, idle = chats
        history = manager.account_dir(self.paths, "a") / server.CONVERSATIONS
        with closing(sqlite3.connect(database)) as db:
            completed = Turn(db, idle[0], str(uuid4()), resumed=True)
            with db:
                db.executemany("INSERT INTO sessions VALUES (?,?)", chats)
            completed.begin("a", shared=True)
            completed.complete(idle[1])
        for _, sid in chats:
            with closing(sqlite3.connect(history / (sid + ".db"))) as db, db:
                db.execute("CREATE TABLE steps (idx INTEGER PRIMARY KEY, step_type, status, step_payload)")
                db.execute("INSERT INTO steps VALUES (0,15,3,NULL)")

        def start(front, failover):
            with closing(sqlite3.connect(database)) as db:
                turn = Turn(db, front, str(uuid4()), resumed=True)
                return server.backend("fake", "task", None, root=self.paths.root, turn=turn, failover=failover)

        ready = Barrier(3, timeout=5)

        def worker(binary, prompt, sid, env, *, turn, **kwargs):
            self.calls.append((Path(env["HOME"]).name, sid, prompt))
            if prompt == "task":
                with closing(sqlite3.connect(history / (sid + ".db"))) as db, db:
                    db.execute("INSERT INTO steps VALUES (1,14,3,?)", (b"\x12\x04task",))
                if turn.checkpoint:
                    turn.checkpoint.observe(dict(event="step_update", step_update=dict(
                        conversation_id=sid, step_index=1, step_type="user_input", state="DONE")))
                ready.wait()
                self.assertTrue(select.select([turn.stop], [], [], 4)[0])
                self.assertEqual(self.state()["active"], "a")
                raise coordination.SwitchInterrupted
            return sid or str(uuid4()), "ok"

        with patch.object(server, "worker_turn", worker):
            resume = self.pool.submit(start, opted_in[0], True)
            review = self.pool.submit(start, manual[0], False)
            ready.wait()
            self.set_pools({"Gemini Models": 0, "Argon": 9}, standby)
            # The rule is global, even when this frontend has no automatic resume.
            self.assertEqual(self.send("boundary"), "ok")
            self.assertEqual(resume.result(timeout=3), (opted_in[1], "ok"))
            with self.assertRaisesRegex(server.AccountError, "interrupted"):
                review.result(timeout=3)
        self.assertCountEqual(self.calls, [("a", opted_in[1], "task"), ("a", manual[1], "task"),
                                          ("b", opted_in[1], "continue"), ("b", None, "boundary")])
        with closing(sqlite3.connect(database)) as db:
            rows = db.execute("SELECT front,account,completed IS NOT NULL FROM turns").fetchall()
            self.assertCountEqual(rows, [(opted_in[0], "b", 1), (manual[0], "a", 0), (idle[0], "a", 1)])
        state = self.state()
        switch, = state["switch_history"]
        self.assertEqual(switch["request_id"], state["switch_runtime"]["request_id"])
        for record in (switch, state["switch_runtime"]):
            self.assertEqual((record["trigger"], record["reason"]), ("relay-threshold", "threshold"))
        self.refresh.assert_not_called()

    def test_manual_request_still_holds_with_immediate_rule(self):
        running = self.busy()
        self.configure("immediate")
        with patch.object(coordination.Group, "interrupt", side_effect=AssertionError("interrupted")):
            result = graceful.request(self.paths)
            self.assertEqual((result["status"], result["wait"]), ("waiting", "hold"))
            self.release.set()
            self.assertEqual(running.result(timeout=3), "ok")
        switch, = self.state()["switch_history"]
        self.assertEqual((switch["trigger"], switch["reason"]), ("relay-graceful", "manual"))

    def test_immediate_on_completion_never_resumes_finished_work(self):
        running = self.busy(failover=True)
        self.configure("immediate")
        with patch.object(coordination.Group, "interrupt", side_effect=AssertionError("no running peers")):
            self.release.set()
            self.assertEqual(running.result(timeout=3), "ok")
        self.assertEqual(self.calls, [("a", "busy")])
        switch, = self.state()["switch_history"]
        self.assertEqual((switch["trigger"], switch["active"]), ("relay-threshold", "b"))

    def test_immediate_without_standby_keeps_work_running_and_can_be_cancelled(self):
        running = self.busy()
        accounts = self.state()["accounts"]
        accounts["b"]["enabled"] = False
        self.configure("immediate", accounts=accounts)
        with patch.object(coordination.Group, "interrupt", side_effect=AssertionError("interrupted")):
            with self.assertRaisesRegex(TurnBlocked, "No eligible standby"):
                self.send("blocked")
            self.assertFalse(running.done())
            self.assertEqual(graceful.status(self.state())["trigger"], "threshold")
            self.assertIn("cancelled", self.local(" cancel"))
            self.release.set()
            self.assertEqual(running.result(timeout=3), "ok")
            self.assertEqual(self.send("fresh"), "ok")
        self.assertEqual(self.calls, [("a", "busy"), ("a", "fresh")])
        self.assertEqual(self.state()["switch_history"], [])

    def test_immediate_shutdown_failure_pauses_before_activation(self):
        running = self.busy()
        self.configure("immediate")
        with patch.object(coordination.Group, "interrupt", side_effect=TimeoutError):
            with self.assertRaisesRegex(TurnBlocked, "shutdown"):
                self.send("blocked")
        self.release.set()
        self.assertEqual(running.result(timeout=3), "ok")
        self.assertEqual(graceful.status(self.state())["reason"], "shutdown_failed")
        self.assertEqual(self.state()["active"], "a")
        self.assertEqual(self.state()["switch_history"], [])
        self.assertEqual(self.calls, [("a", "busy")])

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
        self.assertIn("· Cached", self.router.handle(str(uuid4()), "/relay usage", str(uuid4())))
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
        self.assertIn("report 0% Gemini quota", self.local(" status"))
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

    def test_zero_reading_keeps_switch_paused_until_cancel_or_external_switch(self):
        state = self.state()
        for account in state["accounts"].values():
            account["usage_families"]["gemini"]["weekly"]["value"] = 0
        manager.save_state(self.paths, state)
        self.assertIn("Relay paused", self.local())
        with self.assertRaisesRegex(TurnBlocked, "Relay paused"):
            self.send("blocked", failover=True)
        self.assertIn("cancelled", self.local(" cancel"))
        self.assertEqual(self.send("try current", failover=True), "ok")
        self.assertIn("Relay paused", self.local())
        state = self.state()
        state["accounts"]["b"]["usage_families"]["gemini"]["weekly"]["value"] = 80
        manager.save_state(self.paths, state)
        manager.switch_account(self.paths, "b")
        self.assertEqual(graceful.status(self.state())["status"], "idle")
        self.assertEqual(self.send("fresh"), "ok")
        self.assertEqual(self.calls, [("a", "try current"), ("b", "fresh")])
        self.refresh.assert_not_called()

    def test_zero_while_idle_switches_by_threshold_and_delivers_prompt_once(self):
        self.configure()
        self.set_pools({"Gemini Models": 0}, {"Gemini Models": 90})
        self.assertEqual(self.send("first", failover=True), "ok")
        self.assertEqual(self.calls, [("b", "first")])
        self.assertEqual(self.state()["switch_history"][0]["reason"], "threshold")
        self.assertNotIn("relay_graceful_standby_at", self.state())
        self.refresh.assert_not_called()

    def test_held_prompt_shows_one_notice_before_generation_across_rechecks(self):
        import fcntl

        running = self.busy()
        self.configure("hold")
        frames = []
        notice = "· Message queued locally. Waiting for other chats to finish before switching accounts.\n"
        checks = 0

        def display(text):
            with (self.paths.root / "relay/admission.lock").open("a+") as gate:
                fcntl.flock(gate, fcntl.LOCK_EX | fcntl.LOCK_NB)
                frames.append(text)

        def wait(*args):
            nonlocal checks
            checks += 1
            self.assertLessEqual(checks, 2)
            self.assertEqual(frames, [notice])
            self.assertEqual(self.calls, [("a", "busy")])
            if checks == 2:
                self.release.set()
                self.assertEqual(running.result(timeout=3), "ok")

        with patch.object(graceful, "_wait_for_change", wait):
            self.assertEqual(self.send("held", progress=ChatStream(display)), "ok")
        self.assertEqual(checks, 2)
        self.assertEqual(frames, [notice])
        self.assertEqual(self.calls, [("a", "busy"), ("b", "held")])
        self.refresh.assert_not_called()

    def test_fresh_zero_holds_new_prompt_until_busy_chat_finishes(self):
        running = self.busy(failover=True)
        accounts = self.state()["accounts"]
        accounts["a"]["quota_pools_refreshed_at"] = (manager.utc_now() - timedelta(hours=1)).isoformat()
        self.configure("hold", accounts=accounts)

        def refresh(paths, name, *args, **kwargs):
            self.assertEqual(name, "a")
            self.set_pools({"Gemini Models": 0}, {"Gemini Models": 90})

        self.refresh.side_effect = refresh
        with patch.object(coordination.Group, "interrupt", side_effect=AssertionError("interrupted")):
            held = self.held_prompt(failover=True)
            self.assertEqual(self.calls, [("a", "busy")])
            self.assertEqual(self.state()["active"], "a")
            self.release.set()
            self.assertEqual(running.result(timeout=3), "ok")
            self.assertEqual(held.result(timeout=3), "ok")
        self.assertEqual(self.calls, [("a", "busy"), ("b", "held")])
        switch, = self.state()["switch_history"]
        self.assertEqual(switch["trigger"], "relay-graceful")
        self.refresh.assert_called_once()

    def test_single_custom_pool_uses_manager_threshold_without_family_windows(self):
        self.configure()
        manager.update_quota_policy(self.paths, pools=["Argon"], threshold_percent=15)
        self.set_pools({"Argon": 15}, {"Argon": 16})
        self.send("first")
        self.assertEqual(self.calls, [("b", "first")])
        self.assertEqual(self.state()["switch_history"][0]["reason"], "threshold")
        self.refresh.assert_not_called()

    def test_relay_obeys_manager_warning_even_when_auto_is_requested(self):
        self.configure()
        manager.update_quota_policy(self.paths, pools=["Argon"])
        self.set_pools({"Argon": 4}, {"Argon": 80})
        warn = manager.decide_quota_failover(self.state(), allow_automatic=False)
        with (patch.object(manager, "decide_quota_failover", return_value=warn),
              patch.object(manager, "_select_quota_standby", side_effect=AssertionError("unexpected rotation"))):
            self.assertIn("Argon", self.frontend_reply())
            self.assertEqual(runtime.status(self.paths, self.paths.root)["graceful_action"], "warn")
        self.assertEqual(self.calls, [("a", "test")])
        self.assertFalse(self.state()["switch_history"])

    def frontend_reply(self, notices=True, *, failover=False):
        request = object.__new__(server.Request)
        request.server = SimpleNamespace(
            aliases={}, database=self.paths.root / "test.sqlite", show_notices=notices,
            commands=self.router, worker=server.ManagedWorker(Path("fake"), self.paths.root, failover=failover),
        )
        request.rfile = io.BytesIO(json.dumps([str(uuid4()), "test"]).encode() + b"\n")
        request.wfile = io.BytesIO()
        request.handle()
        return json.loads(request.wfile.getvalue())

    def test_frontend_notices_follow_matching_pools_once_per_condition(self):
        manager.update_quota_policy(self.paths, pools=["Argon", "Other"], threshold_percent=15)
        self.set_pools({"Gemini Models": 5, "Argon": 14, "Other": 80}, {"Argon": 50})
        self.assertEqual(self.frontend_reply(notices=False), "ok")
        notice = self.frontend_reply()
        for part in ("ANY", "Argon", "14%", "/relay switch"):
            self.assertIn(part, notice)
        self.assertNotIn("Gemini", notice)
        self.assertNotIn("Other", notice)
        self.assertEqual(self.frontend_reply(), "ok")
        self.assertIn("Argon", self.local(" status"))
        manager.update_quota_policy(self.paths, match="all")
        self.assertEqual(self.frontend_reply(), "ok")
        self.set_pools({"Argon": 14, "Other": 7}, {"Argon": 50})
        notice = self.frontend_reply()
        for part in ("ALL", "Other", "7%", "Argon", "14%"):
            self.assertIn(part, notice)
        manager.update_quota_policy(self.paths, pools=["Other"])
        notice = self.frontend_reply()
        self.assertIn("Other", notice)
        self.assertNotIn("Argon", notice)
        self.assertEqual(self.calls, [("a", "test")] * 6)
        self.assertEqual(self.state()["switch_history"], [])
        self.refresh.assert_not_called()

    def test_zero_reading_only_warns_when_selected_pool_policy_matches(self):
        manager.update_quota_policy(self.paths, pools=["Gemini Models", "Argon"], match="all")
        self.set_pools({"Gemini Models": 0, "Argon": 80}, {"Gemini Models": 90, "Argon": 60})
        self.assertEqual(self.frontend_reply(failover=True), "ok")
        manager.update_quota_policy(self.paths, match="any")
        self.assertIn("/relay switch", self.frontend_reply(failover=True))
        self.assertEqual(self.calls, [("a", "test"), ("a", "test")])
        self.refresh.assert_not_called()
        self.assertFalse(self.state()["switch_history"])

    def test_notify_at_zero_with_exhaustion_failover_keeps_both_chats_running(self):
        # Warn at the threshold and switch only on a backend limit.
        rules.configure(self.paths, mode="manual")
        running = self.busy(failover=True)
        with coordination.admission(self.paths):
            self.set_pools({"Gemini Models": 0}, {"Gemini Models": 90})
        with patch.object(coordination.Group, "interrupt", side_effect=AssertionError("interrupted")):
            reply = self.frontend_reply(failover=True)
            self.assertIn("0%", reply)
            self.assertIn("/relay switch", reply)
            self.assertFalse(running.done())
            self.release.set()
            self.assertEqual(running.result(timeout=3), "ok")
        self.assertEqual(self.calls, [("a", "busy"), ("a", "test")])
        self.assertEqual(graceful.status(self.state())["status"], "idle")
        self.assertFalse(self.state()["switch_history"])
        self.refresh.assert_not_called()

    def test_backend_quota_error_warns_after_refresh_without_sending_a_second_prompt(self):
        self.check_backend_quota_warning(failover=False)

    def test_fractional_balance_after_worker_error_does_not_confirm_exhaustion(self):
        self.set_pools({"Gemini Models": 0}, {"Gemini Models": 90})

        def refresh(*args, **kwargs):
            self.set_pools({"Gemini Models": 0.25}, {"Gemini Models": 90})

        self.refresh.side_effect = refresh
        with patch.object(server, "worker_turn", side_effect=quota.WorkerFailure("quota")) as worker:
            reply = self.frontend_reply(failover=True)
        self.assertIn("did not confirm zero", reply)
        self.assertIn("0.25%", reply)
        self.assertIn("acknowledge", reply)
        self.assertEqual(self.state()["active"], "a")
        self.assertFalse(self.state()["switch_history"])
        worker.assert_called_once()
        self.refresh.assert_called_once()

    def test_manual_manager_warns_on_backend_exhaustion_even_with_failover(self):
        manager.set_switch_mode(self.paths, "manual")
        self.check_backend_quota_warning(failover=True)

    def test_new_log_event_can_trigger_a_verified_pool_warning(self):
        with patch.object(quota, "new_quota_event", return_value=True) as event:
            self.check_backend_quota_warning(failover=False, kind="unknown")
        event.assert_called_once()

    def check_backend_quota_warning(self, *, failover, kind="quota"):
        manager.update_quota_policy(self.paths, pools=["Gemini Models", "Argon"], match="any")

        def refresh(*args, **kwargs):
            self.set_pools({"Gemini Models": 0, "Argon": 80}, {"Gemini Models": 90, "Argon": 60})

        self.refresh.side_effect = refresh
        with patch.object(server, "worker_turn", side_effect=quota.WorkerFailure(kind)) as worker:
            blocked = self.frontend_reply(failover=failover)
        self.assertIn("ANY", blocked)
        self.assertIn("0%", blocked)
        self.assertIn("/relay switch", blocked)
        self.assertIn("acknowledge", blocked)
        worker.assert_called_once()
        self.refresh.assert_called_once()
        self.assertFalse(self.state()["switch_history"])

    def test_manual_manager_warns_on_zero_but_allows_work_even_with_failover(self):
        manager.set_switch_mode(self.paths, "manual")
        manager.update_quota_policy(self.paths, pools=["Gemini Models", "Argon"], match="any")
        self.set_pools({"Gemini Models": 0, "Argon": 80}, {"Gemini Models": 90, "Argon": 60})
        reply = self.frontend_reply(failover=True)
        for part in ("ok", "ANY", "Gemini Models", "0%", "/relay switch"):
            self.assertIn(part, reply)
        self.refresh.assert_not_called()
        self.assertEqual(self.calls, [("a", "test")])
        self.assertEqual(self.state()["active"], "a")
        self.assertFalse(self.state()["switch_history"])

    def test_manual_retry_uses_new_pool_policy_after_ordinary_family_pause(self):
        self.set_pools({"Gemini Models": 9, "Argon": 5}, {"Gemini Models": 5, "Argon": 80})
        self.assertEqual(graceful.request(self.paths)["status"], "blocked")
        manager.update_quota_policy(self.paths, pools=["Argon"])
        self.assertEqual(graceful.request(self.paths)["status"], "switched")
        self.assertEqual(self.state()["active"], "b")
        self.refresh.assert_not_called()

    def test_verified_exhaustion_retry_still_requires_the_affected_family(self):
        manager.update_quota_policy(self.paths, pools=["Gemini Models", "Argon"], match="all")
        self.set_pools({"Gemini Models": 0, "Argon": 5}, {"Gemini Models": 0, "Argon": 90})
        self.refresh.side_effect = None
        with (patch.object(server, "worker_turn", side_effect=quota.WorkerFailure("quota")) as worker,
              self.assertRaisesRegex(server.AccountError, "Relay paused")):
            self.send("blocked", failover=True)
        worker.assert_called_once()
        for _ in range(2):
            self.assertEqual(graceful.request(self.paths)["status"], "blocked")
            self.assertEqual(self.state()["active"], "a")
        self.set_pools({"Gemini Models": 0, "Argon": 5}, {"Gemini Models": 75, "Argon": 0})
        self.assertEqual(graceful.request(self.paths)["status"], "switched")
        self.assertEqual(self.calls, [])
        self.refresh.assert_called_once()

    def test_standby_reset_uses_pool_replacement_rule(self):
        self.set_pools({"Argon": 4, "Other": 2}, {"Argon": 0, "Other": 7})
        state = self.state()
        pools = state["accounts"]["b"]["quota_pools"]
        pools["Argon"][1]["reset_at"] = "2099-01-04T00:00:00Z"
        pools["Other"][0]["reset_at"] = "2099-01-03T00:00:00Z"
        manager.save_state(self.paths, state)
        for match, reason, day in (("any", "no_quota", "04"), ("all", "low_quota", "03")):
            manager.update_quota_policy(self.paths, pools=list(pools), match=match)
            result = graceful.request(self.paths)
            self.assertEqual(result["reason"], reason)
            self.assertIsNone(result["family"])
            self.assertNotIn("Gemini", result["message"])
            self.assertEqual(result["reset_at"], f"2099-01-{day}T00:00:00+00:00")
            self.assertEqual(graceful.request(self.paths, cancel=True)["status"], "cancelled")

    def test_any_needs_all_standby_pools_even_on_manual_retry(self):
        self.configure()
        manager.update_quota_policy(self.paths, pools=["Gemini Models", "Argon"], match="any")
        active = {"Gemini Models": 80, "Argon": 8}
        self.set_pools(active, {"Gemini Models": 90})
        with self.assertRaises(TurnBlocked):
            self.send("held")
        self.assertEqual(self.calls, [])
        self.assertEqual(graceful.request(self.paths)["status"], "blocked")
        self.set_pools(active, {"Gemini Models": 90, "Argon": 50})
        self.assertEqual(graceful.request(self.paths)["status"], "switched")
        self.send("fresh")
        self.assertEqual(self.calls, [("b", "fresh")])
        self.refresh.assert_not_called()

    def test_all_waits_for_both_pools_and_accepts_one_usable_standby_pool(self):
        self.configure()
        manager.update_quota_policy(self.paths, pools=["Gemini Models", "Argon"], match="all")
        standby = {"Gemini Models": 5, "Argon": 80}
        self.set_pools({"Gemini Models": 9, "Argon": 80}, standby)
        self.send("one low")
        self.assertIsNone(self.router.switch_notice(None))
        self.set_pools({"Gemini Models": 9, "Argon": 8}, standby)
        self.send("both low")
        self.assertEqual(self.calls, [("a", "one low"), ("b", "both low")])
        self.assertEqual(len(self.state()["switch_history"]), 1)
        self.refresh.assert_not_called()

    def test_missing_or_stale_selected_pool_never_falls_back_to_low_gemini(self):
        self.configure()
        manager.update_features(self.paths, {"auto-refresh": False})
        manager.update_quota_policy(self.paths, pools=["Argon"])
        standby = {"Gemini Models": 90, "Argon": 70}
        self.set_pools({"Gemini Models": 9}, standby)
        self.send("missing")
        self.set_pools({"Gemini Models": 9, "Argon": 1}, standby)
        state = self.state()
        state["accounts"]["a"]["quota_pools_refreshed_at"] = (manager.utc_now() - timedelta(days=1)).isoformat()
        manager.save_state(self.paths, state)
        self.send("stale")
        self.assertEqual(self.calls, [("a", "missing"), ("a", "stale")])
        self.assertEqual(self.state()["switch_history"], [])
        self.refresh.assert_not_called()

    def test_disabled_pool_policy_leaves_switch_to_user(self):
        self.configure()
        manager.update_quota_policy(self.paths, pools=["Argon"], enabled=False)
        self.set_pools({"Gemini Models": 9, "Argon": 1}, {"Gemini Models": 90, "Argon": 1})
        self.send("manual")
        self.assertEqual(self.calls, [("a", "manual")])
        self.assertIsNone(self.router.switch_notice(None))
        self.assertEqual(graceful.request(self.paths)["status"], "switched")
        self.refresh.assert_not_called()

    def test_changing_any_to_all_while_busy_cancels_automatic_wait(self):
        manager.update_quota_policy(self.paths, pools=["Gemini Models", "Argon"], match="any")
        self.set_pools({"Gemini Models": 9, "Argon": 80}, {"Gemini Models": 90, "Argon": 70})
        running = self.busy()
        self.configure("idle")
        self.send("other")
        self.assertIn(graceful.PENDING, self.state())
        with coordination.admission(self.paths):
            state = self.state()
            state["quota_policy"]["match"] = "all"
            manager.save_state(self.paths, state)
        self.release.set()
        self.assertEqual(running.result(timeout=3), "ok")
        self.assertNotIn(graceful.PENDING, self.state())
        self.assertEqual(self.state()["active"], "a")
        self.assertEqual(self.state()["switch_history"], [])
        self.refresh.assert_not_called()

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
        self.set_pools({"Gemini Models": 0}, {"Gemini Models": 90})
        self.configure()
        pending = self.held_prompt(failover=True)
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
        copy = manager._copy_account_profile

        def fail_runtime(source, destination):
            if destination == self.paths.runtime_dir:
                raise OSError("synthetic private detail")
            copy(source, destination)

        with patch.object(manager, "_copy_account_profile", fail_runtime):
            held = self.held_prompt()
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
        with patch.object(coordination.Group, "interrupt", side_effect=AssertionError("interrupted")):
            with (patch.object(server, "worker_turn", side_effect=quota.WorkerFailure("quota")),
                  self.assertRaisesRegex(server.AccountError, "Review history")):
                self.send("failed", failover=False)
            self.assertEqual(self.state()["active"], "a")
            self.assertIn(graceful.PENDING, self.state())
            self.assertEqual(self.send("another chat", failover=True), "ok")
            self.refresh.assert_called_once()
        self.release.set()
        self.assertEqual(running.result(timeout=3), "ok")
        switch, = self.state()["switch_history"]
        self.assertEqual((switch["trigger"], switch["active"]), ("relay-graceful", "b"))
        self.assertEqual(self.calls, [("a", "busy"), ("a", "another chat")])
