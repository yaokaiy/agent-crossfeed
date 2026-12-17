# How agent-crossfeed works

This page explains how crossfeed decides where subagent work runs and what it does about background work. Setup and everyday use are in the [README](../README.md). Commands, the dispatcher and stored data are in the [reference](reference.md).

## Why

Much of what fills Claude's 5-hour window is execution: subagents, and long
runs of commands and edits. Several subagents started together can fill a
window within half an hour.

Some models also have a weekly limit of their own. In one heavy user's logs
it ran out before its reset three weeks in a row, once 2.3 days into the
week while the all-model week was at 54%. In that week about 28% of the
model's use (weighted by API prices) came from subagents that never asked
for it and inherited it from the main loop.

A usage meter shows how fast you are using Claude, and a delegation
command lets you move one task by hand. crossfeed decides for every
subagent call from the main loop at the moment it starts, and says why.

The name comes from aviation, where crossfeed lets an engine draw fuel from
the other side's tank so that neither runs dry first.

## Overview

```mermaid
flowchart TD
    S(["Claude wants to<br/>start a subagent"]) --> F{{"Task fit<br/>(keyword rules)"}}
    F -- "C: design, UX, naming" --> CL["Stays on Claude"]
    F -- "B: other eligible work" --> H{{"Codex has headroom?"}}
    H -- "yes" --> CX["Handed off to the Codex CLI"]
    H -- "no" --> CL
    CX --> R(["Claude is told to<br/>check the result"])
```

## How it routes

In `auto`, crossfeed asks Claude to decide before the first command of each
task whether to hand off substantial work worth a brief and a check.
It need not wait for a reminder. The prompt asks Claude to keep quick
commands, small edits, design, user discussion and work requiring
Claude-only tools for itself. A requested Claude model, reserve notice or
Codex stop takes precedence. Eligible subagent calls still follow the
routing rules below.

Design and front-end judgment keywords select tier C and keep an eligible call on Claude.
Other eligible briefs fall in tier B, including research, review and implementation
with or without a check command. In `auto`, these calls move whenever Codex has positive headroom.

Codex windows of six hours or less stop hand-offs at 90% usage. For a longer window
the stop rises from `codexStopPercent` (default 85%) to 100% as the reset approaches.
Without a reset time, the configured percentage applies. Crossfeed uses the tightest
current window. A missing or stale Codex reading keeps the subagent call on Claude
and suppresses hand-off reminders. The task-start rule stays in the prompt.
`run` checks quota again and proceeds if it is unknown. An explicit refusal
can stop a launch even without windows. With available or unlimited
credits, denied ordinary usage alone does not stop a launch. A reached limit,
a spend cap or the stop percentage still does.

When `CODEX_API_KEY` is nonblank, Codex may bill that key while crossfeed
checks plan quota. When a quota probe detects the key, `/crossfeed status`
shows a warning and `auto` notifies Claude once per conversation.

By default a call is considered when it names no
agent type or one of the general-purpose types (the `eligibleTypes`
option). Other agent types, calls that name a model (an empty `model` or
`inherit` counts as none), named or remote agents, calls made by a
subagent itself, and briefs that mention browser tools or other
Claude-only tools crossfeed recognises stay on Claude.

Claude’s five-hour pace and model-specific weekly usage inform notices. When the
main model runs ahead of pace or pressure reaches 0.3, crossfeed can remind Claude
to hand off checkable work. These reminders require headroom of at least one half.
At 90% of Claude’s five-hour window, the reserve notice asks Claude to finish the
current step and leave a hand-off note. Mode `off` pauses steering.

A routine subagent hand-off uses the judgment model (Astra by default) with high effort.
Mark a fresh launch `--stakes important` for work the owner
calls important, publication, or work that is hard to undo. Important execution uses
Astra with high effort, and important judgment uses Astra with xhigh effort.

For an acceptance review, supply `--kind review --artifact ID`. Resume the reviewer’s
thread for up to two checks on fixes. A further review requires the owner’s words
in `--owner-ok`. The receipt reports the latest successful review.
If the Codex guard stops a review or Codex ends it at its usage limit, the caller
reports the work as unreviewed. It must leave the review for a later retry.
Crossfeed prints a retry time when it can determine one. For other job kinds, do the work yourself. If a running non-review job hits the limit, text output gives that instruction and JSON reports `status` as `limit` with exit 75.

The exact rules and formulas are in [design.md](design.md).

## Background work

A few workflows running at once can fill the 5-hour
window before the pressure rule reacts, so
crossfeed also checks every agent start Claude Code exposes. The window is
short at `shedPercent` (85% by default), or when the current pace would
fill it within 15 minutes and before its reset. While it is short,
crossfeed refuses new background Claude work, including workflow agents
and descendants of background work. A subagent the main loop waits for
passes this check and follows the usual hand-off rules. At the first reading at or above
the shed line, the breaker selects the background workflows, agents and
teammates this conversation has registered and tries to stop them with
TaskStop. It reports explicit denials and retries those tasks on later
readings at or above the line. A pace warning can arrive before anything
stops. Breaker messages name stopped tasks or denied stops and explain
how to resume each stopped workflow with a known run ID. Both the warning
and the breaker messages reach Claude on the next eligible main-loop tool
result or ordinary prompt. Mode `off` disables this protection.

## What you get

- A routing decision for every subagent call from the main loop, with its
  reason in one line.
  `/crossfeed status` shows the readings, the pressure, what would be
  handed off now, and why the last call was or was not.
- Notices about pressure, model limits and the 5-hour reserve, plus a note when the context
  reaches 200k tokens. Hand-off reminders repeat during long
  hands-on stretches and arrive sooner as the context grows.
- Model-specific weekly usage, pace and state in status.
- While the 5-hour window is short, crossfeed refuses new background Claude agents. At the shed line, the breaker tries to stop this conversation’s registered background tasks.
- A local record of each routing decision outside `off` mode (a decision
  whose write fails is logged and left out), with its reason and the
  readings it rested on, and of every finished job: how long it took, the
  Codex token count it reported, and, when recorded, whether its check
  passed or its result was used. `/crossfeed report` sums up the last 7
  days, including the lockouts it saw. It opens with the last reading in
  each weekly window, a lower bound on use. A window can reset early.
  The report shows how many completed writes had a check. First-check
  results for completed and unfinished jobs appear separately.
- A hook fault before admission lets the original call proceed.
- A small footprint: no daemon, no database, no MCP server. The dispatcher
  is one Python file that uses only the standard library, and it also works
  [without the plugin](reference.md#the-dispatcher).

## Measured so far

The first five rows come from one heavy user's Claude Code logs. That measurement counted
general-purpose calls with briefs of at least 100 characters as routable. The last three rows come from building
crossfeed itself, where implementation jobs were given to Codex by hand
with the same kind of brief and check the plugin uses.

| Measure | Result |
| --- | --- |
| Lockouts of the 5-hour window in the 30 days before installing | 6, with Claude locked for 12.9 hours in total |
| Of those, windows in which three or more routable subagents started within 10 minutes | 3 of the 6 |
| Share of a locked window's usage that came from routable subagents | about a quarter (median; 4% to 42%) |
| Fastest burn on record, on the first day installed | 7 routable subagents started within 73 seconds, and the window was full 29 minutes after its reset |
| Share of that window's usage from routable subagents | 63% |
| Implementation jobs handed to Codex with a test command | 10, and all 10 passed their tests on first delivery |
| Codex time per job | 7 minutes (median; 5 to 16) |
| Codex quota used | about 5 points of one week's quota on that user's plan, two review jobs included |

Usage shares are estimates: tokens are weighted by API price ratios,
because the subscription's own weighting is not published. Nothing was
handed off during the fastest burn: version 0.1.0 could not find Codex in
that session. Version 0.1.1 fixed that. A
before and after count of lockouts needs more weeks of use and is not in
yet.

## Limits

- Astra's weight in the Codex weekly allowance and how often Claude
  follows the start-of-task rule have yet to be measured. The reserve that shrinks as the reset approaches, the 85% shed line and the 15-minute pace line are judgment calls.
- Concurrent launches can each pass the guard on the same quota reading.
- Switching to or from `off` changes the next composed prompt and may
  cause a cache miss. The static instructions are present in `auto`.

- Hand-offs aim to make lockouts rarer and later. A before and after count
  is not in yet (see [Measured so far](#measured-so-far)), and what the
  hand-offs themselves cost in Claude usage has not been measured.
- Fit uses keywords drawn from published benchmarks and one practitioner's routing rules.
  It can misclassify a brief. The report groups completed jobs’ first checks and result ratings by job kind.
- Orca routing covers local starts on default accounts. Parallel workers can share a quota reading.
  A Claude worker using its default model can encounter a family limit the prefix could not see.
  See the [Orca rules](design.md#orca-worker-starts).
- In a very heavy window only part of the usage can move, so a lockout can
  still happen.
- The breaker acts only on background tasks this conversation registered.
  Claude Code exposes no admission event for some forked skills, and usage
  readings can lag behind requests already in flight.
- A Codex job starts with none of the conversation's context. Thin briefs
  give poor results.
- Running the command in the background and checking the result are
  instructions to the model, not something the plugin can enforce.
- The pressure controller's constants were calculated, not tuned on
  measurements, and most are fixed in code. The model-limit thresholds
  come from replaying three weeks of one user's logs.
- Model limits are read from text Claude Code prints for people. If the
  lines crossfeed reads change, it stops seeing model limits until it is
  updated. If only a reset time cannot be read, it uses the all-model
  weekly reset time, or acts only from 80% when there is none.
- A Claude lockout still interrupts the conversation. crossfeed hands off
  individual tasks before that point.

## Research behind the design

The routing rules draw on published work on LLM routing, budget pacing and
coding-agent teams. crossfeed does not reproduce these papers' results, and
its own thresholds have not been tuned on measurements yet.

| Paper | What crossfeed takes from it |
| --- | --- |
| Ong et al., [RouteLLM: Learning to Route LLMs with Preference Data](https://arxiv.org/abs/2406.18665) (2024) | Routing is decided per request. "Which model suits this task" is a separate question from "how tight is the budget". |
| Ding et al., [Hybrid LLM: Cost-Efficient and Quality-Aware Query Routing](https://arxiv.org/abs/2404.14618) (2024) | How much work goes to the other model can be tuned at run time. Crossfeed checks available Codex headroom at each routing decision. |
| Chen, Zaharia and Zou, [FrugalGPT: How to Use Large Language Models While Reducing Cost and Improving Performance](https://arxiv.org/abs/2305.05176) (2023) | Choosing the model per query can cut cost at the same quality. Unlike the paper's cascade, crossfeed routes each call once, because a second attempt would spend quota too. |
| Taberner-Miller, [ParetoBandit: Budget-Paced Adaptive Routing for Non-Stationary LLM Serving](https://arxiv.org/abs/2604.00136) (2026) | Budget pacing as a closed loop. The pressure controller reacts to a forecast of the window in place of a fixed threshold. |
| Qin et al., [Pathwise-Budgeted LLM Routing: Online Allocation with K-Bit Tail-Cost Learning](https://arxiv.org/abs/2611.05835) (2026) | One expensive task can exhaust what is left of a budget, so the controller's line for "too fast" is a forecast of 95%, which leaves a margin below a full window. |
| Samway et al., [Scaling Inference-Time Compute with Teams of Coding Agents](https://arxiv.org/abs/2610.17471) (2026) | What delegation buys depends on the stage that is delegated and on the models in the team. Crossfeed judges fit per brief and reports outcomes by job kind. |
| Xiang et al., [Cross-Model LLM Code Review: Should you use Claude to review Codex or vice versa?](https://arxiv.org/abs/2607.21656) (2026) | In the paper Claude's review raised Codex drafts from 71.6% to 89.7% on 116 tasks, and the reverse order did not pay off. In crossfeed Codex does the work and Claude is told to check the result before reporting it. |
| Huang et al., [SWE-Shift: Evaluating Coding Agents in Evolving Workspaces](https://arxiv.org/abs/2610.32196) (2026) | Every coding agent the paper tested did worse when the task changed during a run. Crossfeed asks Claude to state the goal, decisions and check command in the brief before handing it off. |

The full source list, including the benchmarks consulted, is in
[design.md](design.md#references).
