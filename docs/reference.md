# Reference

Setup and everyday use are in the [README](../README.md). This page covers the commands, the options, the status line, the dispatcher script, install details and what crossfeed stores.

## Commands

| Command | Effect |
| --- | --- |
| `/crossfeed` or `/crossfeed status` | Claude and Codex usage, Codex headroom, pressure, the five-hour short-window state, tier decisions and the last subagent decision |
| `/crossfeed report` | Shows the latest usage in each weekly window and summarizes the past seven days of five-hour lockouts, routing decisions, jobs, checks, read-result ratings, notices, agent starts and breaker outcomes. |
| `/crossfeed auto` | back to the default (this session) |
| `/crossfeed off` | stop steering, keep the record (this session) |

## Options

Set them with `/plugin configure agent-crossfeed@agent-crossfeed`.

| Option | Default | Meaning |
| --- | --- | --- |
| `mode` | `auto` | `auto` routes eligible tier B calls whenever Codex has headroom. `off` stops steering. |
| `eligibleTypes` | `general-purpose,claude` | Comma-separated subagent types whose briefs can be handed to Codex. |
| `stretchCalls` | `12` | Caps the calculated reminder interval in counted calls and sets the interval when context size is unknown. A closed hand-off gate can delay delivery beyond that interval. |
| `stretchContextBudget` | 3,000,000 | Positive token budget used to scale the interval to the current context size. |
| `codexStopPercent` | `85` | Stop handing off new work when a long Codex quota window reaches this percentage at its start. The stop rises in step with the time elapsed to 100 at the reset. Use a value greater than 0 and at most 100. |
| `shedPercent` | `85` | Refuse new background Claude agents and try to stop this conversation's registered background tasks when the 5-hour window reaches this percentage. Use a value greater than 0 and at most 100. |
| `timeoutMinutes` | `30` | Codex execution time limit in minutes for subagent hand-offs. |

With the default settings, the interval is 12 calls up to about 273k context and falls to 6 as the context grows.
For a known context size C it is min(stretchCalls, max(6, ceil(stretchContextBudget / C))); with an
unknown size it is stretchCalls. A reminder requires enabled steering, Codex headroom of at least
0.5 and no 5-hour reading at or above 90%.

## Status line

When Codex's quota cannot be read the status line says `codex unavailable`,
and a reading older than 15 minutes is marked `stale`. Both states prevent
subagent redirection and hand-off reminders. In `auto`, the system prompt
still asks Claude to decide before the first command on each task whether
to hand off substantial work worth a brief and a check. `run` checks quota
at launch. A model limit appears in the status line, as
`fable wk 62% ahead` for example, when your main loop runs on that model or
the limit is ahead or used up. The status line also shows account-wide seven-day usage.

## The dispatcher

`scripts/crossfeed.py` works without the plugin. Write the task into a file,
here `brief.md`, and use the job id that `run` prints:

```bash
python3 -I scripts/crossfeed.py run --dir "$PWD" --write < brief.md
python3 -I scripts/crossfeed.py check 20260101-120000-ab12 -- pytest -q
python3 -I scripts/crossfeed.py run --kind review --artifact draft-v1 --dir "$PWD" < review.md
python3 -I scripts/crossfeed.py used 20260101-120500-cd34 partly
python3 -I scripts/crossfeed.py receipt draft-v1 --path draft.md --json
python3 -I scripts/crossfeed.py quota
python3 -I scripts/crossfeed.py report
```

`run` tells Codex to keep changes inside the workspace, permits reads of
paths named in the brief, and forbids pushing, committing, posting, or
printing secrets. Ordinary runs request an answer of at most 40 lines.
`run --json` asks Codex to use the brief's answer format. The command
saves the full result in `result.md` and returns a capped preview.
`truncated` is true when the preview was cut. A single line longer than
8 KiB at the start of the result leaves an empty preview.
Every job reports `codex_edited` from Codex's completed file-change
events. Read jobs take no workspace snapshot. Their edit warning uses
those events, which do not cover edits made through shell commands.
Write jobs also report `observed` and `head_moved` from Git snapshots.
The comparison can include other agents' changes. It is unavailable
for managed worktrees, directories outside Git, or failed snapshots.
A failed snapshot leaves the job outcome intact. `--brief-file PATH` reads the
brief from a file instead of standard input, and `stash` saves standard
input to such a file and prints its path; the plugin uses the pair. Without
`--session`, `run` records the session from `CLAUDE_CODE_SESSION_ID`, which
Claude Code sets in the shells it starts.

Fresh and resumed jobs use your Codex configuration. `--write` tells Codex
to make changes within the workspace and run the check in the brief.
A read job can use temporary files and is told to leave project files
alone. A resume keeps the original job’s read or write instructions. Codex configuration controls filesystem access. Pass `--kind review` again when resuming an acceptance review for a check. Every job, including a resume,
lets Codex use `CLAUDE.md` as a fallback for project instructions.

Fresh jobs default to `--stakes routine`. Use `--stakes important` when the owner
says the work matters, the result will be published, or the work is hard to undo.

| Role | Routine | Important |
| --- | --- | --- |
| Execute (task, custom kinds) | Sol, high | Astra, high |
| Judge (review, research, subagent) | Astra, high | Astra, xhigh |

For each fresh job, crossfeed passes the selected model with `-m`. It picks
the newest visible model in the family from the launched Codex CLI's
`model/list`. Only names of the form `gpt-<version>-sol` or
`gpt-<version>-astra` qualify. Versions compare numerically, so 6.10
beats 6.9. Effort is independent. Hand-offs use the routine defaults.

`--model` takes priority over `CROSSFEED_EXECUTION_MODEL` for Sol jobs and
`CROSSFEED_JUDGMENT_MODEL` for Astra jobs. Either pin can name any listed
model, including a hidden one. An empty pin is an error. `--effort` overrides
the table. After the quota guard passes, an unlisted pin or a family with
no visible match and no pin stops the job with exit 2.

If the list is unavailable, crossfeed honors pins and uses the latest
eligible fresh job in the family for unpinned work. It looks for ledger
rows with source `auto`, `last`, `table` or `table-unverified`, regardless
of job status. With no usable history, it falls back to `gpt-6.2-sol`
or `gpt-6.2-astra`. Without `--json`,
`run` reports this fallback on stderr. It also announces an automatic
model change until a job on the new model writes its ledger row.

Jobs record `stakes`, `model`, `effort`, `model_source` and `effort_source`.
Model sources are `auto` for the newest listed version, `last` for a reused
model, `table-unverified` for the built-in fallback, `env` for an environment
pin and `flag` for `--model`. Older rows can contain `table`. Effort uses
`table` or `flag`. Resumes inherit stakes, model and effort
and record inherited sources as `resume`. Only effort accepts a new override.
A legacy thread without a recorded model resumes without `-m` and records
`legacy-unknown`. Legacy jobs default to routine stakes.

- `--artifact ID` labels jobs for the same draft or other artifact. Use
  1 to 64 ASCII letters, digits, dots, underscores or hyphens. `run`
  prints the round, one more than the number of earlier successful jobs
  with the same label and kind. A resume inherits the label if present.
  You can repeat the inherited label with `--artifact`. A non-review resume can also add a label. A tagged review resume requires a chain that began with a fresh review bearing that label.
  Use `--kind review` again when the resumed job is a review.
- A tagged artifact gets one fresh acceptance review and two resumed checks per fresh review thread.
  Each check counts against the thread it resumes, even if the fresh review timed out. Another needs `--owner-ok "the owner’s words"`
  (1–500 characters after trimming). Admission counts successful and in-flight
  reviews under the ledger lock. A failed, timed-out or interrupted review releases
  its slot. A start without an end expires ten minutes after its timeout. Both the
  start and job rows record the owner’s words. Untagged reviews have no bound.
- `--role-file PATH` puts a UTF-8 Markdown role between the preamble and
  the brief. It accepts an optional BOM and strips opening YAML
  frontmatter delimited by `---` lines, so you can use a file from
  `~/.claude/agents/`. The file must be at most 64 KiB and contain a
  nonempty body. `brief.md` stores the brief alone. Use the flag on the
  first turn of a thread.
- `--output-schema PATH` passes a JSON object from a file to Codex as its
  output schema. Codex writes the structured final message to `result.md`.
  The flag works on fresh jobs and resumes with Codex CLI 0.170.0. Supply
  it on each turn that needs the schema.

`receipt ID` looks up the latest successful `review` for an artifact.
Use `--kind KIND` to select a different kind or `--kind any` to look across
all kinds. The receipt includes the job ID, kind, round, timestamps, model,
latest `used` rating, completed rounds for that kind, and paths to
`brief.md` and `result.md`. The receipt takes its verdict from a string
`verdict` in a JSON object in `result.md`. Run the review with
`--output-schema` to produce that result. If `result.md` lacks a JSON object with a string `verdict`, the receipt prints `none` in text output and `null` in JSON output.
Pass `--path PATH` for each file whose modification time you want checked.
A directory argument checks only the directory’s own modification time.
`--json` prints one object with `stale` and `stale_paths` alongside the
job details. Receipt exit codes are 0 for
a match with no stale paths, 1 for no match, 2 for bad input such as a
missing or empty path, and 3 for a match with stale paths.

The default timeout is 30 minutes. It covers Codex execution after the quota check.

If Codex never started, `run --json` returns the reason. An interrupted JSON job records its thread
ID if Codex reported it, even during the final workspace snapshot.

If `CODEX_API_KEY` is set to a nonblank value, Codex may bill the job
to that key. Crossfeed checks your ChatGPT plan quota. `quota` and
`run --json` include the boolean `codex_api_key_set`, even on an unknown
reading or a refused launch. Text runs warn on stderr before
launching Codex. When a quota probe detects the key, even with quota
unknown, `/crossfeed status` shows a warning and `auto` notifies Claude
once per conversation.

Before starting or resuming a job, `run` checks Codex's quota. A window
of 6 hours or less stops the launch at 90%. A longer window stops it at
`--codex-stop PERCENT` (default 85, greater than 0 and at most 100) when
the window starts, rising with the time elapsed to 100% at its reset.
The plugin includes the flag in its commands for a nondefault stop.
A window counts until its reset. Without a reset it counts only on a
reading at most 15 minutes old. A fresh refusal from Codex's app
server stops the launch even when it reports no current windows. It gives
no retry time and takes precedence over old session logs. A reached limit or spend control is a refusal.
If ordinary usage is denied and the account has available or unlimited
credits, the denial alone does not stop a launch. Those limits and the stop
percentages still apply. A session log whose windows have
all reset never stops a launch. With no reading or one dated more than five minutes ahead, the quota guard allows the launch to continue through the remaining checks and prints a warning unless `--json` is set.

If the guard refuses a review, report the work as unreviewed. The same
instruction applies if Codex starts the review and then reports its usage limit.
Do not perform the review yourself or count another read as the review.
Rerun the same command after the printed retry time, or after the Codex reset
if no time is known. For other job kinds, do the work yourself. If a running non-review job hits the limit, text output gives that instruction and JSON reports `status` as `limit` with exit 75.

Both cases exit 75. In `run --json`, a guard refusal has status `not-started`
for every kind. A review that reached the limit during execution has status
`limit` and a job ID. In both cases `error` contains the guidance and `until`
is the estimated retry time in epoch milliseconds, or null. Other kinds that
reach the limit during execution omit `until`.

Exit codes of `run`: 0 done, 1 failed, 2 usage error, 75 the launch guard
stopped the job or Codex reported its limit, 124 timeout, 127 Codex not
found, 130 for an interrupt handled during an allocated job. A timeout
or a handled interrupt stops the Codex process group if it started.
With `run --json`, a handled interrupt writes the job's end row before
stopping that group. The ordinary text command collects final accounting
before writing its end row. An interrupt before job allocation can end
`run` without a job record.
The `tokens` field in a job row holds the running totals Codex reported
for the thread, including prior turns on a resume, or zeros if no turn completed.

`check` runs your check command and records pass or fail for the job. The
verdict comes from the command's exit status, not from the model. The
report skips checks with exit status 126 or 127, the shell's codes for a
command it could not run, when selecting the first check. `used`
records whether the result of a successful job was used: `yes`, `partly` or
`no`. That one is the model's own rating, and a later rating replaces an
earlier one. The plugin sends `record` one JSON object per line with a
`type` of `decision`, `nudge`, `spawn` or `breaker`. Decision and nudge
payloads can hold up to 16,384 bytes plus the compact `type` field added by the hook.
Spawn and breaker rows have no byte limit. The command validates each row, appends the
valid rows under one lock and returns the counts written and skipped.
Each `nudge` row carries its session. A `stretch` row records the reasons, counted calls since
the prompt, rounded token count (`context`, or null when unknown) and reminder ordinal (`seq`,
starting at 1). Older stretch rows may lack the last two fields. A `context` row records the
delivered notice's `tier` (200000) and rounded token count. On the next ordinary prompt
or session end, a message with reminders gets one `stretch-end` row with its total `calls` and
`reminders`. Meta prompts and commands leave the message open.

For a reminder with a known session and `seq`, use the interval from its `ts` to the `ts` of the
first later `stretch-end` in that session. Treat the outcome as unknown if either field is missing,
the session is null, or another reminder restarts at `seq: 1` before the end row.
A `run` job belongs to that interval when its `session` matches and its
`started` time falls within it. Without a later end row the interval is open and the outcome unknown.
The report counts delivered context notices and stretch reminders. Its follow-up count uses
a fixed ten-minute interval from each stretch reminder. A reminder counts once if a fresh
Codex job from the same session started in that interval and has a job row. The denominator
includes every stretch reminder in the reporting period.

A launch stopped by the Codex quota guard writes a `stop` row before a job directory
is created. Alongside `v`, `type` and `ts`, it records `session`, `kind`, `artifact`,
`brief_file`, `dir`, `resume_of`, `reason`, `codex_weekly` and `until`.
`codex_weekly` is the usage percentage of the longest counted window over six hours,
or null. `until` uses the same units and null value as the JSON response.

Job and stop rows also store `readings`. Each entry has `limit`, `used_percent`,
`resets_at` (epoch seconds or null), `read_at` (epoch seconds) and `source`.
Codex supplies its longest window over six hours from the launch check
(`app-server` or `log`). Claude's seven-day and model figures come from
`claude-usage.json` (source `usage`). The cache can be old. Launches never
wait for a cache lock or start a Claude probe.

The report opens with the last reading for each weekly window. It is a
lower bound on usage. A window can reset early. Readings are captured at
launch and appear once the job ends or the launch is stopped. The report groups readings
in time order when consecutive reset times are within an hour. It skips
unknown resets, readings taken after their own reset and windows last read
before the report period.
`report --json` lists the percent and both timestamps in `weekly_limits`
under `Codex`, `Claude 7-day` and any observed Claude model labels.

For each kind, `writes` counts completed writes and how many had a check.
The `by_kind` job count includes all outcomes. Its `checked` and `passed`
counts use the first valid check on completed jobs only. `unfinished_checks`
counts first checks on other jobs separately, including timeouts.

`run --cause` still records the cause on the job. The report's “jobs by model” line includes resumes
and groups jobs without a recorded model name under “Codex default.”
For each model in the window with a fresh `auto` job anywhere in the ledger,
“auto since” gives the earliest such job's UTC start date. `report --json`
maps these models to `YYYY-MM-DD` dates in `model_auto_since` and keeps
counts in `by_model`.
The report also groups successful read jobs' latest `used` ratings and stopped launches by kind.
For the hand-off `run` count, the report takes fresh `subagent` jobs that
have ended, in start order. Each matches the newest unmatched hand-off with
the same session ID at or before the job's start, if there is one.

### Other hosts

`decide` answers whether to start a worker as planned, on the other
provider, or later. Send one JSON object on standard input:

```bash
printf '%s' '{"contract": 1, "host": "my-orchestrator", "provider": "claude", "movable": true,
  "description": "Fix flaky test", "brief": "Run pytest and fix the test until it passes."}' \
  | python3 -I scripts/crossfeed.py decide
```

An invalid request gets `{"contract": 1, "error": "..."}` with exit 0 and
writes no row. Otherwise the answer has `action` (`run`, `route` or `defer`), `provider`, `model`
and `effort` (null means the host's default), `until` (epoch milliseconds
for a `defer`, or null), `tier` (B or C), `fitReason`, `reason` and the readings it used.
If the command fails or times out, start as planned. The request fields
and the rules are in [the design](design.md#other-hosts-decide).

### Orca workers

```text
python3 -I scripts/crossfeed.py orca [--movable] -- <orca executable> orchestration worker-start <arguments>
```

Use the executable and start arguments from Orca's orchestration guide.
Keep grouped starts in one shell command and prefix each start separately.
For a supported start, the prefix calls the same admission logic as `decide`.

- **Run.** Start Orca with the original arguments.
- **Route.** Change only `--agent` and report the choice on stderr. The worker
  uses the selected agent's default model. Supply `--movable` only when the
  user named neither agent nor model. Without it, the planned agent can still
  be deferred. An explicit `--model` pins the agent even with `--movable`.
- **Defer.** No worker starts. The prefix exits 75 and writes one JSON line to
  stdout with `crossfeed` set to `not_started`. Check both the exit code and
  the marker. The line includes the planned `provider`, the `reason`, and
  `until` in epoch milliseconds. `untilLocal` is the local ISO 8601 time with
  its UTC offset. Unknown times are null. For a `--task` start, `task` and
  `run` identify the task and its run. For an inline or file spec both are null.

V1 checks starts with `--environment local` and an explicit Claude or Codex
agent on default accounts. Omit `--worktree` or use `current` or `new-child`.
Supply one nonblank brief from `--spec`, a regular `--spec-file`, or a resolvable
`--task`. SSH, WSL, custom provider homes and Orca-managed accounts pass through.
So do unsupported commands or flags, stdin specs and failed lookups. Once Orca starts,
its exit status is the command's exit status. A missing executable gives 127
and other execution errors give 126. See the [scope and routing rules](design.md#orca-worker-starts).

#### Install the coordinator skill

Run `orca-skill` from the copy of the dispatcher you want the coordinator to
use. It prints a complete skill with the absolute dispatcher path. From the
crossfeed checkout, install it for a Claude coordinator with:

```bash
mkdir -p ~/.claude/skills/crossfeed-orca
python3 -I scripts/crossfeed.py orca-skill > ~/.claude/skills/crossfeed-orca/SKILL.md
```

For a Codex coordinator, use `~/.agents/skills/crossfeed-orca/` in both commands.
Regenerate the skill after moving or updating the dispatcher.

The skill tells the coordinator to report agent changes and deferred tasks.
After a group start it reads the other receipts and checks `worker-list` for
missing ones. After a defer it ends its turn instead of waiting inside it.
For a task start with a known retry time, if the host keeps timers running after
the turn ends, it sets one background timer for the retry time unless a wake is
already scheduled for that same time. On a later wake after the retry time, it repeats just the
deferred command, with its prefix, if the task is still listed by
`orchestration task-list --environment local --ready` without `--run`.
For a spec-only start or an unknown retry time it waits for the user.
It uses the plain command only if `python3` was missing or Python could not open the dispatcher file.

## Install notes

crossfeed uses Claude Code's function-hook plugin API, which is early access
and may change.

It looks for `codex` in `$CROSSFEED_CODEX` when that is set and not empty,
then on `PATH`, then in the usual install directories listed in
[the design](design.md#the-dispatcher). If your Codex is somewhere
else and Claude Code runs with a `PATH` that lacks it, set `CROSSFEED_CODEX`
to the executable's path.

Claude Code asks you to approve the dispatcher command when Claude runs it
for a hand-off, as it does for any shell command. For ordinary hand-offs,
you can allow the dispatcher's `run` command using the script path shown
in the refusal:

```json
{
  "permissions": {
    "allow": ["Bash(python3 -I '/path/to/agent-crossfeed/scripts/crossfeed.py' run *)"]
  }
}
```

Do not allow `check` the same way: it runs whatever command you give it.

To try the plugin from a clone for one session:

```bash
claude --plugin-dir /path/to/agent-crossfeed
```

To remove it: `claude plugin uninstall agent-crossfeed@agent-crossfeed`.

## Safety and data

- If a hook of the plugin throws before it handles a call, the original
  event continues. An Agent hand-off can send a brief on standard input
  when saving it fails.
- Codex configuration controls permissions for every job. Crossfeed
  instructs read jobs to leave project files alone and reports any
  edits it detects.
- For a Claude Code hand-off, crossfeed sends the brief only to your Codex CLI.
  Codex handles it under your Codex configuration. Orca starts go through
  Orca's own worker command.
- What crossfeed stores stays on your machine, in `$CROSSFEED_HOME`, else
  `$CLAUDE_CONFIG_DIR/crossfeed`, else `~/.claude/crossfeed`: a ledger with
  a line for each subagent routing decision it could record outside `off`
  mode (the call's type and model, the first 100 characters of its
  description and the brief's length, not the brief), tagged review start, finished job, check,
  rating, lockout, nudge, stopped launch, agent start, breaker outcome and `decide` decision, the saved briefs, each job's brief,
  event log (`events.jsonl`), error log (`stderr.log`), state
  (`state.json`) and result (`result.md`), a cache of Claude usage readings
  (`claude-usage.json`). Job and stop rows include weekly quota readings.
  Crossfeed reports only whether `CODEX_API_KEY` is set. It stores raw Codex
  events and diagnostics, which may contain sensitive information. The
  dispatcher creates its files so only you can read them. A check is recorded by program name,
  without its arguments. Claude Code separately stores registered task IDs,
  agent lineage and the breaker cutoff in this conversation's plugin state.

To report a vulnerability, see [SECURITY.md](../SECURITY.md).
