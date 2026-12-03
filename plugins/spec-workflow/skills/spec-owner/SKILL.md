---
name: spec-owner
description: Owner mode, a pilot that runs one spec the pstack way. One owner designs, builds, and proves it, agents that did not write the code verify the exact patch, and every bug they file is real and fixed before the merge. This is poteto-mode's Feature playbook adapted to Claude Code and the tracker. Load it as the parent when the user asks for owner mode or poteto mode on a spec, and as implementer, fixer, reviewer, or tester when the prompt carries a `Mode: owner` line.
---

# Spec owner (pilot)

Owner mode keeps everything ldgstack records (specs, requirement ids, the tracker record, gates, the merge queue) and changes how the work runs. In one project's archive a median spec took 4.3 hours, needed 3 tester rounds, and collected about 6 bugs, nearly half of them low. Most of the time went into fix and re-verify rounds started by findings no user would hit. Owner mode attacks those rounds. Measure it with `scripts/rounds.py` (below) before making it the default.

pstack's `poteto-mode` skill is the source. Read its Principles section. Skip its Subagents and model sections, its Playbooks list, and `worker.md`: they assume Cursor, and the mapping below replaces them.

## Mapping

| poteto-mode (Cursor) | Owner mode (Claude Code + tracker) |
|---|---|
| `poteto-agent` delegate, model slugs, `/setup-pstack` | The spec-workflow agents with their own models: `spec-implementer` is the owner, `spec-fixer` a fresh owner for a fix round, `spec-reviewer` and `spec-tester` the verifiers |
| `worker.md` kickoff rules | Owner and verifier rules below. Agents keep `ask` and `blocked`, and the tracker owns branches and merges |
| Opening a PR, Babysit, Shipping, `gh` | The owner's `done` (or `pr open` in worktree mode), parallel verify, `gate acceptance`, the merge queue |
| Verdict tied to `git patch-id` | Reviewer and tester checks already store the patch id, and acceptance compares it with the branch |
| Swarm verify, then one verifier after a minor fix | Parallel verify (reviewer and tester on the same patch), then a light round (`--light`, retest only) for a small fix of low bugs |
| `show-me-your-work` TSV | `tracker decision add` (same columns: decision, why, evidence, result) |
| `/deslop`, `/no-comments` from cursor-team-kit | `spec-workflow:deslop`, `spec-workflow:no-comments` |
| `control-ui`, `control-cli` | The project's verify skill (`create-verification-skill`) or registered toolkit tools |
| Fable or Gemini panels | Not available. Skip them |

## Parent

1. **The bar: every filed bug is fixed.** Don't ask the user about it and don't move filed bugs to follow-ups. The filter is at filing time: verifiers file only a failing run at this patch or a bug a user would hit, so every bug is real. The only follow-ups are the ones the tracker files itself (`--preexisting`, and low or medium `--unproven`). Ask the user only when a fix would change the spec.
2. **Before the spec.** Settle any fork that a run can settle with poteto-mode's Prototype playbook (`skills/poteto-mode/playbooks/prototype.md`), or with `interrogate` or `architect`. Then write the spec with `write-specs`. Write each `## Testability` item as a live check: a concrete scenario on the real surface with a pass condition, naming the verify skill's feature entry when one exists.
3. **Start with one owner, before `tracker next` does.** With `"owner": true` in `implementation/workspace.json`, `next` does this itself for every spec and appends `Mode: owner` to every brief; add only the goal below it. Without the flag: `next` starts ready specs with the planner, so start a pilot spec yourself: `tracker init specs/<spec>.md`, `tracker requirement import <feature> --parent-confirmed` (without it the owner gets a record with no requirements), `tracker worktree create <feature> --parent-confirmed` in worktree mode, then `tracker handoff <feature> --to implementer --completed "spec ready" --remaining "owner builds and proves it" --parent-confirmed --reason "owner mode: the owner plans"`. Run the loop as usual after that. Every brief `next` launches for a pilot spec (implementer, fixer, reviewer, tester) still goes in verbatim. Below it, add `Mode: owner` on its own line and the goal in one sentence. The implementer owns the whole spec, with no batches.
4. **Verify.** The owner's handoff starts parallel verify, with the reviewer and the tester on the same patch.
5. **Let `next` send every open bug to a fixer.** Read each bug first. A bug that contradicts the spec goes to the user as a question; don't close it yourself. When verifiers file slop or style as bugs, the bug is still fixed, and the next verifier brief gets a reminder of the filing rule.
6. **Fix with a fresh owner.** Below the fixer's brief, add `Mode: owner`, the goal, and the earlier owner's and verifiers' reports. The fixer is a writer, so the independence rule doesn't apply to it. The tracker picks the re-verify: a light round (retest only) for a small fix of low bugs, otherwise parallel verify again.
7. **Accept as usual.** `gate acceptance`, the merge queue or `worktree merge`, `spec archive`. When the spec added or changed something a user does, run `maintain-verification-skill` so the feature map covers it for the next spec.
8. **Measure.** `python3 <this skill>/scripts/rounds.py --ids <pilot spec ids>` compares the pilot specs with the rest of the archive.

## Owner (implementer or fixer with `Mode: owner`)

- Restate the goal and the smallest change that meets it. The spec is the whole bar: add no scope, check, or gate above it.
- You own the design. Without a `Plan:` you plan. Name the data shape first (the **model-the-domain** principle). When several shapes are valid, pick one and say why in a decision row.
- Build in small units that each end in a check, and commit each one (the **sequence-verifiable-units** principle).
- Prove it on the real surface before `done`. Run each Testability check with the project's verify skill or toolkit tools, and put the command and its output in your handoff. Inconclusive is not a pass: record it with `done --not-run "<check>: <why>"`. It holds the acceptance gate until the check is recorded again as passed (the gate error names who and how) or the user waives it.
- Before `done`, run `deslop` and `no-comments` over your diff. The verifiers no longer file slop.
- Log each real fork, pivot, or revert: `tracker decision add --feature <feature> --phase build --decision "..." --why "..." --evidence "<commit, file:line, check>" --result "..."`.
- In your report, name each principle that changed a choice, and the choice it changed.

## Verifiers (reviewer or tester with `Mode: owner`)

- You did not write the code. Check it and never take a claim on trust: rerun the checks the owner recorded (`tracker status <feature>`) at this patch. You don't get the owner's report, by the independence rule.
- File a bug only for a failing run at this patch or a bug a user would hit. Put slop, style, and hygiene in one line of your handoff, not in bugs. Mark a problem main already has `--preexisting`.
- Tester: drive each requirement's live check on the real surface. Report each requirement as verified, not verified, or inconclusive. Inconclusive is a `done --not-run "<check>: <why>"`, not a pass. When you later run that check and it passes, record it under the same name: `done --passed "<check>: <command and result>"`.
