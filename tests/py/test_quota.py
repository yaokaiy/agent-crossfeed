import contextlib
import datetime
import io
import json
import os
from pathlib import Path
import subprocess
import time
from unittest.mock import patch

from helpers import CrossfeedCase, load_crossfeed, run_crossfeed


WEEKLY = {"minutes": 10080, "used_percent": 18.0, "resets_at": 1900000000}
LOG_LIMITS = {
    "primary": None,
    "secondary": {"window_minutes": 10080, "used_percent": 18.0, "resets_at": 1900000000},
}


class QuotaTests(CrossfeedCase):
    def quota(self, mode="ok", args=(), **environment):
        env = dict(self.env, FAKE_CODEX_APPSERVER=mode, **environment)
        result = run_crossfeed(["quota", *args], env=env)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, b"")
        self.assertEqual(len(result.stdout.splitlines()), 1)
        reading = json.loads(result.stdout)
        self.assertIs(type(reading["age_s"]), int)
        self.assertEqual(set(reading), {"source", "age_s", "limit_reached", "error", "windows", "app_server_error", "codex_api_key_set"})
        return reading

    def write_log(self, name="rollout-test.jsonl", age=120, timestamp=True, limits=None):
        directory = Path(self.env["CODEX_HOME"]) / "sessions" / "2026" / "11" / "17"
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / name
        event = {"type": "event_msg", "payload": {
            "type": "token_count", "rate_limits": LOG_LIMITS if limits is None else limits,
        }}
        if timestamp:
            event["timestamp"] = datetime.datetime.fromtimestamp(
                time.time() - age, datetime.timezone.utc
            ).isoformat().replace("+00:00", "Z")
        path.write_text(json.dumps(event) + "\r\n", encoding="utf-8")
        return path

    def test_app_server_reading(self):
        self.assertEqual(self.quota(), {
            "source": "app-server", "age_s": 0, "limit_reached": False, "codex_api_key_set": False,
            "error": None, "windows": [WEEKLY], "app_server_error": None,
        })

    def run_with_limits(self, limits, *args, **env):
        return run_crossfeed(["run", "--dir", str(self.root), *args], stdin=b"Brief\n", cwd=self.root,
                             env=dict(self.env, FAKE_CODEX_RATE_LIMITS=json.dumps(limits), **env))

    def run_usage_limited_job(self, kind, after, *flags):
        cf = load_crossfeed()
        read_quota = cf.read_quota
        brief = self.root / "brief.md"
        brief.write_text("Check the parser.")

        def read_again(**kwargs):
            if probe.call_count == 1:
                return read_quota(**kwargs)
            self.assertFalse(kwargs)
            if isinstance(after, Exception):
                raise after
            with patch.dict(os.environ, FAKE_CODEX_RATE_LIMITS=json.dumps(after)):
                return read_quota()

        output = io.StringIO()
        with patch.object(cf, "read_quota", side_effect=read_again) as probe, \
                patch.dict(os.environ, FAKE_CODEX="limit"), contextlib.redirect_stdout(output):
            code = cf.main(["run", "--dir", str(self.root), "--brief-file", str(brief), "--kind", kind, *flags])
        self.assertEqual(code, 75)
        return output.getvalue(), probe.call_count

    def test_review_limit_text_uses_second_quota_reading(self):
        reset = int(time.time()) + 3600
        limits = {"primary": {"window_minutes": 300, "used_percent": 90, "resets_at": reset}}
        text, probes = self.run_usage_limited_job("review", limits)
        utc = datetime.datetime.fromtimestamp(reset, datetime.timezone.utc)
        self.assertIn("rerun the same command after " + utc.strftime("%Y-%m-%d %H:%M UTC"), text)
        self.assertIn(utc.astimezone().strftime("%Y-%m-%d %H:%M %Z"), text)
        self.assertEqual(probes, 2)
        for kind in ("task", "subagent", "research"):
            text, probes = self.run_usage_limited_job(kind, limits)
            self.assertIn("Do not retry on Codex; do this work on Claude.", text)
            self.assertEqual(probes, 1)

    def test_review_limit_json_carries_guidance_and_guard_retry(self):
        now = int(time.time())
        # The configured 80% rising stop will pass in two minutes, ahead of the weekly reset.
        limits = {"secondary": {"window_minutes": 10080, "used_percent": 80.003,
                                "resets_at": now + 7 * 86400}}
        for after in (limits, LOG_LIMITS, OSError("quota unavailable")):
            with self.subTest(after=after):
                text, probes = self.run_usage_limited_job("review", after, "--json", "--codex-stop", "80")
                data = json.loads(text)
                self.assertEqual((data["status"], data["exit"]), ("limit", 75))
                self.assertIn("This review did not run.", data["error"])
                self.assertIn("Report it as not reviewed", data["error"])
                self.assertIn("Do not wait or poll", data["error"])
                if after is limits:
                    self.assertGreaterEqual(data["until"], (now + 120) * 1000)
                    self.assertLessEqual(data["until"], (time.time() + 120) * 1000)
                    utc = datetime.datetime.fromtimestamp(data["until"] / 1000, datetime.timezone.utc)
                    self.assertIn(utc.strftime("%Y-%m-%d %H:%M UTC"), data["error"])
                else:
                    self.assertIsNone(data["until"])
                    self.assertIn("after the Codex reset", data["error"])
                self.assertEqual(probes, 2)
        for kind in ("task", "subagent", "research"):
            text, probes = self.run_usage_limited_job(kind, limits, "--json")
            data = json.loads(text)
            self.assertEqual((data["status"], data["exit"]), ("limit", 75))
            self.assertNotIn("until", data)
            self.assertNotIn("error", data)
            self.assertEqual(probes, 1)

    def test_stopped_review_preserves_brief_and_prints_first_passing_minute(self):
        # Just above the current rising stop. It will pass within two minutes, days before reset.
        now = int(time.time())
        reset = now + 7 * 86400
        limits = {"secondary": {"window_minutes": 10080, "used_percent": 85.002, "resets_at": reset}}
        brief = self.root / "review.md"
        brief.write_text("Review the parser")
        args = ("--kind", "review", "--artifact", "parser", "--brief-file", str(brief))
        result = self.run_with_limits(limits, *args, "--json")
        self.assertEqual(result.returncode, 75)
        data = json.loads(result.stdout)
        self.assertEqual(data["status"], "not-started")
        self.assertIn("This review did not run.", data["error"])
        until = data["until"]
        self.assertGreaterEqual(until, (now + 120) * 1000)
        self.assertLessEqual(until, (time.time() + 120) * 1000)
        utc = datetime.datetime.fromtimestamp(until / 1000, datetime.timezone.utc)
        self.assertIn(utc.strftime("%Y-%m-%d %H:%M UTC"), data["error"])
        self.assertIn(utc.astimezone().strftime("%Y-%m-%d %H:%M %Z"), data["error"])
        self.assertIn("Do not wait or poll", data["error"])
        row, = load_crossfeed().read_ledger()
        self.assertEqual((row["artifact"], row["brief_file"], row["dir"], row["until"]),
                         ("parser", str(brief), str(self.root.resolve()), until))
        self.assertNotIn("tier", row)
        human = self.run_with_limits(limits, *args)
        self.assertEqual(human.returncode, 75)
        self.assertIn(b"Report it as not reviewed and rerun the same command after ", human.stderr)
        self.assertNotIn(b"Do this work yourself", human.stderr)

    def test_stopped_task_keeps_fallback_and_reports_unknown_until(self):
        limits = {"primary": {"window_minutes": 300, "used_percent": 90}}
        result = self.run_with_limits(limits, "--kind", "task")
        self.assertEqual(result.returncode, 75)
        self.assertIn(b"Do this work yourself.", result.stderr)
        result = self.run_with_limits(limits, "--kind", "task", "--json")
        self.assertIsNone(json.loads(result.stdout)["until"])

    def test_stopped_review_leaves_slot_for_first_actual_review(self):
        args = ("--kind", "review", "--artifact", "parser")
        limits = {"primary": {"window_minutes": 300, "used_percent": 90}}
        stopped = self.run_with_limits(limits, *args)
        self.assertEqual(stopped.returncode, 75)
        self.assertEqual(self.run_with_limits({}, *args).returncode, 0)
        self.assertEqual(self.run_with_limits({}, *args).returncode, 2)
        stop, start, job = load_crossfeed().read_ledger()
        self.assertEqual((stop["artifact"], start["type"], job["round"]), ("parser", "review-start", 1))

    def test_launch_stops_before_allocation_with_exact_message_and_record(self):
        reset = datetime.datetime(2099, 11, 22, 1, 27, tzinfo=datetime.timezone.utc).timestamp()
        limits = {"secondary": {"window_minutes": 10080, "used_percent": 86, "resets_at": reset}}
        argv = self.root / "exec-argv"
        result = self.run_with_limits(limits, "--kind", "subagent",
                                      CLAUDE_CODE_SESSION_ID="session", FAKE_CODEX_ARGV=str(argv))
        reason = "Codex weekly 86% used, at or above the 85% stop (resets 2099-11-22 01:27 UTC)"
        self.assertEqual((result.returncode, result.stdout, result.stderr.decode()),
                         (75, b"", "crossfeed: not started: {}. Do this work yourself.\n".format(reason)))
        record, = load_crossfeed().read_ledger()
        reading, = record.pop("readings")
        self.assertEqual((reading["limit"], reading["used_percent"]), ("Codex", 86))
        self.assertEqual(record, {"v": 1, "ts": record["ts"], "type": "stop", "reason": reason,
                                  "codex_weekly": 86, "kind": "subagent", "artifact": None,
                                  "brief_file": None, "dir": str(self.root.resolve()), "until": record["until"],
                                  "session": "session", "resume_of": None})
        self.assertFalse(argv.exists())
        self.assertFalse((self.home / "jobs").exists())

    def test_launch_thresholds_and_limit_flag(self):
        for minutes, percent, args, limited, code in (
            (360, 89.99, [], False, 0), (360, 90, ["--codex-stop", "100"], False, 75),
            (361, 84.99, [], False, 0), (361, 85, [], False, 75),
            (10080, 85, ["--codex-stop", "85.5"], False, 0),
            (10080, 85.5, ["--codex-stop", "85.5"], False, 75),
            (10080, 0.1, ["--codex-stop", "0.1"], False, 75),
            (10080, 0, ["--codex-stop", "100"], True, 75),
        ):
            with self.subTest(minutes=minutes, percent=percent, args=args, limited=limited):
                limits = {"primary": {"window_minutes": minutes, "used_percent": percent},
                          "rateLimitReachedType": "primary" if limited else None}
                result = self.run_with_limits(limits, *args)
                self.assertEqual(result.returncode, code, result.stderr)
                record = load_crossfeed().read_ledger()[-1]
                self.assertEqual(record["type"], "stop" if code == 75 else "job")
                if code == 75:
                    self.assertEqual(record["codex_weekly"], percent if minutes > 360 else None)

    def test_long_window_stop_rises_from_the_configured_stop_to_100_at_the_reset(self):
        for days, percent, args, code, stop in (
            (7, 84.9, [], 0, None), (7, 85.1, [], 75, "85"),
            (3.5, 92.4, [], 0, None), (3.5, 92.6, [], 75, "92.5"),
            (0.875, 85, [], 0, None), (0.875, 98.1, [], 0, None), (0.875, 98.2, [], 75, "98.125"),
            (0.875, 99.9, ["--codex-stop", "100"], 0, None), (0.875, 100, ["--codex-stop", "100"], 75, "100"),
        ):
            with self.subTest(days=days, percent=percent, args=args):
                reset = time.time() + days * 86400
                limits = {"secondary": {"window_minutes": 10080, "used_percent": percent, "resets_at": reset}}
                result = self.run_with_limits(limits, *args)
                self.assertEqual(result.returncode, code, result.stderr)
                if stop is not None:
                    # The wall clock moves the stop by millionths; exact values are checked with a fixed clock below.
                    self.assertIn("at or above the {}".format(stop).encode(), result.stderr)

    def test_stop_is_exact_at_the_configured_value_and_at_a_moving_threshold(self):
        crossfeed = load_crossfeed()
        now = 1_800_000_000.0
        reset = now + 0.875 * 86400

        def week(used, resets_at):
            return {"minutes": 10080, "used_percent": used, "resets_at": resets_at}

        self.assertEqual(crossfeed._window_stop(week(0, reset), 85, now), 98.125)
        self.assertIsNone(crossfeed._stopping_windows([week(98.124, reset)], False, 85, now)[0])
        self.assertTrue(crossfeed._stopping_windows([week(98.125, reset)], False, 85, now)[0].startswith(
            "Codex weekly 98.125% used, at or above the 98.125% stop (resets "))
        # The same literal fixtures as tests/ts/policy.pressure.test.ts, so the hook and the dispatcher agree.
        for stop, resets_at, expected in ((0.2, now + 2, 99.99967), (85, now + 0.875 * 86400, 98.125),
                                          (85.1234, None, 85.1234), (0.0001, None, 0.0001), (85, now + 7 * 86400, 85)):
            self.assertEqual(crossfeed._window_stop(week(0, resets_at), stop, now), expected)
        # A reset a fraction of a millisecond short of a 361-minute window: no time elapsed, as in the hook.
        self.assertEqual(crossfeed._window_stop({"minutes": 361, "used_percent": 0, "resets_at": now + 21659.999625}, 10, now), 10)
        # Values the parser accepts but milliseconds cannot hold keep the configured stop instead of raising.
        self.assertEqual(crossfeed._window_stop({"minutes": 1e308, "used_percent": 0, "resets_at": None}, 85, now), 85)
        self.assertEqual(crossfeed._window_stop(week(0, 1e308), 85, now), 85)
        windows = crossfeed.parse_rate_limits({"secondary": {"windowDurationMins": 1e308, "usedPercent": 90, "resetsAt": 1e308}})
        self.assertIn("at or above the 85% stop", crossfeed._stopping_windows(windows, False, 85, now)[0])
        self.assertIn("at or above the 85.1234% stop", crossfeed._stopping_windows([week(85.1234, None)], False, 85.1234, now)[0])
        self.assertIsNone(crossfeed._stopping_windows([week(85.1231, None)], False, 85.1234, now)[0])
        self.assertIn("at or above the 0.0001% stop", crossfeed._stopping_windows([week(0.0001, None)], False, 0.0001, now)[0])
        for stop in (0.1, 0.2, 85.5):
            for resets_at in (None, now + 7 * 86400, now + 14 * 86400):
                with self.subTest(stop=stop, resets_at=resets_at):
                    self.assertEqual(crossfeed._window_stop(week(0, resets_at), stop, now), stop)
                    self.assertIsNone(crossfeed._stopping_windows([week(stop * 0.99, resets_at)], False, stop, now)[0])
                    self.assertIn("at or above the {:g}% stop".format(stop),
                                  crossfeed._stopping_windows([week(stop, resets_at)], False, stop, now)[0])

    def test_unknown_quota_proceeds_and_resumed_launch_is_guarded(self):
        result = self.run_with_limits({})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(b"quota is unknown", result.stderr)
        job, = load_crossfeed().read_ledger()
        limits = {"primary": {"window_minutes": 300, "used_percent": 90},
                  "secondary": {"window_minutes": 10080, "used_percent": 45}}
        result = self.run_with_limits(limits, "--resume", job["id"], "--session", "next")
        self.assertEqual(result.returncode, 75, result.stderr)
        self.assertEqual([p.name for p in (self.home / "jobs").iterdir()], [job["id"]])
        original, stop = load_crossfeed().read_ledger()
        self.assertEqual(original, job)
        self.assertEqual((stop["type"], stop["resume_of"], stop["session"], stop["codex_weekly"]),
                         ("stop", job["id"], "next", 45))

    def test_limit_flag_with_a_mix_of_expired_and_current_windows(self):
        limits = {"primary": {"window_minutes": 300, "used_percent": 100, "resets_at": 1},
                  "secondary": {"window_minutes": 10080, "used_percent": 12}}
        result = self.run_with_limits(limits)
        self.assertEqual(result.returncode, 0, result.stderr)
        result = self.run_with_limits(dict(limits, rateLimitReachedType="primary"))
        self.assertEqual(result.returncode, 75, result.stderr)
        record = load_crossfeed().read_ledger()[-1]
        self.assertEqual((record["reason"], record["codex_weekly"]), ("Codex reported its limit", 12))

    def test_invalid_codex_stop_is_a_usage_error_before_probing(self):
        probe = self.root / "app-server.pid"
        for value in ("", "0", "-1", "101", "nan", "inf", "-inf", "bad"):
            with self.subTest(value=value):
                result = self.run_with_limits({}, "--codex-stop=" + value, FAKE_CODEX_APPSERVER_PIDFILE=str(probe))
                self.assertEqual(result.returncode, 2)
                self.assertIn(b"--codex-stop", result.stderr)
        self.assertFalse(probe.exists())
        self.assertFalse((self.home / "jobs").exists())
        self.assertEqual(load_crossfeed().read_ledger(), [])

    def test_launch_guard_on_dated_log_windows(self):
        crossfeed = load_crossfeed()
        now = datetime.datetime(2026, 11, 21, tzinfo=datetime.timezone.utc)
        stamp = now.timestamp()
        brief = self.root / "brief"
        brief.write_bytes(b"Brief\n")
        for age, reset, percent, limited, code in (
            (604800, stamp - 1, 100, True, 0), (0, stamp, 100, True, 0),
            (604800, stamp + 1, 100, False, 75), (901, stamp + 1, 0, True, 0),
            (900, stamp + 1, 0, True, 75), (901, None, 85, True, 0),
            (900, None, 85, False, 75), (900, None, 0, True, 75),
            (-300, stamp + 1, 100, False, 75), (-301, stamp + 1, 100, True, 0),
        ):
            with self.subTest(age=age, reset=reset, limited=limited, percent=percent):
                limits = {"secondary": {"window_minutes": 10080, "used_percent": percent, "resets_at": reset},
                          "rateLimitReachedType": "secondary" if limited else None}
                stderr = io.StringIO()
                with patch.object(time, "time", return_value=stamp), \
                        patch.dict(os.environ, FAKE_CODEX_APPSERVER="error"):
                    self.write_log(age=age, limits=limits)
                    with patch.object(datetime, "datetime", wraps=datetime.datetime) as clock, \
                            contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(stderr):
                        clock.now.return_value = now
                        result = crossfeed.main(["run", "--brief-file", str(brief), "--dir", str(self.root)])
                self.assertEqual(result, code, stderr.getvalue())
                self.assertEqual("quota is unknown" in stderr.getvalue(), age < -300)
                readings = crossfeed.read_ledger()[-1]["readings"]
                self.assertEqual(readings, [] if age < -300 else [
                    {"limit": "Codex", "source": "log", "read_at": stamp - age,
                     "resets_at": reset, "used_percent": percent}])

    def test_garbage_lines_are_ignored(self):
        reading = self.quota("garbage")
        self.assertEqual(reading["source"], "app-server")
        self.assertEqual(reading["windows"], [WEEKLY])

    def test_falls_back_to_log(self):
        path = self.write_log(age=600)
        old_event = path.read_text()
        self.write_log(age=120)
        latest_event = path.read_text()
        path.write_text(old_event + latest_event + '{bad "rate_limits"\r\n' +
                        '{"payload":{"text":"检查 naïve"}}\r\n', encoding="utf-8")
        reading = self.quota("error")
        self.assertEqual(reading["source"], "log")
        self.assertEqual(reading["windows"], [WEEKLY])
        self.assertIsNone(reading["error"])
        self.assertIn("codex app-server failed", reading["app_server_error"])
        self.assertFalse(reading["limit_reached"])
        self.assertGreaterEqual(reading["age_s"], 115)
        self.assertLessEqual(reading["age_s"], 130)

    def test_log_without_timestamp_uses_mtime(self):
        path = self.write_log(timestamp=False)
        modified = time.time() - 300
        os.utime(path, (modified, modified))
        reading = self.quota("error")
        self.assertEqual(reading["source"], "log")
        self.assertGreaterEqual(reading["age_s"], 295)
        self.assertLessEqual(reading["age_s"], 310)

    def test_log_age_is_rounded(self):
        crossfeed = load_crossfeed()
        path = self.write_log(timestamp=False)
        os.utime(path, (1000, 1000))
        with patch.dict(os.environ, self.env), patch.object(crossfeed.time, "time", return_value=1120.6):
            reading = crossfeed.read_quota(str(self.root / "missing-codex"))
        self.assertEqual(reading["source"], "log")
        self.assertIs(type(reading["age_s"]), int)
        self.assertEqual(reading["age_s"], 121)

    def test_only_newest_eight_logs_are_scanned(self):
        usable = self.write_log(name="rollout-old.jsonl")
        now = time.time()
        os.utime(usable, (now - 100, now - 100))
        for index in range(8):
            path = usable.with_name("rollout-{}.jsonl".format(index))
            path.write_text("\n", encoding="utf-8")
            os.utime(path, (now - index, now - index))
        self.assertEqual(self.quota("error")["source"], "none")
        usable.touch()
        self.assertEqual(self.quota("error")["source"], "log")

    def test_fallback_skips_newer_logs_without_readings(self):
        usable = self.write_log()
        empty = usable.with_name("rollout-empty.jsonl")
        empty.touch()
        self.assertEqual(self.quota("error")["windows"], [WEEKLY])

    def assert_child_stopped(self, mode):
        pidfile = self.root / "child.pid"
        start = time.monotonic()
        reading = self.quota(mode, args=("--timeout", "1"), FAKE_CODEX_APPSERVER_PIDFILE=str(pidfile))
        self.assertLess(time.monotonic() - start, 20)
        self.assertEqual(reading["source"], "none")
        self.assertIn("timed out", reading["error"])
        self.assertTrue(pidfile.exists(), "fake must have started")
        pid = int(pidfile.read_text())
        with self.assertRaises(ProcessLookupError):
            os.kill(pid, 0)
        processes = subprocess.run(["/bin/ps", "-axo", "command="], capture_output=True)
        self.assertEqual(processes.returncode, 0, processes.stderr)
        self.assertNotIn(str(self.shim).encode(), processes.stdout)

    def test_hang_times_out_and_leaves_no_child(self):
        self.assert_child_stopped("hang")

    def test_partial_line_cannot_bypass_timeout(self):
        self.assert_child_stopped("partial")

    def test_child_ignoring_terminate_is_killed(self):
        self.assert_child_stopped("stubborn")

    def test_no_codex_on_path(self):
        empty_bin = self.root / "empty-bin"
        empty_bin.mkdir()
        reading = self.quota(PATH=str(empty_bin))
        self.assertEqual(reading["source"], "none")
        self.assertEqual(reading["windows"], [])
        self.assertIn("codex", reading["error"])

    def test_logged_out_is_explicit_unknown(self):
        reading = self.quota("logged-out")
        self.assertEqual(reading["source"], "none")
        self.assertEqual(reading["windows"], [])
        self.assertIn("Not logged in", reading["error"])

    def test_unknown_protocol_response_is_not_success(self):
        reading = self.quota("unknown")
        self.assertEqual(reading["source"], "none")
        self.assertEqual(reading["windows"], [])
        self.assertTrue(reading["error"])

    def test_billing_warning_and_flag_never_expose_value(self):
        marker = "test-only-billing-marker"
        warning = ("crossfeed: CODEX_API_KEY is set, so Codex may bill this job to that API key "
                   "instead of your ChatGPT plan. The quota crossfeed checks is the plan's.")
        for value in (None, "", " \r\n\t", " " + marker + " "):
            env = dict(self.env)
            if value is not None:
                env["CODEX_API_KEY"] = value
            enabled = bool(value and value.strip())
            for args, brief in [(["quota"], b""), (["run"], b"job"), (["run", "--json"], b"job"),
                                (["run", "--json"], b""), (["run"], b"")]:
                result = run_crossfeed(args, brief, env, self.root)
                self.assertNotIn(marker, (result.stdout + result.stderr).decode())
                if args == ["run"]:
                    self.assertEqual(result.stderr.decode().splitlines().count(warning), int(enabled and bool(brief)))
                else:
                    self.assertEqual(result.stderr, b"")
                    self.assertIs(json.loads(result.stdout)["codex_api_key_set"], enabled)
        self.assertIs(self.quota("error", CODEX_API_KEY=marker)["codex_api_key_set"], True)
        stopped = self.run_with_limits({"spendControlReached": True}, CODEX_API_KEY=marker)
        self.assertEqual(stopped.returncode, 75)
        self.assertNotIn(b"CODEX_API_KEY", stopped.stderr)
        for path in self.home.rglob("*"):
            if path.is_file():
                self.assertNotIn(marker.encode(), path.read_bytes())

    def test_refusals_override_log_even_without_windows(self):
        self.write_log(limits={"primary": {"window_minutes": 300, "used_percent": 12}})
        for fields, allowed in [({"rateLimitReachedType": "primary", "credits": {"unlimited": True}}, True),
                                ({"spendControlReached": True, "credits": {"hasCredits": True}}, True),
                                ({"credits": None}, False),
                                ({"credits": {"hasCredits": 1, "unlimited": "true"}}, False)]:
            for windows in ({}, LOG_LIMITS):
                response = {"ordinaryUsageAllowed": allowed, "rateLimits": dict(fields, **windows)}
                env = {"FAKE_CODEX_QUOTA": json.dumps(response)}
                reading = self.quota(**env)
                self.assertEqual((reading["source"], reading["windows"]), ("app-server", [WEEKLY] if windows else []))
                self.assertIs(reading["limit_reached"], True)
                result = self.run_with_limits({}, "--json", **env)
                self.assertEqual(result.returncode, 75)
                self.assertIsNone(json.loads(result.stdout)["until"])
                self.assertEqual(load_crossfeed().read_ledger()[-1]["reason"], "Codex reported its limit")
        for response in ({"ordinaryUsageAllowed": False}, {"ordinaryUsageAllowed": False, "rateLimits": None}):
            raw = json.dumps(response)
            self.assertIs(self.quota(FAKE_CODEX_QUOTA=raw)["limit_reached"], True)
            request = {"contract": 1, "provider": "codex", "host": "test", "brief": "work"}
            reply = run_crossfeed(["decide"], json.dumps(request).encode(), dict(self.env, FAKE_CODEX_QUOTA=raw))
            decision = json.loads(reply.stdout)
            self.assertEqual((decision["action"], decision["until"], decision["codex"]["g"]), ("defer", None, 0))

    def test_fresh_refusal_stands_when_every_window_has_expired(self):
        expired = {"primary": {"usedPercent": 12, "windowDurationMins": 10080, "resetsAt": time.time() - 86400}}
        raw = json.dumps({"rateLimits": dict(expired, spendControlReached=True)})
        self.assertEqual(self.run_with_limits({}, FAKE_CODEX_QUOTA=raw).returncode, 75)
        request = {"contract": 1, "provider": "codex", "host": "test", "brief": "work"}
        reply = run_crossfeed(["decide"], json.dumps(request).encode(), dict(self.env, FAKE_CODEX_QUOTA=raw))
        decision = json.loads(reply.stdout)
        self.assertEqual((decision["action"], decision["codex"]["stopped"], decision["codex"]["g"]), ("defer", True, 0))
        log = {"source": "log", "age_s": 0, "limit_reached": True,
               "windows": [{"minutes": 10080, "used_percent": 12, "resets_at": time.time() - 86400}]}
        self.assertIsNone(load_crossfeed()._quota_stop(log, 85, time.time())["reason"])

    def test_paid_usage_and_non_boolean_fields_do_not_stop(self):
        for allowed, credits in [(False, {"unlimited": True}), (False, {"hasCredits": True}),
                                 (None, None), (0, {}), ("false", None)]:
            limits = {"credits": credits, "spendControlReached": None if allowed is None else 1,
                      "rateLimitReachedType": None}
            response = {"ordinaryUsageAllowed": allowed, "rateLimits": limits}
            result = self.run_with_limits({}, FAKE_CODEX_QUOTA=json.dumps(response))
            self.assertEqual(result.returncode, 0, result.stderr)
            limits.update(LOG_LIMITS)
            self.assertIs(self.quota(FAKE_CODEX_QUOTA=json.dumps(response))["limit_reached"], False)

    def test_usage_limit_messages(self):
        cf = load_crossfeed()
        for message in ["You’ve hit your usage limit.", "Your workspace is out of credits.",
                        "You hit your spend cap set in your workspace. Increase your spend cap to continue.",
                        "You hit your spend cap set by the owner of your workspace. Ask an owner to continue.",
                        "Quota exceeded. Check your plan and billing details.",
                        *("Your API {} has reached its spend limit.".format(who)
                          for who in ("key", "project", "organization"))]:
            self.assertTrue(cf.is_usage_limit(["error: " + message.upper()]), message)
        for message in ("Disk quota exceeded.", "Review your spend cap.", "API key has expired.",
                        "Warning if you hit your spend cap, billing alerts will fire."):
            self.assertFalse(cf.is_usage_limit([message]))

    def test_limit_reached_flag(self):
        limits = {"primary": {"usedPercent": 100, "windowDurationMins": 300},
                  "rateLimitReachedType": "primary"}
        reading = self.quota(FAKE_CODEX_RATE_LIMITS=json.dumps(limits))
        self.assertTrue(reading["limit_reached"])
        self.assertEqual(reading["windows"], [
            {"minutes": 300, "used_percent": 100, "resets_at": None},
        ])

    def test_empty_app_server_reading_falls_back(self):
        self.write_log()
        for limits in (None, {}, {"primary": None, "secondary": {}}):
            with self.subTest(limits=limits):
                self.assertEqual(self.quota(
                    FAKE_CODEX_RATE_LIMITS=json.dumps(limits)
                )["source"], "log")

    def test_parse_both_shapes(self):
        crossfeed = load_crossfeed()
        app_limits = {"secondary": {
            "usedPercent": 18.0, "windowDurationMins": 10080, "resetsAt": 1900000000,
        }}
        self.assertEqual(crossfeed.parse_rate_limits(app_limits), [WEEKLY])
        self.assertEqual(crossfeed.parse_rate_limits(LOG_LIMITS), [WEEKLY])
        self.assertEqual(crossfeed.parse_rate_limits({"primary": {
            "used_percent": 0, "window_minutes": 300,
        }}), [{"minutes": 300, "used_percent": 0, "resets_at": None}])

    def test_parse_drops_incomplete_windows(self):
        crossfeed = load_crossfeed()
        for value in (None, {}, [], "", {"primary": None},
                      {"primary": {"windowDurationMins": 300}},
                      {"secondary": {"used_percent": None, "window_minutes": 10080}}):
            with self.subTest(value=value):
                self.assertEqual(crossfeed.parse_rate_limits(value), [])

    def test_malformed_numbers_are_not_capacity(self):
        crossfeed = load_crossfeed()
        for percent in ("", "18", True, float("nan"), float("inf")):
            with self.subTest(percent=percent):
                self.assertEqual(crossfeed.parse_rate_limits({"primary": {
                    "usedPercent": percent, "windowDurationMins": 300,
                }}), [])
        for minutes in (None, "", 0, -1, True):
            with self.subTest(minutes=minutes):
                self.assertEqual(crossfeed.parse_rate_limits({"primary": {
                    "usedPercent": 18, "windowDurationMins": minutes,
                }}), [])

    def test_oversized_json_numbers_do_not_crash_quota(self):
        for field in ("usedPercent", "windowDurationMins", "resetsAt"):
            with self.subTest(field=field):
                window = {"usedPercent": 18, "windowDurationMins": 10080}
                window[field] = 10 ** 400
                reading = self.quota(FAKE_CODEX_RATE_LIMITS=json.dumps({"primary": window}))
                if field == "resetsAt":
                    self.assertEqual(reading["source"], "app-server")
                    self.assertEqual(reading["windows"], [
                        {"minutes": 10080, "used_percent": 18, "resets_at": None},
                    ])
                else:
                    self.assertEqual(reading["source"], "none")
                    self.assertEqual(reading["windows"], [])
                    self.assertTrue(reading["error"])

    def test_log_without_rate_limits(self):
        path = self.write_log()
        for content in ("", "\r\n", '{"payload":{"type":"token_count"}}\n'):
            with self.subTest(content=content):
                path.write_text(content, encoding="utf-8")
                reading = self.quota("error")
                self.assertEqual(reading["source"], "none")
                self.assertEqual(reading["windows"], [])
                self.assertTrue(reading["error"])

    def test_read_quota_accepts_explicit_binary_and_timeout(self):
        crossfeed = load_crossfeed()
        with patch.dict(os.environ, self.env):
            reading = crossfeed.read_quota(str(self.shim), timeout_s=1)
        self.assertEqual(reading["source"], "app-server")
        self.assertEqual(reading["windows"], [WEEKLY])

    def test_app_server_stderr_is_bounded_single_line(self):
        for mode, detail in (("multiline", "first line second line"),
                             ("long-stderr", "diagnostic"), ("non-utf8", "bad byte: \ufffd")):
            for with_log in (False, True):
                with self.subTest(mode=mode, with_log=with_log):
                    if with_log:
                        self.write_log()
                    reading = self.quota(mode)
                    self.assertEqual(reading["source"], "log" if with_log else "none")
                    error = reading["app_server_error"]
                    self.assertIn(detail, error)
                    self.assertEqual(len(error.splitlines()), 1)
                    self.assertLessEqual(len(error), 300)
                    if with_log:
                        for path in Path(self.env["CODEX_HOME"]).rglob("*.jsonl"):
                            path.unlink()

    def test_missing_codex_retains_error_with_and_without_log(self):
        for with_log in (False, True):
            with self.subTest(with_log=with_log):
                if with_log:
                    self.write_log()
                reading = self.quota(PATH="")
                self.assertEqual(reading["source"], "log" if with_log else "none")
                self.assertIn("codex was not found", reading["app_server_error"])
                self.assertIn("CROSSFEED_CODEX", reading["app_server_error"])
