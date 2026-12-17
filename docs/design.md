# Design

This document says what agent-crossfeed decides, how, and why. The routing
rules and their thresholds are stated here; a routing threshold that exists
only in code is a bug.

## Problem

Claude Code on a subscription has a rolling 5-hour usage window. When it
fills, every Claude session stops until the reset. Much of what fills it is
execution rather than judgment: subagents, and long runs of commands and
edits. Many people who hit that limit also hold a Codex subscription whose
quota is left over.

crossfeed moves execution work to the Codex CLI before the window fills.
Claude keeps coordinating the work, talking to the user and reviewing what
comes back.

A second limit works the same way. Some Claude models have their own weekly
limit on top of the all-model one (Claude Code's `/usage` lists them as
"Current week (Fable)", for example). That limit can run out days before
the week resets while the all-model week, the 5-hour window and Codex all
have room left. Much of what uses it is subagents that never asked for that
model and inherited it from the main loop. Crossfeed tracks each model's limit and reminds the coordinator when its family is ahead or full.

## Goals and non-goals

Goals:

1. Fewer and shorter 5-hour lockouts for the same work, shown by numbers.
2. Fewer weeks in which a model's own weekly limit runs out before its
   reset, and fewer hours without that model, for the same work.
3. Crossfeed uses the user's existing Codex configuration. Workspace
   writes must be configured for `codex exec`.
4. Every job the dispatcher finishes leaves a record of what ran, how long
   it took and the token counts Codex reported. Each check records whether
   it passed.

Non-goals:

- No daemon, no database, no MCP server.
- One executor for now, the Codex CLI.
- No quota estimates from token counts. Only readings the vendors report.

Constraints the design works under:

- A hand-off must not cost more Claude quota than it saves, through turns
  spent waiting or results read back at length. Hence one background
  command, an exit notification, and a capped result.
- It must not drain the Codex quota the user needs for their own Codex
  work. Hence the headroom rule.
- A Codex result is a claim. Claude is told to check it. The report shows
  how many completed writes have a recorded check.
- Quota updates must preserve the prompt cache. Live readings go in
  notices and refusals.
- A hook fault before admission lets the original event continue.

## The decision

Crossfeed decides whether to admit every agent start Claude Code exposes.
It also evaluates main-loop Agent calls for Codex hand-off. Routing research
keeps "which model suits this task" apart from "how tight is the budget" (see
[References](#references)).

### 1. Eligibility

The following eligibility and worktree rules apply to main-loop Agent
hand-offs.

A call can be redirected only when all of these hold:

- its `subagent_type` is absent or in the `eligibleTypes` option (default
  `general-purpose`, `claude`). Other agent types carry their own system
  prompt, tool limits or MCP servers, which a brief does not carry to Codex;
- its `model` is absent, empty or `inherit`. A call that names a model
  stays on Claude, since the model is often the point of the call (a juror
  or a skill test on that model).
- it is not `isolation: "remote"` and has no `name` (a named agent expects
  follow-up messages);
- its brief does not contain `mcp__`, `claude-in-chrome`, `computer-use`,
  `Claude_Browser`, `AskUserQuestion`, `SendMessage`, `Artifact tool`, or a
  word starting with `screenshot` (tools Codex does not have);
- its brief is not empty.

A call with `isolation: "worktree"` is eligible and runs in a Codex-managed
worktree.

### 2. Fit

Keyword rules on the call's description and brief, checked in this order, so
the reason fits in one line. "Head" means the description plus the first 300
characters of the brief.

| Tier | Rule | Handed to Codex |
| --- | --- | --- |
| C | the head contains one of the words design, architect…, ux, ui, frontend / front-end / front end, css, styling, layout, look and feel, naming, brainstorm… | never |
| B | every other eligible call, including implementation, research and review | when headroom is positive |

Why these tiers. Published agentic coding benchmarks, a study of agents
whose requirements change during a run, a study of cross-model code review,
and one practitioner's published routing rules informed them (see
[References](#references)). Read together they suggest that the strongest
models of both vendors are close on repository-level implementation tasks
with a clear target, that Claude models tend to lead where judgment about
design and front-end quality matters, and that an executor does worst when
the brief is not fixed. The fit rule keeps design judgment on Claude.
A test command helps the caller verify a hand-off but has no bearing on fit.
The project has no comparison of Claude and Codex on the same user's tasks.
Outside `off` mode, the plugin tries to record each decision and its reason. The fit tier is B or C for eligible calls and null for ineligible calls.
The report groups job outcomes such as first checks and result ratings by kind.

### 3. Pressure: how fast is Claude's window filling?

A feedback controller, in the manner of budget pacing in online
advertising, not a fixed threshold. A threshold such as "start at 50%"
reacts too late in a window that is burning fast and too early in one that
is not.

- `u` is the five-hour percent used and `R` the minutes to its reset.
  Readings are kept for 30 minutes. `r` is the rise in percent per minute
  since a reference reading: the newest one at least 10 minutes old, or the
  oldest one kept. `F = u + r * R` is where the window ends if that pace
  continues.
- `p` lies in [0, 0.8] and starts each window at `p0`, which is 0 except
  early in a window that follows a lockout (below). While the readings span
  less than 10 minutes,
  `p` is 0.5 when `u >= 80` and `p0` otherwise. After that it changes at
  most every 5 minutes: while `F > 95` it rises by
  `min(0.10, 0.20 * (r - a) / max(r, 0.05))`, where
  `a = max(0, 90 - u) / max(R, 1)` is the pace that would end at 90%; while
  `F < 80` it falls by 0.10; between the two it stays.
- A reset time that moves by more than one minute means a new window: the
  samples and queued pressure and reserve notices are cleared and `p` returns to `p0`. A
  reading without a reset time, once the known reset time has passed, also
  starts over, with `p0 = 0`.
- After a lockout `p0` is 0.3, on the assumption that the work that filled
  one window continues into the next; the first minutes of a window have no
  pace to measure. It applies when the new window began between 5 minutes
  before and 2 hours after the time the locked window was due to reset, and
  only during that window's first 30 minutes, judged from the reading's own
  reset time (a reading for a window that begins more than 5 minutes from
  now does not count). Outside those minutes `p0` is 0, so a session that
  starts later in the window, or whose readings resume after a long pause,
  is treated as in any other window. The plugin knows a lockout from the
  session's own rate-limit error and, at session start, from the newest
  lockout in the ledger that has a reset time.

Pressure is the five-hour controller's `p`. Weekly use does not change it.

### 4. Headroom: how much Codex quota is left?

`g` is 1 while Codex's use is low and falls to 0 as it nears the window's
stop. A window longer than 6 hours keeps `100 - codexStopPercent` points
(option default 85) for your own Codex work over a whole window, and that
reserve shrinks with the time left to use it. With `S` the configured
stop, `v` the percent used, `length` the window length in milliseconds,
`left` the milliseconds remaining (clamped to [0, `length`], rounded to a
whole millisecond, `length` when the reset is unknown) and `D` the days
to its reset (7 when unknown):

`stop = fine(S + (100 - S) * (length - left) / length)`

`g = fine(clamp((stop - v) / (10 + 10 * clamp(D / 7, 0, 1)), 0, 1))`

where `fine(x) = floor(x * 1e6 + 0.5) / 1e6`, explained below.

The stop is 85 when a weekly window starts, 92.5 halfway and 100 at the
reset, so quota that would otherwise expire unused can still be handed
off. The headroom score falls over the final 10 to 20 percentage points before the stop. In `auto`, every eligible tier B call is handed off while that score is positive. A window of 6 hours or less gives 0 at 90%
used and 1 below. With several windows the smallest value counts,
excluding any whose reset time has arrived. A fresh reported limit gives known headroom of 0. Absent a
reported limit, an empty set of current windows gives unknown headroom.
A missing reading or one dated more than 15 minutes from now also gives
unknown headroom. Routing uses 0 for unknown headroom.

The stop and headroom are computed from
whole milliseconds and rounded with `fine`, to a millionth of a
percentage point, before they are compared or shown. The hook and `run`
use the same operations in the same order, so they draw the same stop for
the same reading at the same instant.

When `g` is 0 the plugin keeps the cause: no reading, a reading that is too
old, Codex's reported limit, or the window that is used up. `/crossfeed
status` names it, and so does the last-decision line when headroom is what
kept the call on Claude, with the dispatcher's error when there is one. The
status line shows `codex unavailable` without a reading and marks one that
is too old as `stale`.

The Codex reading is refreshed when it is older than 5 minutes and a call
could be handed off, and, unless the mode is `off`, on a usage update
(Claude Code reports one after each turn and when a usage figure moves a
whole point) when there is none or it is too old to use, so a stretch
without such calls does not by itself leave the status line `stale`. A usage
update never replaces a reading a call could still use, and nothing is
read while the session is idle. The plugin waits 5 minutes after any
attempt before the next, whichever event made it. A reading whose age is
missing or not a number, or that is dated more than 5 minutes ahead of the
clock, counts as no reading. The hook dates the reading when the probe
answers, less its reported age (zero for an accepted future timestamp).
An older reading cannot replace a newer one unless the held reading is
dated more than 5 minutes ahead of the clock.

### 5. Model limits: is one model's weekly limit going too fast?

**Reading.** The plugin API reports only the 5-hour and all-model weekly
windows. Model-scoped weekly limits appear in Claude Code's `/usage`, which
reads them from the server without a model call. The dispatcher's
`claude-usage` runs `claude -p /usage --output-format json
--no-session-persistence --setting-sources project` from the data
directory (no transcript is kept, and no user plugin loads in that process)
with a 20-second limit, and parses each `Current week (<label>): <n>% used
· resets <time>` line whose label is not `all models`. The label's model
family is the first of fable, opus, sonnet, haiku it contains. Results are
cached in the data directory for 5 minutes, failures for 1 minute, and
shared by all sessions; a file lock lets only one session run the probe at
a time.

The plugin reads at session start; before a subagent decision and on a
usage update, when its reading is more than 10 minutes old and its last
attempt was more than 10 minutes ago; and, bypassing the cache, after a
turn ends with a rate-limit error.

**State.** For a limit at `q` percent with reset time `T`, the even-pace
line is `L = 100 * (1 - (T - now) / 7 days)`, clamped to [0, 100]. `T` is
the limit's own reset time, else the all-model weekly reset time Claude
reports. The limit is

- `unknown` when there is no reading, or it is more than 20 minutes old or
  dated more than 5 minutes ahead of the clock, or `T` has passed (the
  reading belongs to a week that has ended; a cached reading in that state
  is not reused either);
- `full` at `q >= 100`;
- `ahead` at `q >= 80`, or at `q >= L + 5` when `T` is known;
- `ok` otherwise.

Only `ahead` and `full` change anything; `unknown` acts like `ok`, since
there is no evidence that the model is short. The thresholds were chosen by
replaying three past weeks of one user's logs; they are heuristics.

When the main loop uses a family that is ahead or full, crossfeed queues
one notice per state per conversation. It reports the usage and advises
handing self-contained execution to Codex. Delivery and stretch reminders
both require the main-loop headroom and reserve checks below.

### The decision

**Subagents.** In `auto`, eligible tier B calls go to Codex whenever
`g > 0`, including before a Claude usage reading arrives. Tier C stays on
Claude. Mode `off` disables hand-offs.

**Background admission.** Outside `off`, crossfeed refreshes Claude usage at
every agent start. It refuses
background Claude starts, including workflow agents and descendants of
background work, while the 5-hour window is short. Synchronous
starts in the main loop's foreground chain can still run.
A short-window refusal explains how the coordinator can resume the workflow after reset.

The window is short at `shedPercent` (default 85%), or when rising usage
measured over at least 10 minutes would fill it within 15 minutes and
before its reset. A reading expires at its reset, or after 10 minutes
when the reset is unknown.

**Breaker.** At the first reading at or above the shed line,
the breaker selects the tasks this conversation has already registered and
tries to stop them with TaskStop. It checks TaskStop permission, reports
explicit denials and retries those tasks on later readings at or above the
line. The first qualifying pace reading queues a warning. A pace crossing with
registered tasks includes a reminder to leave a hand-off note once per window. A confirmed
stop or denial queues a message naming the task and the outcome. A stopped
workflow with a known run ID includes instructions for `resumeFromRunId`.
Claude receives these messages on the next eligible main-loop tool result
or ordinary prompt. Mode `off` disables this protection.

**Main loop.** In auto mode the system prompt asks Claude to decide before
the first command of every task, without waiting for a reminder. Hand over
substantial self-contained execution worth a brief and a check. Keep user
discussion, design, architecture, UX, Claude-only tools, quick commands
and edits under about 20 lines on Claude. A requested Claude model, reserve
notice or Codex stop takes precedence. Redirection and hand-off reminders
require a usable Codex reading. The standing rule stays in the prompt and
`run` checks quota at launch.

A stretch reminder requires steering to be enabled, Codex
headroom `g >= 0.5`, and no 5-hour reading at or above 90%. It names
`pressure` when there is a 5-hour reading and `p >= 0.3`, and `limit`
when the main model's family is ahead or full. With neither reason it
names `context`. It includes a `run --kind task` command.

With the default settings, the interval is 12 calls up to about 273k context
and falls to 6 as the context grows. For a known context size C it is
min(stretchCalls, max(6, ceil(stretchContextBudget / C))); with an
unknown size it is stretchCalls. Bash, Edit, Write, Read, Grep, Glob and
NotebookEdit count individually, including parallel calls. Refused calls
and subagent tools do not count. Each counted result compares the calls
since the last reminder against the interval for its current C. Calls
accumulate while the gate is closed. An ordinary prompt resets the count.

After an eligible main-thread tool result (including uncounted tools)
and on an ordinary prompt, crossfeed reads the last main-thread request's
input tokens, including cache writes and reads, from `session.usage()`.
A missing or invalid size uses the unknown interval and leaves the context
notice state alone. In enabled mode, the first observation at or above
200k tokens queues a notice after existing notices. It suggests saving the
current item's state and asking the user to `/clear` when the item finishes.
An observation below 150k re-arms the notice in any mode. Switching off
discards queued notices. Reserve and Codex headroom do not gate this notice.
Crossfeed queues the 200k notice when it observes that size on an ordinary prompt or eligible tool result. Context can compact between observations, before the notice appears.

At 90% of the 5-hour window, reserve takes precedence at delivery. Claude
gets the reserve notice once per window and is asked to finish the current
step, keep a hand-off note and start no new autonomous work. Pressure,
family and stretch advice is suppressed while in reserve.
Subagent admission uses its own rules above. Pressure, reserve and family notices can arrive with a main-loop tool result or an ordinary
user prompt. A refused tool call, slash command or meta prompt does not
carry them. Prompt submission uses the quota readings already held.

Notices and the stretch count belong to a conversation. Claude Code reports
`/clear` and a resume as the end of a session without a new start; after
either, they begin again, and later commands and records carry the new
session id. Readings and the pressure state are kept.

## What a hand-off looks like

1. The plugin saves the subagent's brief to a file through the dispatcher
   (`crossfeed.py stash`).
2. It refuses the subagent call and gives Claude one command to run.
   The `Why` line shows only the available readings, for example
   `Why: Claude 5h 62%, on pace for 104%; Codex weekly 17%.`
   The command starts with `python3 -I '.../scripts/crossfeed.py' run --kind subagent`.
3. The main agent starts that command as a background shell command and is
   notified when it exits. Waiting costs no model turns.
4. The dispatcher runs `codex exec` on the brief and prints the result,
   capped at 60 lines and 8 KB, with the job id and, where it can, the list
   of files that changed.
5. After a write job, the main agent runs the brief's check through
   `crossfeed.py check`, which records pass or fail, and reports to the user. After a read
   job that succeeded, it verifies the job's claims and records through
   `crossfeed.py used` whether it used the result.

The plugin enforces step 2. Steps 3 and 5 are instructions in the refusal
text and in the section the plugin adds to the system prompt; the model
normally follows them, and nothing forces it to.

If saving the brief fails, the call is still refused, and the command takes
the brief on standard input through a quoted heredoc whose delimiter is
checked to be absent from the brief.

The system-prompt section depends only on the script path and configured
stop in `auto`. In `off` the hook omits it. Live readings
appear in refusals and notices.
## The dispatcher

`scripts/crossfeed.py` is one Python file with no third-party dependencies.
It needs the Codex CLI, and git for change lists. It works without the
plugin.

- **Finding Codex.** It uses the executable named by `$CROSSFEED_CODEX`
  when that is set and not empty, else `codex` on `PATH`, else the first
  match in a list
  of install directories: `/opt/homebrew/bin`, `/usr/local/bin`,
  `/home/linuxbrew/.linuxbrew/bin`, and `.local/bin`, `.npm-global/bin`,
  `.bun/bin` and `.volta/bin` under the home directory.
  `$CROSSFEED_CODEX_DIRS`, separated like `PATH`, replaces the list. The
  list exists because a Claude Code session's `PATH` can lack the directory
  Codex was installed in. When the directory Codex was found in is not on
  the child's `PATH`, it is put first, since a Codex installed through npm
  starts `node` from there. A `$CROSSFEED_CODEX` that is not an executable
  file is an error, not a reason to look further. If the launch passes
  the quota guard and Codex cannot be found, `run` exits with 127 and
  says where it looked. Any error creating the Codex process returns
  `not-started` with the reason in the machine response.
- **Permissions.** Fresh and resumed jobs use the user's Codex
  configuration. Crossfeed passes no sandbox or approval flags.
  See the [quick start](../README.md#quick-start) to configure workspace writes and network access.
- **Project instructions.** Every job, including a resume, sets
  `project_doc_fallback_filenames=["CLAUDE.md"]` so Codex can use the
  project's Claude instructions when its usual instruction file is absent.
- **Preamble.** Every brief is preceded by fixed rules: stay in the
  directory for changes, read the paths named in the brief, never push,
  commit or post, and print no secrets. Read jobs are told to leave
  project files alone and may write temporary files. Write jobs are
  asked to work inside the workspace and run the brief's check. Ordinary runs request at most 40
  lines with the conclusion, evidence and what is not done. A `--json`
  run requests the answer format specified by the brief.
- **Model and effort.** Routine execution uses Sol. Reviews, research,
  subagent hand-offs and all important jobs use Astra. Effort is high
  except for important judgment jobs, which use xhigh. Explicit `--effort`
  wins. Resumes keep the thread's model and stakes and inherit effort
  unless overridden.
  Fresh jobs and `decide` request `model/list` from the same Codex app-server
  session after the quota exchange, even on a quota RPC error. The list
  has its own five-second deadline and ten-page limit. An empty, malformed
  or incomplete list leaves quota handling unchanged.
  After the launch guard passes, `run` resolves the model before reserving
  a job. `--model` wins over `CROSSFEED_EXECUTION_MODEL` (Sol) or
  `CROSSFEED_JUDGMENT_MODEL` (Astra). Pins must appear on an available
  list, which includes hidden models. For unpinned jobs, crossfeed picks the
  highest dotted numeric version among visible `gpt-<version>-sol` or
  `gpt-<version>-astra` names in the chosen family, regardless of effort.
  An unlisted pin or a missing family without a pin gives exit 2.
  With no usable list, pins stand. Unpinned jobs reuse the latest fresh
  job's model in that family from a ledger row with source `auto`, `last`,
  `table` or `table-unverified`, regardless of status. With no such row,
  crossfeed uses `gpt-6.2-sol` or `gpt-6.2-astra`. Fresh jobs always pass
  the selected model with `-m`.
- **Launch guard.** After validating the brief and arguments, `run`
  reads quota before allocating a job directory, including for a resume.
  With no reading or one dated more than five minutes ahead, the quota guard allows the launch to continue through the remaining checks and prints a warning unless `--json` is set.
  A window counts until its reset, or,
  without a reset time, when the reading is at most 15 minutes old.
  A fresh refusal from the app server stops the launch with no known retry
  time, even if it has no windows or they have all reset. A session log whose
  windows have all reset does not stop a launch. A reached type or spend control means refusal.
  So does denied ordinary usage unless the account has credits or unlimited
  credit. The stop percentages below apply either way. A refusal without windows takes precedence over session logs.
  Any counted window of at most 360 minutes
  stops the launch at 90% used. Longer windows stop it at the rising stop
  from section 4, `fine(S + (100 - S) * (length - left) / length)` with
  `S` from `--codex-stop`
  (default 85, finite, greater than 0 and at most 100). A stop prints
  the reason, records it and exits 75. The plugin uses 85 for an invalid
  `codexStopPercent` and includes the flag in every suggested `run`
  command, including resumes, when the configured value differs from 85.
- **Time limit.** 30 minutes by default for Codex execution after the
  quota check. During an allocated job, a timeout or a handled SIGINT,
  SIGTERM or SIGHUP stops the Codex process group if it started. The job
  is recorded as `timeout` or `interrupted`. Under `--json`, the dispatcher
  writes the interrupted end row before stopping the group. Signals also
  interrupt a pending workspace snapshot. The early row retains the
  thread ID and completed edit events received by then. A pending write
  comparison is recorded as unavailable.
  Ordinary runs collect tokens, thread ID and file changes before writing
  the end row.
  An interrupt before job allocation can end `run` without a job record.
- **Machine-readable output.** `run --json` prints a single object on stdout
  with `id`, `status`, `exit`, `result_path`, capped `result`, and
  `codex_edited`. The boolean `truncated` says whether the preview was cut.
  Every answer includes `codex_api_key_set`. A write job also includes `observed` and `head_moved`.
  The ledger uses the same edit and comparison fields. Codex's successful
  file-change events supply the edit paths. Paths inside the job directory
  are shown relative to it, preserving the event's filename. A read
  job's warning uses those paths. Shell edits may escape that warning.
  Job rows record `write` and a legacy `sandbox` label for the role so
  0.5.0 readers can count and resume jobs.
  A preflight refusal has status `not-started` with an `error` reason,
  null `id` and `result_path`, and an empty `result`. A guard refusal also
  includes `until` in epoch milliseconds, or null if the retry time is unknown.
  A review that starts and hits Codex's usage limit has status `limit`, a
  job ID, review guidance in `error`, and the same `until` field.
- **Reviews at the Codex stop.** Both a guard refusal and Codex's own usage
  limit give exit 75. For a review, the caller must report the work as
  unreviewed. It must neither review the work itself nor substitute another
  read. The dispatcher tells it to rerun the command later. It prints the
  retry time in UTC and local time when known. After an in-flight review
  hits the limit, it reads quota again to estimate that time using the
  same guard as `decide`. For other job kinds, do the work yourself. If a running non-review job hits the limit, text output gives that instruction and JSON reports `status` as `limit` with exit 75.
- **Other failures.** If Codex starts and the job ends with status `failed`,
  the dispatcher exits 1 and prints the last log lines in text mode.
  Retries are manual. Exit 0 from Codex requires a result for the job to
  succeed. A job can finish successfully after a recoverable error event.
- **Change reports.** For a write job in a Git repository the dispatcher
  snapshots modified and untracked files before and after the run, using
  content digests and executable bits. Paths it identifies as symbolic
  links or special files are skipped during content hashing. Snapshots
  can include changes from other agents in the checkout. The workspace
  comparison is `"unavailable"` for managed worktrees, directories
  outside Git, or failed snapshots. A failed snapshot leaves the job's
  outcome intact. Human-readable output lists up to 10 paths per line.
- **Ledger.** `ledger.jsonl` in the data directory, append-only, written
  under a file lock: one line when a job ends, one per check, one per
  five-hour lockout, one per
  subagent call the plugin decides unless the mode is `off` (`decision`: the
  call's type and model, the first 100 characters of its description, the
  brief's length, the tier, the outcome and its reason, and the readings it
  rested on; best effort, a failed write is logged), one per rating of a
  successful job's result (`use`; the last one counts), and one per valid
  `decide` request (`admission`, below). A check records the
  program's name, not its arguments. When a job ends, its row records the
  `--brief-file` path if supplied and the session from `--session` or,
  when omitted, `CLAUDE_CODE_SESSION_ID`. The report matches hand-offs by
  session and start time, so the brief can be edited or copied.
  `lockout --last` prints the reset time of the newest 5-hour lockout
  that has one. `run --cause
  <word>` stores why a job was handed off.
  Jobs record a boolean `write` role, which a resume inherits. For
  older rows without `write`, `sandbox: "workspace-write"` identifies a
  write job. The role also determines which jobs count toward result use.
  Jobs record stakes, model, effort and the sources of both selections.
  A legacy resume without a recorded model omits the model flag.
  A guard refusal writes a `stop` row with `session`, `kind`, `artifact`,
  `brief_file`, `dir`, `resume_of`, `reason`, `codex_weekly` and `until`.
  Job and stop rows include `readings` with the limit name, percent used,
  reset and read times in epoch seconds, and source. They take the longest
  Codex window over six hours from the guard and Claude's weekly and model
  windows from the existing usage cache, even if old. No probe or lock is
  needed. Readings over five minutes in the future are skipped.
  A review that reaches the limit after launch gets a job row with status `limit`. The
  plugin records each stretch reminder's session, reasons, calls, context size and
  sequence, and each context notice's session, threshold and context size. At the
  next ordinary prompt or session end, a message with reminders gets a
  `stretch-end` row with its final call and reminder counts.
  The same command accepts routing decisions, agent starts and breaker outcomes.
- **Claude usage.** `claude-usage` reads model-scoped weekly limits as
  section 5 says. It finds Claude Code through `$CROSSFEED_CLAUDE`, then
  `PATH`, then `~/.local/bin`, `/opt/homebrew/bin` and `/usr/local/bin`.
- **Billing.** When `CODEX_API_KEY` is nonblank, Codex may bill jobs to that
  key even though the app server checks plan quota. `quota` reports only the boolean
  `codex_api_key_set`. Text runs warn before launching Codex. When a quota
  probe detects the key, even without quota data, `/crossfeed status` warns
  and auto mode gives Claude one billing notice per conversation, at the
  next prompt or tool result.
- **Quota.** `quota` asks `codex app-server` for the account's rate limits,
  with no model turn. If that fails it reads the last rate-limit event in
  the newest 8 Codex session logs and reports its age and the app server's
  error.

The data directory is `$CROSSFEED_HOME`, else `$CLAUDE_CONFIG_DIR/crossfeed`,
else `~/.claude/crossfeed`. Exit codes of `run`: 0 done, 1 failed, 2 usage
error, 75 launch stopped or Codex usage limit, 124 timeout, 127 Codex not
found, 130 for an interrupt handled during an allocated job.

### Artifact rounds and receipts

Before launching a tagged review, crossfeed locks the ledger, counts completed and
in-flight reviews, and reserves the new job ID with a start row. Each artifact gets
one fresh review. Each fresh review roots its own chain of up to two checks. A failed job
releases its slot and any recorded thread can still be resumed. An unmatched start expires after its execution timeout plus ten
minutes. Further launches need `--owner-ok` with 1–500 trimmed characters. The start
and end rows retain that text. Untagged reviews proceed without a reservation.

Job records store `artifact` and `round`, both null for an unlabelled job.
For a labelled job, the dispatcher assigns the round under the ledger lock
when it appends the record. It adds one to the count of earlier `done`
jobs with that artifact and kind. Failed or interrupted attempts leave
that round available for the next attempt. `role_file` and `output_schema`
store absolute paths for files supplied on that turn, or null. The role
body goes into the Codex prompt between the preamble and brief.

`receipt` selects the last matching `done` job in ledger order and uses
the last `use` rating for that job. It takes the verdict from a string
`verdict` in a JSON object in `result.md`, or returns null otherwise.
Run the review with `--output-schema` to produce a structured verdict.
A checked path is stale when its modification time in epoch nanoseconds
is strictly later than `started` converted to epoch nanoseconds. Older
ledger entries without labels still count in `report`.

## Other hosts: `decide`

A host other than Claude Code, such as an orchestrator that starts Claude
and Codex workers, can ask the dispatcher before each start whether to run
it as planned, move it to the other provider, or wait. `decide` keeps
nothing between calls except the reading caches and one ledger row. It has
none of the plugin's pace, pressure, breaker or reminders, so a burst that
fills the 5-hour window between two calls is not caught early.

### Contract 1

`python3 -I crossfeed.py decide` reads one JSON object on standard input
and prints one JSON object. A leading UTF-8 BOM is accepted. Times are
epoch milliseconds. Every answer exits 0, including an error answer
`{"contract": 1, "error": "..."}`; exit 2 means standard input could not be
read. Unknown request fields are ignored. An unknown contract version or an
invalid field gives an error answer, probes nothing and writes no row.

| Field | Type, default | Meaning |
| --- | --- | --- |
| `contract` | 1, required | |
| `host` | string of 1-64 characters, required | recorded in the row |
| `session` | string or null | recorded in the row |
| `provider` | `claude` or `codex`, required | what the host plans to start |
| `model`, `effort` | string or null | the planned model and effort, for the planned provider |
| `claudeFallbackModel` | string or null | the Claude model to start if Codex work moves to Claude; null is the host's default |
| `movable` | bool, false | the host allows the other provider |
| `background` | bool, true | a worker, not the user's foreground session |
| `description` | string, "" | short title, used for the tier |
| `brief` | non-empty string, required | the task text, used for the tier |
| `kind` | `task`, `review`, `research` or null | selects the Codex model and effort (see **Model and effort** above). Null uses the subagent judgment defaults. |
| `stakes` | `routine` or `important`, routine | for the Codex model table |
| `codexStopPercent`, `shedPercent` | number in (0, 100], 85 | as the plugin options |

The answer:

- `contract`: 1. `action`: `run`, `route` or `defer`. `provider`: where to
  start; for `defer`, the planned one.
- `model`, `effort`: what to start with; null means the host's default. A
  `defer` echoes the planned values. Call `decide` again before the
  deferred start, because `until` may be the other provider's reset.
- `until`: for `defer`, the retry time, or null when none is known; null
  for the other actions.
- `tier`, `fitReason` (from section 2) and `reason`.
- `codex`: `status` (`read` or `unavailable`); `stopped`, a boolean that
  is false when the reading is unavailable; and `g`, `stopReason`,
  `weeklyPercent` (the longest reported window over 360 minutes), `readAt`
  and `problem`, each null when unknown.
- `claude`: `fiveHour` and `sevenDay`, each `{"status": "read",
  "percentUsed", "resetsAt"}`, `{"status": "absent"}` or `{"status":
  "unavailable", "problem"}`; and `modelBucket` for the Claude model that
  would start: null, or `{"family", "state", "percentUsed", "resetsAt"}`.

A window missing from a readable `/usage` is absent: some plans have no
5-hour window, and the rules that need a window are then inactive. A
probe that failed is unavailable.

### The decision for other hosts

- **Claude block:** a background start while the 5-hour window is at or
  above `shedPercent` and its reading has not expired (section 3, without
  the pace rule), or a start on a model whose family limit is `full`
  (section 5), or any start while the 7-day (all models) window is at 100%
  and has not reset. A full family or a full week blocks, because a start
  then fails at once. The plugin can refuse background starts at the
  five-hour shed threshold and can notify on a full model family. The
  block for a full all-models week applies to `decide`. A model with no
  known family has no family block.
- **Codex stopped:** the dispatcher's launch guard over the same reading.
  `run` and `decide` call the same function.
- **Codex headroom `g`:** as section 4, from the same reading. As in the
  plugin, a reading dated more than 5 minutes ahead is unavailable, and one
  dated less than that counts as read now. `g` and stopped are computed
  separately, so a reading more than 15 minutes old can stop a start while
  `g` is unknown.

For a planned Claude start: if the host allows a move, the tier is B,
crossfeed can select a Codex model, and either `g > 0` or a Claude block stops
the start while Codex is not stopped, `route` to Codex with the selected
model and effort; else `defer` on a Claude block; else `run`. For a
planned Codex start: if Codex is stopped, the host allows a move and the
fallback Claude model has no Claude block, `route` to Claude with that
model and the default effort; else `defer` if Codex is stopped; else
`run`, filling a null model or effort using the same rules as a fresh job.
If model selection fails, crossfeed skips the move to Codex or keeps
the planned values and puts the error in `reason`. `decide` prints no
model notices and reads the ledger only for an unpinned fallback.

Claude's retry time is the latest reset among its active blocks, or
unknown when one of them has none. Codex's retry time is the first whole
minute after the decision at which the launch guard passes on the same
reading. A window longer than 6 hours has a rising stop (section 4), so
this can come hours before its reset. When no minute passes before the
latest reset of the windows that stop Codex, the retry time is that
reset. A stopping window with no reset, and Codex's limit flag, which
names no window, leave it unknown. `until` is the earliest known retry
time of the planned provider and, when the start may move there, of the
other provider. Both assume use does not grow.

### Readings

`decide` takes no readings from the host. It reads Codex as `quota` does,
and Claude through the `/usage` probe of section 5, whose parser also
reads `Current session` (the 5-hour window) and `Current week (all
models)` (the 7-day window) for this command. The cache entry keeps the
`result` that `claude-usage` returns and the plugin reads, unchanged, and
adds an `admission` part with the two windows. That part is kept 5 minutes
when read and 1 minute when the probe failed or its text had no known
line. `decide` treats an entry without `admission` as a miss and probes
again. An unavailable reading cannot establish a block on that provider.
A known block on the planned provider can still trigger a move to the other one.

Each answer to a valid request appends one `admission` row: `host`,
`session`, the `planned` provider, `movable`, `background`, `action`,
`provider`, `until`, `model`, `model_source`, `tier`, `reason`, `codex_g`, `codex_weekly`,
`five_hour`, `seven_day` and `bucket_state`. The source is null when
crossfeed made no Codex model selection. A failed write leaves the
answer unchanged.

### One rule set in two runtimes

The rules `decide` shares with the plugin (fit classification and reason, the stop line,
headroom, the 5-hour shed and expiry, family state, family lookup and the
two default percentages) exist in `hooks/policy.ts` and in the dispatcher.
`tests/conformance/policy-v1.json` holds cases for each, with expected
values written by `tests/conformance/generate.mjs` from the TypeScript
functions. The Python suite checks the dispatcher against the file, and
`make test` and a CI job rerun the generator with `--check`, which fails
when the committed file differs. The Python regexes follow JavaScript's:
ASCII `\b`, `\w` and case folding, `.` not matching `\r`, U+2028 or U+2029,
and lengths counted in UTF-16 code units.

### Orca worker starts

The prefix makes the decision before Orca creates a worker. At that point
it has both the task text and the argument that selects the agent. Orca
plugin hooks have a two-second limit per plugin. A cold quota probe can
outlast it. The launch hook lacks the task text, and the prompt hook runs
after the worker terminal exists.

V1 calls `decide`'s admission logic only when it can match the proposed
worker to the accounts it can read and obtain the full brief:

- The command must be `orchestration worker-start` with explicit
  `--environment local` and `--agent claude` or `--agent codex`.
  The worktree may be omitted, `current` or `new-child`.
- The parser accepts the switches `--full`, `--json` and `--keep-open`.
  The supported value flags are listed in `ORCA_VALUES` in
  [the dispatcher](../scripts/crossfeed.py). Unfamiliar flags, missing values and switches written with `=value` pass through. Orca validates values such as `--timeout-ms` only when the start reaches it. This also leaves explicit run, terminal and retry
  selection to Orca, including `--run`, `--terminal` and `--retry-of`.
- SSH and WSL environments pass through. So do starts with a nonblank
  `CODEX_HOME` or `CLAUDE_CONFIG_DIR`. Both providers must have empty
  account lists in the result of `orca account list --json`.
- Supply exactly one brief source. The prefix reads `--spec` directly.
  For `--spec-file` it reads a regular file as UTF-8 or BOM-marked UTF-16.
  Relative paths use `ORCA_CLI_CWD` when set, otherwise the current
  directory. A file argument of `-` passes through with stdin untouched.
- For `--task` the prefix asks Orca for `orchestration task-list --environment local --full --json`,
  forwarding `--from` when present. It needs a run ID and exactly one
  matching task with a complete spec. Blank briefs and failed lookups pass through.
- The coordinator sets `--movable` only if the user left both agent and
  model open. A start naming a model can still be deferred, but cannot
  switch agents. An effort without a model passes through.

The request uses host `orca`, the terminal handle from `ORCA_TERMINAL_HANDLE`
as the session when available, and `--task-title` as the description when given.
It marks the worker as background, uses routine stakes and leaves the kind
and fallback Claude model null. Valid requests use the usual admission ledger.

A run keeps the original command. A route replaces all occurrences of
`--agent` with one selection and leaves every other argument in order.
The prefix ignores model and effort suggestions so Orca can apply the new
agent's defaults. If it cannot report the change on stderr, it uses the
original command. A defer returns a receipt and exit 75 before launch.
Lookup or decision errors pass through to Orca. The prefix executes the
selected start once. The [reference](reference.md#orca-workers) describes
the receipt and how a coordinator handles grouped starts and retries.

## Architecture

Ports and adapters.

| File | Role |
| --- | --- |
| `hooks/policy.ts` | pure functions: eligibility, fit, pressure, headroom, decision |
| `hooks/text.ts` | pure text builders |
| `hooks/config.ts` | options with defaults and validation |
| `hooks/core.ts` | the session state machine, engine-free |
| `hooks/register.ts` | the only code that touches Claude Code's hook API |
| `scripts/crossfeed.py` | execution, quota reading, ledger, `decide` for other hosts |

Claude Code's function-hook API is early access. Keeping every decision out
of `register.ts` means an API change touches one thin file. Other hosts
call the dispatcher's `decide`, which has its own copy of the rules it
needs, held equal to `policy.ts` by the case file.

The main agent starts ordinary hand-offs as background shell commands.
They belong to Claude Code's task tracking and survive a plugin reload.

If a hook throws, it logs the failure. A hook fault before admission lets
the original event continue.

## How to tell whether it works

`/crossfeed report` shows, for the last 7 days:

- **weekly limits** show the last reading per window for each limit.
  This is a lower bound on usage. A window can reset early. The report
  orders readings by read time and groups consecutive reset times within
  one hour. It skips missing resets, readings taken after
  their own reset and windows last read before the cutoff.
- **lockouts**: turns that ended with a rate-limit error while the last
  five-hour reading was 95% or more, and the time from each to its window's
  reset. This is the time the window stayed closed, an upper bound on time
  lost;
- **jobs** by outcome, Codex tokens and median job time. The report counts
  each thread's tokens once across resumes. Each job adds only the increase
  over the highest total recorded earlier, even before the reporting period.
- **first-delivery checks** shows how many jobs passed their first check
  out of completed jobs checked, by kind. Checks after unfinished jobs
  appear separately. Checks with exit 126 or 127 are skipped.
- **completed write jobs with a check** gives the number checked out of
  completed writes by kind.
- **subagent calls** counts ineligible calls, hand-offs to Codex and eligible
  calls that stayed on Claude, including calls another hook later refused.
  For `run`, the report considers fresh `subagent` jobs in start order.
  Each matches the newest unmatched hand-off in the same session at or
  before the job's start, if there is one, so an earlier hand-off that never
  ran does not take its place. A job counts for one hand-off at most. Both
  need a session ID. A job appears only after it ends.
- **agent starts** by origin and outcome, and **breaker stops**. These counts are unavailable until background events have been recorded.
- **read job results used** groups successful read jobs by kind and shows
  their latest rating (`yes`, `partly` or `no`) or counts them as unrated.
- **jobs by model** counts all recorded jobs, including resumes. A missing
  model name counts under `Codex default`. Each model in the window also
  shows the earliest UTC start date of any fresh `auto` job on that model,
  even before the window, if one exists.
- **launches stopped at the Codex stop** counts pre-launch guard refusals
  by kind. These launches have no job record.
- **nudges** counts stretch reminders and context notices.
- **stretch reminders followed by a fresh Codex job from the same session within 10 minutes**
  shows how many delivered stretch reminders had a matching job, out of all
  stretch reminders in the period. It compares the reminder time to the job's
  start time. A job appears only after its end row is written. Resumes do not count.
- **admissions** counts `decide` answers by host and action, when there are any.

Compare weeks with similar work before and after enabling crossfeed. Compare
the lockout count and time to reset. For each kind, look at the number
checked alongside the first-check pass rate and the number of read results
used. Compare Codex weekly usage with the stop at the time of each reading.
The ten-minute count measures the timing of hand-offs. A job can follow a
reminder even if the coordinator was already planning to launch it.

## Limits

- No measurement yet shows that hand-offs reduce lockouts, or what they
  cost in Claude usage.
- Astra's weight in the Codex weekly allowance has yet to be measured.
  How often Claude follows the start-of-task rule is also unknown.
- The reserve that shrinks with time remaining is a judgment call. Concurrent launches can each pass the
  guard before either job's usage appears in a reading, and near the reset
  the stop leaves little room for that overshoot.
- Switching to or from `off` changes the next composed prompt and may
  cause a cache miss.
- In a very heavy window, demand can be several times the window's capacity
  and only part of it can move.
- The fit rules are keyword heuristics. They will misfile some briefs.
- Orca decisions use local default-account readings. Without an explicit
  Claude model, the prefix cannot see a family limit on the default model.
  A blocked Claude worker may route to Codex with unknown Codex headroom.
  Orca can still fail to start that worker.
- Parallel Orca starts can all route on the same quota reading. An admission
  row records a decision. It does not measure worker usage.
- The Orca skill stores the dispatcher's absolute path. Regenerate it after
  an update so the coordinator uses the current copy.
- The controller's constants were derived by calculation, not tuned on
  measurements. Apart from the options listed in the README they are fixed
  in code.
- A Codex job starts with none of the conversation. A thin brief gives a
  poor result.
- Claude's reading comes from its last API response and Codex's from its
  app server, with a session-log fallback. Unknown Codex headroom prevents
  redirection and hand-off reminders. The standing rule still applies.
  `run` proceeds on unknown quota.
- The breaker acts on this conversation's registered tasks. Claude Code
  exposes no admission event for some forked skills. Usage reports can
  lag behind requests already in flight.
- Model limits are parsed from text Claude Code prints for people. A change
  in that text makes the reading fail (no limit is acted on) until the
  parser is updated. A feature request to expose these limits to plugins
  would remove the parser.
- A Claude lockout interrupts the conversation. Hand-offs move individual
  tasks while Claude can still coordinate and review them.

## References

Routing and budgets:

- Ong et al., "RouteLLM: Learning to Route LLMs with Preference Data",
  [arXiv:2406.18665](https://arxiv.org/abs/2406.18665)
- Chen, Zaharia and Zou, "FrugalGPT: How to Use Large Language Models While
  Reducing Cost and Improving Performance",
  [arXiv:2305.05176](https://arxiv.org/abs/2305.05176)
- Ding et al., "Hybrid LLM: Cost-Efficient and Quality-Aware Query Routing",
  [arXiv:2404.14618](https://arxiv.org/abs/2404.14618)
- Taberner-Miller, "ParetoBandit: Budget-Paced Adaptive Routing for
  Non-Stationary LLM Serving",
  [arXiv:2604.00136](https://arxiv.org/abs/2604.00136)
- Qin et al., "Pathwise-Budgeted LLM Routing: Online Allocation with K-Bit
  Tail-Cost Learning", [arXiv:2611.05835](https://arxiv.org/abs/2611.05835)

Coding agents and delegation:

- Samway et al., "Scaling Inference-Time Compute with Teams of Coding
  Agents", [arXiv:2610.17471](https://arxiv.org/abs/2610.17471)
- Xiang et al., "Cross-Model LLM Code Review: Should you use Claude to
  review Codex or vice versa?",
  [arXiv:2607.21656](https://arxiv.org/abs/2607.21656)
- Huang et al., "SWE-Shift: Evaluating Coding Agents in Evolving
  Workspaces", [arXiv:2610.32196](https://arxiv.org/abs/2610.32196)
- skrode's delegation benchmark, which measured that handing small tasks to
  another model raised the planner's token use while pass rates stayed the
  same: <https://github.com/gabrielqfr/skrode/blob/main/docs/benchmark.md>
- A practitioner's routing rules for Claude and Codex:
  <https://github.com/steipete/agent-scripts/blob/main/skills/codex-first/SKILL.md>

Benchmarks consulted: [Terminal-Bench](https://www.tbench.ai/),
[SWE-bench Pro](https://labs.scale.com/leaderboard/swe_bench_pro_public_v2),
WebDev Arena.
