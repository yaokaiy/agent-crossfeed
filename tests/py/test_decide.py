import contextlib
import datetime
import io
import json
import os
import random
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

from helpers import CROSSFEED, CrossfeedCase, load_crossfeed, run_crossfeed


REQUEST = {"contract": 1, "provider": "claude", "host": "orca", "brief": "implement with pytest"}
NOW = datetime.datetime(2030, 1, 1, tzinfo=datetime.timezone.utc).timestamp()


class ContractTests(CrossfeedCase):
    def test_invalid_input_neither_probes_nor_records(self):
        pid = self.root / "codex.pid"
        log = self.root / "claude.log"
        env = dict(self.env, FAKE_CODEX_APPSERVER_PIDFILE=str(pid), FAKE_CLAUDE_LOG=str(log))
        invalid = [b"", b" \r\n", b"null", b"{}", b"[]", b"{", b"\xff"]
        for field in REQUEST:
            invalid.append(json.dumps({k: v for k, v in REQUEST.items() if k != field}).encode())
        for field, values in {
            "contract": [2, True, "1"], "host": ["", "x" * 65, None], "provider": ["other", []],
            "brief": [False, ""], "description": [None], "kind": ["subagent", {}], "stakes": [None, 5],
            "model": [0], "effort": [[]], "session": [{}], "claudeFallbackModel": [True],
            "movable": [1], "background": [None], "codexStopPercent": [True, 0, -1, 100.01, float("nan")],
            "shedPercent": ["85", None, float("inf"), 101],
        }.items():
            invalid.extend(json.dumps(dict(REQUEST, **{field: v})).encode() for v in values)
        for raw in invalid:
            with self.subTest(raw=raw):
                result = run_crossfeed(["decide"], raw, env)
                self.assertEqual(result.returncode, 0, result.stderr)
                answer = json.loads(result.stdout)
                self.assertEqual(set(answer), {"contract", "error"})
                self.assertEqual(answer["contract"], 1)
                self.assertTrue(answer["error"])
        self.assertFalse(pid.exists() or log.exists())
        self.assertEqual(list(self.home.iterdir()), [])

    def test_unreadable_stdin(self):
        result = subprocess.run([sys.executable, "-I", str(CROSSFEED), "decide"], capture_output=True,
                                preexec_fn=lambda: os.close(0), env=self.env, timeout=10)
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertTrue(json.loads(result.stdout)["error"])
        self.assertEqual(list(self.home.iterdir()), [])

    def test_bom_crlf_unicode_and_unknown_fields(self):
        request = dict(REQUEST, host="检" * 64, session="🦉", description="设计", brief="检查",
                       model="opus", effort="max", codexStopPercent=0.1, shedPercent=100,
                       codex={"g": 0}, claude={"modelBucket": {"state": "full"}})
        raw = ("\ufeff" + json.dumps(request, ensure_ascii=False, indent=2).replace("\n", "\r\n")).encode()
        result = run_crossfeed(["decide"], raw, self.env)
        self.assertEqual(result.returncode, 0, result.stderr)
        answer = json.loads(result.stdout)
        self.assertEqual(set(answer), {"contract", "provider", "action", "until", "model", "effort", "tier",
                                       "fitReason", "reason", "claude", "codex"})
        self.assertEqual((answer["action"], answer["model"], answer["effort"]), ("run", "opus", "max"))
        row, = load_crossfeed().read_ledger()
        self.assertEqual((row["host"], row["session"]), (request["host"], request["session"]))


def window(used, reset=None, minutes=300):
    return {"usedPercent": used, "resetsAt": reset, "windowDurationMins": minutes}


class DecisionTests(CrossfeedCase):
    def setUp(self):
        super().setUp()
        self.cf = load_crossfeed()
        self.fixture = self.root / "usage.txt"
        os.environ["FAKE_CLAUDE_STDOUT"] = str(self.fixture)
        self.fixture.write_text("Current session: 10% used")
        clock = patch.object(self.cf.time, "time", return_value=NOW)
        self.clock = clock.start()
        self.addCleanup(clock.stop)

    def decide(self, **fields):
        stdin = io.TextIOWrapper(io.BytesIO(json.dumps(dict(REQUEST, **fields)).encode()))
        output = io.StringIO()
        with patch.object(sys, "stdin", stdin), contextlib.redirect_stdout(output):
            self.assertEqual(self.cf.main(["decide"]), 0)
        return json.loads(output.getvalue())

    def quota(self, primary, secondary=None, flag=None):
        os.environ["FAKE_CODEX_RATE_LIMITS"] = json.dumps(
            {"primary": primary, "secondary": secondary, "rateLimitReachedType": flag})

    def usage(self, *lines):
        self.fixture.write_text("\n".join(lines), encoding="utf-8")
        (self.home / "claude-usage.json").unlink(missing_ok=True)

    def test_claude_routes_before_blocks_and_uses_only_codex_table(self):
        self.usage("Current session: 100% used", "Current week (Opus): 100% used · resets soon")
        answer = self.decide(movable=True, model="opus", effort="max")
        self.assertEqual((answer["action"], answer["provider"], answer["model"], answer["effort"], answer["until"]),
                         ("route", "codex", "gpt-6.2-astra", "high", None))
        answer = self.decide(movable=True, brief="investigate", stakes="important")
        self.assertEqual((answer["tier"], answer["model"], answer["effort"]), ("B", "gpt-6.2-astra", "xhigh"))

    def test_claude_defers_until_latest_active_block(self):
        self.usage("Current session: 85% used · resets 1am (UTC)",
                   "Current week (Opus): 100% used · resets unknown",
                   "Current week (all models): 30% used · resets 2am (UTC)")
        answer = self.decide(model="opus", effort="max")
        self.assertEqual((answer["action"], answer["provider"], answer["until"], answer["model"], answer["effort"]),
                         ("defer", "claude", (NOW + 7200) * 1000, "opus", "max"))
        self.assertEqual(answer["claude"]["modelBucket"],
                         {"family": "opus", "state": "full", "percentUsed": 100, "resetsAt": (NOW + 7200) * 1000})
        self.assertEqual(self.decide(background=False, model="opus")["action"], "defer")

    def test_claude_runs_with_planned_settings_when_unblocked(self):
        self.usage("Current session: 85% used", "Current week (Opus): 100% used · resets unknown")
        answer = self.decide(background=False, model="other", effort="low")
        self.assertEqual((answer["action"], answer["provider"], answer["model"], answer["effort"], answer["until"]),
                         ("run", "claude", "other", "low", None))
        self.assertEqual(self.decide(shedPercent=86)["action"], "run")

    def test_codex_routes_to_fallback_clearing_effort(self):
        self.quota(window(90))
        self.usage("Current week (Opus): 100% used · resets unknown")
        answer = self.decide(provider="codex", movable=True, model="opus", claudeFallbackModel="sonnet", effort="max")
        self.assertEqual((answer["action"], answer["provider"], answer["model"], answer["effort"], answer["until"]),
                         ("route", "claude", "sonnet", None, None))

    def test_codex_defers_until_latest_stopping_window(self):
        self.quota(window(90, NOW + 100), window(100, NOW + 200, 10080))
        answer = self.decide(provider="codex")
        self.assertEqual((answer["action"], answer["provider"], answer["model"], answer["effort"], answer["until"]),
                         ("defer", "codex", None, None, (NOW + 200) * 1000))
        self.quota(window(90, NOW + 100), window(50, NOW + 300, 10080))
        answer = self.decide(provider="codex", model="planned", effort="max")
        self.assertEqual((answer["until"], answer["model"], answer["effort"]), ((NOW + 100) * 1000, "planned", "max"))

    def test_codex_choices_keep_contract_one_fields(self):
        for provider, action in (("codex", "run"), ("claude", "route")):
            with self.subTest(provider=provider):
                answer = self.decide(provider=provider, movable=True)
                self.assertEqual((answer["contract"], answer["provider"], answer["action"]), (1, "codex", action))
                self.assertEqual(set(answer), {"contract", "provider", "action", "until", "model", "effort",
                                               "tier", "fitReason", "reason", "claude", "codex"})

    def test_codex_runs_with_independent_model_and_effort_defaults(self):
        for supplied, expected in [({}, ("gpt-6.2-astra", "xhigh")), ({"model": "mine"}, ("mine", "xhigh")),
                                   ({"effort": "low"}, ("gpt-6.2-astra", "low"))]:
            with self.subTest(supplied=supplied):
                answer = self.decide(provider="codex", kind="review", stakes="important", **supplied)
                self.assertEqual((answer["action"], answer["provider"], answer["until"]), ("run", "codex", None))
                self.assertEqual((answer["model"], answer["effort"]), expected)

    def test_codex_table_judges_tier_b_and_c_without_a_kind(self):
        for brief, expected in [("implement with pytest", ("B", "gpt-6.2-astra")), ("investigate", ("B", "gpt-6.2-astra")),
                                ("design the layout", ("C", "gpt-6.2-astra"))]:
            with self.subTest(brief=brief):
                answer = self.decide(provider="codex", brief=brief)
                self.assertEqual((answer["action"], answer["tier"], answer["model"], answer["effort"]),
                                 ("run",) + expected + ("high",))

    def test_earliest_retry_among_eligible_providers(self):
        self.usage("Current week (Opus): 100% used · resets 1am (UTC)")
        for other, expected in [(100, 100), (7200, 3600)]:
            self.quota(window(90, NOW + other))
            for provider in ("codex", "claude"):
                with self.subTest(other=other, provider=provider):
                    answer = self.decide(provider=provider, movable=True, model="opus", claudeFallbackModel="opus")
                    self.assertEqual((answer["action"], answer["until"]), ("defer", (NOW + expected) * 1000))
        self.quota(window(90, NOW + 1))
        for fields in [{"movable": False}, {"movable": True, "brief": "design"}]:
            self.assertEqual(self.decide(model="opus", **fields)["until"], (NOW + 3600) * 1000)

    def test_unknown_retry_does_not_hide_other_providers_known_retry(self):
        self.usage("Current session: 90% used", "Current week (Opus): 100% used · resets 2am (UTC)")
        self.quota(window(90, NOW + 100))
        answer = self.decide(movable=True, model="opus")
        self.assertEqual(answer["until"], (NOW + 100) * 1000)
        self.assertIsNone(self.decide(model="opus")["until"])
        self.usage("Current session: 90% used · resets 1am (UTC)")
        for limits in [(window(90, NOW + 100), None, "primary"), (window(90), window(100, NOW + 50, 10080), None)]:
            self.quota(*limits)
            self.assertIsNone(self.decide(provider="codex")["until"])
            self.assertEqual(self.decide(provider="codex", movable=True)["until"], (NOW + 3600) * 1000)
        self.usage("Current session: 90% used")
        self.assertIsNone(self.decide(provider="codex", movable=True)["until"])

    def test_model_table_error_preserves_planned_fields_and_decision_order(self):
        os.environ["FAKE_CODEX_MODEL_PAGES"] = json.dumps([
            {"data": [{"model": "other", "hidden": False}], "nextCursor": None}])
        reason = "the Codex CLI lists no Astra model (listed: other); set CROSSFEED_JUDGMENT_MODEL to one of them"
        for provider, action, model, effort in [("claude", "run", "opus", "max"), ("codex", "run", None, None),
                                               ("codex", "run", None, "max")]:
            answer = self.decide(provider=provider, model=model, effort=effort, movable=True)
            self.assertEqual((answer["action"], answer["model"], answer["effort"]), (action, model, effort))
            self.assertEqual(answer["reason"], reason)
        self.usage("Current session: 100% used")
        answer = self.decide(movable=True)
        self.assertEqual((answer["action"], answer["model"], answer["effort"]), ("defer", None, None))
        self.assertTrue(answer["reason"].endswith(reason))

    def test_probe_failures_use_only_available_facts(self):
        os.environ["FAKE_CODEX_APPSERVER"] = "error"
        self.usage("unrecognized")
        for provider in ("codex", "claude"):
            answer = self.decide(provider=provider, movable=True)
            self.assertEqual((answer["action"], answer["provider"]), ("run", provider))
            self.assertEqual(answer["codex"], dict(status="unavailable", g=None, stopped=False, stopReason=None,
                                                   weeklyPercent=None, readAt=None, problem=answer["codex"]["problem"]))
            self.assertTrue(answer["codex"]["problem"])
            for field in ("fiveHour", "sevenDay"):
                self.assertEqual(answer["claude"][field]["status"], "unavailable")
                self.assertTrue(answer["claude"][field]["problem"])
            self.assertIsNone(answer["claude"]["modelBucket"])
        # A start that Claude blocks moves to Codex when Codex is not stopped, as `run` proceeds without a reading.
        self.usage("Current session: 100% used")
        answer = self.decide(movable=True)
        self.assertEqual((answer["action"], answer["provider"]), ("route", "codex"))
        self.assertEqual(self.decide()["action"], "defer")

    def test_stale_quota_adapter_uses_log_age_and_reset_seconds(self):
        os.environ["FAKE_CODEX_APPSERVER"] = "error"
        sessions = Path(os.environ["CODEX_HOME"]) / "sessions"
        sessions.mkdir(parents=True)
        path = sessions / "rollout-test.jsonl"
        path.write_text(json.dumps({"rate_limits": {"primary": window(90, NOW + 300),
                                                    "secondary": window(77, NOW - 1, 10080)}}))
        os.utime(path, (NOW - 901, NOW - 901))
        answer = self.decide(provider="codex")
        codex = answer["codex"]
        self.assertEqual((codex["status"], codex["readAt"], codex["weeklyPercent"], codex["g"], codex["stopped"]),
                         ("read", (NOW - 901) * 1000, 77, None, True))
        self.assertEqual(answer["until"], (NOW + 300) * 1000)
        reset = NOW + 302400
        self.assertEqual(self.cf._window_stop({"minutes": 10080, "resets_at": reset}, 85, NOW), 92.5)
        self.assertEqual(self.cf._codex_stop({"minutes": 10080, "resetsAt": reset * 1000}, 85, NOW * 1000), 92.5)

    def test_reading_dated_ahead_counts_as_now_up_to_five_minutes(self):
        os.environ["FAKE_CODEX_APPSERVER"] = "error"
        sessions = Path(os.environ["CODEX_HOME"]) / "sessions"
        sessions.mkdir(parents=True)
        path = sessions / "rollout-test.jsonl"
        path.write_text(json.dumps({"rate_limits": {"primary": window(10, NOW + 3600)}}))
        os.utime(path, (NOW + 120, NOW + 120))
        codex = self.decide(movable=True)["codex"]
        self.assertEqual((codex["status"], codex["readAt"], codex["g"]), ("read", NOW * 1000, 1))
        os.utime(path, (NOW + 600, NOW + 600))
        answer = self.decide(movable=True)
        self.assertEqual((answer["action"], answer["provider"]), ("run", "claude"))
        self.assertEqual({k: answer["codex"][k] for k in ("status", "g", "stopped", "weeklyPercent", "readAt")},
                         {"status": "unavailable", "g": None, "stopped": False, "weeklyPercent": None, "readAt": None})
        self.assertIn("ahead", answer["codex"]["problem"])

    def test_family_bucket_uses_the_last_line_like_the_plugin(self):
        first, last = "Current week (Opus): 35% used · resets unknown", "Current week (Opus only): 100% used · resets unknown"
        self.usage(first, last)
        answer = self.decide(model="opus")
        self.assertEqual((answer["action"], answer["claude"]["modelBucket"]["state"]), ("defer", "full"))
        self.usage(last, first)
        answer = self.decide(model="opus")
        self.assertEqual((answer["action"], answer["claude"]["modelBucket"]["state"]), ("run", "ok"))

    def test_weekly_stop_lifts_at_the_first_minute_the_guard_passes(self):
        # Half a day into a week the line is 86.07; at 87% used it passes the use 10.4 hours later, not at the reset.
        reset = NOW + 561600
        self.quota(window(87, reset, 10080))
        answer = self.decide(provider="codex", model="m", effort="low")
        self.assertEqual((answer["action"], answer["until"]), ("defer", (NOW + 625 * 60) * 1000))
        week = [{"minutes": 10080, "used_percent": 87, "resets_at": reset}]
        self.assertIsNotNone(self.cf._stopping_windows(week, False, 85, NOW + 624 * 60)[0])
        self.assertIsNone(self.cf._stopping_windows(week, False, 85, NOW + 625 * 60)[0])
        # A 5-hour stop alongside it lifts at its reset; the provider waits for the later of the two.
        self.quota(window(95, NOW + 100), window(87, reset, 10080))
        self.assertEqual(self.decide(provider="codex")["until"], (NOW + 625 * 60) * 1000)
        # At 100% or more the line never passes the use before the reset.
        self.quota(window(100, reset, 10080))
        self.assertEqual(self.decide(provider="codex")["until"], reset * 1000)

    def test_a_retry_at_until_is_not_deferred_by_codex(self):
        # The Claude block has no known reset, so a movable start's `until` is Codex's.
        self.quota(window(87, NOW + 561600, 10080))
        for fields, action in [({"provider": "codex"}, "run"), ({"movable": True, "model": "opus"}, "route")]:
            with self.subTest(fields=fields):
                self.clock.return_value = NOW
                self.usage("Current week (Opus): 100% used · resets unknown")
                until = self.decide(**fields)["until"] / 1000
                self.clock.return_value = until - 60
                answer = self.decide(**fields)
                self.assertEqual((answer["action"], answer["until"]), ("defer", until * 1000))
                self.clock.return_value = until
                answer = self.decide(**fields)
                self.assertEqual((answer["action"], answer["provider"]), (action, "codex"))

    def test_first_pass_is_the_first_whole_minute_before_the_end(self):
        minute = self.cf.MINUTE_MS
        self.assertIsNone(self.cf._first_pass(lambda t: True, 0, None))
        self.assertEqual(self.cf._first_pass(lambda t: True, 5, 5 + minute), 5 + minute)
        self.assertEqual(self.cf._first_pass(lambda t: True, 5, 6 + minute), 5 + minute)
        self.assertEqual(self.cf._first_pass(lambda t: False, 5, 5.5 + 9 * minute), 5.5 + 9 * minute)
        for lift in range(1, 40 * minute, 7919):
            for end in (lift, lift + 1, 40 * minute):
                expected = next((k * minute for k in range(1, 41) if lift <= k * minute < end), end)
                self.assertEqual(self.cf._first_pass(lambda t: t >= lift, 0, end), expected, (lift, end))

    def test_codex_retry_matches_the_guard_on_random_readings(self):
        rng = random.Random(20261209)
        minute = self.cf.MINUTE_MS
        for case in range(400):
            now_s = NOW + rng.random()
            stop = rng.choice([85, 50, 99.5, 99.99, 100])
            windows = []
            for _ in range(rng.choice([1, 2])):
                minutes = rng.choice([300, 1440, 10080])
                reset = rng.choice([None, now_s + rng.uniform(1, minutes * 60), now_s + rng.randint(1, minutes * 60),
                                    now_s - 1])
                windows.append({"minutes": minutes, "used_percent": rng.choice([0, 50, 86, 87.5, 90, 95, 99.9, 100, 104]),
                                "resets_at": reset})
            quota = {"source": "app-server", "age_s": rng.choice([0, 100, 899, 901]), "windows": windows,
                     "limit_reached": rng.random() < 0.1, "error": None, "app_server_error": None}
            codex, retry = self.cf._codex_admission(quota, stop, now_s)
            now = int(now_s * 1000)

            def runs(t):
                return self.cf._quota_stop(quota, stop, t / 1000)["reason"] is None

            if retry is None:
                continue
            with self.subTest(case=case):
                self.assertTrue(codex["stopped"])
                self.assertFalse(runs(now))
                self.assertTrue(retry > now)
                self.assertTrue(runs(retry))
                if (retry - now) % minute == 0:
                    # A minute found by the search: the guard fails a minute earlier.
                    if retry - minute > now:
                        self.assertFalse(runs(retry - minute))
                else:
                    # A reset off the grid: no minute before it passes.
                    self.assertFalse(runs(now + int(-((now - retry) // minute) - 1) * minute))
                span = int(-((now - retry) // minute)) + 60
                for k in rng.sample(range(1, span + 1), 30):
                    self.assertEqual(runs(now + k * minute), now + k * minute >= retry, k)

    def test_a_blocked_movable_claude_start_moves_when_codex_opens(self):
        # Codex opens while `g` is still zero (a stop near 100), or when its only window has reset.
        for limits, stop in [((window(90, NOW + 120), window(99.99, NOW + 604800 - 120, 10080)), 99.99),
                             ((window(90, NOW + 300),), 85)]:
            with self.subTest(stop=stop):
                self.quota(*limits)
                self.clock.return_value = NOW
                self.usage("Current week (Opus): 100% used · resets unknown")
                answer = self.decide(movable=True, model="opus", codexStopPercent=stop)
                self.assertEqual((answer["action"], answer["until"]), ("defer", limits[0]["resetsAt"] * 1000))
                self.clock.return_value = limits[0]["resetsAt"]
                answer = self.decide(movable=True, model="opus", codexStopPercent=stop)
                self.assertEqual((answer["action"], answer["provider"]), ("route", "codex"))
                self.assertEqual(answer["reason"], "Claude opus bucket is full; Codex is not stopped")
                self.assertLessEqual(answer["codex"]["g"] or 0, 0)
                # Tier C stays on Claude.
                self.assertEqual(self.decide(movable=True, model="opus", brief="design", codexStopPercent=stop)["action"],
                                 "defer")

    def test_full_all_models_week_blocks_claude(self):
        self.quota(window(10))
        self.usage("Current week (all models): 100% used · resets unknown")
        answer = self.decide()
        self.assertEqual((answer["action"], answer["until"]), ("defer", None))
        self.assertIn("all models", answer["reason"])
        self.quota(window(90))
        self.assertEqual(self.decide(provider="codex", movable=True)["action"], "defer")
        self.usage("Current week (all models): 99% used · resets unknown")
        answer = self.decide(provider="codex", movable=True)
        self.assertEqual((answer["action"], answer["provider"]), ("route", "claude"))

    def test_lone_surrogate_host_keeps_answer_without_row(self):
        answer = self.decide(host="\ud800")
        self.assertEqual(answer["action"], "run")
        self.assertEqual(self.cf.read_ledger(), [])

    def test_weekly_percent_is_the_longest_window(self):
        self.quota(window(30, None, 10080), window(60, None, 43200))
        self.assertEqual(self.decide()["codex"]["weeklyPercent"], 60)

    def test_large_finite_vendor_numbers_still_yield_a_json_answer(self):
        self.quota(window(90, 1e308, 10 ** 305))
        answer = self.decide(provider="codex")
        # The guard passes at the last minute whose seconds round to the reset.
        self.assertEqual(answer["action"], "defer")
        self.assertEqual(answer["until"] / 1000, 1e308)
        self.quota(window(90, NOW + 60, 1e303))
        self.assertEqual(self.decide(provider="codex")["action"], "run")

    def test_admission_row_and_report(self):
        self.usage("Current session: 10% used", "Current week (all models): 20% used",
                   "Current week (Opus): 30% used · resets unknown")
        self.quota(window(0, NOW + 604800, 10080))
        answer = self.decide(model="opus", movable=True, session="worker-1")
        row, = self.cf.read_ledger()
        self.assertEqual({k: v for k, v in row.items() if k not in ("v", "ts")},
                         {"type": "admission", "host": "orca", "session": "worker-1", "planned": "claude",
                          "movable": True, "background": True, "until": None,
                          "action": "route", "provider": "codex", "model": answer["model"], "tier": "B",
                          "model_source": "auto",
                          "reason": answer["reason"], "codex_g": 1, "codex_weekly": 0, "five_hour": 10,
                          "seven_day": 20, "bucket_state": "ok"})
        self.decide()
        self.decide(host="other")
        summary = json.loads(run_crossfeed(["report", "--json"], env=self.env).stdout)
        self.assertEqual(summary["admissions"], {"orca": {"route": 1, "run": 1}, "other": {"run": 1}})
        lines = run_crossfeed(["report"], env=self.env).stdout.decode().splitlines()
        self.assertEqual([line for line in lines if line.startswith("admissions:")],
                         ['admissions: "orca" (route 1, run 1), "other" (run 1)'])

    def test_failed_ledger_write_keeps_answer(self):
        first = self.decide()
        with patch.object(self.cf, "append_ledger", side_effect=OSError):
            self.assertEqual(self.decide(), first)
