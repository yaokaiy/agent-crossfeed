import json
import unittest

from helpers import CROSSFEED, load_crossfeed


class PolicyConformanceTests(unittest.TestCase):
    def test_policy_v1(self):
        policy = load_crossfeed()
        fixture = CROSSFEED.parents[1] / "tests/conformance/policy-v1.json"
        document = json.loads(fixture.read_text(encoding="utf-8"))
        self.assertEqual(document["version"], 1)

        def short_window(case):
            shed = policy._short_window(case["observed"], case["now"], case["shedPercent"])
            return {"present": shed is not None, "shed": shed}

        def refusal_reason(case):
            codex = case["codex"]
            quota = {"source": "app-server", "windows": codex["windows"], "limit_reached": codex["limitReached"],
                     "age_s": (case["now"] - codex["readAt"]) / 1000, "error": None, "app_server_error": None}
            reading, retry = policy._codex_admission(quota, case["codexStopPercent"], case["now"] / 1000)
            self.assertIsNone(retry)
            self.assertTrue(reading["stopped"])
            return reading["stopReason"]

        rules = {
            "headroomCause": refusal_reason,
            "fit": lambda c: policy._fit(c.get("description"), c["prompt"]),
            "codexStop": lambda c: policy._codex_stop(c["window"], c["codexStopPercent"], c["now"]),
            "knownHeadroom": lambda c: policy._known_headroom(c["codex"], c["codexStopPercent"], c["now"]),
            "decide": lambda c: policy._hand_off(c["tier"], c["g"], c["mode"]),
            "shortWindow": short_window,
            "bucketState": lambda c: policy._bucket_state(c["bucket"]["usedPercent"], c["readAt"], c["now"],
                                                          c["bucket"].get("resetsAt"), c["sevenDayResetsAt"]),
            "familyOf": lambda c: policy._family_of(c["model"]),
            "codexStopPercent": lambda _: policy.CODEX_STOP_PERCENT,
            "shedPercent": lambda _: policy.SHED_PERCENT,
        }
        self.assertEqual(set(rules), {row["fn"] for row in document["cases"]})
        for row in document["cases"]:
            with self.subTest(rule=row["fn"], case=row["input"]):
                self.assertEqual(rules[row["fn"]](row["input"]), row["expected"])
