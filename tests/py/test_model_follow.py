import json
import os
from pathlib import Path
import subprocess
import sys
import time
from unittest.mock import patch

from helpers import CROSSFEED, CrossfeedCase, load_crossfeed, run_crossfeed


def entry(slug, hidden=False, **fields):
    return dict(model=slug, hidden=hidden, **fields)


def page(*entries, cursor=None):
    return {"data": list(entries), "nextCursor": cursor}


REVIEW = ["--kind", "review"]
STOP = json.dumps({"primary": {"windowDurationMins": 300, "usedPercent": 100}})
QUOTA = ["initialize", "initialized", "account/rateLimits/read"]


class ModelFollowTests(CrossfeedCase):
    def setUp(self):
        super().setUp()
        self.cf = load_crossfeed()
        self.rpc = self.root / "requests"
        self.argv = self.root / "argv"
        self.env.update(FAKE_CODEX_RPC_LOG=str(self.rpc), FAKE_CODEX_ARGV=str(self.argv))

    def pages(self, *pages):
        self.env["FAKE_CODEX_MODEL_PAGES"] = json.dumps(pages)

    def job(self, *args, code=0, **env):
        result = run_crossfeed(["run", *args], b"Check this.", dict(self.env, **env), self.root)
        self.assertEqual(result.returncode, code, result.stderr)
        return result

    def picked(self, model, source, *args, **env):
        result = self.job(*args, **env)
        argv = json.loads(self.argv.read_text())
        self.assertEqual(argv[argv.index("-m") + 1], model)
        row = self.cf.read_ledger()[-1]
        self.assertEqual((row["model"], row["model_source"]), (model, source))
        return result.stderr.decode()

    def test_model_list_uses_job_directory(self):
        project = self.root / "project"
        project.mkdir()
        (self.root / "models.json").write_text(json.dumps(page(entry("gpt-9-sol"))))
        (project / "models.json").write_text(json.dumps(page(entry("gpt-7-sol"))))
        self.picked("gpt-7-sol", "auto", "--dir", str(project), FAKE_CODEX_APPSERVER="project-models")

    def test_missing_next_cursor_makes_list_unavailable(self):
        self.pages({"data": [entry("gpt-7-astra")]})
        self.assertIn("model list is unavailable", self.picked("gpt-6.2-sol", "table-unverified"))

    def test_unavailable_inputs_never_validate_a_partial_list(self):
        valid = entry("gpt-9-sol")
        for pages in ([{}], [page()], [{"data": None}], [{"data": "bad"}], [{"data": {}}],
                      [page(None)], [page({"hidden": False})], [page({"model": "a"})],
                      [page(entry(1))], [page(entry("a", 0))], [page(entry("a", "false"))],
                      [page(valid, entry("gpt-9-sol", None))], [page(valid, cursor=42)],
                      [page(valid, cursor="two"), {"data": {}}]):
            with self.subTest(pages=pages):
                self.pages(*pages)
                source = "last" if self.cf.read_ledger() else "table-unverified"
                error = self.picked("gpt-6.2-sol", source)
                self.assertRegex(error, r"^crossfeed: the Codex CLI model list is unavailable \(.{1,300}\); using gpt-6\.2-sol\.\n$")

    def test_numeric_versions_exact_names_and_family(self):
        misses = ["gpt-6.3-astra-mini", "GPT-6.3-Astra", "gpt-6.3-astra-2026-12",
                  "gpt-6.3-astra\n", "gpt-９-astra", "gpt-6..4-astra"]
        self.pages(page(*(entry(m) for m in misses), entry("gpt-7-astra", True),
                        entry("gpt-6.2-astra", isDefault=True, upgrade="gpt-7-astra"),
                        entry("gpt-6-astra"), entry("gpt-6.2.1-astra", supportedReasoningEfforts=[]),
                        entry("gpt-6.10-sol"), entry("gpt-6.9-sol")))
        self.assertEqual(self.picked("gpt-6.2.1-astra", "auto", *REVIEW), "")
        self.assertEqual(self.picked("gpt-6.10-sol", "auto"), "")
        for kind in ("research", "subagent"):
            self.picked("gpt-6.2.1-astra", "auto", "--kind", kind)
        self.picked("gpt-6.2.1-astra", "auto", "--stakes", "important")
        self.assertEqual(self.cf.read_ledger()[-1]["effort"], "high")

    def test_version_component_with_4301_digits(self):
        newest = "gpt-6." + "1" + "0" * 4300 + "-astra"
        self.pages(page(entry("gpt-6." + "9" * 4300 + "-astra"), entry(newest)))
        self.picked(newest, "auto", *REVIEW)

    def test_leading_zero_component_keeps_first_equal_version(self):
        for first, second in (("gpt-6.02-astra", "gpt-6.2-astra"), ("gpt-6.2-astra", "gpt-6.02-astra")):
            self.pages(page(entry(first), entry(second)))
            self.picked(first, "auto", *REVIEW)

    def test_two_pages_keep_first_duplicate_and_share_quota_session(self):
        self.pages(page(entry("gpt-8-sol", True), entry("gpt-6-sol"), cursor="opaque/2"),
                   page(entry("gpt-8-sol"), entry("gpt-7-sol"), entry("gpt-7-sol", True)))
        self.picked("gpt-7-sol", "auto")
        self.assertEqual(self.rpc.read_text().splitlines(), QUOTA + ["model/list"] * 2)

    def test_ten_pages_allowed_eleven_discarded(self):
        pages = [page(cursor=str(i)) for i in range(1, 10)]
        self.pages(*pages, page(entry("gpt-7-sol")))
        self.picked("gpt-7-sol", "auto")
        self.pages(*pages, page(entry("gpt-8-sol"), cursor="10"), page(entry("gpt-9-sol")))
        self.assertIn("10 pages", self.picked("gpt-7-sol", "last"))
        self.assertEqual(self.rpc.read_text().splitlines(), (QUOTA + ["model/list"] * 10) * 2)

    def test_quota_rpc_error_still_reads_list_and_uses_log(self):
        sessions = Path(self.env["CODEX_HOME"]) / "sessions"
        sessions.mkdir(parents=True)
        log = sessions / "rollout-test.jsonl"
        log.write_text(json.dumps({"rate_limits": json.loads(STOP)}))
        self.pages(page(entry("gpt-7-sol")))
        self.env["FAKE_CODEX_APPSERVER"] = "logged-out"
        self.job(code=75)
        self.assertEqual(self.rpc.read_text().splitlines(), QUOTA + ["model/list"])
        log.unlink()
        self.assertEqual(self.picked("gpt-7-sol", "auto"), "crossfeed: Codex quota is unknown; proceeding.\n")

    def test_list_error_and_silence_keep_quota(self):
        for mode in ("model-error", "model-silent"):
            with self.subTest(mode=mode):
                start = time.monotonic()
                self.job(code=75, FAKE_CODEX_APPSERVER=mode, FAKE_CODEX_RATE_LIMITS=STOP)
                elapsed = time.monotonic() - start
                if mode == "model-silent":
                    self.assertGreaterEqual(elapsed, 4.9)
                    self.assertLess(elapsed, 9)
                self.assertEqual(self.cf.read_ledger()[-1]["type"], "stop")
        self.assertIn("RPC error", self.picked("gpt-6.2-sol", "table-unverified", FAKE_CODEX_APPSERVER="model-error"))

    def test_missing_family_or_pin_never_reserves_review(self):
        self.pages(page(entry("gpt-7-astra", True), entry("gpt-6-sol"), entry("new")))
        for args, message in [
            ([], "the Codex CLI lists no Astra model (listed: gpt-6-sol, new); set CROSSFEED_JUDGMENT_MODEL to one of them"),
            (["--model", "missing"], "model missing is not listed by the Codex CLI: set CROSSFEED_JUDGMENT_MODEL to a listed slug"),
        ]:
            result = self.job(*REVIEW, "--artifact", "draft", *args, code=2)
            self.assertEqual(result.stderr.decode(), "crossfeed: " + message + "\n")
        self.assertFalse(self.argv.exists())
        self.assertEqual(self.cf.read_ledger(), [])
        self.picked("new", "env", *REVIEW, "--artifact", "draft", CROSSFEED_JUDGMENT_MODEL="new")

    def test_pin_precedence_and_stop_order(self):
        self.pages(page(entry("hidden", True), entry("other")))
        for args, env in [([], {"CROSSFEED_EXECUTION_MODEL": " "}), (["--model", ""], {})]:
            self.assertIn(b"empty model", self.job(*args, code=2, **env).stderr)
        self.assertFalse(self.rpc.exists())
        self.job("--model", "missing", code=75, FAKE_CODEX_RATE_LIMITS=STOP)
        self.assertEqual(self.rpc.read_text().splitlines(), QUOTA + ["model/list"])
        self.assertEqual(self.cf.read_ledger()[-1]["type"], "stop")
        self.job(code=2, CROSSFEED_EXECUTION_MODEL="missing")
        self.picked("hidden", "env", CROSSFEED_EXECUTION_MODEL="hidden")
        self.picked("hidden", "flag", "--model", "hidden", CROSSFEED_EXECUTION_MODEL="missing")
        self.pages(page())
        self.picked("missing", "flag", "--model", "missing")
        self.picked("missing", "env", CROSSFEED_EXECUTION_MODEL="missing")

    def test_previous_model_filters_ledger_and_ignores_cache(self):
        cache = Path(self.env["CODEX_HOME"]) / "models_cache.json"
        cache.parent.mkdir()
        cache.write_text('{"models": [{"slug": "other"}]}')
        for model, source, extra in [
            ("gpt-6-astra", "auto", {}), ("gpt-6.3-astra", "table", {"status": "failed"}),
            ("gpt-7-sol", "table-unverified", {}), ("gpt-7-astra", "flag", {}), ("gpt-7-astra", "env", {}),
            ("gpt-7-astra", "auto", {"resume_of": "parent"}), ("gpt-7-astra", "auto", {"type": "admission"}),
            ("gpt-7-astra-preview", "last", {}),
        ]:
            self.cf.append_ledger(dict({"type": "job", "model": model, "model_source": source}, **extra))
        self.env["FAKE_CODEX_APPSERVER"] = "error"
        self.assertIn("using gpt-6.3-astra.", self.picked("gpt-6.3-astra", "last", *REVIEW))
        self.assertEqual(self.picked("gpt-7-sol", "last", "--json"), "")
        self.assertEqual(self.picked("gpt-6.2-sol", "auto", FAKE_CODEX_APPSERVER="ok"),
                         "crossfeed: execution model is now gpt-6.2-sol (was gpt-7-sol), the newest Sol the Codex CLI lists\n")

    def test_unreadable_ledger_keeps_auto_and_defaults_when_unavailable(self):
        ledger = self.home / "ledger.jsonl"
        ledger.write_bytes(b"\xff\n")
        self.pages(page(entry("gpt-7-sol")))
        self.assertEqual(self.job().stderr, b"")
        self.pages(page())
        self.assertIn(b"using gpt-6.2-sol.", self.job().stderr)
        rows = [json.loads(line) for line in ledger.read_bytes().splitlines()[1:]]
        self.assertEqual([(r["model"], r["model_source"]) for r in rows],
                         [("gpt-7-sol", "auto"), ("gpt-6.2-sol", "table-unverified")])

    def test_notice_repeats_until_a_new_job_finishes(self):
        self.assertEqual(self.picked("gpt-6.2-astra", "auto", *REVIEW), "")
        self.pages(page(entry("gpt-6.3-astra")))
        notice = "crossfeed: judgment model is now gpt-6.3-astra (was gpt-6.2-astra), the newest Astra the Codex CLI lists\n"
        ready, release, brief = (self.root / name for name in ("ready", "release", "brief"))
        brief.write_text("Review it.")
        with subprocess.Popen([sys.executable, "-I", str(CROSSFEED), "run", *REVIEW, "--brief-file", str(brief)],
                              cwd=self.root, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              env=dict(self.env, FAKE_CODEX="hold", FAKE_CODEX_READY=str(ready),
                                       FAKE_CODEX_RELEASE=str(release))) as held:
            try:
                deadline = time.monotonic() + 8
                while not ready.exists() and time.monotonic() < deadline and held.poll() is None:
                    time.sleep(0.02)
                self.assertTrue(ready.exists())
                self.assertEqual(held.stderr.readline().decode(), notice)
                self.assertEqual(self.picked("gpt-6.3-astra", "auto", *REVIEW), notice)
                self.assertEqual(self.picked("gpt-6.3-astra", "auto", *REVIEW), "")
            finally:
                release.touch()
                held.communicate(timeout=8)
            self.assertEqual(held.returncode, 0)
        self.pages(page(entry("gpt-6.2-astra")))
        self.assertEqual(self.picked("gpt-6.2-astra", "auto", *REVIEW, "--json"), "")

    def test_only_fresh_runs_request_models(self):
        self.job()
        parent = self.cf.read_ledger()[-1]["id"]
        self.pages(page(entry("other")))
        self.picked("gpt-6.2-sol", "resume", "--resume", parent)
        self.assertEqual(run_crossfeed(["quota"], env=self.env).returncode, 0)
        self.job(*REVIEW, code=75, FAKE_CODEX="limit", FAKE_CODEX_APPSERVER="model-error")
        fresh = QUOTA + ["model/list"]
        self.assertEqual(self.rpc.read_text().splitlines(), fresh + QUOTA + QUOTA + fresh + QUOTA)

    def test_decide_silent_fallback_and_model_sources(self):
        request = {"contract": 1, "provider": "codex", "host": "test", "brief": "Inspect"}
        def decide(source, **fields):
            result = run_crossfeed(["decide"], json.dumps(dict(request, **fields)).encode(), self.env)
            self.assertEqual((result.returncode, result.stderr), (0, b""))
            answer = json.loads(result.stdout)
            self.assertEqual(answer["action"], "run")
            self.assertNotIn("model_source", answer)
            self.assertEqual(self.cf.read_ledger()[-1]["model_source"], source)
            return answer

        self.pages(page())
        self.assertEqual(decide("table-unverified")["model"], "gpt-6.2-astra")
        self.cf.append_ledger({"type": "job", "model": "gpt-7-astra", "model_source": "auto"})
        self.assertEqual(decide("last")["model"], "gpt-7-astra")
        self.pages(page(entry("gpt-8-astra"), entry("other", True)))
        self.assertEqual(decide("auto")["model"], "gpt-8-astra")
        self.assertEqual(decide("flag", model="other")["model"], "other")
        self.env["CROSSFEED_JUDGMENT_MODEL"] = "other"
        self.assertEqual(decide("env")["model"], "other")
        self.assertEqual(decide(None, model="bad")["reason"],
                         "model bad is not listed by the Codex CLI: set CROSSFEED_JUDGMENT_MODEL to a listed slug")
        with patch.object(self.cf, "read_ledger", side_effect=AssertionError("unneeded lookup")):
            self.assertEqual(self.cf._admission_decision(request)["model"], "gpt-6.2-astra")

    def test_report_uses_first_utc_start_across_all_fresh_auto_jobs(self):
        model = "gpt-6.3-astra"
        old = {"type": "job", "id": "old", "status": "done", "ts": "2020-02-01T12:00:00Z",
               "model": model, "model_source": "auto", "started": "2020-01-15T01:00:00Z"}
        for changes in ({}, {"started": "2020-01-01T23:30:00-08:00"},
                        {"started": "2019-01-01T00:00:00Z", "model_source": "flag"},
                        {"started": "2018-01-01T00:00:00Z", "resume_of": "parent"},
                        {"model": "outside"}):
            self.cf.append_ledger(dict(old, **changes))
        for slug in (model, model, "manual"):
            self.cf.append_ledger({"type": "job", "id": "new", "status": "done", "model": slug, "model_source": "flag"})
        report = json.loads(run_crossfeed(["report", "--json"], env=self.env).stdout)
        self.assertEqual(report["by_model"], {model: 2, "manual": 1})
        self.assertEqual(report["model_auto_since"], {model: "2020-01-02"})
        self.assertIn(b"jobs by model: gpt-6.3-astra 2 (auto since 2020-01-02), manual 1\n",
                      run_crossfeed(["report"], env=self.env).stdout)
