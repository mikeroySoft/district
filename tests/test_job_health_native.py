"""Native job-health regressions through status/doctor and fixture transports."""

import json
from datetime import datetime, timedelta, timezone

from district import streak
from tests import test_job_health as fixtures
from tests.test_district import DistrictCase
from tests.test_streak import ERROR


class TestNativeJobHealth(DistrictCase):
    launchd = fixtures.TestJobHealth.launchd
    entry = fixtures.TestJobHealth.entry

    def systemd(self, codes, *, age=0, enabled=True, running=False, latest=None):
        data = fixtures.TestJobHealth.systemd(self, codes, age=age)
        at = datetime.now(timezone.utc) - timedelta(hours=age)
        stamp = f"@{at.timestamp():.6f}"
        code = latest if latest is not None else (codes[-1] if codes else 0)
        self.stub("systemctl",
                  ("list-units *", "factory-widgets.service loaded inactive dead\n"),
                  ("show factory-widgets.service *",
                   f"ExecMainStatus={code}\nResult={'exit-code' if code else 'success'}\n"
                   f"ExecMainStartTimestamp={stamp}\nExecMainExitTimestamp={stamp if latest is not None else ''}\n"
                   f"ActiveState={'active' if running else 'inactive'}\n"),
                  ("show factory-widgets.timer *",
                   f"UnitFileState={'enabled' if enabled else 'disabled'}\nLastTriggerUSec={stamp}\n"
                   f"ActiveEnterTimestamp={stamp}\n"),
                  ("is-active *.service", "inactive\n"), ("is-active *", "active\n"))
        return data

    def test_launchd_plain_date_three_dispatch_failures_alert(self):
        self.launchd([1, 1, 1])
        code, entry = self.entry()
        self.assertEqual(code, 1, entry)
        alert = next(a for a in entry["failure_streaks"] if a["rule"] == "failure_streak")
        self.assertEqual((alert["host"], alert["label"], alert["count"], alert["total"]),
                         ("ultron", "com.mikeroysoft.factory-widgets", 3, 3))
        self.assertEqual(alert["first_error"], ERROR)
        self.assertIsNotNone(alert["first_failed_at"])
        _, out = self.district("status")
        for text in ("ultron", alert["label"], "last 3", "6 h", ERROR):
            self.assertIn(text, out)
        calls = self.calls("launchctl")
        self.assertTrue(any(c.startswith("print-disabled ") for c in calls), calls)
        self.assertTrue(any(c.startswith("print ") and c.endswith("/" + alert["label"]) for c in calls), calls)

    def test_healthy_launchd_does_not_alert(self):
        self.launchd([0, 0, 0])
        _, entry = self.entry()
        self.assertEqual(entry["failure_streaks"], [])
        self.assertNotIn("launchd_history_unsupported", str(entry["pass_history_errors"]))

    def test_undated_runs_alert_and_disclose_uncertain_window(self):
        self.launchd([1, 1, 1], dated=False)
        _, entry = self.entry()
        alerts = {a["rule"]: a for a in entry["failure_streaks"]}
        self.assertEqual(alerts["failure_streak"]["count"], 3)
        rate = alerts["failure_rate"]
        self.assertEqual((rate["count"], rate["total"], rate["undated_count"]), (3, 3, 3))
        self.assertIn("window uncertain", streak.describe(rate))
        self.assertIn("undated_history", str(entry["pass_history_errors"]))

    def test_failure_rate_uses_six_hours_and_strict_majority(self):
        for codes, age, failed in (([1, 1, 0, 1, 0], 0, 3), ([1, 0], 0, None),
                                   ([1, 1, 0, 1, 0], 7, None)):
            with self.subTest(codes=codes, age=age):
                self.systemd(codes, age=age)
                _, entry = self.entry()
                rates = [a for a in entry["failure_streaks"] if a["rule"] == "failure_rate"]
                self.assertEqual(len(rates), int(failed is not None), entry)
                if rates:
                    self.assertEqual((rates[0]["count"], rates[0]["total"], rates[0]["window_hours"]), (3, 5, 6))

    def test_launchd_native_exit_is_one_run_not_the_runs_counter(self):
        self.launchd([])
        self.stub("launchctl", ("print-disabled *", "{}"),
                  ("print */com.mikeroysoft.factory-widgets", "state = exited\nruns = 567\nlast exit code = 1\n"))
        _, entry = self.entry()
        alerts = entry["failure_streaks"]
        self.assertFalse(any(a["rule"] == "failure_streak" for a in alerts), entry)
        rate = next(a for a in alerts if a["rule"] == "failure_rate")
        self.assertEqual((rate["count"], rate["total"]), (1, 1))
        self.assertIn("last exit code=1", rate["first_error"])

    def test_systemd_three_exec_status_failures_and_healthy_runs(self):
        for exit_code in (1, 0):
            with self.subTest(exit_code=exit_code):
                self.systemd([exit_code] * 3)
                # A completion event's ExecMainStatus must win even if RESULT says success.
                path = self.bin / "journalctl.json"
                cases = json.loads(path.read_text())
                records = [json.loads(row) for row in cases[0][1].splitlines()]
                for record in records:
                    if "ExecMainStatus" in record:
                        record.update(RESULT="success", MESSAGE_ID=streak.UNIT_STARTED)
                self.stub("journalctl", ("*", "\n".join(map(json.dumps, records))))
                _, entry = self.entry()
                alerts = entry["failure_streaks"]
                self.assertEqual(bool(alerts), bool(exit_code), entry)
                if exit_code:
                    self.assertEqual(alerts[0]["count"], 3)
                    self.assertEqual(alerts[0]["first_error"], ERROR)
                self.assertTrue(any(c.startswith("show factory-widgets.service ") for c in self.calls("systemctl")))

    def test_systemd_latest_native_exit_completes_history_once(self):
        self.systemd([1, 1], latest=1)
        _, entry = self.entry()
        alert = next(a for a in entry["failure_streaks"] if a["rule"] == "failure_streak")
        self.assertEqual((alert["count"], alert["total"]), (3, 3))
        _, again = self.entry()
        self.assertEqual(again["failure_streaks"], entry["failure_streaks"])

    def test_enabled_stalled_systemd_and_nonstalled_controls(self):
        for age, enabled, running, expected in ((3, True, False, True), (1, True, False, False),
                                                 (3, False, False, False), (3, True, True, False)):
            with self.subTest(age=age, enabled=enabled, running=running):
                self.systemd([], age=age, enabled=enabled, running=running)
                _, entry = self.entry()
                stalled = [a for a in entry["failure_streaks"] if a["rule"] == "stalled"]
                self.assertEqual(bool(stalled), expected, entry)
                if expected:
                    self.assertEqual((stalled[0]["count"], stalled[0]["window_hours"]), (0, 2))
        self.systemd([], age=3)
        _, out = self.district("doctor", "--json")
        self.assertIn("0 runs in last 2 h", out)
        self.assertIn('"status": "FAIL"', out)

    def test_enabled_stalled_launchd_uses_last_pass_time(self):
        self.launchd([0], age=3)
        _, entry = self.entry()
        self.assertTrue(any(a["rule"] == "stalled" for a in entry["failure_streaks"]), entry)

    def test_unrecognized_host_job_does_not_pollute_report_totals(self):
        self.launchd([1, 1, 1], assigned=False, label="factory-orphan")
        code, output = self.district("report")
        self.assertEqual(code, 1, output)
        self.assertIn("Registered repositories: 0", output)
        self.assertIn("## Host findings", output)
        self.assertNotIn("## host:ultron", output)
        self.assertIn("factory-orphan", output)

    def test_native_exit_keeps_journal_error_before_missing_completion(self):
        self.systemd([], latest=1)
        record = {"MESSAGE": ERROR, "_SYSTEMD_USER_UNIT": "factory-widgets.service",
                  "__REALTIME_TIMESTAMP": str(int(datetime.now(timezone.utc).timestamp() * 1e6))}
        self.stub("journalctl", ("*", json.dumps(record)))
        _, entry = self.entry()
        rate = next(a for a in entry["failure_streaks"] if a["rule"] == "failure_rate")
        self.assertEqual(rate["first_error"], ERROR)

    def test_old_undated_launchd_history_does_not_claim_recent_failure_rate(self):
        self.launchd([1, 1, 1], dated=False, age=7)
        _, entry = self.entry()
        self.assertEqual([a["rule"] for a in entry["failure_streaks"]], ["failure_streak", "stalled"])

    def test_launchd_disabled_and_running_jobs_are_not_stalled(self):
        for state, disabled in (("running", False), ("exited", True)):
            with self.subTest(state=state, disabled=disabled):
                self.launchd([0], age=3)
                label = "com.mikeroysoft.factory-widgets"
                self.stub("launchctl", ("print-disabled *", f'"{label}" => {str(disabled).lower()}'),
                          (f"print */{label}", f"state = {state}\nruns = 1\nlast exit code = 0\n"))
                _, entry = self.entry()
                self.assertEqual(entry["failure_streaks"], [])
