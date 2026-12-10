import contextlib
import io
import json
import os
import time
from unittest.mock import patch

from helpers import CrossfeedCase, load_crossfeed, run_crossfeed


class AdmissionCacheTests(CrossfeedCase):
    def setUp(self):
        super().setUp()
        self.cf = load_crossfeed()
        self.cache = self.home / "claude-usage.json"
        self.fixture = self.root / "usage.txt"
        self.log = self.root / "probes"
        self.env.update(FAKE_CLAUDE_STDOUT=str(self.fixture), FAKE_CLAUDE_LOG=str(self.log))
        os.environ.update(self.env)
        self.now = int(time.time())

    def calls(self):
        return len(self.log.read_text().splitlines())

    def usage(self, age):
        output = io.StringIO()
        with patch.object(time, "time", return_value=self.now + age), contextlib.redirect_stdout(output):
            self.assertEqual(self.cf.main(["claude-usage"]), 0)
        return json.loads(output.getvalue())

    def admission(self, age):
        with patch.object(time, "time", return_value=self.now + age):
            envelope, _ = self.cf._read_usage_envelope(for_admission=True)
        return envelope["admission"]

    def test_cold_and_warm_legacy_result_and_output(self):
        # These are the 0.6 results, including its asymmetric session/all-models success test.
        session = "Current session: <1% used · resets unknown"
        week = "Current week (all models): 20% used · resets unknown"
        model = "Current week (Haiku): 99.5% used · resets unknown"
        empty = {"source": "usage", "error": None, "buckets": []}
        full = dict(empty, buckets=[{"label": "Haiku", "family": "haiku", "used_percent": 99.5, "resets_at": None}])
        missing = {"source": "none", "buckets": [], "error": "claude usage has no matching lines"}
        for fixture, exit_code, result, windows in [
            (week, "0", missing, (None, 20)), (session, "0", empty, (0, None)),
            ("\r\n".join([session, week, model]), "0", full, (0, 20)),
            ("unrecognized", "0", missing, None), (model, "3", dict(missing, error="claude usage exited 3"), None),
        ]:
            with self.subTest(fixture=fixture, exit_code=exit_code):
                os.environ["FAKE_CLAUDE_EXIT"] = exit_code
                self.cache.unlink(missing_ok=True)
                self.fixture.write_text(json.dumps({"result": fixture}))
                self.assertEqual(self.usage(0), dict(result, age_s=0))
                calls = self.calls()
                cached = json.loads(self.cache.read_text())
                self.assertEqual(set(cached), {"read_at", "result", "admission"})
                self.assertEqual(cached["result"], result)
                self.assertEqual(self.usage(57), dict(result, age_s=57))
                admission = self.admission(59)
                self.assertEqual(self.calls(), calls)
                if windows is None:
                    self.assertEqual(admission, {"status": "unavailable", "problem": result["error"]})
                    self.admission(60)
                else:
                    self.assertEqual(admission["status"], "read")
                    for key, percent in zip(("fiveHour", "sevenDay"), windows):
                        expected = ({"status": "absent"} if percent is None else
                                    {"status": "read", "percentUsed": percent, "resetsAt": None})
                        self.assertEqual(admission[key], expected)
                    self.assertEqual(self.admission(299), admission)
                    self.assertEqual(self.calls(), calls)
                    self.admission(300)
                self.assertEqual(self.calls(), calls + 1)

    def test_segments_between_percentage_and_reset(self):
        self.now = 1_796_688_000  # 2026-12-08 00:00 UTC, six days before the fixture reset.
        # Verbatim from Claude Code 2.1.339 on a plan without a five-hour window.
        week = "Current week (all models): 7% used · day 1 of 7 · resets Dec 14 at 2pm (America/Los_Angeles)"
        fable = "Current week (Fable): 11% used · resets Dec 14 at 2pm (America/Los_Angeles)"
        self.fixture.write_text(json.dumps({"result": "\n".join([week, fable])}))
        result = self.usage(0)
        self.assertEqual([bucket["label"] for bucket in result["buckets"]], ["Fable"])
        reset = result["buckets"][0]["resets_at"]
        self.assertIsNotNone(reset)
        admission = self.admission(1)
        self.assertEqual(admission["fiveHour"], {"status": "absent"})
        self.assertEqual(admission["sevenDay"], {"status": "read", "percentUsed": 7, "resetsAt": reset * 1000})
        self.cache.unlink()
        self.fixture.write_text("Current session: 40% used · day 1 of 7")
        self.assertEqual(self.admission(0)["fiveHour"], {"status": "read", "percentUsed": 40, "resetsAt": None})

    def test_observed_output_with_a_session_line(self):
        from test_claude_usage import OBSERVED  # verbatim /usage text from a plan with a five-hour window
        self.now = 1_794_960_000  # 2026-11-18 00:00 UTC, before both fixture resets.
        admissions = []
        for text in (OBSERVED, OBSERVED.replace("\n", "\r\n"), "﻿" + OBSERVED, json.dumps({"result": OBSERVED})):
            self.cache.unlink(missing_ok=True)
            self.fixture.write_text(text, encoding="utf-8")
            admissions.append(self.admission(0))
        five, seven = admissions[0]["fiveHour"], admissions[0]["sevenDay"]
        self.assertEqual((five["status"], five["percentUsed"], seven["status"], seven["percentUsed"]),
                         ("read", 69, "read", 56))
        self.assertTrue(self.now * 1000 < five["resetsAt"] < seven["resetsAt"])
        self.assertEqual(admissions, [admissions[0]] * 4)

    def test_passed_bucket_reset_is_a_miss_as_in_0_6(self):
        self.fixture.write_text("Current week (Opus): 10% used · resets Nov 19 at 1:29am (America/Los_Angeles)")
        self.now = 1_794_960_000
        self.admission(0)
        reset = json.loads(self.cache.read_text())["result"]["buckets"][0]["resets_at"]
        self.cache.unlink()
        self.now = reset - 100  # well inside the 300-second lifetime on both sides of the reset
        self.admission(0)
        calls = self.calls()
        self.admission(50)
        self.assertEqual(self.calls(), calls)
        self.admission(150)
        self.assertEqual(self.calls(), calls + 1)

    def test_damaged_bucket_is_a_miss_for_admission(self):
        self.fixture.write_text("Current week (Opus): 10% used · resets unknown")
        self.admission(0)
        cached = json.loads(self.cache.read_text())
        for key in ("family", "resets_at"):
            with self.subTest(missing=key):
                damaged = dict(cached, result=dict(cached["result"], buckets=[
                    {k: v for k, v in cached["result"]["buckets"][0].items() if k != key}]))
                self.cache.write_text(json.dumps(damaged))
                calls = self.calls()
                self.assertEqual(self.admission(1)["status"], "read")
                self.assertEqual(self.calls(), calls + 1)

    def test_all_models_only_keeps_legacy_failure_ttl(self):
        self.fixture.write_text("Current week (all models): 30% used")
        self.assertEqual(self.usage(0)["source"], "none")
        self.assertEqual(self.usage(59)["age_s"], 59)
        self.assertEqual(self.calls(), 1)
        self.assertEqual(self.usage(60)["age_s"], 0)
        self.assertEqual(self.calls(), 2)
        self.assertEqual(self.admission(359)["sevenDay"]["percentUsed"], 30)
        self.assertEqual(self.calls(), 2)

    def test_decide_replaces_legacy_envelope_under_the_usage_lock(self):
        legacy = {"source": "usage", "error": None, "buckets": []}
        self.cache.write_text(json.dumps({"read_at": self.now, "result": legacy}))
        self.fixture.write_text("Current week (all models): 25% used")
        self.assertEqual(self.usage(0), dict(legacy, age_s=0))
        self.assertFalse(self.log.exists())
        raw = b'{"contract":1,"host":"orca","provider":"claude","brief":"check"}'
        for _ in range(2):
            result = run_crossfeed(["decide"], raw, self.env)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(json.loads(result.stdout)["claude"]["sevenDay"]["percentUsed"], 25)
        self.assertEqual(self.calls(), 1)
        cached = json.loads(self.cache.read_text())
        self.assertEqual(cached["result"]["source"], "none")
        self.assertEqual(cached["admission"]["status"], "read")
