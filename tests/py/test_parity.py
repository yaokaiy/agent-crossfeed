import json

from helpers import CrossfeedCase, load_crossfeed, run_crossfeed


class ParityTests(CrossfeedCase):
    def cli(self, *args, **env):
        return run_crossfeed(args, b"Check draft\n", dict(self.env, **env), cwd=self.root)

    def test_resume_receipt_check_used_and_mixed_report(self):
        cf = load_crossfeed()
        cf.append_ledger({"type": "job", "id": "old", "status": "done", "kind": "task"})
        first = self.cli("run", "--kind", "review", "--artifact", "draft", "--write")
        self.assertEqual(first.returncode, 0, first.stderr)
        prior = cf.read_ledger()[-1]
        argv = self.root / "argv"
        second = self.cli("run", "--kind", "review", "--resume", prior["id"], "--dir", "/missing",
                          FAKE_CODEX_ARGV=str(argv))
        self.assertEqual(second.returncode, 0, second.stderr)
        job = cf.read_ledger()[-1]
        self.assertEqual(json.loads(argv.read_text())[1:4], ["exec", "resume", prior["codex_thread"]])
        self.assertEqual((job["dir"], job["write"], job["artifact"]), (str(self.root.resolve()), True, "draft"))
        self.assertEqual(self.cli("check", job["id"], "--", "false").returncode, 1)
        self.assertEqual(self.cli("used", job["id"], "partly").returncode, 0)
        receipt = json.loads(self.cli("receipt", "draft", "--json").stdout)
        self.assertEqual([receipt[k] for k in ("id", "round", "done_rounds", "used")], [job["id"], 2, 2, "partly"])
        self.assertEqual(json.loads(self.cli("report", "--json").stdout)["by_status"]["done"], 3)

    def test_run_stops_at_quota_line(self):
        for used, code in ((89.99, 0), (90, 75)):
            limits = {"primary": {"window_minutes": 300, "used_percent": used}}
            result = self.cli("run", FAKE_CODEX_RATE_LIMITS=json.dumps(limits))
            self.assertEqual(result.returncode, code, result.stderr)
