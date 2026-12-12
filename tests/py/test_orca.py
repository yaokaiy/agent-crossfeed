import codecs
import contextlib
import datetime
import io
import json
import os
import shlex
import shutil
import signal
import subprocess
import sys
import time
from unittest.mock import patch

from helpers import CROSSFEED, CrossfeedCase, load_crossfeed, run_crossfeed
from test_decide import window


ACCOUNTS = ["account", "list", "--json"]
TASKS = ["orchestration", "task-list", "--environment", "local", "--full", "--json"]
SYSTEM = {"claude": {"accounts": []}, "codex": {"accounts": []}}
HOST_OVERRIDES = ("SSH_CONNECTION", "SSH_CLIENT", "SSH_TTY", "WSL_DISTRO_NAME", "WSL_INTEROP",
                  "CODEX_HOME", "CLAUDE_CONFIG_DIR")
PATH = ["orchestration", "worker-start"]
LOCAL = ["--environment", "local"]
START = PATH + LOCAL + ["--agent", "claude"]
BRIEF = ["--spec", "implement with pytest"]
STDIN = b"coordinator input\n"
RECEIPT = b'{"receipt":"orca"}\n' + STDIN
DIAGNOSTIC = b"orca diagnostic\n"

# Relative paths exercise the invocation cwd. Reading stdin on every call also
# checks that lookups see EOF and the final process receives the original input.
FAKE_ORCA = r'''
import json, os, sys
from pathlib import Path

args = sys.argv[1:]
with Path("argv.jsonl").open("a", encoding="utf-8") as log:
    print(json.dumps(args), file=log)
if args == ["account", "list", "--json"]:
    lookup = "account"
elif args[:2] == ["orchestration", "task-list"]:
    lookup = "task"
else:
    if not os.environ.get("ORCA_TEST_QUIET"):
        sys.stdout.buffer.write(b'{"receipt":"orca"}\n' + sys.stdin.buffer.read())
        print("orca diagnostic", file=sys.stderr)
    sys.exit(int(os.environ["ORCA_TEST_EXIT"]))
assert sys.stdin.buffer.read() == b""
print("private lookup diagnostic", file=sys.stderr)
print(Path(lookup + ".json").read_text(encoding="utf-8"))
sys.exit(int(os.environ.get("ORCA_TEST_" + lookup.upper(), "0")))
'''


class OrcaTests(CrossfeedCase):
    def setUp(self):
        super().setUp()
        self.cf = load_crossfeed()
        self.orca = self.bin / "orca"
        self.orca.write_text(f"#!{sys.executable} -I\n" + FAKE_ORCA, encoding="utf-8")
        self.orca.chmod(0o755)
        self.accounts = self.root / "account.json"
        self.accounts.write_text(json.dumps({"result": SYSTEM}))
        self.tasks = self.root / "task.json"
        self.log = self.root / "argv.jsonl"
        self.ledger = self.home / "ledger.jsonl"
        self.usage = self.root / "usage.txt"
        self.usage.write_text("Current session: 10% used")
        # Quota probes use fake executables and even the system-account paths
        # resolve beneath the test directory.
        for key in (*HOST_OVERRIDES, "ORCA_CLI_CWD", "ORCA_TERMINAL_HANDLE"):
            self.env.pop(key, None)
        self.env.update(HOME=str(self.root), FAKE_CLAUDE_STDOUT=str(self.usage), ORCA_TEST_EXIT="19")
        self.quota(10)

    def quota(self, used, reset=None):
        self.env["FAKE_CODEX_RATE_LIMITS"] = json.dumps({"primary": window(used, reset)})

    def invoke(self, args, movable=False):
        for path in (self.log, self.ledger):
            path.unlink(missing_ok=True)
        prefix = ["orca", "--movable"] if movable else ["orca"]
        return run_crossfeed([*prefix, "--", "orca", *args], STDIN, self.env, self.root)

    def calls(self):
        return [json.loads(line) for line in self.log.read_text().splitlines()]

    def row(self, action):
        row, = self.cf.read_ledger()
        self.assertEqual((row["type"], row["host"], row["action"]), ("admission", "orca", action))
        return row

    def started(self, result, calls, message=b""):
        self.assertEqual((result.returncode, result.stdout, result.stderr),
                         (int(self.env["ORCA_TEST_EXIT"]), RECEIPT, message + DIAGNOSTIC))
        self.assertEqual(self.calls(), calls)

    def passthrough(self, args, *lookups):
        self.started(self.invoke(args, movable=True), [*lookups, args])
        self.assertFalse(self.ledger.exists())

    def test_command_shape_and_placement_pass_through(self):
        for args in [
            [], ["orchestration", "worker-list"], START + BRIEF + ["extra"],
            ["--comment", *START, *BRIEF], START + BRIEF + ["--unknown=one"],
            PATH + ["--agent", "claude"] + BRIEF, START + BRIEF + ["--environment=remote"],
            PATH + LOCAL + BRIEF, START + BRIEF + ["--agent=other"],
            START, START + ["--spec-file=a", "--task=t"], START + BRIEF + ["--task=t"],
            START + BRIEF + ["--spec-file=a"], START + BRIEF + ["--effort=high"],
            START + ["--spec"], START + ["--spec", "--json"], START + BRIEF + ["--name="],
            START + BRIEF + ["--name", "--name=otherwise-valid"],
            START + BRIEF + ["--worktree=new-top-level"], START + BRIEF + ["--worktree=somewhere"],
            *[START + BRIEF + [flag] for flag in ("--help", "--full=true", "--json=false", "--keep-open=1")],
            *[START + BRIEF + ["--" + key, "value"] for key in
              ("on", "terminal", "retry-of", "retry-request", "pairing-code", "repo", "run")],
        ]:
            with self.subTest(args=args):
                self.passthrough(args)

    def test_host_overrides_and_ambient_selectors(self):
        args = START + BRIEF
        for key in HOST_OVERRIDES:
            with self.subTest(key=key), patch.dict(self.env, {key: " override "}):
                self.passthrough(args)
        self.env.update(ORCA_ENVIRONMENT="remote", ORCA_PAIRING_CODE="ambient", ORCA_REMOTE_PAIRING="1",
                        ORCA_TERMINAL_HANDLE="coordinator", **dict.fromkeys(HOST_OVERRIDES, " \t"))
        self.passthrough(PATH + ["--agent=claude", *BRIEF])
        self.started(self.invoke(args), [ACCOUNTS, args])
        row = self.row("run")
        self.assertEqual((row["session"], row["planned"], row["movable"], row["background"]),
                         ("coordinator", "claude", False, True))

    def test_accounts_must_confirm_both_system_signins(self):
        args = START + BRIEF
        for result in (None, {}, {"claude": SYSTEM["claude"]},
                       {**SYSTEM, "claude": {"accounts": ["managed"]}},
                       {**SYSTEM, "codex": {"accounts": ["managed"]}},
                       {**SYSTEM, "codex": {"accounts": {}}}):
            with self.subTest(result=result):
                self.accounts.write_text(json.dumps({"result": result}))
                self.passthrough(args, ACCOUNTS)
        self.accounts.write_text("invalid json")
        self.passthrough(args, ACCOUNTS)
        self.accounts.write_text(json.dumps({"result": SYSTEM}))
        self.env["ORCA_TEST_ACCOUNT"] = "1"
        self.passthrough(args, ACCOUNTS)

    def test_wsl_marker_bypasses_decision_only_on_linux(self):
        argv = ["orca", *START, *BRIEF]
        for platform, present, bypass in (("linux", True, True), ("linux", False, False), ("darwin", True, False)):
            with (self.subTest(platform=platform, present=present), patch.dict(os.environ, self.env, clear=True),
                  patch.object(sys, "platform", platform), patch.object(os.path, "exists", return_value=present) as exists,
                  patch.object(self.cf, "_orca_lookup", return_value=SYSTEM) as lookup,
                  patch.object(self.cf, "_admission_decision", return_value={"action": "run"}) as decide):
                self.assertEqual(self.cf._orca_plan(argv, False), argv)
                if platform == "linux":
                    exists.assert_called_once_with("/proc/sys/fs/binfmt_misc/WSLInterop")
                else:
                    exists.assert_not_called()
                if bypass:
                    lookup.assert_not_called()
                    decide.assert_not_called()
                else:
                    lookup.assert_called_once_with("orca", *ACCOUNTS)
                    decide.assert_called_once()

    def test_repeated_interleaved_flags_route_only_agent_in_both_directions(self):
        for agent, destination, used in (("claude", "codex", 10), ("codex", "claude", 100)):
            self.quota(used)
            for spelling in (["--agent", agent], ["--agent=" + agent]):
                with self.subTest(agent=agent, spelling=spelling):
                    prefix = ["--environment=remote", "orchestration"]
                    middle = ["--environment=local", "--json", "--keep-open", "worker-start",
                              "--full", "--spec=--agent=literal=pytest", "--spec", BRIEF[1],
                              "--worktree", "new-child", "--comment=--agent", "--deps=[]", "--parent=p",
                              "--item=1", "--for=msg", "--setup=run", "--timeout-ms=30", "--from=h",
                              "--base-branch=main", "--display-name=name", "--name=child"]
                    args = prefix + ["--agent=other", *middle, *spelling]
                    selected = prefix + middle + ["--agent=" + destination]
                    result = self.invoke(args, movable=True)
                    row = self.row("route")
                    self.assertEqual((row["provider"], row["planned"], row["tier"]), (destination, agent, "B"))
                    message = f"crossfeed: selected {destination} instead of {agent}: {row['reason']}\n"
                    self.started(result, [ACCOUNTS, selected], message.encode())

    def test_named_model_and_effort_lock_the_agent(self):
        for params in (["--model=opus"], ["--model", "opus", "--effort=high"]):
            args = START + BRIEF + params + ["--worktree=current", "--task-title=design"]
            self.started(self.invoke(args, movable=True), [ACCOUNTS, args])
            row = self.row("run")
            self.assertEqual((row["model"], row["movable"], row["tier"]), ("opus", False, "C"))

    def test_spec_file_decodings_preserve_text_and_use_caller_directory(self):
        directory = self.root / "specs"
        directory.mkdir()
        path = directory / "文件"
        brief = " 检查\r\nimplement with pytest 🦉\r\n"
        args = START + ["--spec-file", path.name]
        self.env["ORCA_CLI_CWD"] = str(directory)
        for encoding, bom in (("utf-8", b""), ("utf-8", codecs.BOM_UTF8),
                              ("utf-16-le", codecs.BOM_UTF16_LE), ("utf-16-be", codecs.BOM_UTF16_BE)):
            with self.subTest(encoding=encoding, bom=bom):
                path.write_bytes(bom + brief.encode(encoding))
                with patch.dict(os.environ, self.env, clear=True):
                    self.assertEqual(self.cf._orca_brief("orca", {"spec-file": path.name}), (brief, None))
                self.started(self.invoke(args), [ACCOUNTS, args])
                self.assertEqual(self.row("run")["tier"], "B")
        del self.env["ORCA_CLI_CWD"]
        args = START + ["--spec-file=specs/" + path.name]
        self.started(self.invoke(args), [ACCOUNTS, args])
        self.row("run")

    def test_blank_unreadable_and_stdin_specs_pass_through(self):
        for brief in ("", " \r\n"):
            self.passthrough(START + ["--spec", brief], *([ACCOUNTS] if brief else []))
        os.mkfifo(self.root / "fifo")
        for name in ("-", "missing", ".", "fifo"):
            self.passthrough(START + ["--spec-file", name], ACCOUNTS)
        path = self.root / "spec"
        for raw in (b"", b" \n", b"\xff", codecs.BOM_UTF16_LE + b"a", "task".encode("utf-32")):
            with self.subTest(raw=raw):
                path.write_bytes(raw)
                self.passthrough(START + ["--spec-file", str(path)], ACCOUNTS)

    def test_relative_spec_file_collapses_dotdot_before_following_symlinks(self):
        caller = self.root / "caller"
        caller.mkdir()
        target = self.root / "other" / "nested"
        target.mkdir(parents=True)
        (caller / "via").symlink_to(target)
        (caller / "brief.md").write_text(BRIEF[1])
        (target.parent / "brief.md").write_text("design the layout")
        self.env["ORCA_CLI_CWD"] = str(caller)
        args = START + ["--spec-file=via/../brief.md"]
        self.started(self.invoke(args), [ACCOUNTS, args])
        self.assertEqual(self.row("run")["tier"], "B")

    def test_task_lookup_defer_includes_run_and_local_retry(self):
        reset = int(time.time()) + 3600
        self.quota(100, reset)
        self.env["TZ"] = "America/Los_Angeles"
        self.tasks.write_text(json.dumps({"result": {"runId": "run-3", "tasks": [
            {"id": "other", "spec": "design"}, {"id": "t", "spec": BRIEF[1]}]}}))
        args = PATH + LOCAL + ["--agent=codex", "--from=old", "--task=t", "--from", "handle"]
        result = self.invoke(args)
        self.assertEqual(result.returncode, 75, result.stderr)
        self.assertEqual(self.calls(), [ACCOUNTS, TASKS + ["--from", "handle"]])
        row = self.row("defer")
        self.assertEqual(row["tier"], "B")
        receipt = json.loads(result.stdout)
        local = datetime.datetime.fromisoformat(receipt["untilLocal"])
        self.assertIn(local.utcoffset(), (datetime.timedelta(hours=-7), datetime.timedelta(hours=-8)))
        self.assertEqual(local.timestamp(), reset)
        self.assertEqual(receipt, {"crossfeed": "not_started", "provider": "codex", "until": reset * 1000,
                                   "untilLocal": local.isoformat(), "task": "t", "run": "run-3", "reason": row["reason"]})
        self.assertIn(local.isoformat().encode(), result.stderr)
        self.assertEqual((len(result.stdout.splitlines()), len(result.stderr.splitlines())), (1, 1))

    def test_bad_task_lookups_pass_through(self):
        args = START + ["--task=t"]
        task = {"id": "t", "spec": BRIEF[1]}
        for tasks in (None, {}, [], [dict(task, id="wrong")], [task, task], [None],
                      [{"id": "t"}], [dict(task, spec=5)], [dict(task, spec=" \r\n")],
                      [dict(task, spec_truncated=True)]):
            with self.subTest(tasks=tasks):
                self.tasks.write_text(json.dumps({"result": {"runId": "r", "tasks": tasks}}))
                self.passthrough(args, ACCOUNTS, TASKS)
        self.tasks.write_text(json.dumps({"result": {"tasks": [task]}}))
        self.passthrough(args, ACCOUNTS, TASKS)
        self.tasks.write_text("{")
        self.passthrough(args, ACCOUNTS, TASKS)
        self.tasks.write_text(json.dumps({"result": {"runId": "r", "tasks": [task]}}))
        self.env["ORCA_TEST_TASK"] = "1"
        self.passthrough(args, ACCOUNTS, TASKS)

    def test_unknown_retry_and_orca_exit_75(self):
        self.quota(100)
        args = START + BRIEF + ["--agent=codex", "--model=mine"]
        result = self.invoke(args, movable=True)
        row = self.row("defer")
        self.assertFalse(row["movable"])
        self.assertEqual(json.loads(result.stdout), {"crossfeed": "not_started", "provider": "codex",
                         "until": None, "untilLocal": None, "reason": row["reason"], "task": None, "run": None})
        self.assertIn(b"no retry time known", result.stderr)
        self.assertEqual((result.returncode, self.calls()), (75, [ACCOUNTS]))
        self.env["ORCA_TEST_EXIT"] = "75"
        args = START + BRIEF
        self.started(self.invoke(args), [ACCOUNTS, args])
        self.row("run")

    def test_out_of_range_retry_preserves_defer_and_ledger(self):
        reset = 300_000_000_000  # A valid quota timestamp beyond datetime's last year.
        self.quota(100, reset)
        result = self.invoke(START + BRIEF + ["--agent=codex"])
        self.assertEqual((result.returncode, self.calls()), (75, [ACCOUNTS]))
        receipt = json.loads(result.stdout)
        self.assertEqual((receipt["crossfeed"], receipt["until"], receipt["untilLocal"]),
                         ("not_started", reset * 1000, None))
        self.assertEqual(self.row("defer")["until"], receipt["until"])
        self.assertIn(b"no retry time known", result.stderr)

    def test_unwritable_streams_preserve_exec_or_defer(self):
        self.env["ORCA_TEST_QUIET"] = "1"  # Observe exec independently of Orca's own writes.
        reader, writer = os.pipe()
        os.close(reader)
        self.addCleanup(os.close, writer)
        args = START + BRIEF
        help_args = args + ["--help"]
        orca_exit = int(self.env["ORCA_TEST_EXIT"])
        cases = [
            ("passthrough", help_args, [help_args], orca_exit),
            ("route", args, [ACCOUNTS, PATH + LOCAL + BRIEF + ["--agent=codex"]], orca_exit),
            ("defer", args + ["--agent=codex", "--model=mine"], [ACCOUNTS], 75),
        ]
        for fd in (1, 2):
            for broken in (False, True):
                for outcome, start, calls, status in cases:
                    with self.subTest(fd=fd, broken=broken, outcome=outcome):
                        self.log.unlink(missing_ok=True)
                        self.ledger.unlink(missing_ok=True)
                        self.quota(100 if outcome == "defer" else 10)
                        result = subprocess.run(
                            [sys.executable, "-I", str(CROSSFEED), "orca", "--movable", "--", "orca", *start],
                            input=STDIN, cwd=self.root, env=self.env, timeout=20,
                            stdout=writer if broken and fd == 1 else subprocess.PIPE,
                            stderr=writer if broken and fd == 2 else subprocess.PIPE,
                            preexec_fn=None if broken else lambda: os.close(fd),
                        )
                        expected = [ACCOUNTS, start] if outcome == "route" and fd == 2 else calls
                        self.assertEqual((result.returncode, self.calls()), (status, expected))
                        if outcome == "passthrough":
                            self.assertFalse(self.ledger.exists())
                        else:
                            row = self.row(outcome)
                            if outcome == "route":
                                self.assertEqual(row["provider"], "codex")
                                if fd == 1:
                                    self.assertIn(b"crossfeed: selected codex instead of claude:", result.stderr)
                        if outcome == "defer":
                            if fd == 2:
                                self.assertEqual(json.loads(result.stdout)["crossfeed"], "not_started")
                            else:
                                self.assertIn(b"worker deferred", result.stderr)

    def test_exec_orca_inherits_default_sigpipe(self):
        # A noninteractive shell preserves an inherited SIG_IGN. Python startup
        # would itself ignore SIGPIPE and hide the disposition supplied by exec.
        self.orca.write_text('#!/bin/sh\nkill -s PIPE "$$"\nexit 99\n')
        result = run_crossfeed(["orca", "--", "orca", "--help"], env=self.env, cwd=self.root)
        self.assertEqual(result.returncode, -signal.SIGPIPE, result.stderr)

    def test_error_answer_and_phase_one_exception_start_original_once(self):
        argv = ["orca", *START, *BRIEF]
        for injection, message in [({"return_value": {"contract": 1, "error": "invalid request"}},
                                    "crossfeed: no decision (invalid request); starting as written\n"),
                                   ({"side_effect": RuntimeError("probe failed")}, "")]:
            stderr = io.StringIO()
            with (patch.dict(os.environ, self.env, clear=True), patch.object(self.cf, "_orca_lookup", return_value=SYSTEM),
                  patch.object(self.cf, "_admission_decision", **injection), patch.object(os, "execvp") as execute,
                  contextlib.redirect_stderr(stderr)):
                self.cf.main(["orca", "--movable", "--", *argv])
            execute.assert_called_once_with(argv[0], argv)
            self.assertEqual(stderr.getvalue(), message)
            self.assertFalse(self.ledger.exists())

    def test_request_matches_contract_and_leaves_thresholds_to_policy(self):
        argv = ["orca", *START, "--spec=\r\n检查", "--task-title", "implement", "--model=opus", "--effort=max"]
        with patch.dict(os.environ, self.env, clear=True), patch.object(self.cf, "_orca_lookup", return_value=SYSTEM), \
                patch.object(self.cf, "_admission_decision", return_value={"action": "run"}) as decide:
            self.assertEqual(self.cf._orca_plan(argv, True), argv)
        decide.assert_called_once_with({
            "contract": 1, "host": "orca", "session": None, "provider": "claude", "model": "opus",
            "effort": "max", "movable": False, "background": True, "description": "implement",
            "brief": "\r\n检查", "kind": None, "stakes": "routine", "claudeFallbackModel": None,
        })

    def test_lookup_timeout_uses_original_start_without_admission(self):
        argv = ["orca", *START, "--task=t"]
        timeout = subprocess.TimeoutExpired("orca", 60)
        accounts = subprocess.CompletedProcess(ACCOUNTS, 0, json.dumps({"result": SYSTEM}).encode())
        for replies, command in (([timeout], ACCOUNTS), ([accounts, timeout], TASKS)):
            with patch.dict(os.environ, self.env, clear=True), patch.object(subprocess, "run", side_effect=replies) as probe, \
                    patch.object(os, "execvp") as execute:
                self.cf.main(["orca", "--", *argv])
            probe.assert_called_with(["orca", *command], stdin=subprocess.DEVNULL, capture_output=True,
                                     timeout=60, check=True)
            execute.assert_called_once_with("orca", argv)
            self.assertFalse(self.ledger.exists())

    def test_exec_failures_and_prefix_usage(self):
        for executable, code in (("missing-orca", 127), (str(self.usage), 126)):
            result = run_crossfeed(["orca", "--", executable, *START, *BRIEF], STDIN, self.env, self.root)
            self.assertEqual((result.returncode, result.stdout, len(result.stderr.splitlines())), (code, b"", 1))
        for args in ([], ["--movable"], ["--"], ["--movable", "--"], ["orca", *START], ["--unknown", "--", "orca"]):
            result = run_crossfeed(["orca", *args], env=self.env, cwd=self.root)
            self.assertEqual(result.returncode, 2)
            self.assertTrue(result.stderr)
        self.assertFalse(self.log.exists() or self.ledger.exists())

    def test_generated_skill_uses_shell_quoted_real_path(self):
        dispatcher = self.root / "coordinator's dispatcher.py"
        shutil.copyfile(CROSSFEED, dispatcher)
        link = self.root / "dispatcher"
        link.symlink_to(dispatcher)
        result = subprocess.run([sys.executable, "-I", str(link), "orca-skill"], capture_output=True, env=self.env)
        self.assertEqual((result.returncode, result.stderr), (0, b""))
        skill = result.stdout.decode()
        self.assertTrue(skill.startswith("---\nname: crossfeed-orca\ndescription:"))
        self.assertIn("python3 -I " + shlex.quote(str(dispatcher.resolve())) + " orca [--movable] -- ORCA", skill)
        wording = " ".join(skill.split())
        self.assertIn("If the user named neither an agent nor a model for this work, add `--movable`. Otherwise omit it.", wording)
        self.assertIn("- Do not restart before `untilLocal`, and do not sleep, wait or poll inside your turn: "
                      "report and end it. For a start with a task ID and a known `untilLocal`, if your host keeps "
                      "timers running after your turn ends and no wake is already scheduled for that time, set one "
                      "background timer to wake you at `untilLocal`. On a later "
                      "wake after `untilLocal`, repeat that one prefixed command only if the task still shows in "
                      "`task-list --environment local --ready` without `--run`. For a start without a task ID, or "
                      "if no retry time is known, report the hold and wait for the user.", skill.splitlines())
        for term in ("worker-list", "not_started", "exit 75",
                     "default model", "crossfeed: selected", "orca-skill"):
            self.assertIn(term, skill)
