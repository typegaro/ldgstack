# spec-workflow

Spec-driven development for Claude Code and OpenCode, built on a fork of [pstack](https://github.com/cursor/plugins/tree/main/pstack).

Specs in `specs/` are the contract. For each spec, a deep-reasoning planner writes a batched plan, an implementer builds it batch by batch, a reviewer audits the code, a tester verifies real behavior, and a fixer fixes the findings. A tracker CLI runs the loop and enforces the gates, and the parent session archives a spec only when every gate passes.

pstack supplies the engineering half: the 24 principles, and skills such as `how`, `why`, `architect`, `arena`, `swarm`, `interrogate`, `tdd`, `unslop`, and the verification-skill generators. ldgstack adds specs, the tracker, worktrees with local PRs and queues, the test toolkit, and the inspection CLI.

Requires Python 3.10+.

## Install

### Claude Code

```text
/plugin marketplace add typegaro/ldgstack
/plugin install spec-workflow@ldgstack
```

Update with `/plugin marketplace update ldgstack`.

### OpenCode

Add the plugin to `opencode.json` (global `~/.config/opencode/opencode.json` or a project's), then restart OpenCode:

```jsonc
// OpenCode 1.x
{ "plugin": ["spec-workflow@git+https://github.com/typegaro/ldgstack.git"] }
// OpenCode 2.x
{ "plugins": ["spec-workflow@git+https://github.com/typegaro/ldgstack.git"] }
```

The plugin registers the skills, runs the path guard before file and shell tools, puts `spec` and `spec-tracker` on `PATH`, and maps the Claude Code tool names in the skills to OpenCode's.

On 2.x, plugins can't add agents yet, so link them once from a clone:

```bash
git clone https://github.com/typegaro/ldgstack.git
ldgstack/plugins/spec-workflow/opencode/install.sh                   # ~/.config/opencode/agents
ldgstack/plugins/spec-workflow/opencode/install.sh --project <dir>   # or <dir>/.opencode/agents
```

Agents inherit your default model. Set tiers per agent, for example `"agent": {"spec-planner": {"model": "<deep model>"}}` on 1.x, or install with `--copy` and add a `model:` line to the copied agent files on 2.x.

## Start a project

```text
CLAUDE.md or AGENTS.md          project rules: verification commands, inspection CLI, test accounts
specs/NNNN-<slug>.md            the specs, created with `spec new`; one convention spec defines the inspection CLI
implementation/preflight.json   {"commands": [...]} that every agent must be able to run
implementation/workspace.json   worktree mode: repos, slots, CI tiers, hooks
implementation/toolkit.json     created by `spec-tracker toolkit add`: durable test tools
.claude/skills/verify-<app>/    the feature map, made by `create-verification-skill`
```

Then ask the agent to write a spec (`write-specs`) or to implement all specs (`spec-orchestrator`).

## What's inside

**The spec loop** (ldgstack)

| Name | Purpose |
|---|---|
| `write-specs`, `adversarial-spec-review`, `spec-cli` | Write and review specs; `spec` is git for specs |
| `spec-orchestrator` | The parent's loop around `tracker next` |
| `spec-tracker` | Records, gates, assignments, PRs, queues |
| `spec-implementer`, `spec-reviewer`, `spec-tester` | Role rules |
| `test-toolkit`, `dev-inspection` | Durable test tools and the read-only inspection CLI |
| `workflow-retro` | Cost, friction, and conformance metrics from transcripts |
| `spec-owner` | Owner mode (pilot): one spec run the pstack way, with `rounds.py` to compare it with the archive |
| `deslop`, `go-practices`, `prototype`, `ldgstack` | Code cleanup before review, Go rules, settle a question by running it, plugin version |
| Agents | `spec-planner`, `spec-implementer`, `spec-fixer`, `spec-toolsmith`, `spec-reviewer`, `spec-tester` |

**The pstack fork**

| Name | Purpose |
|---|---|
| `engineering-principles` + `principle-*` | The 24 principles; the index is what agents load |
| `how`, `why`, `blast-radius` | How it works, why it is this way, what a change can break |
| `architect`, `arena`, `swarm`, `interrogate` | Design before code, parallel attempts, fan-out, adversarial review |
| `tdd`, `typescript-best-practices`, `benchmark-checklist` | Test-first fixes, TypeScript rules, vetting a measured number |
| `create-verification-skill`, `maintain-verification-skill` | The feature map: how to reach and prove each user-facing feature |
| `create-formal-verification-skill`, `maintain-formal-verification-skill` | Model-checked or property-tested invariants |
| `no-comments` + `comment-sicko` agent, `unslop`, `technical-writing` | Comment review, prose cleanup, docs |
| `poteto-mode` (+ playbooks), `figure-it-out`, `show-me-your-work` | pstack's agent style and playbooks, an auditable plan for work with no playbook, the decision trail |
| `correct`, `sharpen`, `ketchup` | Turn repeated corrections into checks, deepen a request, catch the user up |

**Guards**: `hooks/guard_paths.py` blocks direct edits to tracker state, spec files outside `spec new`, accepted specs, and subagent writes to `specs/`. It also enforces each writer's file lane. `hooks/brief_check.py` warns when an agent prompt isn't a tracker brief.

## The pstack fork

The files listed in `pstack/pstack.json` are copies of pstack at the pinned upstream commit, under pstack's names. They are edited only where the spec process needs it: Cursor tool and model names mapped to Claude Code, links to pstack skills we don't ship removed, and an `## In a spec run` section at the end of a skill.

```bash
pstack/sync.py status          # which files we edited, and which ones upstream changed since the pin
pstack/sync.py diff [FILE]     # our edits against upstream
pstack/sync.py update          # three-way merge upstream main into our copies, then move the pin
pstack/sync.py import FILE...  # take a new upstream file
```

Keep local edits small and at the end of a file where possible, so `update` merges without conflicts.

## The CLIs

`bin/spec` and `bin/spec-tracker` wrap `spec.py` and `spec_tracker.py`. To use them in your shell, put `bin/` on `PATH`. Every command has `--help`. The tracker's command reference is `skills/spec-tracker/references/commands.md`.

`spec-tracker ui` starts a read-only dashboard on `127.0.0.1:8733`: PRs, queues, agents, the spec pipeline, and activity.

## What is enforced, and what isn't

- **Enforced by the tracker and hooks**: spec hashes, gates (a current reviewer pass and later tester checks; `not_run` blocks acceptance), dependency order, role-gated commands, handoff order, file lanes, path guards, and recorded user decisions.
- **Honor system**: `--parent-confirmed` and `--user-decision` can be passed by any caller, and the Bash guard can't see every way a script writes a file. Whether the parent sends briefs verbatim is measured by `workflow-retro --conformance`, not enforced.

## Development

The Claude Code plugin is the source. After changing an agent or the version in `.claude-plugin/plugin.json`, run `python3 opencode/build.py`: it regenerates `opencode/agents/` and syncs the version into `package.json` and the `ldgstack` skill. Keep skill text in Claude Code terms; add a line to `mapping()` in `opencode/core.js` when a skill starts using a new Claude-only tool.

```bash
python3 -m unittest discover -s tests     # includes the OpenCode suite when node is installed
```

Set `SPEC_WORKFLOW_COMPAT_ROOT` to a real project to run the compatibility tests.

Known open problems are in [ISSUES.md](ISSUES.md). Past changes are in the git log.
