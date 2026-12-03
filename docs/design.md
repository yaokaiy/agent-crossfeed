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
4. Every job the dispatcher finishes leaves a record: what ran, how long it
   took, how many Codex tokens it used, and, when a check was run, whether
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
- A Codex result is a claim. The model is told to check it, and jobs
  without a recorded check are counted as unchecked.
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
| C | the brief is under 100 characters; or the head contains one of the words design, architect…, ux, ui, frontend / front-end / front end, css, styling, layout, look and feel, naming, brainstorm… | never |
| A | the brief contains a check command (`pytest`, `unittest`, `npm test`, `pnpm test`, `yarn test`, `cargo test`, `go test`, `make test`, `make check`, `tox`, `jest`, `vitest`, `mvn test`, `gradle test`, `ctest`, `rspec`, `claude plugin test`) and the head or brief contains one of implement…, refactor…, migrat…, rename, port, convert, fix… failing / broken, make … pass, reproduc…, bisect, triage, log(s), flaky, upgrade, bump | when headroom is at least 0.5 |
| B | every other eligible call: research, reading code, review, implementation without a recognised check command | when pressure is at least 0.3 and headroom is above 0 |

Why these tiers. Published agentic coding benchmarks, a study of agents
whose requirements change during a run, a study of cross-model code review,
and one practitioner's published routing rules informed them (see
[References](#references)). Read together they suggest that the strongest
models of both vendors are close on repository-level implementation tasks
with a clear target, that Claude models tend to lead where judgment about
design and front-end quality matters, and that an executor does worst when
the brief is not fixed. So work with a fixed brief and a check goes in tier
A, and design work stays. This project did not re-verify the numbers in
those sources, and it has not measured that Codex does tier A work as well
as Claude on any user's tasks. The rules are heuristics: outside `off` mode the
ledger records decisions with their tier and reason, as far as the write
succeeds, and jobs with the check results and ratings recorded for them, so
the rules can be corrected from outcomes.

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
- Claude's weekly use `w` adds `b = 0.25 * clamp((w - 75) / 15, 0, 1)`.
  Pressure is `P = max(p, b)`.

The all-models week also has a pace of its own. Its even-pace line is
`L = 100 * clamp(1 - (reset - now) / 7 days, 0, 1)`. The week is full
at 100% used, ahead at `w >= L + 5` or `w >= 90`, and on pace otherwise.
The state is unknown if the latest applied usage reading omits the week,
the reset is missing or has passed, or the reading was applied more than
5 minutes ahead of the current clock. Within the same week there is no
other age limit. An older percentage is a lower bound on use.

The controller sees only usage that has been reported, and a subagent's
usage arrives minutes after it starts. Several subagents started together
can use most of a window before `p` moves. So calls are counted as well:
when 2 eligible tier A or B calls have stayed on Claude in the last 10
minutes of the session, the next call is decided with `P` taken as at least
0.3. A call that something else then refuses, so that no subagent starts,
is taken out of the count when the refusal arrives. A burst affects only
subagent decisions.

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
off. Hand-offs taper over the last 10 to 20 points before the stop, sooner
when the reset is far away. A window of 6 hours or less gives 0 at 90%
used and 1 below. With several windows the smallest value counts,
excluding any whose reset time has arrived. A fresh reported limit gives known headroom of 0. Absent a
reported limit, an empty set of current windows gives unknown headroom.
A missing reading or one dated more than 15 minutes from now also gives
unknown headroom. Routing uses 0 for unknown headroom.

For the surplus, take the longest Codex window over 360 minutes. It needs
a future reset, a reading within 15 minutes of now and no reported limit.
With `length` and `left` as above, the surplus in percentage points is
`fine(100 * (length - left) / length - usedPercent)`: how far use is below
an even pace that reaches 100% at the reset. With `f = left / length`, it
turns on at `fine(min(15, S * left / length / 2))`, that is
`min(15, S * f / 2)` points, so the closer the reset, the smaller a surplus
has to be to count. It is active when it reaches that
and `g >= 0.5`. At 92.3% of the window elapsed (`f` 0.077) and 40% used,
the surplus is about 52.3 points and turns on at about 3.3.

The stop, the headroom, the surplus and its thresholds are computed from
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

**Subagents.** An eligible call stays in `off` mode or at zero headroom.
It also stays without a 5-hour reading. Tier C always stays. Mode `always`
hands off the remaining calls. In `auto`, tier A goes at `g >= 0.5` and
tier B at `P >= 0.3`. A burst, the all-models week ahead or full, or
an active Codex surplus can each raise effective pressure to 0.3.

To attribute a tier B hand-off in `auto`, crossfeed asks whether pressure
and the burst alone would have handed it off, keeping the usual 5-hour
reading requirement. If the call would have stayed, the first applicable
cause is `account-week` or `codex-surplus`, in that order.
The command passes it as `--cause`. Other hand-offs have no recorded cause.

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

**Main loop.** Hand-offs are on with `g >= 0.5`, steering enabled, no
5-hour reading at or above 90%, and at least one of these reasons:

- `pressure` when there is a 5-hour reading and `P >= 0.3`
- `limit` when the main model's family is ahead or full
- `account-week` when the all-models week is ahead or full
- `codex-surplus` when the surplus is active
- `always` in that mode

A missing 5-hour reading leaves the reserve inactive. The other reasons
can still turn on main-loop hand-offs. The status line marks the all-models
week `ahead` for both ahead and full, and shows the active Codex surplus
rounded down to whole points. `/crossfeed status` shows the account-week
state and pace, surplus or reason it is unavailable, and current hand-off
reasons. The tier lines show the current subagent routing decision.

The pressure and family notices use their own reasons. An all-models
week ahead or full, active surplus or `always` produces a balance-on
notice unless the conversation already received one as its last balance
notice. It names the applicable facts. At the start of each task, before
the first command, Claude is asked to give Codex execution with a checkable
result. Examples include fixing failing tests, a change across several
files, three or more dependent shell steps, and searches across many files.
Claude keeps the conversation, design and UX decisions, steps requiring
Claude-only tools and edits under about 20 lines. The brief gives the
goal, prior decisions, paths, constraints, check and expected answer.

After a balance-on notice, known headroom below 0.5 triggers balance-off.
With enough headroom, balance-off requires all reasons to have cleared,
an `ok` account week below `L + 2` and a known surplus below two thirds
of the points it turns on at (10 when that is 15).
These lower thresholds apply only to withdrawing the notice. Unknown
readings alone leave the last notice in place. Balance-off asks Claude
to do execution itself unless a subagent call is refused. Selecting
`off` clears the remembered balance notice silently.

The stretch reminder fires once per ordinary user prompt, on the first
counted main-loop tool result at or after `stretchCalls` (default 12)
when hand-offs are on. Bash, Edit, Write, Read, Grep, Glob and NotebookEdit
count. The reminder lists the active reasons and gives a `run --kind task`
command. Refused calls and tools run by a subagent do not count.

At 90% of the 5-hour window, reserve takes precedence at delivery. Claude
gets the reserve notice once per window and is asked to finish the current
step, keep a hand-off note and start no new autonomous work. Pressure,
family, balance and stretch advice is suppressed while in reserve.
Subagent admission uses its own rules above. Pressure, reserve, family and
balance notices can arrive with a main-loop tool result or an ordinary
user prompt. A refused tool call, slash command or meta prompt does not
carry them. Prompt submission uses the readings already held.

Notices and the stretch count belong to a conversation. Claude Code reports
`/clear` and a resume as the end of a session without a new start; after
either, they begin again, and later commands and records carry the new
session id. Readings and the pressure state are kept.

## What a hand-off looks like

1. The plugin saves the subagent's brief to a file through the dispatcher
   (`crossfeed.py stash`).
2. It refuses the subagent call. The refusal text holds the tier, the
   reason for the hand-off and one command to run. The explanation uses the readings from
   the decision, including the weekly figures when they caused the hand-off.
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
stop in `auto` and `always`. In `off` the hook omits it. Live readings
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
- **Effort.** Reasoning effort defaults to `high` and is an option.
- **Model.** On a fresh job, a nonempty `--model` wins. Otherwise
  `--kind review`, `--kind research` and `--kind subagent --tier B` use
  `gpt-6.2-astra` if it appears under `models[].slug` in
  `$CODEX_HOME/models_cache.json` (default directory `~/.codex`).
  `CROSSFEED_JUDGMENT_MODEL` replaces the slug, and an empty value
  disables the choice. If the slug is absent, the cache is unreadable
  or malformed, or the work is another kind (default `task`), Codex uses
  its own default. A resume keeps the prior model selection and rejects
  `--model`. To try another model after Codex rejects a cached model,
  start a fresh job with `--model`.
- **Launch guard.** After validating the brief and arguments, `run`
  reads quota before allocating a job directory, including for a resume.
  A missing reading or one dated more than 5 minutes ahead prints a quota
  warning and the launch proceeds. A window counts until its reset, or,
  without a reset time, when the reading is at most 15 minutes old.
  A reported limit stops the launch only with a reading that fresh and at
  least one counted window. Any counted window of at most 360 minutes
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
  `codex_edited`. A write job also includes `observed` and `head_moved`.
  The ledger uses the same edit and comparison fields. Codex's successful
  file-change events supply the edit paths. Paths inside the job directory
  are shown relative to it, preserving the event's filename. A read
  job's warning uses those paths. Shell edits may escape that warning.
  Job rows record `write` and a legacy `sandbox` label for the role so
  0.5.0 readers can count and resume jobs.
  A preflight refusal has status `not-started` with an `error` reason,
  null `id` and `result_path`, and an empty `result`.
- **Failures are told apart.** Codex's own usage-limit message gives exit
  code 75 and a line telling the model to do the work itself; hand-offs stop
  once a later quota reading reports the limit. Any other failure of a Codex
  that started gives exit code 1 with the last log lines. Nothing is retried
  automatically. An exit
  code of 0 without a result is a failure. An error event during a run that
  still finished with a result is not.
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
  rested on; best effort, a failed write is logged), and one per rating of a
  successful job's result (`use`; the last one counts). A check records the
  program's name, not its arguments. A job records the `--brief-file` it
  was given, which links a hand-off's decision to the job started from it,
  and, when `--session` is omitted, the session in `CLAUDE_CODE_SESSION_ID`.
  A job's line is written when it ends, so a running job is not linked yet.
  A hand-off whose brief could not be saved, or whose command `run` rejected
  before it started a job, has no link. `lockout --last` prints the
  reset time of the newest 5-hour lockout that has one. `run --cause
  <word>` stores why a job was handed off.
  Decisions include `account_week` (percent, even-pace line and state) and
  `codex_surplus` in points to one decimal, with null for missing data.
  Jobs record a boolean `write` role, which a resume inherits. For
  older rows without `write`, `sandbox: "workspace-write"` identifies a
  write job. The role also determines which jobs count toward result use.
  Jobs record the selected model (null for the Codex default) and
  `model_source` (`flag`, `judgment`, `codex-default` or `resume`).
  A resume copies the earlier model field and continues the Codex thread
  without passing a new model flag.
  A `stop` line records the session, kind, tier, prior job on a resume,
  reason and longest counted weekly window's use when available. The
  plugin sends `record` a JSON line of type `nudge` for each delivered
  `balance-on`, `balance-off` or `stretch`. The line records the session,
  kind, reasons and the call count (null for balance notices). Writes are
  best effort on both prompt and tool-result delivery.
  The same command accepts routing decisions, agent starts and breaker outcomes.
- **Claude usage.** `claude-usage` reads model-scoped weekly limits as
  section 5 says. It finds Claude Code through `$CROSSFEED_CLAUDE`, then
  `PATH`, then `~/.local/bin`, `/opt/homebrew/bin` and `/usr/local/bin`.
- **Quota.** `quota` asks `codex app-server` for the account's rate limits,
  with no model turn. If that fails it reads the last rate-limit event in
  the newest 8 Codex session logs and reports its age and the app server's
  error.

The data directory is `$CROSSFEED_HOME`, else `$CLAUDE_CONFIG_DIR/crossfeed`,
else `~/.claude/crossfeed`. Exit codes of `run`: 0 done, 1 failed, 2 usage
error, 75 launch stopped or Codex usage limit, 124 timeout, 127 Codex not
found, 130 for an interrupt handled during an allocated job.

### Artifact rounds and receipts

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

## Architecture

Ports and adapters.

| File | Role |
| --- | --- |
| `hooks/policy.ts` | pure functions: eligibility, fit, pressure, headroom, decision |
| `hooks/text.ts` | pure text builders |
| `hooks/config.ts` | options with defaults and validation |
| `hooks/core.ts` | the session state machine, engine-free |
| `hooks/register.ts` | the only code that touches Claude Code's hook API |
| `scripts/crossfeed.py` | execution, quota reading, ledger |

Claude Code's function-hook API is early access. Keeping every decision out
of `register.ts` means an API change touches one thin file, and a second
adapter for another host can reuse the rest.

The main agent starts ordinary hand-offs as background shell commands.
They belong to Claude Code's task tracking and survive a plugin reload.

If a hook throws, it logs the failure. A hook fault before admission lets
the original event continue.

## How to tell whether it works

`/crossfeed report` shows, for the last 7 days:

- **lockouts**: turns that ended with a rate-limit error while the last
  five-hour reading was 95% or more, and the time from each to its window's
  reset. This is the time the window stayed closed, an upper bound on time
  lost;
- **jobs** by outcome, Codex tokens, and median job time;
- **checks**: for each tier, how many jobs' first recorded check passed, and
  how many jobs have no check;
- **subagent calls**: how many were not eligible, how many were handed to
  Codex and of those how many are linked by their saved brief to a job that
  has ended, and how many stayed on Claude (eligible calls it did not hand
  off, including any that another hook refused afterwards);
- **agent starts** by origin and outcome, and **breaker stops**. These counts are unavailable until background events have been recorded.
- **read job results used**: how many successful read jobs the model
  rated as used, partly used or not used, and how many it did not rate;
- **jobs handed off by cause**, including the all-models week and Codex surplus. Only fresh jobs count. A resume inherits the cause.
- **jobs by model** counts all recorded jobs, including resumes. A missing
  model name counts under `Codex default`.
- **launches stopped at the Codex stop** counts guard refusals. These
  launches have no job record.
- **nudges** counts balance-on notices, balance-off notices and stretch
  reminders separately.

Compare a week with crossfeed against a week without. Time locked out
should fall; most checked jobs should pass their first check in each tier;
Codex weekly use should stay below the stop calculated at the time of each reading. If one tier's pass
rate is clearly lower than the other's, its rules are wrong for your work:
change the options or open an issue with the numbers.

## Limits

- No measurement yet shows that hand-offs reduce lockouts, or what they
  cost in Claude usage.
- Astra's weight in the Codex weekly allowance has yet to be measured.
  How often Claude follows the start-of-task rule is also unknown.
- The 5-point all-models pace margin, the surplus threshold
  `min(15, codexStopPercent * f / 2)`, and the reserve that shrinks with
  time remaining are judgment calls. Concurrent launches can each pass the
  guard before either job's usage appears in a reading, and near the reset
  the stop leaves little room for that overshoot.
- Switching to or from `off` changes the next composed prompt and may
  cause a cache miss.
- In a very heavy window, demand can be several times the window's capacity
  and only part of it can move.
- The fit rules are keyword heuristics. They will misfile some briefs.
- The controller's constants were derived by calculation, not tuned on
  measurements. Apart from the options listed in the README they are fixed
  in code.
- A Codex job starts with none of the conversation. A thin brief gives a
  poor result.
- Claude's reading comes from its last API response and Codex's from its
  app server, with a session-log fallback. Unknown Codex headroom blocks
  hand-offs to Codex. A subagent hand-off also requires a five-hour reading. Weekly signals or `always`
  can still prompt main-loop hand-offs with sufficient headroom.
  Standalone `run` proceeds on unknown quota.
- Calls are counted per session. Subagents started from two sessions at
  the same time are not seen as one burst, and subagents that are already
  running cannot be moved.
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
