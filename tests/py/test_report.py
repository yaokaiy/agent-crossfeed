import datetime
import json
from pathlib import Path
import subprocess
import sys

from helpers import CROSSFEED, CrossfeedCase, load_crossfeed, run_crossfeed


UTC = datetime.timezone.utc


class ReportTests(CrossfeedCase):
    def test_052_single_background_row_establishes_zero_counts(self):
        for row in [
            {"type": "spawn", "origin": "workflow", "outcome": "stage-codex"},
            {"type": "wake", "trigger": "pace", "outcome": "notice"},
        ]:
            with self.subTest(row=row):
                self.write_records([dict(row, ts=self.stamp, v=1, session="s")])
                result = run_crossfeed(["report", "--json"], env=self.env)
                self.assertEqual(result.returncode, 0, result.stderr)
                summary = json.loads(result.stdout)
                self.assertEqual(summary["breaker"], {"stopped": 0, "denied": 0, "error": 0})
                self.assertEqual(summary["spawns"], {})

    def test_mixed_052_ledger(self):
        rows = [
            *({"type": "spawn", "origin": "workflow", "outcome": outcome, "agent_index": 2}
              for outcome in ("stage-codex", "stage-fallback", "stage-failed")),
            {"type": "lockout", "bucket": "Fable", "reset_at": "unknown"},
            {"type": "spawn", "origin": "workflow", "outcome": "started"},
            {"type": "breaker", "task_id": "wf", "outcome": "denied"},
            {"type": "wake", "trigger": "breaker", "outcome": "notice"},
            {"type": "downgrade", "from": "fable", "to": "opus", "bucket": "Fable", "percent": 100},
            {"type": "decision", "eligible": True, "handed_off": False},
            {"type": "nudge", "kind": "stretch", "calls": 12, "reasons": ["limit"]},
        ]
        records = [dict(row, ts=self.stamp, v=1, session="s") for row in rows]
        self.write_records(records)
        self.assertEqual(load_crossfeed().read_ledger(), records)
        result = run_crossfeed(["report", "--json"], env=self.env)
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual(report["spawns"], {"workflow": {"started": 1, "refused": 0, "unconfirmed": 0}})
        self.assertEqual(report["breaker"]["denied"], 1)
        self.assertEqual(report["lockouts"], 0)
        for key in ("wakes", "downgrades", "bucket_lockouts"):
            self.assertNotIn(key, report)
        text = run_crossfeed(["report"], env=self.env)
        self.assertEqual(text.returncode, 0, text.stderr)
        for label in (b"wake-ups", b"subagents moved to a cheaper model", b"model limits:", b"stage-"):
            self.assertNotIn(label, text.stdout)
        self.assertEqual(report["decisions"]["stayed"], 1)
        self.assertEqual(report["nudges"]["stretch"], 1)

    def test_report_counts_only_five_hour_lockouts(self):
        records = [
            {"type": "lockout", "ts": self.stamp,
             "reset_at": (self.now + datetime.timedelta(hours=2)).isoformat()},
            {"type": "lockout", "ts": self.stamp, "bucket": "Opus",
             "reset_at": (self.now + datetime.timedelta(hours=25, minutes=5)).isoformat()},
            {"type": "lockout", "ts": self.stamp, "bucket": "Fable",
             "reset_at": (self.now + datetime.timedelta(hours=112)).isoformat()},
            {"type": "lockout", "ts": self.stamp, "bucket": "Fable", "reset_at": "unknown"},
        ]
        records += [dict(self.job("one"), cause="limit"), dict(self.job("two"), cause="limit"), self.job("three")]
        self.write_records(records)
        result = run_crossfeed(["report"], env=self.env)
        self.assertEqual(result.returncode, 0, result.stderr)
        lines = result.stdout.decode().splitlines()
        self.assertIn("lockouts: 1; locked: 2h00m; unknown resets: 0", lines)
        self.assertNotIn("jobs handed off because of", result.stdout.decode())
        result = run_crossfeed(["report", "--json"], env=self.env)
        self.assertEqual(result.returncode, 0, result.stderr)
        summary = json.loads(result.stdout)
        self.assertEqual(summary, load_crossfeed().fold(records, self.now - datetime.timedelta(days=7)))
        self.assertEqual((summary["lockouts"], summary["locked_s"], summary["unknown_resets"]), (1, 7200, 0))
        for key in ("limit_jobs", "account_week_jobs", "codex_surplus_jobs", "unchecked"):
            self.assertNotIn(key, summary)

    def test_limit_report_cutoff_and_malformed_buckets(self):
        since = self.now - datetime.timedelta(days=7)
        old = (since - datetime.timedelta(seconds=1)).isoformat()
        records = [
            {"type": "lockout", "ts": old, "bucket": "Fable", "reset_at": "unknown"},
            dict(self.job("old", ts=old), cause="limit"),
            {"type": "lockout", "ts": since.isoformat(), "bucket": "Fable", "reset_at": old},
        ]
        for bucket in (None, [], {}, "", 1):
            records.append({"type": "lockout", "ts": self.stamp, "bucket": bucket, "reset_at": "unknown"})
        summary = load_crossfeed().fold(records, since)
        self.assertEqual(summary["lockouts"], 0)
        self.assertEqual(summary["jobs"], 0)

    def setUp(self):
        super().setUp()
        self.now = datetime.datetime.now(UTC).replace(microsecond=0)
        self.stamp = self.now.strftime("%Y-%m-%dT%H:%M:%SZ")

    def job(self, job_id="one", tier="A", status="done", ts=None, wall_s=365, tokens=None, kind="task"):
        return {
            "v": 1, "type": "job", "ts": ts or self.stamp, "id": job_id,
            "session": "session-one", "kind": kind, "tier": tier, "dir": str(self.root),
            "sandbox": "read-only", "worktree": False, "effort": "high", "model": None,
            "started": ts or self.stamp, "wall_s": wall_s, "status": status,
            "exit": {"done": 0, "failed": 1, "limit": 75, "timeout": 124, "interrupted": 130}[status],
            "tokens": tokens or {"input": 150000, "cached": 999, "output": 50000, "reasoning": 123},
            "codex_thread": "thread-" + job_id, "changed": None, "head_moved": False, "resume_of": None,
        }

    def write_records(self, records):
        (self.home / "ledger.jsonl").write_text(
            "".join(json.dumps(record, ensure_ascii=False) + "\r\n" for record in records), encoding="utf-8")

    def check_record(self, job_id, verdict, ts=None):
        return {"v": 1, "type": "check", "ts": ts or self.stamp, "id": job_id,
                "verdict": verdict, "exit": 0 if verdict == "pass" else 1, "cmd": ["true"]}

    def test_check_pass_and_fail(self):
        self.write_records([self.job()])
        for command, code, verdict in (("true", 0, "pass"), ("false", 1, "fail")):
            with self.subTest(command=command):
                result = run_crossfeed(["check", "one", "--", command], env=self.env)
                self.assertEqual(result.returncode, code, result.stderr)
                record = load_crossfeed().read_ledger()[-1]
                self.assertEqual(set(record), {"v", "type", "ts", "id", "verdict", "exit", "cmd"})
                self.assertEqual(record["type"], "check")
                self.assertEqual(record["v"], 1)
                self.assertRegex(record["ts"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
                self.assertEqual(record["id"], "one")
                self.assertEqual(record["verdict"], verdict)
                self.assertEqual(record["exit"], code)
                self.assertEqual(record["cmd"], command)

    def test_check_unknown_job_exit_2(self):
        # A check record or a job directory alone does not establish a job.
        (self.home / "jobs" / "unknown").mkdir(parents=True)
        self.write_records([self.check_record("unknown", "pass")])
        marker = self.root / "should-not-run"
        command = [sys.executable, "-I", "-c", "import pathlib, sys; pathlib.Path(sys.argv[1]).touch()", str(marker)]
        result = run_crossfeed(["check", "unknown", "--", *command], env=self.env)
        self.assertEqual(result.returncode, 2)
        self.assertIn(b"unknown job", result.stderr)
        self.assertFalse(marker.exists())
        self.assertEqual(len(load_crossfeed().read_ledger()), 1)

    def test_check_missing_command_is_fail_127(self):
        self.write_records([self.job()])
        missing = str(self.root / "missing-command")
        result = run_crossfeed(["check", "one", "--", missing], env=self.env)
        self.assertEqual(result.returncode, 127)
        self.assertIn(b"missing-command", result.stderr)
        record = load_crossfeed().read_ledger()[-1]
        self.assertEqual(record["verdict"], "fail")
        self.assertEqual(record["exit"], 127)

    def test_check_requires_command(self):
        self.write_records([self.job()])
        result = run_crossfeed(["check", "one", "--"], env=self.env)
        self.assertEqual(result.returncode, 2)
        self.assertIn(b"command", result.stderr)
        self.assertEqual(len(load_crossfeed().read_ledger()), 1)

    def test_check_signal_exit_is_normalized(self):
        self.write_records([self.job()])
        command = [sys.executable, "-I", "-c", "import os, signal; os.kill(os.getpid(), signal.SIGTERM)"]
        result = run_crossfeed(["check", "one", "--", *command], env=self.env)
        self.assertEqual(result.returncode, 143)
        record = load_crossfeed().read_ledger()[-1]
        self.assertEqual(record["verdict"], "fail")
        self.assertEqual(record["exit"], 143)

    def test_check_preserves_arguments_output_and_current_directory(self):
        self.write_records([self.job()])
        working = self.root / "check working directory"
        working.mkdir()
        argument = "检查 naïve\r\n$(touch pwned) `touch pwned`; echo nope"
        program = (
            "import os, sys; "
            "sys.stdout.buffer.write(sys.argv[1].encode('utf-8')); "
            "sys.stderr.buffer.write(b'check stderr\\r\\n'); "
            "open('cwd.txt', 'w').write(os.getcwd()); sys.exit(7)"
        )
        command = [sys.executable, "-I", "-c", program, argument]
        result = run_crossfeed(["check", "one", "--", *command], env=self.env, cwd=working)
        self.assertEqual(result.returncode, 7)
        self.assertEqual(result.stdout, argument.encode("utf-8"))
        self.assertEqual(result.stderr, b"check stderr\r\n")
        self.assertEqual((working / "cwd.txt").read_text(), str(working.resolve()))
        self.assertFalse((working / "pwned").exists())
        self.assertEqual(load_crossfeed().read_ledger()[-1]["cmd"], Path(command[0]).name)

    def test_check_arguments_leave_no_secret_under_data_directory(self):
        self.write_records([self.job()])
        command = [sys.executable, "-I", "-c", "pass", "Bearer SECRET"]
        result = run_crossfeed(["check", "one", "--", *command], env=self.env)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(load_crossfeed().read_ledger()[-1]["cmd"], Path(sys.executable).name)
        for path in self.home.rglob("*"):
            if path.is_file():
                self.assertNotIn(b"SECRET", path.read_bytes(), str(path))

    def test_used_appends_verdict_for_done_job(self):
        self.write_records([self.job(status="failed"), self.job()])
        for verdict in ("yes", "partly", "no"):
            with self.subTest(verdict=verdict):
                result = run_crossfeed(["used", "one", verdict], env=self.env)
                self.assertEqual((result.returncode, result.stdout, result.stderr), (0, b"", b""))
                record = load_crossfeed().read_ledger()[-1]
                self.assertRegex(record["ts"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
                self.assertEqual(record, {"v": 1, "ts": record["ts"], "type": "use",
                                          "id": "one", "verdict": verdict})
        self.assertEqual(len(load_crossfeed().read_ledger()), 5)

    def test_used_rejects_unknown_and_unfinished_jobs(self):
        self.write_records([self.job(), self.job(status="failed"), self.check_record("unknown", "pass")])
        ledger = self.home / "ledger.jsonl"
        original = ledger.read_bytes()
        for job_id, error in (("unknown", b"crossfeed: unknown job: unknown\n"),
                              ("one", b"crossfeed: job one did not finish (status failed)\n")):
            with self.subTest(job=job_id):
                result = run_crossfeed(["used", job_id, "yes"], env=self.env)
                self.assertEqual((result.returncode, result.stdout, result.stderr), (2, b"", error))
                self.assertEqual(ledger.read_bytes(), original)

    def test_used_rejects_invalid_verdict(self):
        records = [self.job()]
        self.write_records(records)
        result = run_crossfeed(["used", "one", "maybe"], env=self.env)
        self.assertEqual(result.returncode, 2)
        self.assertEqual(result.stdout, b"")
        self.assertIn(b"invalid choice", result.stderr)
        self.assertEqual(load_crossfeed().read_ledger(), records)

    def test_completed_writes_and_checks_after_unfinished_jobs(self):
        records = [dict(self.job("late", status="timeout"), write=True), self.check_record("late", "pass"),
                   dict(self.job("one"), write=True), self.check_record("one", "fail"),
                   dict(self.job("two"), sandbox="workspace-write"), self.job("three"),
                   self.check_record("three", "pass")]
        report = self.fold(records)
        self.assertEqual(report["unfinished_checks"], {"checked": 1, "passed": 1})
        self.assertEqual(report["by_kind"]["task"], {"jobs": 4, "checked": 2, "passed": 1})
        self.assertEqual(report["writes"]["task"], {"done": 2, "checked": 1})
        text = load_crossfeed()._report_text(report, 7)
        self.assertIn("checks after unfinished jobs: 1/1", text)
        self.assertIn("completed write jobs with a check: task 1/2", text)

    def test_early_reset_starts_a_new_model_window_before_the_old_due_date(self):
        now = int(self.now.timestamp())
        old = {"read_at": now - 86400, "resets_at": now + 86400, "used_percent": 98}
        new = {"read_at": now - 30, "resets_at": now + 6 * 86400, "used_percent": 0}
        rows = [dict(self.job(), readings=[dict(r, limit="Claude Opus", source="usage") for r in (new, old)]),
                {"type": "stop", "ts": self.stamp, "readings": [
                    dict(new, limit="Claude 7-day", source="usage"),
                    dict(new, limit="Claude Opus", source="usage", read_at=1e308),
                    dict(new, limit="Claude Opus", source="usage", resets_at=1e308)]}]
        self.assertEqual(self.fold(rows)["weekly_limits"], {
            "Codex": [], "Claude 7-day": [new], "Claude Opus": [old, new]})

    def test_weekly_windows_use_read_time_and_consecutive_reset_times(self):
        now = int(self.now.timestamp())
        cutoff = now - 7 * 86400
        reset = now - 3600

        def sample(at, due, used):
            return {"limit": "Codex", "used_percent": used, "read_at": at, "resets_at": due, "source": "log"}

        last = sample(reset - 11160, reset, 40)
        current = sample(now - 120, now + 86400, 24)
        rows = [dict(self.job(), readings=[current, None, {}, dict(last, used_percent=True),
                                          sample(now, None, 99), sample(cutoff - 1, cutoff, 80),
                                          sample(now - 60, reset, 0)]),
                {"type": "stop", "ts": self.stamp, "readings": [last, sample(cutoff + 1, reset + 3600, 19)]},
                dict(self.job("old", ts=datetime.datetime.fromtimestamp(cutoff - 1, UTC).isoformat()),
                     readings=[sample(cutoff, reset + 7200, 10)]),
                {"type": "decision", "readings": [sample(now, now + 86400, 99)]},
                {"type": "job", "readings": 1}]
        report = self.fold(rows)
        self.assertEqual(report["weekly_limits"], {"Claude 7-day": [], "Codex": [
            {k: r[k] for k in ("used_percent", "resets_at", "read_at")} for r in (last, current)]})
        text = load_crossfeed()._report_text(report, 7).splitlines()
        self.assertEqual(text[1], "Codex weekly: 40% used, last read 3.1 h before the reset due " +
                         datetime.datetime.fromtimestamp(reset, UTC).strftime("%m-%d %H:%M UTC") +
                         "; 24% used, read 2 min ago, reset due " +
                         datetime.datetime.fromtimestamp(now + 86400, UTC).strftime("%m-%d %H:%M UTC"))
        self.assertEqual(text[2], "Claude 7-day: no reading")

    def test_first_check_wins(self):
        for verdicts, passed in ((("pass", "fail"), 1), (("fail", "pass"), 0)):
            with self.subTest(verdicts=verdicts):
                self.write_records([self.job(), *(self.check_record("one", verdict) for verdict in verdicts)])
                result = run_crossfeed(["report", "--json"], env=self.env)
                self.assertEqual(result.returncode, 0, result.stderr)
                report = json.loads(result.stdout)
                self.assertEqual(report["by_kind"]["task"], {"jobs": 1, "checked": 1, "passed": passed})

    def fold(self, records):
        return load_crossfeed().fold(records, self.now - datetime.timedelta(days=7))

    def test_first_check_skips_exit_127_before_pass(self):
        records = [self.job(), dict(self.check_record("one", "fail"), exit=127), self.check_record("one", "pass")]
        self.assertEqual(self.fold(records)["by_kind"]["task"], {"jobs": 1, "checked": 1, "passed": 1})

    def test_exit_126_alone_leaves_job_unchecked(self):
        report = self.fold([self.job(), dict(self.check_record("one", "fail"), exit=126)])
        self.assertEqual(report["by_kind"]["task"], {"jobs": 1, "checked": 0, "passed": 0})

    def test_lockout_is_deduplicated(self):
        reset_at = (self.now + datetime.timedelta(hours=1)).isoformat()
        for session in ("one", "two"):
            result = run_crossfeed(["lockout", "--reset-at", reset_at, "--session", session], env=self.env)
            self.assertEqual(result.returncode, 0, result.stderr)
        records = load_crossfeed().read_ledger()
        self.assertEqual(len(records), 1)
        self.assertEqual(set(records[0]), {"v", "type", "ts", "reset_at", "session"})
        self.assertEqual(records[0]["type"], "lockout")
        self.assertEqual(records[0]["reset_at"], reset_at)
        self.assertEqual(records[0]["session"], "one")
        for _ in range(2):
            result = run_crossfeed(["lockout", "--reset-at", "unknown"], env=self.env)
            self.assertEqual(result.returncode, 0, result.stderr)
        records = load_crossfeed().read_ledger()
        self.assertEqual(len(records), 3)
        self.assertIsNone(records[-1]["session"])
        report = load_crossfeed().fold(records, self.now - datetime.timedelta(days=1))
        self.assertEqual(report["lockouts"], 3)
        self.assertEqual(report["unknown_resets"], 2)

    def test_concurrent_lockouts_are_deduplicated(self):
        reset_at = (self.now + datetime.timedelta(hours=1)).isoformat()
        children = []
        try:
            for _ in range(8):
                children.append(subprocess.Popen(
                    [sys.executable, "-I", str(CROSSFEED), "lockout", "--reset-at", reset_at],
                    env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE))
            for child in children:
                stdout, stderr = child.communicate(timeout=10)
                self.assertEqual(child.returncode, 0, (stdout, stderr))
        finally:
            for child in children:
                if child.poll() is None:
                    child.kill()
                child.communicate()
        self.assertEqual(len(load_crossfeed().read_ledger()), 1)

    def sample_records(self):
        records = [self.job(str(index), tier="A" if index < 8 else "B", kind="task" if index < 8 else "review",
                            status="done" if index < 12 else "failed" if index == 12 else "timeout")
                   for index in range(14)]
        records[-1]["tokens"]["input"] = 250000
        records += [self.check_record(str(index), "pass" if index < 5 else "fail") for index in range(6)]
        records += [self.check_record("8", "pass"), self.check_record("9", "pass")]
        started = self.now - datetime.timedelta(hours=1)
        records.append({"v": 1, "type": "lockout", "ts": started.isoformat(),
                        "reset_at": (started + datetime.timedelta(minutes=52)).isoformat(), "session": "one"})
        return records

    def balance_records(self):
        records = self.sample_records()
        del records[0]["model"]  # A legacy record with neither a model nor a resume link.
        del records[0]["resume_of"]
        records[0]["cause"] = "limit"
        records[1].update(cause="limit", resume_of="0", model_source="resume")
        records[2].update(cause="account-week", model="gpt-6.2-astra", model_source="judgment")
        records[3].update(cause="account-week", resume_of="2", model="gpt-6.2-astra", model_source="resume")
        records[4].update(cause="codex-surplus", model="custom", model_source="flag")
        records[5].update(cause="codex-surplus", resume_of="4", model="custom", model_source="resume")
        records.extend([
            {"type": "stop", "ts": self.stamp, "resume_of": "0", "kind": "task", "tier": "B",
             "session": None, "reason": "Codex reported its limit", "codex_weekly": None},
            *({"type": "nudge", "ts": self.stamp, "session": "one", "kind": kind, "reasons": [], "calls": calls}
              for kind, calls in (("balance-on", None), ("balance-off", None), ("stretch", 12), ("stretch", 12))),
        ])
        return records

    def test_stretch_follow_through_and_first_checks_by_kind(self):
        def stamp(seconds):
            return (self.now + datetime.timedelta(seconds=seconds)).isoformat()
        records = []
        for session, offset, resume in [("zero", 0, None), ("ten", 600, None), ("late", 601, None),
                                        ("early", -1, None), ("resumed", 0, "prior"), (None, 0, None)]:
            records += [dict(self.job(str(session)), kind="review", session=session,
                             started=stamp(offset), ts=stamp(900), resume_of=resume),
                        {"type": "nudge", "kind": "stretch", "ts": self.stamp, "session": session}]
        records += [self.check_record("zero", "fail"), self.check_record("zero", "pass"),
                    self.check_record("ten", "pass"),
                    {"type": "nudge", "ts": self.stamp, "kind": "context", "tier": 300000}]
        self.write_records(records)
        result = run_crossfeed(["report"], env=self.env)
        self.assertIn(b"stretch reminders followed by a fresh Codex job from the same session within 10 minutes: 2 of 6", result.stdout)
        self.assertIn(b"review 1/2", result.stdout)
        self.assertIn(b"context 1", result.stdout)

    def test_report_text(self):
        self.write_records(self.balance_records())
        result = run_crossfeed(["report"], env=self.env)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.decode(),
                         "crossfeed report, last 7 days\n"
                         "Codex weekly: no reading\nClaude 7-day: no reading\n"
                         "lockouts: 1; locked: 0h52m; unknown resets: 0\n"
                         "subagent calls: 0; not eligible: 0; handed to Codex: 0 (run: 0); stayed on Claude: 0\n"
                         "agent starts: unavailable\n"
                         "breaker stops: unavailable\n"
                         "jobs: 14 (done 12, failed 1, limit 0, timeout 1, interrupted 0); codex tokens: 2900000; median: 6m05s\n"
                         "jobs by model: Codex default 10, custom 2, gpt-6.2-astra 2\n"
                         "launches stopped at the Codex stop: task 1, subagent 0, research 0, review 0\n"
                         "nudges: stretch 2, context 0\n"
                         "stretch reminders followed by a fresh Codex job from the same session within 10 minutes: 0 of 2\n"
                         "completed write jobs with a check: task 0/0, subagent 0/0, research 0/0, review 0/0\n"
                         "first-delivery checks: task 5/6, subagent 0/0, research 0/0, review 2/2; checks after unfinished jobs: 0/0\n"
                         "read job results used: task (yes 0, partly 0, no 0, not rated 8); "
                         "subagent (yes 0, partly 0, no 0, not rated 0); "
                         "research (yes 0, partly 0, no 0, not rated 0); "
                         "review (yes 0, partly 0, no 0, not rated 4)\n")

    def test_report_json_and_fold(self):
        records = self.balance_records()
        self.write_records(records)
        expected = {
            "lockouts": 1, "locked_s": 3120, "unknown_resets": 0, "jobs": 14,
            "by_status": {"done": 12, "failed": 1, "limit": 0, "timeout": 1, "interrupted": 0},
            "by_kind": {"task": {"jobs": 8, "checked": 6, "passed": 5},
                        "subagent": {"jobs": 0, "checked": 0, "passed": 0},
                        "research": {"jobs": 0, "checked": 0, "passed": 0},
                        "review": {"jobs": 6, "checked": 2, "passed": 2}},
            "tokens": 2900000, "median_wall_s": 365.0,
            "weekly_limits": {"Codex": [], "Claude 7-day": []},
            "writes": {kind: {"done": 0, "checked": 0} for kind in ("task", "subagent", "research", "review")},
            "unfinished_checks": {"checked": 0, "passed": 0},
            "by_model": {"Codex default": 10, "custom": 2, "gpt-6.2-astra": 2},
            "model_auto_since": {},
            "stops": {"task": 1, "subagent": 0, "research": 0, "review": 0}, "stretch_followed": 0,
            "nudges": {"stretch": 2, "context": 0},
            "spawns": None, "breaker": None, "admissions": {},
            "decisions": {"total": 0, "ineligible": 0, "handed_off": 0, "run": 0, "stayed": 0},
            "used": {kind: {"yes": 0, "partly": 0, "no": 0, "unrated": n}
                     for kind, n in [("task", 8), ("subagent", 0), ("research", 0), ("review", 4)]},
        }
        result = run_crossfeed(["report", "--json"], env=self.env)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), expected)
        original = json.dumps(records)
        self.assertEqual(load_crossfeed().fold(records, self.now - datetime.timedelta(days=7)), expected)
        self.assertEqual(json.dumps(records), original)

    def test_report_empty_ledger(self):
        for exists in (False, True):
            with self.subTest(exists=exists):
                if exists:
                    (self.home / "ledger.jsonl").touch()
                result = run_crossfeed(["report"], env=self.env)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout.decode(),
                                 "crossfeed report, last 7 days\n"
                                 "Codex weekly: no reading\nClaude 7-day: no reading\n"
                                 "lockouts: 0; locked: 0h00m; unknown resets: 0\n"
                                 "subagent calls: 0; not eligible: 0; handed to Codex: 0 (run: 0); stayed on Claude: 0\n"
                                 "agent starts: unavailable\n"
                                 "breaker stops: unavailable\n"
                                 "jobs: 0 (done 0, failed 0, limit 0, timeout 0, interrupted 0); codex tokens: 0; median: n/a\n"
                                 "jobs by model: none\n"
                                 "launches stopped at the Codex stop: task 0, subagent 0, research 0, review 0\n"
                                 "nudges: stretch 0, context 0\n"
                                 "stretch reminders followed by a fresh Codex job from the same session within 10 minutes: 0 of 0\n"
                                 "completed write jobs with a check: task 0/0, subagent 0/0, research 0/0, review 0/0\n"
                                 "first-delivery checks: task 0/0, subagent 0/0, research 0/0, review 0/0; checks after unfinished jobs: 0/0\n"
                                 "read job results used: task (yes 0, partly 0, no 0, not rated 0); "
                                 "subagent (yes 0, partly 0, no 0, not rated 0); "
                                 "research (yes 0, partly 0, no 0, not rated 0); "
                                 "review (yes 0, partly 0, no 0, not rated 0)\n")

    def test_report_counts_background_events_by_origin_and_outcome(self):
        old = (self.now - datetime.timedelta(days=8)).isoformat()
        self.write_records([
            {"type": "spawn", "origin": "fork", "outcome": "started", "ts": old},
            {"type": "spawn", "origin": "agent-tool", "outcome": "started", "ts": self.stamp},
            {"type": "spawn", "origin": "agent-tool", "outcome": "unconfirmed", "ts": self.stamp},
            {"type": "spawn", "origin": "workflow", "outcome": "refused", "ts": self.stamp},
            {"type": "spawn", "origin": [], "outcome": "refused", "ts": self.stamp},
            {"type": "breaker", "task_id": "job", "outcome": "stopped", "ts": self.stamp},
            {"type": "breaker", "task_id": "agent", "outcome": "denied", "ts": self.stamp},
        ])
        result = run_crossfeed(["report", "--json"], env=self.env)
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual(report["spawns"], {
            "agent-tool": {"started": 1, "refused": 0, "unconfirmed": 1},
            "workflow": {"started": 0, "refused": 1, "unconfirmed": 0},
        })
        self.assertEqual(report["breaker"], {"stopped": 1, "denied": 1, "error": 0})
        text = run_crossfeed(["report"], env=self.env).stdout.decode()
        self.assertIn("agent starts: agent-tool (started 1, refused 0, unconfirmed 1), "
                      "workflow (started 0, refused 1, unconfirmed 0)\n", text)
        self.assertIn("breaker stops: 1 stopped, 1 denied, 0 errors\n", text)

    def test_report_distinguishes_older_events_from_legacy_ledger(self):
        old = (self.now - datetime.timedelta(days=8)).isoformat()
        self.write_records([{"type": "spawn", "origin": "fork", "outcome": "started", "ts": old}])
        result = run_crossfeed(["report", "--json"], env=self.env)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["spawns"], {})

    def test_report_used_counts_read_roles_in_legacy_and_current_rows(self):
        newer_read, newer_write = self.job("new-read"), self.job("new-write")
        for new in (newer_read, newer_write):
            del new["sandbox"]
        self.write_records([
            dict(newer_read, write=False), dict(newer_write, write=True),
            self.job("old-read"), dict(self.job("old-write"), sandbox="workspace-write"),
            *({"type": "use", "id": job, "verdict": verdict, "ts": self.stamp}
              for job, verdict in (("old-read", "yes"), ("new-read", "partly"), ("old-write", "no"), ("new-write", "no"))),
        ])
        result = run_crossfeed(["report", "--json"], env=self.env)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["used"]["task"], {"yes": 1, "partly": 1, "no": 0, "unrated": 0})

    def token_job(self, job_id, thread, total, resume_of=None, **kwargs):
        return dict(self.job(job_id, tokens={"input": total, "output": 0}, **kwargs),
                    codex_thread=thread, resume_of=resume_of)

    def test_resume_counts_only_thread_growth(self):
        records = [self.token_job("a", "t", 110), self.token_job("b", "t", 165, resume_of="a")]
        self.assertEqual(self.fold(records)["tokens"], 165)

    def test_interruption_does_not_reset_thread_total(self):
        records = [self.token_job("a", "t", 110),
                   self.token_job("b", "t", 0, resume_of="a", status="interrupted"),
                   self.token_job("c", "t", 180, resume_of="b")]
        self.assertEqual(self.fold(records)["tokens"], 180)

    def test_resume_subtracts_tokens_before_cutoff(self):
        old = (self.now - datetime.timedelta(days=8)).isoformat()
        records = [self.token_job("a", "t", 110, ts=old), self.token_job("b", "t", 165, resume_of="a")]
        self.assertEqual(self.fold(records)["tokens"], 55)

    def test_resume_from_older_job_uses_thread_maximum(self):
        records = [self.token_job("a", "t", 110), self.token_job("b", "t", 150, resume_of="a"),
                   self.token_job("c", "t", 220, resume_of="a")]
        self.assertEqual(self.fold(records)["tokens"], 220)

    def test_interleaved_threads_count_separately(self):
        records = [self.token_job("a", "first", 100), self.token_job("b", "second", 50),
                   self.token_job("c", "first", 130, resume_of="a"), self.token_job("d", "second", 90, resume_of="b")]
        self.assertEqual(self.fold(records)["tokens"], 220)

    def test_jobs_without_threads_count_independently(self):
        records = [self.token_job("a", None, 100), self.token_job("b", None, 50)]
        self.assertEqual(self.fold(records)["tokens"], 150)

    def handoff(self, seconds=0, session="session-one", brief_file="saved.md"):
        return {"type": "decision", "ts": (self.now + datetime.timedelta(seconds=seconds)).isoformat(),
                "eligible": True, "handed_off": True, "session": session, "brief_file": brief_file}

    def handoff_job(self, job_id="one", seconds=44, kind="subagent", brief_file="edited.md", **kwargs):
        start = self.now + datetime.timedelta(seconds=seconds)
        return dict(self.job(job_id, kind=kind, ts=(start + datetime.timedelta(seconds=60)).isoformat()),
                    started=start.isoformat(), brief_file=brief_file, **kwargs)

    def test_handoff_counts_an_edited_brief(self):
        report = self.fold([self.handoff(), self.handoff_job()])
        self.assertEqual(report["decisions"]["run"], 1)

    def test_handoff_needs_no_brief_path(self):
        report = self.fold([self.handoff(brief_file=None), self.handoff_job(brief_file=None)])
        self.assertEqual(report["decisions"]["run"], 1)

    def test_one_job_counts_for_only_one_handoff(self):
        report = self.fold([self.handoff(), self.handoff(2), self.handoff_job()])
        self.assertEqual(report["decisions"]["run"], 1)

    def test_two_jobs_count_for_two_handoffs(self):
        records = [self.handoff(), self.handoff(2), self.handoff_job("one", 30), self.handoff_job("two", 40)]
        self.assertEqual(self.fold(records)["decisions"]["run"], 2)

    def test_handoffs_match_in_time_order_without_a_deadline(self):
        records = [self.handoff(60), self.handoff(), self.handoff_job("late", 3600), self.handoff_job("early", 30)]
        self.assertEqual(self.fold(records)["decisions"]["run"], 2)

    def test_unanswered_handoff_before_cutoff_does_not_take_a_later_job(self):
        records = [self.handoff(-8 * 86400), self.handoff(), self.handoff_job()]
        self.assertEqual(self.fold(records)["decisions"], {
            "total": 1, "ineligible": 0, "handed_off": 1, "run": 1, "stayed": 0})

    def test_handoff_requires_a_fresh_subagent_in_the_same_session(self):
        for fields in ({"kind": "task"}, {"seconds": -5}, {"resume_of": "prior"}, {"session": "other"}):
            with self.subTest(**fields):
                report = self.fold([self.handoff(), self.handoff_job(**fields)])
                self.assertEqual(report["decisions"]["run"], 0)

    def test_handoff_without_session_cannot_match(self):
        for session in ("session-one", None):
            with self.subTest(session=session):
                report = self.fold([self.handoff(session=None), self.handoff_job(session=session)])
                self.assertEqual(report["decisions"]["run"], 0)

    def test_matching_brief_does_not_count_other_job_kinds(self):
        for kind in ("task", "research", "review"):
            with self.subTest(kind=kind):
                report = self.fold([self.handoff(), self.handoff_job(kind=kind, brief_file="saved.md")])
                self.assertEqual(report["decisions"]["run"], 0)

    def test_report_decisions_and_used(self):
        old = (self.now - datetime.timedelta(days=8)).isoformat()
        decision = {"type": "decision", "ts": self.stamp, "eligible": True, "handed_off": True}
        self.write_records([
            self.handoff(-60),
            dict(decision, brief_file="missing.md"),
            dict(decision, brief_file=""),
            dict(decision, brief_file=[]),
            dict(decision, eligible=False, handed_off=False, brief_file="old.md"),
            dict(decision, handed_off=False, brief_file="old.md"),
            dict(decision, ts=old),
            dict(decision, ts="invalid"),
            dict(decision, eligible=1),
            dict(decision, handed_off="true"),
            dict(decision, eligible=False, handed_off=True),
            {"type": "decision", "ts": self.stamp, "handed_off": False},
            self.job("old", status="failed", ts=old),
            dict(self.job("revision"), brief_file=""),
            {"type": "job", "brief_file": "missing.md", "status": "done"},
            self.job("accepted"), self.job("declined"), self.job("unrated"),
            self.job("old-done", ts=old),
            dict(self.job("write"), sandbox="workspace-write"), self.job("failed", kind="subagent", status="failed"),
            dict(self.job("running"), status="running"),
            {"type": "use", "id": "revision", "verdict": "no", "ts": self.stamp},
            {"type": "use", "id": "revision", "verdict": "partly", "ts": old},
            {"type": "use", "id": "revision", "verdict": "invalid", "ts": self.stamp},
            {"type": "use", "id": "declined", "verdict": "no", "ts": self.stamp},
            *({"type": "use", "id": job_id, "verdict": "yes", "ts": self.stamp}
              for job_id in ("accepted", "write", "failed", "running", "old-done")),
        ])
        result = run_crossfeed(["report", "--json"], env=self.env)
        self.assertEqual(result.returncode, 0, result.stderr)
        summary = json.loads(result.stdout)
        self.assertEqual(summary["decisions"], {"total": 6, "ineligible": 1, "handed_off": 4, "run": 1, "stayed": 1})
        self.assertEqual(summary["used"]["task"], {"yes": 1, "partly": 1, "no": 1, "unrated": 1})
        result = run_crossfeed(["report"], env=self.env)
        self.assertEqual(result.returncode, 0, result.stderr)
        lines = result.stdout.decode().splitlines()
        self.assertEqual(lines[4:5], [
            "subagent calls: 6; not eligible: 1; handed to Codex: 4 (run: 1); stayed on Claude: 1",
        ])
        self.assertEqual(lines[-2:], [
            "first-delivery checks: task 0/0, subagent 0/0, research 0/0, review 0/0; checks after unfinished jobs: 0/0",
            "read job results used: task (yes 1, partly 1, no 1, not rated 1); "
            "subagent (yes 0, partly 0, no 0, not rated 0); "
            "research (yes 0, partly 0, no 0, not rated 0); "
            "review (yes 0, partly 0, no 0, not rated 0)",
        ])

    def test_report_counts_interrupted_after_timeout(self):
        self.write_records([self.job(status="interrupted")])
        result = run_crossfeed(["report", "--json"], env=self.env)
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual(report["jobs"], 1)
        self.assertEqual(report["by_status"], {"done": 0, "failed": 0, "limit": 0, "timeout": 0, "interrupted": 1})
        result = run_crossfeed(["report"], env=self.env)
        self.assertIn(b"timeout 0, interrupted 1)", result.stdout)

    def test_report_ignores_records_older_than_days(self):
        old = (self.now - datetime.timedelta(days=8)).isoformat()
        recent = (self.now - datetime.timedelta(days=2)).isoformat()
        self.write_records([
            self.job("old", ts=old), self.job("recent", ts=recent), self.job("today"),
            self.check_record("old", "pass"),
            {"type": "lockout", "ts": old, "reset_at": "unknown", "session": None},
            {"type": "stop", "ts": old}, {"type": "nudge", "ts": old, "kind": "stretch"},
        ])
        for days, count in ((7, 2), (1, 1)):
            with self.subTest(days=days):
                result = run_crossfeed(["report", "--days", str(days), "--json"], env=self.env)
                self.assertEqual(result.returncode, 0, result.stderr)
                report = json.loads(result.stdout)
                self.assertEqual(report["jobs"], count)
                self.assertEqual(report["by_kind"]["task"]["checked"], 0)
                self.assertEqual(report["lockouts"], 0)
                self.assertEqual(sum(report["stops"].values()), 0)
                self.assertEqual(report["nudges"]["stretch"], 0)

    def test_fold_includes_exact_cutoff_and_uses_first_ledger_check(self):
        since = self.now - datetime.timedelta(days=7)
        earlier = since - datetime.timedelta(seconds=1)
        records = [self.job(ts=since.isoformat()), self.job("old", ts=earlier.isoformat()),
                   self.check_record("one", "fail", ts=earlier.isoformat()), self.check_record("one", "pass")]
        report = load_crossfeed().fold(records, since)
        self.assertEqual(report["jobs"], 1)
        self.assertEqual(report["by_kind"]["task"], {"jobs": 1, "checked": 1, "passed": 0})

    def test_locked_time_never_negative(self):
        records = [{"type": "lockout", "ts": self.stamp,
                    "reset_at": (self.now - datetime.timedelta(seconds=10)).isoformat()}]
        report = load_crossfeed().fold(records, self.now - datetime.timedelta(days=1))
        self.assertEqual(report["lockouts"], 1)
        self.assertEqual(report["locked_s"], 0)

    def test_fold_handles_empty_and_malformed_records(self):
        records = [None, [], {}, {"type": "future", "ts": self.stamp},
                   {"type": "job", "ts": "not-a-date"}, self.job(wall_s=0,
                   tokens={"input": 0, "cached": 100, "output": 0, "reasoning": 20})]
        report = load_crossfeed().fold(records, self.now - datetime.timedelta(days=1))
        self.assertEqual(report["jobs"], 1)
        self.assertEqual(report["tokens"], 0)
        self.assertEqual(report["median_wall_s"], 0)

    def test_median_for_even_job_count(self):
        report = load_crossfeed().fold([self.job("a", wall_s=10), self.job("b", wall_s=21)], self.now)
        self.assertEqual(report["median_wall_s"], 15.5)

    def test_invalid_reset_and_days_are_usage_errors(self):
        for value in ("", "not-a-date"):
            result = run_crossfeed(["lockout", "--reset-at", value], env=self.env)
            self.assertEqual(result.returncode, 2)
        for value in ("0", "-1", "nan"):
            result = run_crossfeed(["report", "--days", value], env=self.env)
            self.assertEqual(result.returncode, 2)
        self.assertEqual(load_crossfeed().read_ledger(), [])
