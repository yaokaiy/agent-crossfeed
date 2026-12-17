import datetime
import contextlib
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
import io
import json
import os
from pathlib import Path
from select import select
import shlex
import signal
import stat
import subprocess
import sys
import time
from unittest.mock import patch

from helpers import CROSSFEED, CrossfeedCase, load_crossfeed, run_crossfeed


class JobDirectoryTests(CrossfeedCase):
    def test_collision_allocates_another_directory(self):
        crossfeed = load_crossfeed()
        existing = self.home / "jobs" / "20261117-010203-aaaa"
        existing.mkdir(parents=True)
        marker = existing / "brief.md"
        marker.write_bytes(b"original job")
        with patch.object(crossfeed, "new_job_id", side_effect=[existing.name, "20261117-010203-bbbb"]):
            directory = crossfeed._create_job_dir(datetime.datetime(2026, 11, 17, 1, 2, 3))
        self.assertEqual(directory.name, "20261117-010203-bbbb")
        self.assertTrue(directory.is_dir())
        self.assertEqual(marker.read_bytes(), b"original job")

    def test_allocation_stops_after_five_collisions(self):
        crossfeed = load_crossfeed()
        existing = self.home / "jobs" / "20261117-010203-aaaa"
        existing.mkdir(parents=True)
        with patch.object(crossfeed, "new_job_id", return_value=existing.name) as ids:
            with self.assertRaises(FileExistsError):
                crossfeed._create_job_dir(datetime.datetime(2026, 11, 17, 1, 2, 3))
        self.assertEqual(ids.call_count, 5)
        self.assertEqual(list(existing.iterdir()), [])


class RunTests(CrossfeedCase):
    def test_run_records_cause(self):
        for args, cause in ((["--cause", "limit"], "limit"), ([], None),
                            (["--cause", "Ab9-" * 8], "Ab9-" * 8)):
            with self.subTest(cause=cause):
                result = self.run_job(args)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(self.records()[-1]["cause"], cause)
                self.assertEqual(json.loads((self.job_dir() / "state.json").read_text())["cause"], cause)
        records = self.records()
        argv = self.root / "must-not-start.json"
        for cause in ("a b", "", "a" * 33, "a_b", "é", "limit\n"):
            with self.subTest(cause=cause):
                result = self.run_job(["--cause", cause], FAKE_CODEX_ARGV=str(argv))
                self.assertEqual(result.returncode, 2)
                self.assertEqual(self.records(), records)
                self.assertFalse(argv.exists())

    def test_resume_preserves_cause_and_rejects_override(self):
        self.assertEqual(self.run_job(["--cause", "limit"]).returncode, 0)
        first = self.records()[-1]
        result = self.run_job(["--resume", first["id"]])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.records()[-1]["cause"], "limit")
        for cause in ("limit", "other"):
            result = self.run_job(["--resume", first["id"], "--cause", cause])
            self.assertEqual(result.returncode, 2)
            self.assertIn(b"--cause", result.stderr)
        self.assertEqual(len(self.records()), 2)

    def test_resume_prints_token_growth_and_records_thread_total(self):
        first = self.run_job()
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertIn(b"codex tokens 12321\n", first.stdout)
        job, = self.records()
        usage = {"input_tokens": 30000, "cached_input_tokens": 900,
                 "output_tokens": 700, "reasoning_output_tokens": 30}
        result = self.run_job(["--resume", job["id"]], FAKE_CODEX_USAGE=json.dumps(usage))
        self.assertEqual(result.returncode, 0, result.stderr)
        resumed = self.records()[-1]
        self.assertEqual(resumed["codex_thread"], job["codex_thread"])
        self.assertEqual(resumed["tokens"], {"input": 30000, "cached": 900, "output": 700, "reasoning": 30})
        with self.subTest(output="run"):
            self.assertIn(b"codex tokens 18379\n", result.stdout)
        with self.subTest(output="report"):
            report = run_crossfeed(["report", "--json"], env=self.env)
            self.assertEqual(report.returncode, 0, report.stderr)
            self.assertEqual(json.loads(report.stdout)["tokens"], 30700)

    def test_run_session_flag_and_environment(self):
        for args, environment, session in (
            ([], "environment-session", "environment-session"),
            (["--session", "flag-session"], "environment-session", "flag-session"),
            (["--session", ""], "environment-session", None),
            ([], "", None),
        ):
            with self.subTest(args=args, environment=environment):
                result = self.run_job(args, CLAUDE_CODE_SESSION_ID=environment)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(self.records()[-1]["session"], session)

    def test_run_preserves_brief_file_argument(self):
        (self.root / "brief ü.md").write_bytes(b"File brief\n")
        path = "./brief ü.md"
        result = self.run_job(["--brief-file", path])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.records()[-1]["brief_file"], path)

    def test_artifact_round_counts_only_done_jobs_of_the_same_kind(self):
        crossfeed = load_crossfeed()
        for status, kind, artifact in (
            ("done", "review", "draft.v1_2-3"), ("failed", "review", "draft.v1_2-3"),
            ("timeout", "review", "draft.v1_2-3"), ("interrupted", "review", "draft.v1_2-3"),
            ("done", "research", "draft.v1_2-3"), ("done", "review", "another-draft"),
        ):
            crossfeed.append_ledger({"type": "job", "id": "prior-{}-{}-{}".format(status, kind, artifact),
                                     "status": status, "kind": kind, "artifact": artifact})
        args = ["--kind", "review", "--artifact", "draft.v1_2-3", "--owner-ok", "Repeat for this draft"]
        failed = self.run_job(args, mode="fail")
        self.assertEqual(failed.returncode, 1, failed.stderr)
        self.assertEqual(self.records()[-1]["round"], 2)
        done = self.run_job(args)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn(b"[crossfeed] artifact draft.v1_2-3 round 2\n", done.stdout)
        record = self.records()[-1]
        self.assertEqual((record["artifact"], record["round"]), ("draft.v1_2-3", 2))
        state = json.loads((self.job_dir() / "state.json").read_text())
        self.assertEqual((state["artifact"], state["round"]), ("draft.v1_2-3", 2))

    def test_concurrent_artifact_rounds_follow_ledger_order(self):
        args = ["--kind", "review", "--artifact", "draft", "--owner-ok", "Run both"]
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(self.run_job, [args, args]))
        for result in results:
            self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual([record["round"] for record in self.records()], [1, 2])

    def test_resume_inherits_artifact_and_rejects_conflict(self):
        self.assertEqual(self.run_job(["--kind", "review", "--artifact", "draft"]).returncode, 0)
        first = self.records()[-1]
        resume = ["--kind", "review", "--resume", first["id"]]
        for number, flags in enumerate(([], ["--artifact", "draft"]), start=2):
            result = self.run_job(resume + flags)
            self.assertEqual(result.returncode, 0, result.stderr)
            record = self.records()[-1]
            self.assertEqual((record["artifact"], record["round"]), ("draft", number))
        result = self.run_job(resume + ["--artifact", "other"])
        self.assertEqual(result.returncode, 2)
        self.assertEqual(result.stderr, b"crossfeed: --artifact cannot be overridden with --resume\n")
        self.assertEqual(len(self.records()), 3)

    def test_resume_can_label_an_unlabelled_job(self):
        self.assertEqual(self.run_job().returncode, 0)
        first = self.records()[-1]
        result = self.run_job(["--resume", first["id"], "--artifact", "draft"])
        self.assertEqual(result.returncode, 0, result.stderr)
        record = self.records()[-1]
        self.assertEqual((record["artifact"], record["round"]), ("draft", 1))

    def test_run_rejects_invalid_artifact_ids(self):
        for artifact in ("", "a" * 65, "a/b", "two words", "café", "draft\n"):
            with self.subTest(artifact=artifact):
                result = self.run_job(["--artifact", artifact])
                self.assertEqual(result.returncode, 2)
                self.assertIn(b"crossfeed: artifact ID", result.stderr)
        self.assertEqual(self.records(), [])
        self.assertFalse((self.home / "jobs").exists())

    def test_role_file_sends_exact_prompt_bytes_and_saves_only_brief(self):
        preamble = load_crossfeed().PREAMBLE_READ.encode("utf-8")
        role_file = self.root / "role.md"
        brief = b"Retain brief whitespace \r\n\r\n"
        body = "\nReview café. \n".encode("utf-8")
        crlf_body = body.replace(b"\n", b"\r\n")
        for content, expected in (
            (b"---\nname: reviewer\n---\n" + body, body),
            (b"---\r\nname: reviewer\r\n---\r\n" + crlf_body, crlf_body),
            (b"\xef\xbb\xbf---\nname: reviewer\n---\n" + body, body),
            (b"  ---\n" + body, b"  ---\n" + body),
            (b"x" * 65536, b"x" * 65536),
        ):
            with self.subTest(prefix=content[:40]):
                role_file.write_bytes(content)
                result = self.run_job(["--role-file", "role.md"], brief=brief, mode="echo")
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual((self.job_dir() / "brief.md").read_bytes(), brief)
                self.assertEqual((self.job_dir() / "result.md").read_bytes(),
                                 b"\n\n".join((preamble, expected, brief)))
                self.assertEqual(self.records()[-1]["role_file"], str(role_file.resolve()))

    def test_invalid_role_files_are_usage_errors(self):
        role = self.root / "role.md"
        for content, error in (
            (None, b"requires an existing file"),
            (b"", b"must contain a role"),
            (b"---\nname: reviewer\n---\n  \r\n", b"must contain a role"),
            (b"---\nname: reviewer\n--- \n", b"unterminated frontmatter"),
            (b"x" * 65537, b"exceeds 64 KiB"),
            (b"\xff", b"must be UTF-8"),
        ):
            with self.subTest(content=content and content[:40]):
                if content is not None:
                    role.write_bytes(content)
                result = self.run_job(["--role-file", str(role)])
                self.assertEqual(result.returncode, 2)
                self.assertIn(error, result.stderr)
        self.assertEqual(self.records(), [])

    def test_resume_rejects_role_file(self):
        role = self.root / "role.md"
        role.write_text("Review the draft.", encoding="utf-8")
        self.assertEqual(self.run_job(["--role-file", str(role)]).returncode, 0)
        first = self.records()[-1]
        resume = ["--resume", first["id"]]
        result = self.run_job(resume + ["--role-file", str(role)])
        self.assertEqual(result.returncode, 2)
        self.assertIn(b"--role-file cannot be combined with --resume", result.stderr)
        self.assertEqual(self.run_job(resume).returncode, 0)
        self.assertIsNone(self.records()[-1]["role_file"])

    def test_invalid_output_schemas_are_usage_errors(self):
        schema = self.root / "schema.json"
        for content in (None, b"", b"\xef\xbb\xbf{}", b"{invalid}", b"[]", b'{"value": NaN}'):
            with self.subTest(content=content):
                if content is not None:
                    schema.write_bytes(content)
                result = self.run_job(["--output-schema", str(schema)])
                self.assertEqual(result.returncode, 2)
                self.assertIn(b"crossfeed: --output-schema", result.stderr)
        self.assertEqual(self.records(), [])
        self.assertFalse((self.home / "jobs").exists())

    def test_output_schema_reaches_fresh_and_resume_commands_when_supplied(self):
        schema = self.root / "schema opts.json"
        schema.write_text('{"type": "object"}', encoding="utf-8")
        work = self.root / "work"
        work.mkdir()
        argv_file = self.root / "schema-argv.json"
        env = {"FAKE_CODEX_ARGV": str(argv_file)}
        flags = ["--output-schema", schema.name]
        result = self.run_job(["--dir", str(work)] + flags, **env)
        self.assertEqual(result.returncode, 0, result.stderr)
        first = self.records()[-1]
        for resume in (False, True):
            with self.subTest(resume=resume):
                if resume:
                    result = self.run_job(["--resume", first["id"]] + flags, **env)
                    self.assertEqual(result.returncode, 0, result.stderr)
                argv = json.loads(argv_file.read_text())
                self.assertEqual(argv[1:3], ["exec", "resume" if resume else "--skip-git-repo-check"])
                self.assertEqual(argv[argv.index("--output-schema") + 1], str(schema.resolve()))
                self.assertEqual(self.records()[-1]["output_schema"], str(schema.resolve()))
        result = self.run_job(["--resume", first["id"]], **env)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("--output-schema", json.loads(argv_file.read_text()))
        self.assertIsNone(self.records()[-1]["output_schema"])

    def test_write_job_footer(self):
        result = self.run_job(["--write"])
        self.assertEqual(result.returncode, 0, result.stderr)
        record, = self.records()
        self.assertEqual(result.stdout.decode().splitlines()[-1],
                         "[crossfeed] record the outcome: python3 -I {} check {} -- <your check command>"
                         .format(shlex.quote(str(CROSSFEED)), record["id"]))

    def run_job(self, args=(), brief=b"Implement the parser. Check: python3 -m unittest\n", mode="ok", **env):
        return run_crossfeed(["run", "--dir", str(self.root), *args], stdin=brief,
                         env=dict(self.env, FAKE_CODEX=mode, **env), cwd=self.root)

    def records(self):
        return [row for row in load_crossfeed().read_ledger() if row["type"] != "review-start"]

    def job_dir(self):
        return self.home / "jobs" / self.records()[-1]["id"]

    def test_launch_readings_use_stale_cache_without_a_probe_or_lock(self):
        path = self.home / "claude-usage.json"
        log = self.root / "claude.log"
        now = int(time.time())
        old = now - 10 * 86400
        model = {"label": "Opus", "family": "opus", "used_percent": 0, "resets_at": None}
        cache = {"read_at": old, "result": {"source": "usage", "error": None, "buckets": [model]},
                 "admission": {"status": "read", "fiveHour": {"status": "absent"},
                               "sevenDay": {"status": "read", "percentUsed": 42, "resetsAt": (old + 3000) * 1000}}}
        week = {"limit": "Claude 7-day", "read_at": old, "used_percent": 42,
                "resets_at": old + 3000, "source": "usage"}
        opus = {"limit": "Claude Opus", "read_at": old, "used_percent": 0, "resets_at": None, "source": "usage"}
        for data, expected in [(None, []), ("{", []), ([], []), (dict(cache, read_at=now + 600), []),
                               (cache, [week, opus]), (dict(cache, admission=None), [opus]),
                               (dict(cache, result=[]), [week]),
                               (dict(cache, result=dict(cache["result"], buckets=[None, model])), [week, opus])]:
            if data is not None:
                path.write_text(data if isinstance(data, str) else json.dumps(data))
            result = self.run_job(FAKE_CLAUDE_LOG=str(log))
            self.assertEqual(result.returncode, 0, result.stderr)
            codex, *claude = self.records()[-1]["readings"]
            self.assertEqual(codex["source"], "app-server")
            self.assertCountEqual(claude, expected)
        path.write_text(json.dumps(cache))
        limits = {"primary": {"usedPercent": 90, "windowDurationMins": 1440},
                  "secondary": {"usedPercent": 0, "windowDurationMins": 10080}}
        self.assertEqual(self.run_job(FAKE_CODEX_RATE_LIMITS=json.dumps(limits)).returncode, 75)
        stop = self.records()[-1]
        self.assertEqual(stop["codex_weekly"], 0)
        codex, *claude = stop["readings"]
        self.assertEqual(codex, {"limit": "Codex", "read_at": codex["read_at"], "source": "app-server",
                                 "used_percent": 0, "resets_at": None})
        self.assertCountEqual(claude, [week, opus])
        self.assertFalse(log.exists())
        self.assertFalse((self.home / "claude-usage.lock").exists())

    def test_ok_job(self):
        result = self.run_job(["--kind", "subagent", "--session", "session-1"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(b"ok:", result.stdout)
        record, = self.records()
        self.assertEqual(set(record), {
            "v", "type", "ts", "id", "session", "kind", "dir", "write", "sandbox", "worktree",
            "effort", "model", "model_source", "effort_source", "stakes", "owner_ok", "cause", "started", "wall_s", "status", "exit", "tokens", "codex_thread",
            "readings", "codex_edited", "resume_of", "brief_file", "artifact", "round", "role_file", "output_schema",
        })
        self.assertEqual(record["type"], "job")
        self.assertEqual(record["status"], "done")
        self.assertEqual(record["exit"], 0)
        self.assertNotIn("tier", record)
        self.assertEqual(record["kind"], "subagent")
        self.assertEqual(record["session"], "session-1")
        self.assertRegex(record["started"], r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{6}Z\Z")
        self.assertIsNone(record["brief_file"])
        for field in ("artifact", "round", "role_file", "output_schema"):
            self.assertIsNone(record[field])
        self.assertEqual(record["tokens"], {"input": 12000, "cached": 500, "output": 321, "reasoning": 21})
        self.assertTrue(record["codex_thread"])
        self.assertEqual(record["effort"], "high")
        self.assertIs(record["write"], False)
        self.assertEqual(record["dir"], str(self.root.resolve()))
        self.assertIsNone(record["resume_of"])
        state = json.loads((self.job_dir() / "state.json").read_text())
        self.assertEqual(state["status"], "done")
        self.assertEqual({path.name for path in self.job_dir().iterdir()},
                         {"brief.md", "events.jsonl", "stderr.log", "result.md", "state.json"})
        lines = result.stdout.decode().splitlines()
        self.assertTrue(any("codex tokens 12321" in line for line in lines))
        self.assertTrue(lines[-2].startswith("[crossfeed] full result: "))
        self.assertEqual(lines[-1],
                         "[crossfeed] once you have checked its claims, record whether you used this result: "
                         "python3 -I {} used {} <yes|partly|no>".format(shlex.quote(str(CROSSFEED)), record["id"]))

    def test_argv_passed_to_codex(self):
        argv_file = self.root / "argv.json"
        for args in ([], ["--write", "--effort", "xhigh", "--model", "m", "--worktree"]):
            with self.subTest(args=args):
                result = self.run_job(args, FAKE_CODEX_ARGV=str(argv_file))
                self.assertEqual(result.returncode, 0, result.stderr)
                argv = json.loads(argv_file.read_text())
                self.assertEqual(argv[1:4], ["exec", "--skip-git-repo-check", "--json"])
                self.assertNotIn("-s", argv)
                self.assertEqual(argv[argv.index("-C") + 1], str(self.root.resolve()))
                self.assertEqual(argv[-1], "-")
                self.assertIn('project_doc_fallback_filenames=["CLAUDE.md"]', argv)
                if args:
                    self.assertIn('model_reasoning_effort="xhigh"', argv)
                    self.assertEqual(argv[argv.index("-m") + 1], "m")
                    self.assertIn("--worktree", argv)
                else:
                    self.assertIn('model_reasoning_effort="high"', argv)
                    self.assertEqual(argv[argv.index("-m") + 1], "gpt-6.2-sol")

    def test_fresh_and_resumed_jobs_use_user_permissions_for_both_roles(self):
        argv_file = self.root / "argv.json"
        for write in (False, True):
            with self.subTest(write=write):
                flags = ["--write"] if write else []
                fresh = self.run_job(flags, FAKE_CODEX_ARGV=str(argv_file))
                self.assertEqual(fresh.returncode, 0, fresh.stderr)
                job = self.records()[-1]
                outputs = [(fresh, json.loads(argv_file.read_text()), job)]
                resumed = self.run_job(["--resume", job["id"]], FAKE_CODEX_ARGV=str(argv_file))
                self.assertEqual(resumed.returncode, 0, resumed.stderr)
                outputs.append((resumed, json.loads(argv_file.read_text()), self.records()[-1]))
                for result, argv, record in outputs:
                    for flag in ("-s", "--sandbox", "-a", "--ask-for-approval"):
                        self.assertNotIn(flag, argv)
                    overrides = [argv[index + 1] for index, arg in enumerate(argv) if arg == "-c"]
                    self.assertEqual(overrides, ['model_reasoning_effort="high"', 'project_doc_fallback_filenames=["CLAUDE.md"]'])
                    self.assertIs(record["write"], write)
                    self.assertEqual(record["sandbox"], "workspace-write" if write else "read-only")
                    self.assertNotIn("profile", record)
                    self.assertIn(b"; write; codex tokens " if write else b"; read; codex tokens ", result.stdout)

    def assert_run_model(self, args, model, source, **env):
        argv_file = self.root / "model-argv.json"
        result = self.run_job(args, FAKE_CODEX_ARGV=str(argv_file), **env)
        self.assertEqual(result.returncode, 0, result.stderr)
        argv = json.loads(argv_file.read_text())
        if model is None:
            self.assertNotIn("-m", argv)
        else:
            self.assertEqual(argv[argv.index("-m") + 1], model)
        record = self.records()[-1]
        self.assertEqual((record["model"], record["model_source"]), (model, source))
        return record

    def list_models(self, *models):
        self.env["FAKE_CODEX_MODEL_PAGES"] = json.dumps([
            {"data": [{"model": slug, "hidden": False} for slug in models], "nextCursor": None}])

    def test_review_usage_limit_is_not_reviewed(self):
        result = self.run_job(["--kind", "review"], mode="limit")
        self.assertEqual(result.returncode, 75)
        self.assertIn(b"This review did not run.", result.stdout)
        self.assertIn(b"Report it as not reviewed and rerun the same command after the Codex reset.", result.stdout)
        self.assertNotIn(b"do this work on Claude", result.stdout)

    def test_run_rejects_tier(self):
        result = self.run_job(["--tier", "B"])
        self.assertEqual(result.returncode, 2)
        self.assertIn(b"unrecognized arguments: --tier", result.stderr)
        self.assertEqual(self.records(), [])

    def test_subagent_judgment_does_not_depend_on_tier(self):
        job = self.assert_run_model(["--kind", "subagent"], "judge", "env",
                                    CROSSFEED_JUDGMENT_MODEL="judge", FAKE_CODEX_APPSERVER="model-error")
        self.assertNotIn("tier", job)

    def test_role_stakes_table(self):
        self.list_models("exec-model", "judge-model")
        env = dict(CROSSFEED_EXECUTION_MODEL="exec-model", CROSSFEED_JUDGMENT_MODEL="judge-model")
        for kind, judge in (("review", True), ("research", True), ("subagent", True),
                            ("task", False), ("custom", False)):
            for important in (True, False):
                stakes = "important" if important else "routine"
                args = ["--kind", kind] + (["--stakes", stakes] if important else [])
                with self.subTest(kind=kind, stakes=stakes):
                    model = "judge-model" if important or judge else "exec-model"
                    job = self.assert_run_model(args, model, "env", **env)
                    effort = "xhigh" if important and judge else "high"
                    self.assertEqual((job["stakes"], job["effort"], job["effort_source"]), (stakes, effort, "table"))
                    self.assertIn('model_reasoning_effort="{}"'.format(effort),
                                  json.loads((self.root / "model-argv.json").read_text()))

    def test_missing_slug(self):
        self.list_models("other")
        for args, var in (([], "EXECUTION"), (["--kind", "review"], "JUDGMENT"),
                          (["--model", "missing"], "EXECUTION")):
            argv = self.root / "argv"
            result = self.run_job(args, FAKE_CODEX_ARGV=str(argv))
            self.assertEqual(result.returncode, 2)
            self.assertIn(("CROSSFEED_" + var + "_MODEL").encode(), result.stderr)
            self.assertFalse(argv.exists())

    def test_unreadable_cache(self):
        cache = Path(self.env["CODEX_HOME"]) / "models_cache.json"
        cache.mkdir(parents=True)  # open() fails even when tests run with elevated privileges.
        self.env["FAKE_CODEX_APPSERVER"] = "model-error"
        self.assert_run_model([], "gpt-6.2-sol", "table-unverified")
        self.assert_run_model(["--kind", "review"], "gpt-6.2-astra", "table-unverified")

    def test_flags_beat_env_and_resume_ignores_changed_pins(self):
        job = self.assert_run_model(["--kind", "review", "--stakes", "important",
                                     "--model", "custom", "--effort", "low"],
                                    "custom", "flag", CROSSFEED_JUDGMENT_MODEL="other")
        self.assertEqual((job["effort"], job["effort_source"]), ("low", "flag"))
        resumed = self.assert_run_model(["--resume", job["id"]], "custom", "resume",
                                        CROSSFEED_JUDGMENT_MODEL="", CROSSFEED_EXECUTION_MODEL="new")
        self.assertEqual((resumed["stakes"], resumed["effort"], resumed["effort_source"]),
                         ("important", "low", "resume"))

    def test_flag_sources_and_resume(self):
        job = self.assert_run_model(["--model", "custom", "--effort", "max", "--stakes", "important"], "custom", "flag")
        self.assertEqual((job["effort"], job["effort_source"]), ("max", "flag"))
        resume = ["--resume", job["id"]]
        for extra, effort, source in (([], "max", "resume"), (["--effort", "medium"], "medium", "flag")):
            result = self.assert_run_model(resume + extra, "custom", "resume")
            self.assertEqual((result["stakes"], result["effort"], result["effort_source"]), ("important", effort, source))
        for flag, value in (("--model", "custom"), ("--stakes", "important")):
            refused = self.run_job(resume + [flag, value])
            self.assertIn(flag.encode(), refused.stderr)
            self.assertNotEqual(refused.returncode, 0)

    def test_legacy_null_resume(self):
        load_crossfeed().append_ledger({"type": "job", "id": "legacy", "dir": str(self.root), "model": None,
                                        "effort": "low", "codex_thread": "thread"})
        job = self.assert_run_model(["--resume", "legacy"], None, "legacy-unknown")
        self.assertEqual((job["effort"], job["stakes"]), ("low", "routine"))

    review = ["--kind", "review", "--artifact", "draft"]

    def test_concurrent_fresh_review(self):
        ready, release = self.root / "ready", self.root / "release"
        with ThreadPoolExecutor(max_workers=2) as pool:
            launches = [pool.submit(self.run_job, self.review, mode="hold",
                                    FAKE_CODEX_READY=str(ready), FAKE_CODEX_RELEASE=str(release)) for _ in range(2)]
            try:
                finished, running = wait(launches, timeout=10, return_when=FIRST_COMPLETED)
                self.assertEqual((len(finished), len(running)), (1, 1))
                refusal = finished.pop().result()
                self.assertEqual(refusal.returncode, 2)
                self.assertIn(b"--owner-ok", refusal.stderr)
                self.assertEqual([r["type"] for r in load_crossfeed().read_ledger()], ["review-start"])
            finally:
                release.touch()
        self.assertTrue(ready.exists())
        self.assertEqual(running.pop().result().returncode, 0)
        self.assertEqual([r["type"] for r in load_crossfeed().read_ledger()], ["review-start", "job"])

    def test_third_resume_and_owner_words(self):
        args = self.review
        for _ in range(3):
            result = self.run_job(args)
            self.assertEqual(result.returncode, 0, result.stderr)
            args = self.review + ["--resume", self.records()[-1]["id"]]
        refused = self.run_job(args)
        self.assertEqual(refused.returncode, 2)
        self.assertIn(b"--owner-ok", refused.stderr)
        result = self.run_job(args + ["--owner-ok", "  Check before publication  "])
        self.assertEqual(result.returncode, 0, result.stderr)
        for row in load_crossfeed().read_ledger()[-2:]:
            self.assertEqual(row["owner_ok"], "Check before publication")

    def successful_review(self, *flags):
        result = self.run_job(self.review + list(flags))
        self.assertEqual(result.returncode, 0, result.stderr)
        return self.records()[-1]["id"]

    def test_untagged_resume_cannot_bypass_review_bound(self):
        root = self.successful_review()
        first = self.successful_review("--resume", root)
        self.successful_review("--resume", first)

        self.assertEqual(self.run_job(["--kind", "review"]).returncode, 0)
        ledger = load_crossfeed().read_ledger()
        parent = ledger[-1]["id"]
        exits = []
        for flags in (["--artifact", "draft"], [], [], []):
            result = self.run_job(["--kind", "review", "--resume", parent] + flags)
            exits.append(result.returncode)
            if result.returncode:
                break
            parent = self.records()[-1]["id"]
        self.assertEqual(exits, [2])
        self.assertEqual(result.stderr, b"crossfeed: start a fresh tagged review instead\n")
        self.assertEqual(load_crossfeed().read_ledger(), ledger)

    def test_review_refuses_legacy_chain_labeled_on_resume(self):
        cf = load_crossfeed()
        # Before 0.6, a job row recorded the label acquired on resume.
        for job, parent, artifact, round_number in (
            ("acceptance", None, "draft", 1), ("check1", "acceptance", "draft", 2),
            ("check2", "check1", "draft", 3), ("untagged", None, None, None),
            ("labeled", "untagged", "draft", 4),
        ):
            cf.append_ledger({"type": "job", "kind": "review", "status": "done", "id": job,
                              "dir": str(self.root), "resume_of": parent, "artifact": artifact,
                              "round": round_number, "codex_thread": "old-thread" if job in ("untagged", "labeled")
                              else "acceptance-thread"})
        original = cf.read_ledger()
        parent = "labeled"
        exits = []
        for _ in range(4):
            result = self.run_job(["--kind", "review", "--resume", parent])
            exits.append(result.returncode)
            if result.returncode == 0:
                parent = self.records()[-1]["id"]
        self.assertEqual(exits, [2, 2, 2, 2])
        message = b"crossfeed: start a fresh tagged review instead\n"
        self.assertEqual(result.stderr, message)
        override = self.run_job(self.review + ["--resume", parent, "--owner-ok", "Check again"])
        self.assertEqual((override.returncode, override.stderr), (2, message))
        self.assertEqual(cf.read_ledger(), original)

    def test_review_resume_from_task_root(self):
        for flags in ([], ["--artifact", "draft"]):
            with self.subTest(flags=flags):
                self.assertEqual(self.run_job(["--kind", "task"] + flags).returncode, 0)
                parent = self.records()[-1]["id"]
                result = self.run_job(["--kind", "review", "--resume", parent])
                if flags:
                    self.assertEqual(result.returncode, 2)
                    self.assertEqual(result.stderr, b"crossfeed: start a fresh tagged review instead\n")
                else:
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertIsNone(self.records()[-1]["artifact"])

    def test_timed_out_review_bounds_resumes(self):
        result = self.run_job(self.review + ["--timeout", "0.02"], mode="hold",
                              FAKE_CODEX_READY=str(self.root / "ready"), FAKE_CODEX_RELEASE=str(self.root / "release"))
        self.assertEqual(result.returncode, 124, result.stderr)
        root = self.records()[-1]
        self.assertTrue(root["codex_thread"])
        first = self.successful_review("--resume", root["id"])
        second = self.successful_review("--resume", first)
        refused = self.run_job(self.review + ["--resume", second])
        self.assertEqual(refused.returncode, 2, refused.stderr)
        self.assertIn(b"--owner-ok", refused.stderr)
        self.successful_review()  # The timed-out root did not consume the fresh review.

    def test_older_review_bounds_resumes(self):
        older = self.successful_review()
        newer = self.successful_review("--owner-ok", "Review the new scope")
        first = self.successful_review("--resume", older)
        self.successful_review("--resume", first)
        refused = self.run_job(self.review + ["--resume", older])
        self.assertEqual(refused.returncode, 2, refused.stderr)
        self.assertIn(b"--owner-ok", refused.stderr)
        self.successful_review("--resume", newer)

    def test_latest_fresh_review_chain(self):
        older = self.successful_review()
        latest = self.successful_review("--owner-ok", "Review the revised scope")
        self.successful_review("--resume", older)
        followup = self.successful_review("--resume", latest, "--kind", "task")
        check = self.successful_review("--resume", followup)
        self.successful_review("--resume", check)
        result = self.run_job(self.review + ["--resume", latest])
        self.assertEqual(result.returncode, 2)
        self.assertIn(b"--owner-ok", result.stderr)

    def test_invalid_owner_words(self):
        for text in ("", "  ", "x" * 501):
            result = self.run_job(self.review + ["--owner-ok", text])
            self.assertEqual(result.returncode, 2)
        self.assertEqual(load_crossfeed().read_ledger(), [])

    def test_failed_review_releases_slot(self):
        self.assertEqual(self.run_job(self.review, mode="fail").returncode, 1)
        self.assertEqual(self.run_job(self.review).returncode, 0)

    def test_expired_review_start(self):
        cf = load_crossfeed()
        row = {"type": "review-start", "id": "orphan", "kind": "review", "artifact": "draft",
               "resume_of": None, "timeout": 1, "start_time": time.time() - 650}
        cf.append_ledger(row)
        self.assertIn(b"--owner-ok", self.run_job(self.review).stderr)
        row["start_time"] -= 20
        cf.append_ledger(row)
        self.assertEqual(self.run_job(self.review).returncode, 0)

    def test_untagged_reviews(self):
        for _ in range(3):
            self.assertEqual(self.run_job(["--kind", "review"]).returncode, 0)
        self.assertTrue(all(row["type"] == "job" for row in load_crossfeed().read_ledger()))
        self.assertEqual(self.run_job(self.review).returncode, 0)

    def test_empty_brief_is_usage_error(self):
        for brief in (b"", b"  \r\n"):
            with self.subTest(brief=brief):
                result = self.run_job(brief=brief)
                self.assertEqual(result.returncode, 2)
                self.assertIn(b"brief", result.stderr.lower())
                self.assertEqual(self.records(), [])
                self.assertFalse((self.home / "jobs").exists())

    def test_brief_reaches_codex_unchanged(self):
        brief = "$(touch pwned)\r\n`touch pwned`\r\nCROSSFEED_BRIEF_EOF\r\n检查 naïve\r\n".encode()
        for args, preamble in (([], "PREAMBLE_READ"), (["--write"], "PREAMBLE_WRITE")):
            with self.subTest(args=args):
                result = self.run_job(args, brief=brief, mode="echo")
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual((self.job_dir() / "brief.md").read_bytes(), brief)
                self.assertEqual((self.job_dir() / "result.md").read_bytes(),
                                 getattr(load_crossfeed(), preamble).encode() + b"\n\n" + brief)
                self.assertFalse((self.root / "pwned").exists())

    def test_failure_has_log_lines(self):
        result = self.run_job(mode="fail")
        self.assertEqual(result.returncode, 1)
        self.assertIn(b"[crossfeed] last log lines:", result.stdout)
        self.assertIn(b"boom", result.stdout)
        self.assertNotIn(b"ok:", result.stdout)
        self.assertEqual(self.records()[-1]["status"], "failed")

    def test_logged_out_has_clear_failure(self):
        result = self.run_job(mode="logged-out")
        self.assertEqual(result.returncode, 1)
        self.assertIn(b"Not logged in", result.stdout)
        self.assertIn(b"[crossfeed] last log lines:", result.stdout)

    def test_limit_exit_75(self):
        result = self.run_job(mode="limit")
        self.assertEqual(result.returncode, 75)
        self.assertIn(b"Do not retry on Codex; do this work on Claude.", result.stdout)
        self.assertEqual(self.records()[-1]["status"], "limit")

    def test_recoverable_error_events_keep_success_and_print_notice(self):
        for args in ([], ["--write"]):
            with self.subTest(args=args):
                result = self.run_job(args, mode="recoverable")
                self.assertEqual(result.returncode, 0, (result.stdout, result.stderr))
                self.assertEqual(self.records()[-1]["status"], "done")
                self.assertIn(b"ok:", result.stdout)
                lines = result.stdout.decode().splitlines()
                job_line = next(index for index, line in enumerate(lines) if line.startswith("[crossfeed] job "))
                notice = "[crossfeed] codex reported 2 recoverable error event(s); see {}".format(
                    self.job_dir() / "events.jsonl")
                self.assertEqual(lines[job_line + 1], notice)
                self.assertEqual(lines.count(notice), 1)

    def test_recoverable_error_without_result_still_fails(self):
        result = self.run_job(mode="recoverable-noresult")
        self.assertEqual(result.returncode, 1)
        self.assertEqual(self.records()[-1]["status"], "failed")
        self.assertIn(b"[crossfeed] Codex exited 0 without a result.", result.stdout)
        self.assertNotIn(b"recoverable error event(s)", result.stdout)

    def test_usage_limit_requires_nonzero_exit(self):
        result = self.run_job(mode="recovered-limit")
        self.assertEqual(result.returncode, 0, (result.stdout, result.stderr))
        self.assertEqual(self.records()[-1]["status"], "done")
        self.assertIn(b"1 recoverable error event(s)", result.stdout)
        result = self.run_job(mode="limit-with-result")
        self.assertEqual(result.returncode, 75)
        self.assertEqual(self.records()[-1]["status"], "limit")
        self.assertNotIn(b"ok:", result.stdout)
        self.assertNotIn(b"recoverable error event(s)", result.stdout)

    def test_timeout_kills_process_group(self):
        pidfile = self.root / "child.pid"
        start = time.monotonic()
        try:
            result = self.run_job(["--timeout", "0.05"], mode="hang", FAKE_CODEX_PIDFILE=str(pidfile))
            self.assertEqual(result.returncode, 124, (result.stdout, result.stderr))
            self.assertLess(time.monotonic() - start, 15)
            self.assertIn(b"stopped after 0.05 minutes.", result.stdout)
            self.assertEqual(self.records()[-1]["status"], "timeout")
            self.assertTrue(pidfile.exists())
            with self.assertRaises(ProcessLookupError):
                os.kill(int(pidfile.read_text()), 0)
        finally:
            if pidfile.exists():
                try:
                    os.kill(int(pidfile.read_text()), signal.SIGKILL)
                except ProcessLookupError:
                    pass

    def test_dispatcher_signals_stop_the_entire_group_and_record_interrupted(self):
        for signum in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            with self.subTest(signal=signum):
                pidfile = self.root / (str(signum) + ".pid")
                observed = self.root / (str(signum) + ".jsonl")
                output_args = ["--json"] if signum == signal.SIGTERM else []
                dispatcher = subprocess.Popen(
                    [sys.executable, "-I", str(CROSSFEED), "run", "--dir", str(self.root), *output_args],
                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                    env=dict(self.env, FAKE_CODEX="hang", FAKE_CODEX_PIDFILE=str(pidfile),
                             FAKE_CODEX_INTERRUPT_LEDGER=str(observed)))
                group = None
                try:
                    dispatcher.stdin.write(b"Hang until interrupted.\n")
                    dispatcher.stdin.close()
                    dispatcher.stdin = None
                    deadline = time.monotonic() + 20
                    while not pidfile.exists() and time.monotonic() < deadline:
                        time.sleep(0.01)
                    self.assertTrue(pidfile.exists(), "fake Codex never started")
                    descendant = int(pidfile.read_text())
                    group = os.getpgid(descendant)
                    dispatcher.send_signal(signum)
                    stdout, stderr = dispatcher.communicate(timeout=30)
                    self.assertEqual(dispatcher.returncode, 130, (stdout, stderr))
                    if output_args:
                        self.assertEqual(stderr, b"")
                    else:
                        self.assertIn(b"[crossfeed] job ", stdout)
                        self.assertIn(b"[crossfeed] interrupted; Codex was stopped.\n", stdout)
                    self.assertNotIn(b"Traceback", stderr)
                    record = self.records()[-1]
                    self.assertEqual((record["status"], record["exit"]), ("interrupted", 130))
                    at_signal = [json.loads(line) for line in observed.read_text().splitlines()]
                    if output_args:
                        self.assertEqual(at_signal[-1], record)
                        self.assertEqual(record["codex_thread"], "fake-thread-1")
                        self.assertIn(record["sandbox"], ("read-only", "workspace-write"))
                    else:
                        self.assertNotIn(record["id"], [row["id"] for row in at_signal])
                    self.assertEqual(sum(row["id"] == record["id"] for row in self.records()), 1)
                    if output_args:
                        self.assertEqual(json.loads(stdout), {
                            "id": record["id"], "status": "interrupted", "exit": 130,
                            "result_path": str(self.job_dir() / "result.md"), "result": "", "codex_edited": [], "codex_api_key_set": False, "truncated": False,
                        })
                    state = json.loads((self.job_dir() / "state.json").read_text())
                    self.assertEqual((state["status"], state["exit"]), ("interrupted", 130))
                    if signum == signal.SIGTERM:
                        argv = self.root / "resumed-argv"
                        resumed = self.run_job(["--resume", record["id"]], FAKE_CODEX_ARGV=str(argv))
                        self.assertEqual(resumed.returncode, 0, resumed.stderr)
                        self.assertEqual(json.loads(argv.read_text())[1:4], ["exec", "resume", "fake-thread-1"])
                    with self.assertRaises(ProcessLookupError):
                        os.kill(descendant, 0)
                    with self.assertRaises(ProcessLookupError):
                        os.killpg(group, 0)
                finally:
                    if group is not None:
                        try:
                            os.killpg(group, signal.SIGKILL)
                        except ProcessLookupError:
                            pass
                    if dispatcher.poll() is None:
                        dispatcher.kill()
                    dispatcher.communicate()

    def test_json_preamble_follows_the_briefs_format(self):
        brief = "格式\r\nReturn one JSON object.\n".encode()
        preamble = ("The given directory is your workspace: make any changes only inside it. You may read "
                    "the files and directories the brief names, wherever they are. Never push, commit or post "
                    "to any service. Print no secrets. Answer in the form the brief asks for.").encode()
        for args in ([], ["--write"]):
            with self.subTest(args=args):
                result = self.run_job(["--json", *args], brief=brief, mode="echo")
                self.assertEqual(result.returncode, 0, result.stderr)
                role = (b" Change files only inside that directory and run the check the brief states." if args
                        else b" Do not change any project file. You may write temporary files.")
                self.assertEqual((self.job_dir() / "result.md").read_bytes(), preamble + role + b"\n\n" + brief)

    def test_json_failed_file_change_is_not_reported_as_an_edit(self):
        result = self.run_job(["--json"], mode="failed-patch")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["codex_edited"], [])
        self.assertEqual(self.records()[-1]["codex_edited"], [])
        self.assertNotIn(b"never-created", result.stderr)

    def test_json_done_preserves_unicode_and_caps_result(self):
        for mode in ("unicode-result", "big", "boundary", "one-line"):
            with self.subTest(mode=mode):
                result = self.run_job(["--json"], mode=mode)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(len(result.stdout.splitlines()), 1)
                data = json.loads(result.stdout)
                record = self.records()[-1]
                path = self.home / "jobs" / record["id"] / "result.md"
                expected = {"unicode-result": "\ufeff检查 naïve\n下一行\n", "big": "line of result\n" * 60,
                            "boundary": "", "one-line": ""}[mode]
                self.assertEqual(data, {"id": record["id"], "status": "done", "exit": 0,
                                        "result_path": str(path), "result": expected,
                                        "codex_edited": [], "codex_api_key_set": False,
                                        "truncated": mode != "unicode-result"})
                self.assertEqual(result.stderr, b"")
                if mode == "unicode-result":
                    self.assertEqual(path.read_bytes(), "\ufeff检查 naïve\r\n下一行\r\n".encode("utf-8"))

    def test_json_missing_codex_reports_not_started(self):
        absent = str(self.root / "missing-codex")
        for flags in ([], ["--json"]):
            with self.subTest(flags=flags):
                result = self.run_job(flags, CROSSFEED_CODEX=absent)
                self.assertEqual(result.returncode, 127, result.stderr)
                if flags:
                    data = json.loads(result.stdout)
                    self.assertEqual((data["status"], data["exit"]), ("not-started", 127))
                    self.assertEqual(data["codex_edited"], [])
                    self.assertIn(absent, data["error"])
                    self.assertEqual(result.stderr, b"")
                else:
                    self.assertIn(absent.encode(), result.stdout)

    def test_json_process_creation_error_reports_not_started_and_keeps_cli_exit(self):
        shim = self.root / "broken-interpreter"
        shim.write_text("#!" + str(self.root / "absent-interpreter") + "\n", encoding="utf-8")
        shim.chmod(0o700)
        for output in ([], ["--json"]):
            with self.subTest(output=output):
                result = self.run_job(output, CROSSFEED_CODEX=str(shim))
                self.assertEqual(result.returncode, 1, result.stderr)
                if output:
                    data = json.loads(result.stdout)
                    self.assertEqual((data["status"], data["exit"]), ("not-started", 1))
                    self.assertIn("could not start codex", data["error"])
                    self.assertEqual(result.stderr, b"")
                else:
                    self.assertIn(b"could not start codex", result.stdout)
                self.assertEqual(self.records()[-1]["status"], "failed")

    def test_current_job_rows_support_legacy_reader_role_rules(self):
        new_jobs = []
        for write in (False, True):
            result = self.run_job(["--write"] if write else [])
            self.assertEqual(result.returncode, 0, result.stderr)
            row = self.records()[-1]
            legacy_row = {key: value for key, value in row.items() if key != "write"}
            self.assertEqual(legacy_row["sandbox"], "workspace-write" if write else "read-only")
            new_jobs.append(legacy_row)
        self.assertEqual(sum(row["sandbox"] == "read-only" and row["status"] == "done" for row in new_jobs), 1)
        for row in new_jobs:
            self.assertIn(row["sandbox"], ("read-only", "workspace-write"))
            self.assertTrue(row["codex_thread"])
            result = self.run_job(["--resume", row["id"]], mode="echo")
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIs(self.records()[-1]["write"], row["sandbox"] == "workspace-write")

    def test_json_reports_failed_empty_result_and_timeout(self):
        for mode, args, status, code in (("fail", [], "failed", 1), ("emptyresult", [], "failed", 1),
                                         ("hang", ["--timeout", "0.02"], "timeout", 124)):
            with self.subTest(mode=mode):
                result = self.run_job(["--json", *args], mode=mode, FAKE_CODEX_PIDFILE=str(self.root / "child"))
                self.assertEqual(result.returncode, code, result.stderr)
                record = self.records()[-1]
                path = self.home / "jobs" / record["id"] / "result.md"
                self.assertEqual(json.loads(result.stdout), {
                    "id": record["id"], "status": status, "exit": code, "result_path": str(path), "result": "",
                    "codex_edited": [], "codex_api_key_set": False, "truncated": False,
                })
                self.assertEqual(result.stderr, b"")

    def test_json_quota_refusal_and_empty_brief_have_no_job(self):
        limits = {"secondary": {"window_minutes": 10080, "used_percent": 86}}
        for brief, code in ((b"Review this.\n", 75), (b"", 2)):
            with self.subTest(code=code):
                result = self.run_job(["--json"], brief=brief, FAKE_CODEX_RATE_LIMITS=json.dumps(limits))
                data = json.loads(result.stdout)
                self.assertIn("85% stop" if code == 75 else "brief must not be empty", data.pop("error"))
                self.assertEqual(result.returncode, code, result.stderr)
                if code == 75:
                    self.assertIsNone(data.pop("until"))
                self.assertEqual(data, {
                    "id": None, "status": "not-started", "exit": code, "result_path": None, "result": "",
                    "codex_edited": [], "codex_api_key_set": False, "truncated": False,
                })
                self.assertEqual(result.stderr, b"")
        self.assertFalse((self.home / "jobs").exists())
        self.assertEqual([row["type"] for row in self.records()], ["stop"])

    def test_big_result_is_capped(self):
        result = self.run_job(mode="big")
        self.assertEqual(result.returncode, 0, result.stderr)
        text = result.stdout.split(b"[crossfeed]", 1)[0]
        self.assertLessEqual(len(text.splitlines()), 60)
        self.assertLessEqual(len(text), 8192)
        self.assertIn(b"[crossfeed] result truncated: full text in", result.stdout)
        self.assertEqual(len((self.job_dir() / "result.md").read_bytes().splitlines()), 10000)

    def test_output_separator_counts_toward_byte_cap(self):
        result = self.run_job(mode="boundary")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertLessEqual(len(result.stdout.split(b"[crossfeed]", 1)[0]), 8192)
        self.assertIn(b"[crossfeed] result truncated:", result.stdout)
        self.assertEqual((self.job_dir() / "result.md").read_bytes(), b"x" * 8192)

    def test_exit_zero_without_result_is_failure(self):
        for mode in ("noresult", "emptyresult", "unknown"):
            with self.subTest(mode=mode):
                result = self.run_job(mode=mode)
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn(b"[crossfeed] Codex exited 0 without a result.", result.stdout)
                self.assertEqual(self.records()[-1]["status"], "failed")

    def test_garbage_events_tolerated(self):
        result = self.run_job(mode="garbage")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(b"ok:", result.stdout)
        self.assertEqual(self.records()[-1]["tokens"]["input"], 12000)

    def test_stderr_diagnostics_do_not_turn_success_into_failure(self):
        result = self.run_job(mode="stderr-note")
        self.assertEqual(result.returncode, 0, (result.stdout, result.stderr))
        self.assertEqual(self.records()[-1]["status"], "done")
        self.assertIn(b"informational Codex diagnostic", (self.job_dir() / "stderr.log").read_bytes())

    def test_no_codex_on_path(self):
        empty_bin = self.root / "empty"
        empty_bin.mkdir()
        result = self.run_job(PATH=str(empty_bin))
        self.assertEqual(result.returncode, 127)
        self.assertIn(b"codex", result.stdout)
        self.assertIn(b"[crossfeed] last log lines:", result.stdout)
        self.assertEqual(self.records()[-1]["status"], "failed")

        self.assertEqual(self.records()[-1]["exit"], 127)
        detail = (self.job_dir() / "stderr.log").read_text()
        self.assertEqual(len(detail.splitlines()), 1)
        self.assertIn("codex was not found", detail)
        self.assertIn(str(empty_bin), detail)
        self.assertIn("CROSSFEED_CODEX", detail)

    def test_running_state_exists_before_codex_starts(self):
        result = self.run_job(mode="inspect-state")
        self.assertEqual(result.returncode, 0, (result.stdout, result.stderr))
        self.assertIn(b"ok:", result.stdout)

    def test_invalid_directory_and_timeout_are_usage_errors(self):
        for args in (["--dir", str(self.root / "missing")], ["--timeout", "0"],
                     ["--timeout", "nan"], ["--timeout", "-1"]):
            with self.subTest(args=args):
                result = self.run_job(args)
                self.assertEqual(result.returncode, 2)
                self.assertEqual(self.records(), [])

    def test_collision_exhaustion_exits_one_without_overwriting(self):
        crossfeed = load_crossfeed()
        existing = self.home / "jobs" / "20261117-010203-aaaa"
        existing.mkdir(parents=True)
        marker = existing / "brief.md"
        marker.write_bytes(b"original")
        stderr = io.StringIO()
        stdin = io.TextIOWrapper(io.BytesIO(b"new brief"))
        with patch.object(crossfeed, "new_job_id", return_value=existing.name), \
                patch.object(sys, "stdin", stdin), contextlib.redirect_stderr(stderr):
            code = crossfeed.main(["run", "--dir", str(self.root)])
        self.assertEqual(code, 1)
        self.assertIn("5 attempts", stderr.getvalue())
        self.assertEqual(marker.read_bytes(), b"original")
        self.assertEqual(self.records(), [])

    def test_default_directory_is_current_directory(self):
        result = run_crossfeed(["run"], stdin=b"brief", env=self.env, cwd=self.root)
        self.assertEqual(result.returncode, 0, result.stderr)
        record, = self.records()
        self.assertEqual(record["dir"], str(self.root.resolve()))
        self.assertNotIn("tier", record)
        self.assertEqual(record["kind"], "task")


class EventTests(CrossfeedCase):
    def test_cap_text_utf8(self):
        crossfeed = load_crossfeed()
        text = ("检" * 100 + "\r\n") * 60
        capped, truncated = crossfeed.cap_text(text)
        self.assertTrue(truncated)
        self.assertLessEqual(len(capped.encode("utf-8")), 8192)
        self.assertEqual(capped.encode().decode(), capped)
        self.assertTrue(capped.endswith("\r\n"))
        self.assertTrue(text.startswith(capped))
        self.assertEqual(crossfeed.cap_text("检" * 3000), ("", True))
        self.assertEqual(crossfeed.cap_text(""), ("", False))
        self.assertEqual(crossfeed.cap_text("naïve\nlast", max_lines=1), ("naïve\n", True))
        self.assertEqual(crossfeed.cap_text("abc", max_bytes=3), ("abc", False))

    def test_follow_events_consumes_complete_lines_once_then_drains_the_tail(self):
        crossfeed = load_crossfeed()
        path = self.root / "events.jsonl"
        usage = {"type": "turn.completed", "usage": {"input_tokens": 10, "output_tokens": 3}}
        first = json.dumps(usage).encode()
        tail = '{"type":"error","message":"检查"}'.encode()
        path.write_bytes(first + b"\r\nnot json\n" + first[:10])
        record = {"tokens": dict.fromkeys(("input", "cached", "output", "reasoning"), 0)}
        errors, edited = [], set()
        with path.open("rb") as reader:
            crossfeed._follow_events(reader, edited, errors, record)
            self.assertEqual(record["tokens"]["input"], 10)
            with path.open("ab") as writer:
                writer.write(first[10:] + b"\n" + tail)
            crossfeed._follow_events(reader, edited, errors, record)
            self.assertEqual(errors, [])
            crossfeed._follow_events(reader, edited, errors, record, final=True)
            crossfeed._follow_events(reader, edited, errors, record, final=True)
        self.assertEqual(record["tokens"], {"input": 20, "cached": 0, "output": 6, "reasoning": 0})
        self.assertEqual(errors, ["检查"])

    def test_usage_limit_accepts_both_apostrophes(self):
        crossfeed = load_crossfeed()
        for message in ("You've hit your usage limit", "You’ve hit your usage limit", "HIT YOUR USAGE LIMIT"):
            self.assertTrue(crossfeed.is_usage_limit([message]))
        self.assertFalse(crossfeed.is_usage_limit(["rate limit: try later", "Not logged in"]))
