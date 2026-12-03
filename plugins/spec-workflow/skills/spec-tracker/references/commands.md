# Spec tracker: command reference

Agents use their assignment verbs and the parent uses `tracker next` (see the spec-tracker skill). These are all the underlying commands, for unusual cases.

Implementation records under `implementation/active/` and `implementation/archive/` are managed only by this CLI. Its JSON is authoritative, its Markdown is generated; a hook blocks direct edits to both. Records are coordination state; `specs/` remains the source of truth.

Invoke it as `python3 <this skill's base directory>/scripts/spec_tracker.py` (or the plugin's `bin/spec-tracker` wrapper); `tracker` below stands for that. Spell it out in every Bash call: shell state doesn't persist between calls, and zsh doesn't word-split a `$TRACKER` variable.

Run from inside the project. The root is the nearest directory containing `specs/` and one of `CLAUDE.md`, `AGENTS.md`, `.git`; override with `SPEC_WORKFLOW_ROOT`. Put `--json` before the command for machine-readable output. Every subcommand has `--help`.

## Roles and handoffs

Each mutation requires the record's current role:

| Role | May do | May hand off to |
|---|---|---|
| parent | `requirement add/import`, `bug assign/close`, `check waive`, `blocker resolve`, `tool-gap defer`, `assign`, `answer`, `plan add`, `spec-sync`, `archive`, `restore`; light path (below) | planner, implementer, reviewer, tester, fixer, toolsmith (open tool gaps) |
| planner | `plan add`, `blocker add` | parent (after `plan add`) |
| implementer | `requirement implemented`, `file add`, `check add`, `blocker add`, `pr open` | reviewer (`pr open` in worktree mode), tester (see below), parent |
| reviewer | `check add`, `bug add`, `tool-gap add`, `blocker add` | tester (no open bugs or tool gaps), parent |
| tester | `requirement tested`, `check add`, `bug add/verify/reopen`, `tool-gap add`, `blocker add` | parent |
| fixer | `file add`, `check add`, `bug fixed`, `blocker add`, `pr open` | reviewer (`pr open` in worktree mode), parent |
| toolsmith | `file add`, `check add`, `tool-gap resolve`, `blocker add` | tester (no open tool gaps), parent |

Normal flow: `init` (the record starts with the parent, status `new`) → parent derives requirements → planner → parent (`assign --from-plan`) → implementer (executor, per batch) → reviewer → tester → parent. Findings go back through parent → fixer → fresh review → tester; tool gaps through parent → toolsmith → tester. No role hands off to the tester while a tool gap is open.

- Any subagent role may `handoff --to parent --question "..."` (status `needs_answer`) instead of improvising. The parent runs `answer <feature> --text "..."` (back to the asker, same status as before) or `--replan` (to the planner, status `planning`). Answers appear in later briefs' `Decisions`.
- `init --early` (parent) starts a spec whose unaccepted dependencies are all in progress or startable, without a user decision: the record stores `early` and `blocked_on`, `status` shows `blocked_on_pending`, `assign --from-plan [--batch N]` and `brief --batch N` refuse a batch whose plan `**Requires:** <ids>|none` line names an unaccepted spec (no line = all of `blocked_on`), and `gate acceptance` and `archive` fail until all of `blocked_on` are accepted. `--parent-confirmed --user-decision` overrides a batch (stored in `dependency_overrides`).
- `handoff --to planner --parent-confirmed` also works while the executor has implemented nothing.
- `handoff --to implementer` needs a stored plan when the spec has more than 3 requirements or more than one area (top-level dirs of the implementer lane, plan ownership, changed files), unless `--parent-confirmed --reason "..."`. `handoff --to planner|tester` creates a read-only assignment when none is active.
- `implementer → tester` skips review only when a reviewer check already passed, every requirement implemented since then was also added since then, and no bug is unresolved. The handoff records `review_skipped`.
- With `--parent-confirmed`, the parent may `requirement add/import` and `blocker resolve` while the record is in any role; the role at the time is logged.
- **Light path** (parent role, `--parent-confirmed`): `requirement implemented|tested --evidence-from <check>` marks a requirement from an existing passed check (`tested` needs a tester check run after the requirement was implemented), shown as parent-attested in the record and gate. `check add` re-records a mechanical check the parent ran, never a reviewer's or tester's check.

`requirement list` (any role) shows IDs, spec references, and verification, without implementation evidence.

Only the parent agent passes `--parent-confirmed`; subagents never do. `--user-decision` must quote or faithfully summarize what the user actually said. Never fill it in with the parent's own judgment.

## Notes on commands

**PRs and queues** (worktree mode, procedures › Local PRs, CI, and queues). The writer's last command is `pr open`, which refuses (record kept with the writer) on a branch without commits, a conflict with main, a blocking PR check (e.g. a reused migration number), or a failing fast CI tier; with a `ci` section in workspace.json the direct `handoff --to reviewer` is refused. Records join the review queue (`ready_for_review`) and test queue (`ready_for_test`, `ready_for_retest` first) by themselves; `brief --role reviewer|tester` needs the record's slot, else it names `queue wait`. Your `claim` holds the slot and your handoff frees it. `ci-*` checks are recorded only by CI runs; they are the writer's evidence and never replace the reviewer or tester.

**Claims.** `claim <assignment>` (an agent's first command) binds the agent to its lane; the hook refuses a second agent's claim. Every `brief` targets a new agent: when the role's active assignment is already claimed, `brief` reissues it (same paths, new ID, the old one released as `brief: claimed by an earlier agent`) and warns on stderr. This covers a finished agent and one that died at the usage limit. To continue the earlier agent instead, resume it with SendMessage and no new brief. `--fresh` forces a new assignment even when it is unclaimed.

**Toolsmith alongside the fixer.** With open tool gaps while the record is with the fixer, `assign <feature> --role toolsmith --paths <disjoint globs> --alongside --parent-confirmed` keeps the fixer's lane and sets `side_role: toolsmith`. The side toolsmith may run toolsmith commands (`tool-gap resolve`, `toolkit add|verify`), and its brief's next command is `tracker join <feature> --completed "..."`, which releases its lane. Handoffs to the reviewer or tester wait for `join`. A plain `assign` for the fixer keeps the side lane; `assign --release` ends both.

**Carve-outs.** `assign --carve <glob> --from <ASSIGNMENT>` moves a narrow glob, which must lie inside the other spec's lane, into the new assignment. The giving assignment records `carved` and the receiving one records `carved_from`. The hook treats the glob as outside the giving lane, and the giving role's brief shows `except <glob> (carved out to ...)`. An `assign` overlap error lists each overlapping pair, the narrowest existing non-overlapping globs, and the carve command when it applies.

Bug, blocker, gap, and assignment IDs are fully qualified (`BUG-<feature>-001`); short forms (`BUG-001`) are accepted.

## Gates

`ready-test` (also enforced on handoff to reviewer or tester) fails when: the spec hash changed, an open blocker exists, no requirements are tracked or any is unimplemented, no current-generation check passed, or the latest current-generation result of any check is `failed` (except a tester's own check, which the tester re-runs on retest). Handoff to the tester also requires a current-generation reviewer pass and fails while a tool gap is open. Restore, spec synchronization, reimplementation, and fixer work advance the implementation generation so stale review/test evidence cannot satisfy gates.

A gate error for a failed or `not_run` check names the role that must re-record it (the reviewer or tester for their own checks, else the fixer) and the parent's exact handoff command; that role re-records it under the same name.

`acceptance` additionally requires every requirement tested, every bug `verified` or `closed_not_a_bug`, no open tool gap (resolved or deferred with a user decision), no check whose latest result is `not_run` or `failed` (including the tester's own), a passing check **recorded by the reviewer** (or a light fix round's `rereview-skipped`), and a passing check **recorded by the tester**. In worktree mode each of those checks stores the branch's patch id: the review and the tester check must cover the patch that would land (a clean merge of main keeps it; any later commit needs a new review and test). Records without patch ids keep the older rule (the tester's check after the latest review). A failed `ci-fast` that main shares (`main_red` in the merge queue) doesn't count against the spec. Static code reading alone cannot satisfy the tester's part. With a `ci.fast` tier in workspace.json it also needs a passing `ci-fast` on the branch's current SHAs, and after the merge queue returned a conflict, a reviewer check passed after it. A passing gate lists parent-attested requirements and `not_applicable` checks.

A `not_run` check doesn't block review or (re)test handoffs, but it blocks acceptance: run it, or the parent asks the user for a waiver. Always name it in your report. A missing toolchain or database is an environment defect to fix, never a waiver reason. `not_applicable` (with the reason as evidence) is for a check that doesn't apply, such as a missing inspection `check all`; it never blocks.

`tracker archive` and `spec archive` recheck their gates, so chaining them after a failed gate archives nothing; still chain with `&&`.

Severity scale: see the spec-tracker skill.

## Blocker report

Use this structure for every specification blocker. Record it with `blocker add --report`, and return it to the parent:

```markdown
## BLOCKER: Short title

- Specification: `<id>:R<n>` or `specs/NNNN-slug.md` section
- Requirement: concise quotation or faithful summary
- Evidence: code, contract, schema, or runtime fact exposing the problem
- Impact: what cannot be implemented or verified safely
- Conflict: other specification or behavior involved, if any
- Decisions needed: exact questions the parent must resolve
- Options: compatible choices and their consequences
- Recommendation: preferred choice, labeled as a recommendation
- Work status: completed, untouched, and blocked areas
```

## Command catalog

Every command takes the feature first, then any item ID.

```bash
tracker init specs/0000-project-bootstrap.md [--early]   # --early: dependencies in progress or startable; batches gate on **Requires:**
tracker status [0000-project-bootstrap]
tracker requirement list 0000-project-bootstrap
tracker requirement implemented 0000-project-bootstrap REQ-001 --evidence "..." [--location be/internal/database]
tracker requirement tested 0000-project-bootstrap REQ-001 --evidence "..."
tracker file add 0000-project-bootstrap be/internal/database/pool.go
tracker check add 0000-project-bootstrap --name go-tests --method "go test ./..." --result passed|failed|not_run|not_applicable --evidence "ok 14 packages"
tracker bug add 0000-project-bootstrap --title "..." --severity high --spec-ref "..." --environment "..." \
  --reproduction "<command>" --expected "..." --actual "<output>" --evidence "..." --ran   # or --unproven / --preexisting
tracker check add 0000-project-bootstrap --name code-review ... --as reviewer      # parallel verify: --as reviewer|tester
tracker handoff 0000-project-bootstrap --to parent --as tester --completed "..." --remaining "..."   # each verify role ends so
tracker capacity                                                                   # free memory, load, room for more runs per auto slot class
tracker stuck                                                                      # idle assignments, with the retry rule
tracker decision add --feature 0000-project-bootstrap --decision "..." --why "..." --evidence "..."   # --waiting --pick --risk
tracker decision list --waiting ; tracker decision resolve D-001 --answer "<the user's words>"
tracker bug assign|fixed|verify|reopen|close 0000-project-bootstrap BUG-0000-project-bootstrap-001 ...
tracker blocker add 0000-project-bootstrap --summary "..." --report "<blocker report>"
tracker handoff 0000-project-bootstrap --to tester --completed "..." --remaining "..." [--checks-not-run "..."]
tracker gate 0000-project-bootstrap ready-test|acceptance
tracker spec-check 0000-project-bootstrap
tracker overlap [--depth N]          # changed files (or first N path parts) shared by active records
tracker overlap --plans              # pairs whose planned ownership globs / active lanes may select the same files
tracker tool-gap add 0000-project-bootstrap --capability ext.mock.oauth --requirement REQ-003 [--requirement ...] --why "..."
tracker tool-gap resolve GAP-0000-project-bootstrap-001 --tool fake-oauth --evidence "..."   # toolsmith; tool must provide it and pass verify
tracker tool-gap list [0000-project-bootstrap] [--open]
tracker toolkit list [--capability C] | summary | verify [name ...]
tracker toolkit add|update <name> --capability C --command "..." --location be/cmd/<tool> --smoke "..." --owner-spec 0022 --mode read-only|mutating [--guard "..."]
tracker toolkit remove <name> --reason "..."
tracker risk 0000-project-bootstrap high|normal --parent-confirmed      # high: fresh reviewer each round; normal: one review, then the fix diff
tracker bug follow-up 0000-project-bootstrap BUG-... --reason "..." --parent-confirmed [--user-decision "..."]   # low (medium with a decision) leaves the gate
tracker follow-ups                                                     # follow-up bugs in active and archived records
tracker bug add 0000-project-bootstrap ... --parent-confirmed --found-by final-review   # the parent files a finding (e.g. the final review)
tracker restore 0000-project-bootstrap --touches REQ-003 REQ-007 --parent-confirmed      # narrow defect: only these requirements reset
tracker assign 0000-project-bootstrap --role implementer --from-plan --batch 2 --parallel --parent-confirmed   # one more executor, disjoint lane
tracker assign 0000-project-bootstrap --release --assignment ASSIGN-... --parent-confirmed                  # end one parallel lane (parent)
tracker join 0000-project-bootstrap --assignment ASSIGN-... --completed "..."                            # an executor ends its batch lane; siblings keep theirs
tracker worktree create 0000-project-bootstrap [--repos be fe] [--base <branch>] --parent-confirmed   # <repo>/<branch> checkouts
tracker worktree status [0000-project-bootstrap]                       # changes, ahead/behind main, merged, test slot holder
tracker worktree merge 0000-project-bootstrap --parent-confirmed       # after the acceptance gate; all repos or none
tracker worktree remove 0000-project-bootstrap [--force --user-decision "..."] --parent-confirmed
tracker toolkit verify [name ...] [--feature 0000-project-bootstrap]   # worktree mode: smokes run in <repo>/main, or that spec's checkouts
tracker abandon 0000-project-bootstrap --reason "..." --user-decision "..." [--superseded-by 87] --parent-confirmed   # split/replaced spec; record kept in implementation/abandoned/
```

Worktree mode (`implementation/workspace.json`), local PRs, CI, and the queues are described in the orchestrator's procedures.

```bash
tracker pr open 0000-project-bootstrap --completed "..." --remaining "..."   # implementer/fixer: commits, merge-tree vs main, PR checks, ci.fast, then -> reviewer
tracker pr open 0000-project-bootstrap --completed "..." --remaining "..." --light "test-only fix"   # fixer, low bugs, small safe diff: -> tester
tracker handoff 0000-project-bootstrap --to tester --completed "..." --remaining "..." --light "..."   # the same without a ci section
tracker pr status [0000-project-bootstrap]                # re-checks open PRs against main; --json: prs[] with repos, fast_ci, review_rounds, queue
tracker pr return 0000-project-bootstrap --parent-confirmed   # a PR that now conflicts goes to the fixer with an assigned bug
tracker ci run 0000-project-bootstrap [--tier full] [--parent-confirmed]   # records ci-<tier>; log under implementation/ci/<feature>/
tracker queue status                                      # --json: queues.{review,test,merge}.{slots,holders,waiting}, merge.last, agents
tracker queue wait test [--feature 0000-project-bootstrap] [--timeout 2h]   # polls every 2 s; exits 0 with the item once it has a slot
tracker queue hold test --feature 0000-project-bootstrap --class stack --run "make e2e"   # a writer's stack run takes a test slot
tracker queue add merge 0000-project-bootstrap --parent-confirmed   # after gate acceptance; add test F --class browser --priority 1 also works
tracker queue run merge --parent-confirmed                # one item: merge main in, ci.fast + pre_merge, ff main, archive, re-check PRs, post_merge
tracker assign 0000-project-bootstrap --role tester --read-only --slot-class browser --parent-confirmed
```

A reviewer or tester brief without a slot refuses and names `queue wait` (`--parent-confirmed --user-decision` overrides).

The toolkit manifest (`implementation/toolkit.json`) is project-wide and CLI-only; see `test-toolkit` for capabilities and tool rules. Gap IDs are `GAP-<feature>-NNN`; `resolve` and `defer` take the qualified ID alone, or `<feature> GAP-NNN`.

Bug and blocker IDs are fully qualified (`BUG-<feature>-001`, `BLOCKER-<feature>-001`); the short forms (`BUG-001`) are accepted too.

Parent only:

```bash
tracker requirement import 0000-project-bootstrap [--exclude-amended] [--parent-confirmed]
tracker requirement add 0000-project-bootstrap --spec-ref "0:R4" --verification "observable acceptance criterion" [--parent-confirmed]
tracker requirement implemented|tested 0000-project-bootstrap REQ-004 --evidence "..." --evidence-from <check> --parent-confirmed
tracker check add 0000-project-bootstrap --name lint ... --parent-confirmed
tracker check waive 0000-project-bootstrap <check-name> --reason "..." --user-decision "..." --parent-confirmed
tracker bug close 0000-project-bootstrap BUG-0000-project-bootstrap-001 --reason "..." --user-decision "..." --parent-confirmed
tracker blocker resolve 0000-project-bootstrap BLOCKER-0000-project-bootstrap-001 --resolution "..." --parent-confirmed
tracker tool-gap add 0000-project-bootstrap --capability be.fault --requirement REQ-042 --why "..." --parent-confirmed   # parent fallback, any role
tracker tool-gap defer GAP-0000-project-bootstrap-001 --reason "..." --user-decision "..." --parent-confirmed
tracker spec-sync 0000-project-bootstrap --reason "..." --parent-confirmed
tracker archive 0000-project-bootstrap --parent-confirmed
```

`requirement import` adds one requirement per `- **R<n>**` bullet (continuation lines and nested items included, suffixed IDs like `R16a` kept) with `--spec-ref <id>:R<n>` and the Markdown-stripped text as verification. It also adds each older requirement a bullet cites after `replaces`, `amends`, or `removes` (`3:R11`, `22:R7, R9`, `9:R7-R9`); `--exclude-amended` skips those (spec-sync keeps the choice), `--include-amended` is an accepted no-op. It is idempotent. `spec-sync` re-imports itself: a requirement whose text changed, an amended target whose citing requirement changed, and a new requirement lose their implemented/tested marks (old evidence kept in `evidence_history`); unchanged ones keep theirs; removed ones retire. It reports `changed`, `added`, `retired`, keeps the generation and the plan, and marks the plan `stale` (shown in `status` and briefs, where `brief --batch N` still works with a warning) until a new `plan add`. Records with only hand-added requirements fall back to the old full invalidation plus `requirement import`.

Lanes and briefs (parent):

```bash
tracker assign 0000-project-bootstrap --role implementer --paths 'be/internal/db/**' be/cmd/migrate --parent-confirmed
tracker assign 0000-project-bootstrap --role tester --read-only --parent-confirmed
tracker assign 0000-project-bootstrap --release --parent-confirmed
tracker assign 0000-project-bootstrap --role implementer --from-plan [--batch N] --parent-confirmed   # the latest plan's ownership globs; early records also check the batch's Requires
tracker assign 0001-ui --role fixer --paths fe/src/chat/** --carve 'fe/tests/support/**' --from ASSIGN-0000-project-bootstrap-003 --parent-confirmed   # narrow glob out of another spec's active lane
tracker assign 0000-project-bootstrap --role toolsmith --paths 'tools/fault/**' --alongside --parent-confirmed   # beside an active fixer, disjoint lane
tracker join 0000-project-bootstrap --completed "..."   # the side toolsmith's last command
tracker brief 0000-project-bootstrap --role implementer [--batch N | --batch REQ-001..REQ-008 [--final-batch]] [--parent-confirmed [--user-decision "..."]] [--fresh]
tracker brief 0000-project-bootstrap --role planner
tracker claim ASSIGN-0000-project-bootstrap-001     # an agent's first command (from its brief)
tracker init specs/0003-x.md --parent-confirmed --user-decision "..."   # only to start before depends_on/amends are accepted
```

`status` shows `pending` steps (e.g. `spec-sync` then `requirement import` after `spec edit`); gates fail until they run.


Plans and questions:

```bash
tracker handoff 0000-project-bootstrap --to planner --completed "requirements derived" --remaining "plan it"
tracker plan add 0000-project-bootstrap --from - <<'PLAN'     # planner (or parent); validates the template headings
## Ownership
- `be/internal/db/**`
## Findings
...
## Batch 1: pool and migrations
**Requirements:** REQ-001, REQ-002
...
## Stop conditions
...
## Out of scope
...
PLAN
tracker plan show 0000-project-bootstrap [--batch 1] [--version 2]
tracker handoff 0000-project-bootstrap --to parent --question "plan names be/x.go:12 but it does not exist; use be/y.go?"
tracker answer 0000-project-bootstrap --text "use be/y.go; same function" [--replan]
tracker handoff 0000-project-bootstrap --to implementer --completed "..." --remaining "..." --parent-confirmed --reason "one-line fix"   # no plan
```

`brief --batch N` (a plan batch) carries only that batch's text and the ownership, and marks the last batch final. `brief --role implementer` refuses without a plan for more than 3 requirements or more than one area, and without `--batch` for more than 10 requirements, more than 2 areas, or a multi-batch plan; `--parent-confirmed` overrides both. Retest and fixer briefs list failed or `not_run` checks by exact name to re-record. `brief --fresh` releases the role's active assignment and issues a new one with the same paths (plan ownership if none), for a fresh agent on the next batch. Without `--fresh`, `brief` does the same automatically when an agent already claimed the assignment (stderr warning). Each brief has a `First turn:` line: one parallel read of the spec, `requirement list`, and (implementer) the files the plan batch names.

Requirements imported from a spec's `## Testability` section are flagged `testability`. Their `requirement implemented` evidence (including the light path) must name a registered toolkit tool whose smoke passed since its last change, plus its smoke check and `--help`, e.g. `--evidence "tool compute-fault (compute-fault crash --lease ID); --help documents it; smoke: toolkit verify compute-fault passed"`. The record stores the tool and its verification time.
