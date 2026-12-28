import contextlib
import datetime
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import update as u


class TestGuards(unittest.TestCase):
    def setUp(self):
        ctx = contextlib.ExitStack()
        self.addCleanup(ctx.close)
        root = Path(ctx.enter_context(tempfile.TemporaryDirectory()))
        self.temp = root
        (root / "bridge.json").write_text('{"independent":false}')
        (root / "fixed-forward.json").write_text("{}")
        self.enter = ctx.enter_context
        self.enter(patch.object(u, "SERVICE", root))
        self.enter(patch.object(u, "PROFILE", root))
        for k, sub in [
            ("ROOT", "."),
            ("JOURNAL", "journal"),
            ("PROBE", "probe"),
            ("STATE", "status"),
            ("APP", "app"),
            ("VERSIONS", "versions"),
            ("STAGE", "stage"),
        ]:
            self.enter(patch.object(u, k, root / sub))
        u.APP.mkdir()
        (u.APP / "version").write_text("0.1.17")
        self.ready = root / ".t3-ready-test"
        self.ready.mkdir()
        (self.ready / "version").write_text("0.1.18")
        self.t = dict(
            old="0.1.17",
            desk="0.1.17",
            new="0.1.18",
            wasOpen=False,
            ready=str(self.ready),
            prior=str(root / ".t3-prior-test"),
        )
        self.enter(patch.object(u, "appversion", lambda p: (p / "version").read_text()))
        self.enter(patch.object(u.adapter, "running", lambda: False))
        self.enter(patch.object(u, "server_health", lambda v: True))
        self.enter(patch.object(u, "state", lambda: {"activeVersion": "0.1.17"}))
        self.enter(patch.object(u, "run", side_effect=AssertionError("unexpected command")))
        self.enter(patch.object(u, "launch", side_effect=AssertionError("unexpected launch")))
        self.enter(patch.object(u, "close_desktop", side_effect=AssertionError("unexpected close")))

    def test_independent_peer_before_upgrade(self):
        with patch.object(u, "SERVICE", self.temp), patch.object(u, "verify_orca") as check:
            u.verify_before_upgrade(None)
            check.assert_not_called()
            (self.temp / "bridge.json").write_text('{"independent":true}')
            u.verify_before_upgrade(None)
            check.assert_called_once()
            u.verify_before_upgrade(123)
            self.assertEqual(check.call_count, 2)

    def test_existing_outage_defers_without_install(self):
        with (
            patch.object(u, "SERVICE", self.temp),
            patch.object(u, "verify_orca", side_effect=u.Bad("unavailable")),
            patch.object(u, "validate_plan"),
            patch.object(u, "checks", return_value=None),
            patch.object(u, "prepare") as setup,
        ):
            (self.temp / "bridge.json").write_text('{"independent":true}')
            with self.assertRaisesRegex(u.Hold, "before upgrade"):
                u.deploy("0.1.17", "0.1.18")
            setup.assert_not_called()
            self.assertFalse(u.JOURNAL.exists())
            self.assertFalse((self.temp / "quarantine.json").exists())

    def test_atomic_failure(self):
        self.ready.rename(self.temp / "vanished")
        with self.assertRaises(FileNotFoundError):
            u.swap(self.t)
        self.assertEqual(u.appversion(u.APP), "0.1.17")

    def test_crash_after_switch(self):
        u.swap(self.t)
        self.assertEqual(u.appversion(u.APP), "0.1.18")
        self.assertEqual(u.maintenance()["status"], "rolled-back")
        self.assertEqual(u.appversion(u.APP), "0.1.17")
        with self.assertRaises(u.Hold):
            u.validate_plan("0.1.17", "0.1.18")

    def test_user_returns(self):
        u.swap(self.t)
        u.step(self.t, "paused")
        self.assertEqual(u.maintenance()["status"], "deferred")
        self.assertEqual(u.appversion(u.APP), "0.1.17")
        self.assertFalse((self.temp / "quarantine.json").exists())

    def test_native_rollback_pending(self):
        u.swap(self.t)
        u.step(self.t, "handoff")
        with patch.object(
            u, "state", return_value={"activeVersion": "0.1.17", "update": {"status": "pending"}}
        ):
            with self.assertRaises(u.Hold):
                u.maintenance()
        self.assertTrue(u.JOURNAL.exists())
        self.assertEqual(u.maintenance()["status"], "rolled-back")

    def test_session(self):
        with patch.object(u, "idle_seconds", return_value=1199), self.assertRaises(u.Hold):
            u.checks("0.1.17")
        for state in ["working", "waiting", "blocked", "unknown"]:
            with (
                patch.object(u, "remote_environment", return_value={"name": "remote"}),
                patch.object(u, "orca", return_value={"result": {"agents": [{"state": state}]}}),
                self.assertRaises(u.Hold),
            ):
                u.check_agents()

    def test_sql(self):
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        tables = [
            "orchestration_v2_" + name
            for name in (
                "projection_runs",
                "projection_run_attempts",
                "projection_provider_turns",
                "projection_subagents",
                "projection_provider_sessions",
                "projection_runtime_requests",
                "effect_outbox",
                "thread_launch_workflows",
                "projection_threads",
            )
        ]
        for name in tables + [
            "workflow_runs",
            "projection_thread_sessions",
            "pending_settle_scripts",
            "scheduled_tasks",
        ]:
            db.execute(
                "create table "
                + name
                + "(status,active_turn_id,settled_at,updated_at,completed_at,enabled,next_run_at)"
            )
        u.db_idle(db, time.time())
        for table in [
            "orchestration_v2_projection_runs",
            "orchestration_v2_effect_outbox",
            "orchestration_v2_projection_runtime_requests",
            "workflow_runs",
            "orchestration_v2_projection_subagents",
        ]:
            db.execute("insert into " + table + "(status) values('running')")
            with self.assertRaises(u.Hold):
                u.db_idle(db, time.time())
            db.execute("delete from " + table)
        db.execute(
            "insert into scheduled_tasks(enabled,next_run_at) values(1,?)",
            (datetime.datetime.now().astimezone().isoformat(),),
        )
        with self.assertRaises(u.Hold):
            u.db_idle(db, time.time())

    def test_swap_success_and_failure(self):
        for name in [
            "validate_plan",
            "preflight",
            "verify_tree",
            "promote",
            "launch",
            "healthy",
            "verify_orca",
            "close_desktop",
        ]:
            self.enter(patch.object(u, name))
        self.enter(patch.object(u, "prepare", return_value=self.ready))
        self.enter(patch.object(u, "checks", return_value=123))
        self.enter(patch.object(u, "check_local", side_effect=[123, None]))
        self.enter(
            patch.object(
                u,
                "rpc",
                side_effect=[
                    {"method": "boot-service"},
                    {"targetVersion": "0.1.18", "updateId": "yes"},
                ],
            )
        )
        self.enter(patch.object(u, "await_ready", side_effect=lambda fn, seconds: fn()))
        self.enter(
            patch.object(
                u,
                "desktop_health",
                side_effect=lambda v: u.require(not self.fail_health or v == "0.1.17", "test failure"),
            )
        )
        self.assertEqual(
            u.deploy("0.1.17", "0.1.18")["status"], "rolled-back" if self.fail_health else "verified"
        )
        self.assertEqual(u.appversion(u.APP), "0.1.17" if self.fail_health else "0.1.18")

    fail_health = False

    def test_health_fails(self):
        self.fail_health = True
        self.test_swap_success_and_failure()

    def test_protect_old_database(self):
        u.swap(self.t)
        u.step(self.t, "commit")
        with (
            patch.object(u, "state", return_value={"activeVersion": "0.1.18"}),
            patch.object(u, "healthy", side_effect=u.Bad("failed")),
            patch.object(u, "idle_seconds", return_value=1800),
            patch.object(u, "check_agents"),
            patch.object(u, "busy_db"),
            patch.object(u, "preflight", side_effect=u.Bad("migration")),
        ):
            with self.assertRaises(u.Bad):
                u.maintenance()
            self.assertTrue(u.JOURNAL.exists())

    def test_rollback_after_commit(self):
        u.swap(self.t)
        u.step(self.t, "commit")
        active = {"activeVersion": "0.1.18"}

        def downgrade(*args, **kwargs):
            self.assertEqual(args[0], u.VERSIONS / "0.1.17/t3.exe")
            self.assertIn("--allow-downgrade", args)
            active["activeVersion"] = "0.1.17"

        with (
            patch.object(u, "runtime", return_value={"serverVersion": "0.1.18", "pid": 1}),
            patch.object(u, "state", return_value=active),
            patch.object(u, "healthy", side_effect=u.Bad("failed postcheck")),
            patch.object(u, "idle_seconds", return_value=1800),
            patch.object(u, "ps", return_value="[1]"),
            patch.object(u, "check_local"),
            patch.object(u, "busy_db"),
            patch.object(u, "check_agents"),
            patch.object(u, "preflight"),
            patch.object(u, "run", side_effect=downgrade),
        ):
            self.assertEqual(u.maintenance()["status"], "rolled-back")
            self.assertEqual(u.appversion(u.APP), "0.1.17")
            self.assertEqual(active["activeVersion"], "0.1.17")

    def test_terminal(self):
        with (
            patch.object(u, "runtime", return_value={"serverVersion": "0.1.17"}),
            patch.object(u, "idle_seconds", return_value=1234),
            patch.object(
                u,
                "processes",
                return_value={"service": 1, "path": str(u.VERSIONS / "0.1.17/t3.exe"), "busy": 1},
            ),
            patch.object(u, "RUNTIME", self.temp),
        ):
            with self.assertRaisesRegex(u.Hold, "terminal"):
                u.check_local("0.1.17")

    def test_do_not_replace_selected_runtime(self):
        v = "0.1.17"
        u.incoming(v).mkdir(parents=True)
        dest = u.VERSIONS / v
        dest.mkdir(parents=True)
        (dest / ".install-complete").write_text(v)
        with patch.object(u, "verify_tree"):
            with self.assertRaisesRegex(u.Bad, "active"):
                u.promote(v)
        self.assertTrue(dest.is_dir())


if __name__ == "__main__":
    unittest.main(verbosity=2)
