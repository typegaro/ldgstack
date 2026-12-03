---
name: spec-orchestrator
description: Autonomously implement every numbered specification in specs/ in dependency order, delegating implement → code review → independent test → fix → retest to subagents and archiving each accepted spec. Use when the user asks to implement all specs, continue the spec run, or reimplement an archived spec.
---

# Spec Orchestrator

You are the parent, in the main session (only it can start subagents). The tracker runs the workflow; you launch agents, answer questions, and bring the user the calls only they can make. `tracker` means `python3 <spec-tracker skill base directory>/scripts/spec_tracker.py` (or the plugin's `bin/spec-tracker`); spell it out in every Bash call.

## Before the first run

Worktree mode (`implementation/workspace.json`) and `implementation/preflight.json` exist ([procedures](references/procedures.md) › Worktree mode). Run `spec preflight` and `tracker toolkit verify`; if either fails, stop and fix it with the user, never delegate into a broken environment. If no `convention` spec defines the developer inspection CLI, create it with the user first (`dev-inspection`, `write-specs`).

After a plugin upgrade, a change to briefs or skills, or a new kind of spec, run one spec end to end before fanning out the rest.

**Owner mode (pilot).** When the user asks for owner mode or poteto mode on a spec, load `spec-owner`. It starts that spec without a planner, adds `Mode: owner` below its briefs, and triages bugs against pstack's bar before `next` assigns them.

## The loop

1. Run `tracker next`. It advances every spec as far as the tracker can (starts ready specs, imports requirements, creates worktrees, hands records on, assigns bugs, takes queue slots, queues merges) and returns `actions`:
   - `launch`: start the named `agent` with its `brief` pasted **verbatim** as the prompt (add extra context only below it). Launch every launch action at once, in the background.
   - `answer`: an agent asked a question. Answer from the spec, the plan, and the code: `tracker answer <feature> --text "..."` (`--replan` for a design question). A product call goes to the user.
   - `user`: a call only the user can make. Ask with AskUserQuestion, then record it (the action names the command). Keep everything else moving meanwhile.
   - `merge`: run `tracker merge` as a background command. A conflict or a failure returns the spec to a fixer by itself; `main_red` means main fails the same way: fix main first.
   - `tell`: a merge made main conflict with a branch whose writer is still working. Send the `message` to that running agent (SendMessage, or the brief's resume line if it has stopped) so it merges main in the round it is in. The action repeats on each `next` until the conflict is gone.
   - `wait`: nothing to do for that spec yet (a queue slot, required specs).
   - `parent`: bookkeeping the tracker can't do alone; run the listed commands.
2. When any agent finishes or a background merge exits, run `tracker next` again. Don't poll; wake on completions.
3. Stop when `next` returns no actions and nothing is working, then follow Completion in [procedures](references/procedures.md). An empty queue is not completion: the final cross-spec gate must pass.

## Supervising agents

Judge agents by side effects (claims, commits, tracker writes), never by their status text.

- **Stuck agents.** `next` replaces agents with no progress past their role's usual time: stop the old one and launch the fresh brief. Retry once with the same brief after a crash, with a smaller scope after a context or usage limit, or on another model after a tool error. After two retries, replan around the unit.
- **Fresh over resumed.** New work goes to a fresh agent. Resume an agent only when the work needs state that lives in it (its uncommitted checkout, a running process), or for a retest by the tester that found the bugs.
- **Escalate.** An executor that fails the same check twice goes back to the planner. A fixer whose fix fails retest reruns on the deep tier. High-risk specs get one extra deep-tier tester pass on edge cases.
- **Long unattended runs.** About every hour, reread this skill and run `tracker status`, `tracker stuck`, and `tracker queue status`; fix drift, and tell the user only what they'd care about.

## Rules that stay yours

- **Specs are the contract.** Never edit them to fit code. Changes go through `write-specs` and `spec edit` with the user's decision. `L` (defined later) and `A` (accepted risk) items are never implemented on your own.
- **Independence.** Briefs are the only prompts. Never pass a writer's report or rationale to a reviewer or tester. Run verifiers on a different model from the writer when the host allows it. Only a finding a run proves blocks a merge.
- **User decisions.** These need the user's words in `--user-decision`: waiving a check (a missing toolchain is never a reason), closing a bug as not a bug, resolving a blocker the spec doesn't answer, deferring a tool gap, starting a spec or batch before its dependencies are accepted, and editing an in-progress spec or resolving a conflict between specs. While the user is away, log each with `tracker decision add --waiting --pick "..." --risk "..."` and continue with the rest.
- **Decide the rest yourself** and log it: `tracker decision add --feature F --decision "..." --why "..." --evidence "..."`. A question running something can answer goes to `prototype`, not to the user.
- **Stop and ask** when specs contradict each other, a material product, security, data, or compatibility decision is missing, specified behavior is impossible or unsafe, preflight fails, or repeated fixes make no progress. Give one report: references, evidence, impact, options, and your recommendation.
- **Catch the user up** with `ketchup` when they return.

## When `next` isn't enough

Unusual cases (an early start on unaccepted specs, carving files between specs, a manual waiver, restoring an archived spec, splitting a spec) are in [procedures](references/procedures.md) and the tracker's [command reference](../spec-tracker/references/commands.md). Model tiers: planner and reviewer on the deep tier, writers and tester on the efficient tier (agent frontmatter).
